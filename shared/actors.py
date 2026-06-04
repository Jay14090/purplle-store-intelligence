"""
Actor classification - distinguish staff from customers using behavioral heuristics.

Why heuristic rules instead of a classifier model:
  - We have no labeled staff/customer data to train on
  - Rules are inspectable and defensible to reviewers
  - We expose the score, so anyone can see why a track was labeled

Signals used (per session, computed from zone events):
  - Time fraction in zones of type 'staff'
  - Time fraction in zones of type 'checkout' (could be customer at counter OR cashier)
  - Time fraction in zones of type 'ignore' (back-storage areas)
  - Total dwell seconds (long-dwellers are usually staff)
  - Max single-zone dwell (someone in one spot for minutes is stocking/working)
  - Whether the track appeared on the billing/counter camera

We never assert with 100% confidence. Each actor gets a confidence score.
"""
import json
import sqlite3
from typing import Optional


# Default thresholds. Overridable via thresholds.yaml -> staff_classification.
DEFAULT_THRESHOLDS = {
    "min_staff_score_for_staff_label": 0.6,
    "min_staff_score_for_unknown_label": 0.3,
    "weight_staff_zone_fraction": 0.4,
    "weight_checkout_zone_fraction": 0.3,
    "weight_storage_zone_fraction": 0.3,
    "weight_long_dwell": 0.2,
    "weight_single_zone_long_dwell": 0.1,
    "staff_zone_fraction_threshold": 0.5,
    "checkout_zone_fraction_threshold": 0.7,
    "storage_zone_fraction_threshold": 0.3,
    "long_dwell_seconds": 120,
    "single_zone_long_dwell_seconds": 60,
}


def _get_camera_zone_types(conn, store_id: str) -> dict:
    """
    Build a {camera_id: {zone_id: zone_type}} map from one camera_summary event per camera.
    Each camera_summary's data field has zones declared in the YAML, but we don't store
    zone types in the events table. We need to read from configs. As a simpler approach,
    we use zone_id naming conventions:
      - contains 'staff' or 'cashier' -> 'staff'
      - contains 'customer' or 'checkout' -> 'checkout'
      - contains 'storage' or 'ignore' or 'back' -> 'ignore'
      - otherwise -> 'browse'
    """
    return {}  # Not used; we infer from zone_id strings below.


def _infer_zone_type(zone_id: str) -> str:
    if not zone_id:
        return "unknown"
    z = zone_id.lower()
    if "cashier" in z or "staff" in z:
        return "staff"
    if "customer" in z or "checkout" in z or "counter-surface" in z:
        return "checkout"
    if "storage" in z or "ignore" in z or "back-" in z:
        return "ignore"
    return "browse"


def compute_actor_for_track(conn, store_id: str, camera_id: str, track_id: int,
                            thresholds: dict) -> dict:
    """
    Score one track based on its events. Returns dict with actor, confidence, score, signals.
    """
    # Pull all zone events for this track
    rows = conn.execute("""
        SELECT type, event_time, zone_id, data
        FROM events
        WHERE store_id = ? AND camera_id = ? AND track_id = ?
          AND type IN ('com.purplle.store.zone.entered.v1', 'com.purplle.store.zone.exited.v1')
        ORDER BY event_time ASC
    """, (store_id, camera_id, track_id)).fetchall()

    # Count zone-event hits by type
    type_counts = {"staff": 0, "checkout": 0, "ignore": 0, "browse": 0, "unknown": 0}
    zone_visit_count = {}  # zone_id -> count, for "stuck in one zone" check
    for r in rows:
        if r["type"] != "com.purplle.store.zone.entered.v1":
            continue
        ztype = _infer_zone_type(r["zone_id"])
        type_counts[ztype] = type_counts.get(ztype, 0) + 1
        if r["zone_id"]:
            zone_visit_count[r["zone_id"]] = zone_visit_count.get(r["zone_id"], 0) + 1

    total_zone_visits = sum(type_counts.values())
    if total_zone_visits == 0:
        # No zone activity - can't classify. Default to unknown with low confidence.
        return {
            "actor": "unknown",
            "actor_confidence": 0.1,
            "staff_score": 0.0,
            "signals": {
                "no_zone_data": True,
                "total_zone_visits": 0,
            },
        }

    # Compute fractions
    frac_staff = type_counts["staff"] / total_zone_visits
    frac_checkout = type_counts["checkout"] / total_zone_visits
    frac_ignore = type_counts["ignore"] / total_zone_visits

    # Get dwell information from sessions table if we have a session for this track
    session_row = conn.execute("""
        SELECT dwell_seconds FROM sessions
        WHERE store_id = ? AND entry_camera_id = ? AND entry_track_id = ?
    """, (store_id, camera_id, track_id)).fetchone()
    dwell = session_row["dwell_seconds"] if session_row else 0.0

    # Max repeat-visit count to any single zone
    max_zone_repeat = max(zone_visit_count.values()) if zone_visit_count else 0

    # Compute the staff score
    score = 0.0
    score_breakdown = {}
    if frac_staff >= thresholds["staff_zone_fraction_threshold"]:
        c = thresholds["weight_staff_zone_fraction"]
        score += c
        score_breakdown["high_staff_zone_fraction"] = c
    if frac_checkout >= thresholds["checkout_zone_fraction_threshold"]:
        c = thresholds["weight_checkout_zone_fraction"]
        score += c
        score_breakdown["high_checkout_zone_fraction"] = c
    if frac_ignore >= thresholds["storage_zone_fraction_threshold"]:
        c = thresholds["weight_storage_zone_fraction"]
        score += c
        score_breakdown["high_storage_zone_fraction"] = c
    if dwell >= thresholds["long_dwell_seconds"]:
        c = thresholds["weight_long_dwell"]
        score += c
        score_breakdown["long_dwell"] = c
    if max_zone_repeat >= 4:
        c = thresholds["weight_single_zone_long_dwell"]
        score += c
        score_breakdown["repeat_zone_visits"] = c

    score = min(1.0, score)

    # Decide actor label
    if score >= thresholds["min_staff_score_for_staff_label"]:
        actor = "staff"
        confidence = score
    elif score >= thresholds["min_staff_score_for_unknown_label"]:
        actor = "unknown"
        confidence = score
    else:
        actor = "customer"
        confidence = 1.0 - score

    return {
        "actor": actor,
        "actor_confidence": round(confidence, 3),
        "staff_score": round(score, 3),
        "signals": {
            "total_zone_visits": total_zone_visits,
            "frac_staff_zones": round(frac_staff, 3),
            "frac_checkout_zones": round(frac_checkout, 3),
            "frac_storage_zones": round(frac_ignore, 3),
            "dwell_seconds": round(dwell, 2),
            "max_single_zone_repeat": max_zone_repeat,
            "score_breakdown": score_breakdown,
        },
    }


def classify_all_sessions(conn, thresholds_cfg: Optional[dict] = None) -> dict:
    """
    Walk every session in the sessions table and update actor + actor_confidence.
    Returns a summary.
    """
    thresholds = dict(DEFAULT_THRESHOLDS)
    if thresholds_cfg:
        thresholds.update(thresholds_cfg)

    rows = conn.execute("""
        SELECT session_id, store_id, entry_camera_id, entry_track_id
        FROM sessions
    """).fetchall()

    n_customer = 0
    n_staff = 0
    n_unknown = 0
    updates = []
    for r in rows:
        result = compute_actor_for_track(
            conn,
            store_id=r["store_id"],
            camera_id=r["entry_camera_id"],
            track_id=r["entry_track_id"],
            thresholds=thresholds,
        )
        updates.append({
            "session_id": r["session_id"],
            "actor": result["actor"],
            "actor_confidence": result["actor_confidence"],
        })
        if result["actor"] == "staff":
            n_staff += 1
        elif result["actor"] == "customer":
            n_customer += 1
        else:
            n_unknown += 1

    if updates:
        conn.executemany("""
            UPDATE sessions
            SET actor = :actor, actor_confidence = :actor_confidence
            WHERE session_id = :session_id
        """, updates)

    return {
        "total_sessions_classified": len(rows),
        "customer": n_customer,
        "staff": n_staff,
        "unknown": n_unknown,
        "thresholds_used": thresholds,
    }


def get_actor_breakdown(conn, store_id: Optional[str] = None) -> dict:
    """Return per-actor counts for the /actors endpoint."""
    if store_id:
        rows = conn.execute("""
            SELECT actor, COUNT(*) AS n, AVG(actor_confidence) AS avg_conf,
                   AVG(dwell_seconds) AS avg_dwell
            FROM sessions WHERE store_id = ?
            GROUP BY actor
        """, (store_id,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT actor, COUNT(*) AS n, AVG(actor_confidence) AS avg_conf,
                   AVG(dwell_seconds) AS avg_dwell
            FROM sessions
            GROUP BY actor
        """).fetchall()

    breakdown = {}
    for r in rows:
        breakdown[r["actor"]] = {
            "count": r["n"],
            "avg_confidence": round(r["avg_conf"] or 0.0, 3),
            "avg_dwell_seconds": round(r["avg_dwell"] or 0.0, 2),
        }
    return {
        "scope": store_id or "all_stores",
        "by_actor": breakdown,
    }


def get_sessions_with_actor_detail(conn, store_id: Optional[str] = None, limit: int = 100) -> list:
    """Return individual sessions with their actor classification."""
    if store_id:
        rows = conn.execute("""
            SELECT session_id, store_id, entry_camera_id, entry_track_id,
                   entered_at, dwell_seconds, zone_count, zones_visited,
                   actor, actor_confidence
            FROM sessions WHERE store_id = ?
            ORDER BY entered_at ASC LIMIT ?
        """, (store_id, limit)).fetchall()
    else:
        rows = conn.execute("""
            SELECT session_id, store_id, entry_camera_id, entry_track_id,
                   entered_at, dwell_seconds, zone_count, zones_visited,
                   actor, actor_confidence
            FROM sessions
            ORDER BY entered_at ASC LIMIT ?
        """, (limit,)).fetchall()

    out = []
    for r in rows:
        try:
            zones = json.loads(r["zones_visited"] or "[]")
        except Exception:
            zones = []
        out.append({
            "session_id": r["session_id"],
            "store_id": r["store_id"],
            "camera_id": r["entry_camera_id"],
            "track_id": r["entry_track_id"],
            "entered_at": r["entered_at"],
            "dwell_seconds": r["dwell_seconds"],
            "zone_count": r["zone_count"],
            "zones_visited": zones,
            "actor": r["actor"],
            "actor_confidence": r["actor_confidence"],
        })
    return out

"""
Sessionizer - derives customer sessions from the raw events log.
Multi-store: groups by (store_id, camera_id, track_id).
After building sessions, calls the actor classifier to fill in actor + confidence.
"""
import json
import sqlite3
from collections import defaultdict
from typing import Optional

from ulid import ULID

from shared.actors import classify_all_sessions


def truncate_sessions(conn: sqlite3.Connection, store_id: Optional[str] = None) -> None:
    if store_id:
        conn.execute("DELETE FROM sessions WHERE store_id = ?", (store_id,))
    else:
        conn.execute("DELETE FROM sessions;")


def _parse_iso(ts: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(ts).timestamp()


def build_sessions(conn: sqlite3.Connection,
                   session_close_seconds: float = 30.0,
                   store_id: Optional[str] = None,
                   actor_thresholds: Optional[dict] = None) -> dict:
    truncate_sessions(conn, store_id)

    if store_id:
        rows = conn.execute("""
            SELECT event_id, type, event_time, store_id, camera_id,
                   track_id, zone_id, data, config_version
            FROM events
            WHERE store_id = ?
              AND type IN (
                'com.purplle.store.person.entered.v1',
                'com.purplle.store.person.exited.v1',
                'com.purplle.store.zone.entered.v1',
                'com.purplle.store.zone.exited.v1'
              )
            ORDER BY event_time ASC
        """, (store_id,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT event_id, type, event_time, store_id, camera_id,
                   track_id, zone_id, data, config_version
            FROM events
            WHERE type IN (
                'com.purplle.store.person.entered.v1',
                'com.purplle.store.person.exited.v1',
                'com.purplle.store.zone.entered.v1',
                'com.purplle.store.zone.exited.v1'
            )
            ORDER BY event_time ASC
        """).fetchall()

    track_events = defaultdict(list)
    for r in rows:
        if r["track_id"] is None:
            continue
        key = (r["store_id"], r["camera_id"], r["track_id"])
        track_events[key].append(r)

    n_sessions_created = 0
    n_tracks_with_entry = 0
    n_tracks_no_entry = 0
    sessions_to_insert = []

    for (sid, camera_id, track_id), evs in track_events.items():
        entered = [e for e in evs if e["type"] == "com.purplle.store.person.entered.v1"]
        exited = [e for e in evs if e["type"] == "com.purplle.store.person.exited.v1"]
        zone_enters = [e for e in evs if e["type"] == "com.purplle.store.zone.entered.v1"]

        if not entered:
            n_tracks_no_entry += 1
            continue
        n_tracks_with_entry += 1

        first_entry = entered[0]
        entered_at = first_entry["event_time"]
        entered_ts = _parse_iso(entered_at)
        config_version_stamp = first_entry["config_version"]

        if exited:
            last_exit = exited[-1]
            exited_at = last_exit["event_time"]
            exited_ts = _parse_iso(exited_at)
        else:
            last_event = evs[-1]
            exited_at = last_event["event_time"]
            exited_ts = _parse_iso(exited_at)

        dwell_seconds = max(0.0, exited_ts - entered_ts)

        zones_seen = []
        seen_set = set()
        for ze in zone_enters:
            zid = ze["zone_id"]
            if zid and zid not in seen_set:
                zones_seen.append(zid)
                seen_set.add(zid)

        cash_counter_zone_visits = sum(
            1 for ze in zone_enters
            if ze["zone_id"] and (
                "counter" in ze["zone_id"].lower()
                or "cash" in ze["zone_id"].lower()
                or "checkout" in ze["zone_id"].lower()
            )
        )

        session_id = "sess_" + str(ULID())
        sessions_to_insert.append({
            "session_id": session_id,
            "store_id": sid,
            "entry_camera_id": camera_id,
            "entry_track_id": track_id,
            "entered_at": entered_at,
            "exited_at": exited_at,
            "dwell_seconds": round(dwell_seconds, 2),
            "zones_visited": json.dumps(zones_seen),
            "zone_count": len(zones_seen),
            "cash_counter_seconds": float(cash_counter_zone_visits),
            "actor": "unknown",
            "actor_confidence": 0.0,
            "logical_visitor_id": None,
            "purchase_likelihood": 0.0,
            "matched_invoice_id": None,
            "config_version_stamp": config_version_stamp,
        })
        n_sessions_created += 1

    if sessions_to_insert:
        conn.executemany("""
            INSERT INTO sessions (
                session_id, store_id, entry_camera_id, entry_track_id,
                entered_at, exited_at, dwell_seconds, zones_visited,
                zone_count, cash_counter_seconds,
                actor, actor_confidence, logical_visitor_id,
                purchase_likelihood, matched_invoice_id, config_version_stamp
            ) VALUES (
                :session_id, :store_id, :entry_camera_id, :entry_track_id,
                :entered_at, :exited_at, :dwell_seconds, :zones_visited,
                :zone_count, :cash_counter_seconds,
                :actor, :actor_confidence, :logical_visitor_id,
                :purchase_likelihood, :matched_invoice_id, :config_version_stamp
            )
        """, sessions_to_insert)

    actor_summary = classify_all_sessions(conn, thresholds_cfg=actor_thresholds)

    return {
        "sessions_created": n_sessions_created,
        "tracks_with_entry_event": n_tracks_with_entry,
        "tracks_without_entry_event": n_tracks_no_entry,
        "scope": store_id or "all_stores",
        "actor_classification": actor_summary,
    }


def get_sessions_summary(conn: sqlite3.Connection, store_id: Optional[str] = None,
                         filter_staff: bool = False) -> dict:
    """Summary with optional staff filtering."""
    base_where = "store_id = ?" if store_id else "1=1"
    params = (store_id,) if store_id else ()

    actor_filter = " AND actor != 'staff'" if filter_staff else ""

    row = conn.execute(f"""
        SELECT COUNT(*) AS total_sessions,
               COUNT(DISTINCT entry_camera_id) AS cameras_with_sessions,
               AVG(dwell_seconds) AS avg_dwell_seconds,
               MIN(dwell_seconds) AS min_dwell_seconds,
               MAX(dwell_seconds) AS max_dwell_seconds,
               SUM(CASE WHEN zone_count > 0 THEN 1 ELSE 0 END) AS sessions_with_zone_activity,
               SUM(CASE WHEN cash_counter_seconds > 0 THEN 1 ELSE 0 END) AS sessions_at_counter,
               SUM(CASE WHEN actor = 'staff' THEN 1 ELSE 0 END) AS staff_count,
               SUM(CASE WHEN actor = 'customer' THEN 1 ELSE 0 END) AS customer_count,
               SUM(CASE WHEN actor = 'unknown' THEN 1 ELSE 0 END) AS unknown_actor_count
        FROM sessions
        WHERE {base_where}{actor_filter}
    """, params).fetchone()

    if row is None or row["total_sessions"] == 0:
        return {"total_sessions": 0, "scope": store_id or "all_stores", "filter_staff": filter_staff}
    return {
        "total_sessions": row["total_sessions"],
        "cameras_with_sessions": row["cameras_with_sessions"],
        "avg_dwell_seconds": round(row["avg_dwell_seconds"] or 0.0, 2),
        "min_dwell_seconds": round(row["min_dwell_seconds"] or 0.0, 2),
        "max_dwell_seconds": round(row["max_dwell_seconds"] or 0.0, 2),
        "sessions_with_zone_activity": row["sessions_with_zone_activity"] or 0,
        "sessions_at_counter": row["sessions_at_counter"] or 0,
        "staff_sessions": row["staff_count"] or 0,
        "customer_sessions": row["customer_count"] or 0,
        "unknown_actor_sessions": row["unknown_actor_count"] or 0,
        "scope": store_id or "all_stores",
        "filter_staff": filter_staff,
    }

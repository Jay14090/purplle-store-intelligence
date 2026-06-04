"""
Business-metrics computation. Multi-store.
All queries accept optional store_id and filter_staff parameters.
"""
import json
import sqlite3
from datetime import datetime, timezone
from typing import Optional


def _iso_to_hour_key(ts: str) -> str:
    dt = datetime.fromisoformat(ts)
    return dt.strftime("%Y-%m-%dT%H:00")


def get_pipeline_status(conn: sqlite3.Connection, store_id: Optional[str] = None) -> dict:
    if store_id:
        rows = conn.execute("""
            SELECT camera_id, MAX(event_time) AS last_event_time,
                   MAX(processed_at) AS last_processed_at,
                   COUNT(*) AS event_count
            FROM events WHERE store_id = ?
            GROUP BY camera_id
        """, (store_id,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT camera_id, MAX(event_time) AS last_event_time,
                   MAX(processed_at) AS last_processed_at,
                   COUNT(*) AS event_count
            FROM events
            GROUP BY camera_id
        """).fetchall()

    if not rows:
        return {
            "status": "no_data",
            "reason": "no events in database; has the pipeline been run?",
            "last_event_time": None,
            "data_freshness_seconds": None,
            "per_camera": {},
            "scope": store_id or "all_stores",
        }

    per_camera = {}
    last_processed_overall = None
    for r in rows:
        per_camera[r["camera_id"]] = {
            "event_count": r["event_count"],
            "last_event_time": r["last_event_time"],
            "last_processed_at": r["last_processed_at"],
        }
        if r["last_processed_at"] and (last_processed_overall is None or r["last_processed_at"] > last_processed_overall):
            last_processed_overall = r["last_processed_at"]

    freshness = None
    if last_processed_overall:
        try:
            now = datetime.now(timezone.utc)
            then = datetime.fromisoformat(last_processed_overall)
            freshness = (now - then).total_seconds()
        except Exception:
            freshness = None

    return {
        "status": "ok",
        "last_event_time": max((r["last_event_time"] for r in rows if r["last_event_time"]), default=None),
        "last_processed_at": last_processed_overall,
        "data_freshness_seconds": round(freshness, 1) if freshness is not None else None,
        "per_camera": per_camera,
        "scope": store_id or "all_stores",
    }


def get_camera_summaries(conn: sqlite3.Connection, store_id: Optional[str] = None) -> list:
    if store_id:
        rows = conn.execute("""
            SELECT camera_id, store_id, data, processed_at, config_version
            FROM events
            WHERE type = 'com.purplle.store.camera.summary.v1' AND store_id = ?
            ORDER BY processed_at DESC
        """, (store_id,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT camera_id, store_id, data, processed_at, config_version
            FROM events
            WHERE type = 'com.purplle.store.camera.summary.v1'
            ORDER BY processed_at DESC
        """).fetchall()

    seen = set()
    out = []
    for r in rows:
        key = (r["store_id"], r["camera_id"])
        if key in seen:
            continue
        seen.add(key)
        try:
            data = json.loads(r["data"])
        except Exception:
            data = {}
        data["processed_at"] = r["processed_at"]
        data["config_version"] = r["config_version"]
        out.append(data)
    return out


def get_system_data_quality(camera_summaries: list) -> dict:
    any_entry = False
    any_zones = False
    any_txn = False
    cameras_entry = []
    cameras_zones = []
    cameras_txn = []

    for cs in camera_summaries:
        dq = cs.get("data_quality", {})
        cam = cs.get("camera_id")
        if dq.get("entry_counting_enabled"):
            any_entry = True
            cameras_entry.append(cam)
        if dq.get("zone_tracking_enabled"):
            any_zones = True
            cameras_zones.append(cam)
        if dq.get("transaction_correlation_enabled"):
            any_txn = True
            cameras_txn.append(cam)

    return {
        "footfall_measurement_available": any_entry,
        "zone_analytics_available": any_zones,
        "transaction_correlation_available": any_txn,
        "cameras_calibrated_for_entry_counting": cameras_entry,
        "cameras_calibrated_for_zone_tracking": cameras_zones,
        "cameras_calibrated_for_transaction_correlation": cameras_txn,
    }


def _build_session_where(store_id: Optional[str], filter_staff: bool):
    """Return (where_clause, params) for selecting sessions."""
    clauses = []
    params = []
    if store_id:
        clauses.append("store_id = ?")
        params.append(store_id)
    if filter_staff:
        clauses.append("actor != 'staff'")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return where, tuple(params)


def compute_top_level_metrics(conn: sqlite3.Connection, store_id: Optional[str] = None,
                              filter_staff: bool = False) -> dict:
    pipeline = get_pipeline_status(conn, store_id)
    camera_summaries = get_camera_summaries(conn, store_id)
    sysq = get_system_data_quality(camera_summaries)

    detection_totals = {
        "total_person_detections": sum(c.get("person_detections", 0) or 0 for c in camera_summaries),
        "total_unique_tracks": sum(c.get("unique_tracks", 0) or 0 for c in camera_summaries),
        "total_frames_processed": sum(c.get("frames_processed", 0) or 0 for c in camera_summaries),
        "cameras_processed": len(camera_summaries),
        "max_people_observed_in_any_frame": max(
            (c.get("max_people_in_single_frame", 0) or 0 for c in camera_summaries),
            default=0,
        ),
    }

    # Actor breakdown (always include, for transparency)
    if store_id:
        actor_rows = conn.execute("""
            SELECT actor, COUNT(*) AS n FROM sessions WHERE store_id = ? GROUP BY actor
        """, (store_id,)).fetchall()
    else:
        actor_rows = conn.execute("""
            SELECT actor, COUNT(*) AS n FROM sessions GROUP BY actor
        """).fetchall()
    actor_breakdown = {r["actor"]: r["n"] for r in actor_rows}

    if sysq["footfall_measurement_available"]:
        # Raw footfall (no staff filter)
        raw_where, raw_params = _build_session_where(store_id, filter_staff=False)
        raw_row = conn.execute(f"""
            SELECT COUNT(*) AS n_sessions, AVG(dwell_seconds) AS avg_dwell,
                   MIN(entered_at) AS first_entry, MAX(entered_at) AS last_entry
            FROM sessions{raw_where}
        """, raw_params).fetchone()
        raw_footfall = raw_row["n_sessions"] if raw_row else 0

        # Filtered footfall (if requested)
        if filter_staff:
            filt_where, filt_params = _build_session_where(store_id, filter_staff=True)
            filt_row = conn.execute(f"""
                SELECT COUNT(*) AS n_sessions, AVG(dwell_seconds) AS avg_dwell,
                       MIN(entered_at) AS first_entry, MAX(entered_at) AS last_entry
                FROM sessions{filt_where}
            """, filt_params).fetchone()
            chosen_row = filt_row
        else:
            chosen_row = raw_row

        footfall = chosen_row["n_sessions"] if chosen_row else 0
        avg_dwell = round(chosen_row["avg_dwell"] or 0.0, 2) if chosen_row else 0.0
        first_entry = chosen_row["first_entry"] if chosen_row else None
        last_entry = chosen_row["last_entry"] if chosen_row else None

        footfall_metrics = {
            "value": footfall,
            "raw_value_unfiltered": raw_footfall,
            "filter_staff_applied": filter_staff,
            "staff_excluded_count": (raw_footfall - footfall) if filter_staff else 0,
            "avg_dwell_seconds": avg_dwell,
            "first_entry_time": first_entry,
            "last_entry_time": last_entry,
            "source_cameras": sysq["cameras_calibrated_for_entry_counting"],
            "actor_breakdown": actor_breakdown,
        }

        # Hourly breakdown (respects filter)
        where, params = _build_session_where(store_id, filter_staff)
        hour_rows = conn.execute(f"SELECT entered_at FROM sessions{where}", params).fetchall()
        if hour_rows:
            hour_counts = {}
            for r in hour_rows:
                hk = _iso_to_hour_key(r["entered_at"])
                hour_counts[hk] = hour_counts.get(hk, 0) + 1
            peak_hour, peak_count = max(hour_counts.items(), key=lambda kv: kv[1])
            footfall_metrics["peak_hour"] = peak_hour
            footfall_metrics["peak_hour_entries"] = peak_count
            footfall_metrics["hourly_breakdown"] = [{"hour": h, "entries": c} for h, c in sorted(hour_counts.items())]
        else:
            footfall_metrics["peak_hour"] = None
            footfall_metrics["peak_hour_entries"] = None
            footfall_metrics["hourly_breakdown"] = []
    else:
        footfall_metrics = {
            "value": None,
            "reason": "no_active_entry_line_for_any_camera",
            "avg_dwell_seconds": None,
            "peak_hour": None,
            "actor_breakdown": actor_breakdown,
        }

    if sysq["footfall_measurement_available"]:
        if store_id:
            sales_row = conn.execute("SELECT COUNT(DISTINCT invoice_id) AS n_invoices FROM sales WHERE store_id = ?", (store_id,)).fetchone()
        else:
            sales_row = conn.execute("SELECT COUNT(DISTINCT invoice_id) AS n_invoices FROM sales").fetchone()
        total_invoices = sales_row["n_invoices"] if sales_row else 0

        session_hours = {}
        where, params = _build_session_where(store_id, filter_staff)
        sess_rows = conn.execute(f"SELECT entered_at FROM sessions{where}", params).fetchall()
        if store_id:
            sale_rows = conn.execute("SELECT sale_time FROM sales WHERE store_id = ?", (store_id,)).fetchall()
        else:
            sale_rows = conn.execute("SELECT sale_time FROM sales").fetchall()
        for r in sess_rows:
            hk = _iso_to_hour_key(r["entered_at"])
            session_hours[hk] = session_hours.get(hk, 0) + 1

        invoice_hours = {}
        for r in sale_rows:
            if r["sale_time"]:
                hk = _iso_to_hour_key(r["sale_time"])
                invoice_hours[hk] = invoice_hours.get(hk, 0) + 1

        all_hours = sorted(set(session_hours.keys()) | set(invoice_hours.keys()))
        hourly_conversion = []
        total_sessions_aligned = 0
        total_invoices_aligned = 0
        for h in all_hours:
            s = session_hours.get(h, 0)
            i = invoice_hours.get(h, 0)
            cr = round(i / s, 4) if s > 0 else None
            hourly_conversion.append({"hour": h, "entered_sessions": s, "unique_invoices": i, "conversion_rate": cr})
            if s > 0:
                total_sessions_aligned += s
                total_invoices_aligned += i

        overall_rate = None
        overall_note = None
        if total_sessions_aligned > 0:
            overall_rate = round(total_invoices_aligned / total_sessions_aligned, 4)
            if overall_rate > 1.0:
                overall_note = "Conversion >1.0 means invoices in observed hours exceed footfall. Footage covers a short slice; sales span full day."
        else:
            overall_note = "No overlapping hours between sessions and sales - cannot compute."

        conversion = {
            "overall_rate": overall_rate,
            "overall_note": overall_note,
            "filter_staff_applied": filter_staff,
            "total_unique_invoices_all_day": total_invoices,
            "hourly_breakdown": hourly_conversion,
            "method": "bucket_level_hourly",
        }
    else:
        conversion = {
            "overall_rate": None,
            "reason": "footfall_measurement_unavailable_so_cannot_compute_conversion",
        }

    return {
        "store_id": store_id or "all_stores",
        "filter_staff_applied": filter_staff,
        "pipeline_status": pipeline,
        "data_quality": sysq,
        "detection_metrics": detection_totals,
        "footfall": footfall_metrics,
        "conversion": conversion,
        "actor_breakdown": actor_breakdown,
        "per_camera_summaries": camera_summaries,
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }


def compute_zone_metrics(conn: sqlite3.Connection, store_id: Optional[str] = None) -> dict:
    if store_id:
        rows = conn.execute("""
            SELECT camera_id, zone_id, COUNT(*) AS visits
            FROM events
            WHERE type = 'com.purplle.store.zone.entered.v1' AND zone_id IS NOT NULL AND store_id = ?
            GROUP BY camera_id, zone_id
            ORDER BY visits DESC
        """, (store_id,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT store_id, camera_id, zone_id, COUNT(*) AS visits
            FROM events
            WHERE type = 'com.purplle.store.zone.entered.v1' AND zone_id IS NOT NULL
            GROUP BY store_id, camera_id, zone_id
            ORDER BY visits DESC
        """).fetchall()

    return {
        "scope": store_id or "all_stores",
        "zones": [dict(r) for r in rows],
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }


def compute_funnel(conn: sqlite3.Connection,
                   engagement_dwell_seconds: float,
                   high_intent_min_zones: int,
                   store_id: Optional[str] = None,
                   filter_staff: bool = False) -> dict:
    pipeline = get_pipeline_status(conn, store_id)
    camera_summaries = get_camera_summaries(conn, store_id)
    sysq = get_system_data_quality(camera_summaries)

    if not sysq["footfall_measurement_available"]:
        return {
            "funnel": None,
            "reason": "no_active_entry_line_for_any_camera",
            "pipeline_status": pipeline,
            "data_quality": sysq,
            "scope": store_id or "all_stores",
        }

    where, params = _build_session_where(store_id, filter_staff)
    rows = conn.execute(f"SELECT dwell_seconds, zone_count, cash_counter_seconds FROM sessions{where}", params).fetchall()

    if store_id:
        invoice_count = conn.execute("SELECT COUNT(DISTINCT invoice_id) AS n FROM sales WHERE store_id = ?", (store_id,)).fetchone()
    else:
        invoice_count = conn.execute("SELECT COUNT(DISTINCT invoice_id) AS n FROM sales").fetchone()

    n_entered = len(rows)
    n_engaged = sum(1 for r in rows if (r["dwell_seconds"] or 0) >= engagement_dwell_seconds or (r["zone_count"] or 0) >= 1)
    n_high_intent = sum(1 for r in rows if (r["zone_count"] or 0) >= high_intent_min_zones)
    n_converted_proxy = invoice_count["n"] if invoice_count else 0

    funnel = [
        {"stage": "entered", "count": n_entered},
        {"stage": "engaged", "count": n_engaged, "definition": "dwell >= " + str(engagement_dwell_seconds) + "s OR visited >= 1 zone"},
        {"stage": "high_intent", "count": n_high_intent, "definition": "visited >= " + str(high_intent_min_zones) + " zones"},
        {"stage": "converted", "count": n_converted_proxy, "definition": "unique invoices in sales (bucket-level proxy)", "caveat": "not a per-session match; see CHOICES.md"},
    ]

    return {
        "scope": store_id or "all_stores",
        "filter_staff_applied": filter_staff,
        "funnel": funnel,
        "drop_off_pct": [
            None,
            round(1 - n_engaged / n_entered, 3) if n_entered else None,
            round(1 - n_high_intent / max(n_engaged, 1), 3),
            round(1 - n_converted_proxy / max(n_high_intent, 1), 3),
        ],
        "pipeline_status": pipeline,
        "data_quality": sysq,
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }

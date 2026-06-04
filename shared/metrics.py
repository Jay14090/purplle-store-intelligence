"""
Business-metrics computation. Multi-store + actor-aware + data-quality-aware.
"""
import json
import sqlite3
from datetime import datetime, timezone
from typing import Optional


def _iso_to_hour_key(ts: str) -> str:
    dt = datetime.fromisoformat(ts)
    return dt.strftime("%Y-%m-%dT%H:00")


def _infer_zone_type_from_id(zone_id):
    if not zone_id:
        return "unknown"
    z = zone_id.lower()
    if "cashier" in z or "staff" in z:
        return "staff"
    if "customer-side" in z or "counter-surface" in z or "checkout" in z:
        return "checkout"
    if "storage" in z or "ignore" in z or "back-" in z:
        return "ignore"
    if "corridor" in z or "outside" in z or "doorway" in z or "threshold" in z or "transit" in z or "entrance" in z:
        return "transit"
    return "interior"


def get_pipeline_status(conn, store_id=None):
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
            "reason": "no events in database",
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


def get_camera_summaries(conn, store_id=None):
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


def get_system_data_quality(camera_summaries):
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


def _build_session_where(store_id, filter_staff):
    clauses = []
    params = []
    if store_id:
        clauses.append("store_id = ?")
        params.append(store_id)
    if filter_staff:
        clauses.append("actor != 'staff'")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return where, tuple(params)


def _compute_conversion_confidence(session_hours, invoice_hours):
    session_hour_set = set(h for h, n in session_hours.items() if n > 0)
    invoice_hour_set = set(h for h, n in invoice_hours.items() if n > 0)
    overlap = session_hour_set & invoice_hour_set

    if not session_hour_set:
        return {"confidence": "none", "caveat": "No session data available."}
    if not overlap:
        return {"confidence": "none", "caveat": "No hours have both sessions and invoices."}

    coverage_ratio = len(overlap) / max(len(invoice_hour_set), 1)
    if coverage_ratio < 0.3:
        return {
            "confidence": "low",
            "caveat": (
                "Session footage covers only " + str(len(overlap)) + " of " +
                str(len(invoice_hour_set)) + " hours with invoices. " +
                "Conversion is a partial-window proxy, not a true hourly rate. " +
                "Treat as directional only; see hourly_breakdown for exact coverage."
            ),
            "hours_with_sessions": sorted(session_hour_set),
            "hours_with_invoices": sorted(invoice_hour_set),
            "overlapping_hours": sorted(overlap),
        }
    if coverage_ratio < 0.7:
        return {
            "confidence": "medium",
            "caveat": "Partial overlap between session footage and invoice hours.",
            "overlapping_hours": sorted(overlap),
        }
    return {"confidence": "high", "caveat": None}


def compute_top_level_metrics(conn, store_id=None, filter_staff=False):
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

    if store_id:
        actor_rows = conn.execute("SELECT actor, COUNT(*) AS n FROM sessions WHERE store_id = ? GROUP BY actor", (store_id,)).fetchall()
    else:
        actor_rows = conn.execute("SELECT actor, COUNT(*) AS n FROM sessions GROUP BY actor").fetchall()
    actor_breakdown = {r["actor"]: r["n"] for r in actor_rows}

    if sysq["footfall_measurement_available"]:
        raw_where, raw_params = _build_session_where(store_id, False)
        raw_row = conn.execute(
            "SELECT COUNT(*) AS n_sessions, AVG(dwell_seconds) AS avg_dwell, "
            "MIN(entered_at) AS first_entry, MAX(entered_at) AS last_entry "
            "FROM sessions" + raw_where, raw_params
        ).fetchone()
        raw_footfall = raw_row["n_sessions"] if raw_row else 0

        filt_where, filt_params = _build_session_where(store_id, True)
        filt_row = conn.execute(
            "SELECT COUNT(*) AS n_sessions FROM sessions" + filt_where, filt_params
        ).fetchone()
        customer_only_footfall = filt_row["n_sessions"] if filt_row else 0

        chosen_row = raw_row
        chosen_footfall = raw_footfall
        if filter_staff:
            chosen_row = conn.execute(
                "SELECT COUNT(*) AS n_sessions, AVG(dwell_seconds) AS avg_dwell, "
                "MIN(entered_at) AS first_entry, MAX(entered_at) AS last_entry "
                "FROM sessions" + filt_where, filt_params
            ).fetchone()
            chosen_footfall = chosen_row["n_sessions"] if chosen_row else 0

        avg_dwell = round(chosen_row["avg_dwell"] or 0.0, 2) if chosen_row else 0.0
        first_entry = chosen_row["first_entry"] if chosen_row else None
        last_entry = chosen_row["last_entry"] if chosen_row else None

        likely_staff_in_raw = raw_footfall - customer_only_footfall
        value_caveat = None
        if not filter_staff and likely_staff_in_raw > 0:
            value_caveat = (
                "Raw footfall may include staff tracks. See actor_breakdown; "
                "use ?filter_staff=true for customer-only count."
            )

        footfall_metrics = {
            "value": chosen_footfall,
            "raw_value_unfiltered": raw_footfall,
            "customer_only_value": customer_only_footfall,
            "filter_staff_applied": filter_staff,
            "staff_excluded_count": likely_staff_in_raw if filter_staff else 0,
            "value_caveat": value_caveat,
            "avg_dwell_seconds": avg_dwell,
            "first_entry_time": first_entry,
            "last_entry_time": last_entry,
            "source_cameras": sysq["cameras_calibrated_for_entry_counting"],
            "actor_breakdown": actor_breakdown,
        }

        where, params = _build_session_where(store_id, filter_staff)
        hour_rows = conn.execute("SELECT entered_at FROM sessions" + where, params).fetchall()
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
        sess_rows = conn.execute("SELECT entered_at FROM sessions" + where, params).fetchall()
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
        if total_sessions_aligned > 0:
            overall_rate = round(total_invoices_aligned / total_sessions_aligned, 4)

        quality = _compute_conversion_confidence(session_hours, invoice_hours)

        conversion = {
            "overall_rate": overall_rate,
            "overall_rate_confidence": quality["confidence"],
            "overall_rate_caveat": quality.get("caveat"),
            "filter_staff_applied": filter_staff,
            "total_unique_invoices_all_day": total_invoices,
            "hourly_breakdown": hourly_conversion,
            "method": "bucket_level_hourly",
            "method_caveat": (
                "Conversion is hourly_invoices / hourly_sessions. Not per-session attribution. "
                "If footage covers only a slice of an hour, the rate is a directional proxy."
            ),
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


def compute_zone_metrics(conn, store_id=None):
    if store_id:
        rows = conn.execute("""
            SELECT camera_id, zone_id, COUNT(*) AS visits
            FROM events
            WHERE type = 'com.purplle.store.zone.entered.v1'
              AND zone_id IS NOT NULL AND store_id = ?
            GROUP BY camera_id, zone_id
            ORDER BY visits DESC
        """, (store_id,)).fetchall()
        scope_label = store_id
    else:
        rows = conn.execute("""
            SELECT store_id, camera_id, zone_id, COUNT(*) AS visits
            FROM events
            WHERE type = 'com.purplle.store.zone.entered.v1'
              AND zone_id IS NOT NULL
            GROUP BY store_id, camera_id, zone_id
            ORDER BY visits DESC
        """).fetchall()
        scope_label = "all_stores"

    categorized = {
        "interior_product_zones": [],
        "transit_zones": [],
        "staff_zones": [],
        "checkout_zones": [],
        "ignore_zones": [],
        "uncategorized_zones": [],
    }

    flat = []
    for r in rows:
        d = dict(r)
        ztype = _infer_zone_type_from_id(d["zone_id"])
        d["zone_type"] = ztype
        flat.append(d)
        if ztype == "interior":
            categorized["interior_product_zones"].append(d)
        elif ztype == "transit":
            categorized["transit_zones"].append(d)
        elif ztype == "staff":
            categorized["staff_zones"].append(d)
        elif ztype == "checkout":
            categorized["checkout_zones"].append(d)
        elif ztype == "ignore":
            categorized["ignore_zones"].append(d)
        else:
            categorized["uncategorized_zones"].append(d)

    return {
        "scope": scope_label,
        "by_category": categorized,
        "all_zones_flat": flat,
        "category_note": (
            "Zones are categorised by zone_id naming (staff/customer/storage/corridor/etc). "
            "Interior product zones reflect in-store browsing intent. "
            "Transit zones include corridor passerby traffic and doorway thresholds; "
            "these counts are NOT comparable to interior dwell."
        ),
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }


def compute_funnel(conn, engagement_dwell_seconds, high_intent_min_zones, store_id=None, filter_staff=False):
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
    rows = conn.execute("SELECT dwell_seconds, zone_count, cash_counter_seconds FROM sessions" + where, params).fetchall()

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
        {"stage": "converted", "count": n_converted_proxy, "definition": "unique invoices in sales", "caveat": "bucket-level, not per-session"},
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

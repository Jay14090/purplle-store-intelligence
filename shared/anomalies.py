"""
Anomaly detection. Multi-store aware + actor-aware exclusion.

Counter-visit-without-sale now excludes tracks whose session was classified
as staff, dramatically reducing noise from cashiers being counted as
"customers at counter."
"""
import sqlite3
import statistics
from datetime import datetime, timezone
from typing import Optional


def truncate_anomalies(conn: sqlite3.Connection, store_id: Optional[str] = None) -> None:
    conn.execute("DELETE FROM anomalies;")


def _insert_anomaly(conn, anomaly_type, severity, hour, reason,
                    metric_value=None, baseline_value=None):
    conn.execute("""
        INSERT INTO anomalies (
            detected_at, anomaly_type, severity, hour, reason,
            metric_value, baseline_value
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        datetime.now(timezone.utc).isoformat(),
        anomaly_type, severity, hour, reason,
        metric_value, baseline_value,
    ))


def _iso_to_hour_key(ts: str) -> str:
    return datetime.fromisoformat(ts).strftime("%Y-%m-%dT%H:00")


def _prefix(store_id: Optional[str]) -> str:
    return (store_id + ": ") if store_id else ""


def detect_footfall_spikes(conn, zscore_threshold: float = 2.0,
                           store_id: Optional[str] = None) -> int:
    if store_id:
        rows = conn.execute("SELECT entered_at FROM sessions WHERE store_id = ? AND actor != 'staff'", (store_id,)).fetchall()
    else:
        rows = conn.execute("SELECT entered_at FROM sessions WHERE actor != 'staff'").fetchall()
    if not rows:
        return 0

    hour_counts = {}
    for r in rows:
        h = _iso_to_hour_key(r["entered_at"])
        hour_counts[h] = hour_counts.get(h, 0) + 1

    if len(hour_counts) < 2:
        return 0

    values = list(hour_counts.values())
    if len(values) < 3:
        return 0
    try:
        median = statistics.median(values)
        stdev = statistics.pstdev(values) or 1.0
    except statistics.StatisticsError:
        return 0

    pre = _prefix(store_id)
    n_flagged = 0
    for hour, count in hour_counts.items():
        z = (count - median) / stdev
        if abs(z) >= zscore_threshold:
            severity = "warning" if abs(z) < 3.0 else "critical"
            direction = "spike" if z > 0 else "drop"
            reason = (pre + "Customer footfall " + direction + " in hour " + hour +
                      ": " + str(count) + " entries vs median " + str(round(median, 1)) +
                      " (z=" + str(round(z, 2)) + ")")
            _insert_anomaly(conn, "footfall_" + direction, severity, hour, reason,
                            metric_value=count, baseline_value=median)
            n_flagged += 1
    return n_flagged


def detect_conversion_drops(conn, min_hourly_footfall: int = 5,
                            drop_pct: float = 0.30,
                            store_id: Optional[str] = None) -> int:
    # Only count customer (non-staff) sessions for conversion baseline.
    if store_id:
        sess_rows = conn.execute("SELECT entered_at FROM sessions WHERE store_id = ? AND actor != 'staff'", (store_id,)).fetchall()
        sale_rows = conn.execute("SELECT sale_time FROM sales WHERE store_id = ?", (store_id,)).fetchall()
    else:
        sess_rows = conn.execute("SELECT entered_at FROM sessions WHERE actor != 'staff'").fetchall()
        sale_rows = conn.execute("SELECT sale_time FROM sales").fetchall()

    session_h = {}
    for r in sess_rows:
        h = _iso_to_hour_key(r["entered_at"])
        session_h[h] = session_h.get(h, 0) + 1

    invoice_h = {}
    for r in sale_rows:
        if r["sale_time"]:
            h = _iso_to_hour_key(r["sale_time"])
            invoice_h[h] = invoice_h.get(h, 0) + 1

    rates = {}
    for h, n_sessions in session_h.items():
        if n_sessions >= min_hourly_footfall:
            rates[h] = invoice_h.get(h, 0) / n_sessions

    if not rates:
        return 0

    median_rate = statistics.median(rates.values())
    pre = _prefix(store_id)
    n_flagged = 0
    for h, rate in rates.items():
        if median_rate > 0 and rate < median_rate * (1 - drop_pct):
            reason = (pre + "Conversion drop in hour " + h +
                      ": rate=" + str(round(rate, 3)) +
                      " vs median=" + str(round(median_rate, 3)))
            _insert_anomaly(conn, "conversion_drop", "warning", h, reason,
                            metric_value=rate, baseline_value=median_rate)
            n_flagged += 1
    return n_flagged


def detect_long_dwell_no_movement(conn, threshold_seconds: float = 600,
                                  store_id: Optional[str] = None) -> int:
    if store_id:
        rows = conn.execute("""
            SELECT session_id, store_id, entry_camera_id, entered_at, dwell_seconds, zone_count, actor
            FROM sessions
            WHERE dwell_seconds >= ? AND zone_count = 0 AND store_id = ? AND actor != 'staff'
        """, (threshold_seconds, store_id)).fetchall()
    else:
        rows = conn.execute("""
            SELECT session_id, store_id, entry_camera_id, entered_at, dwell_seconds, zone_count, actor
            FROM sessions
            WHERE dwell_seconds >= ? AND zone_count = 0 AND actor != 'staff'
        """, (threshold_seconds,)).fetchall()

    n_flagged = 0
    for r in rows:
        sid_for_reason = r["store_id"] if not store_id else store_id
        reason = (str(sid_for_reason) + ": Long dwell with no zone activity: session " + r["session_id"] +
                  " on " + r["entry_camera_id"] +
                  " dwelled " + str(round(r["dwell_seconds"], 1)) + "s with 0 zone visits")
        h = _iso_to_hour_key(r["entered_at"])
        _insert_anomaly(conn, "long_dwell_no_movement", "info", h, reason,
                        metric_value=r["dwell_seconds"])
        n_flagged += 1
    return n_flagged


def detect_counter_activity_without_sale(conn, window_minutes: int = 5,
                                         store_id: Optional[str] = None) -> int:
    """
    For each zone-entered event on a customer-side zone, check that:
      1. The associated session was NOT classified as staff (excludes cashiers)
      2. No invoice exists within +/- window_minutes
    Without this, cashiers behind the counter get flagged constantly.
    """
    if store_id:
        rows = conn.execute("""
            SELECT e.event_id, e.event_time, e.camera_id, e.zone_id, e.track_id, e.store_id,
                   s.actor
            FROM events e
            LEFT JOIN sessions s
              ON s.store_id = e.store_id
             AND s.entry_camera_id = e.camera_id
             AND s.entry_track_id = e.track_id
            WHERE e.type = 'com.purplle.store.zone.entered.v1'
              AND e.zone_id LIKE '%customer-side%'
              AND e.store_id = ?
              AND (s.actor IS NULL OR s.actor != 'staff')
        """, (store_id,)).fetchall()
        sale_rows = conn.execute("SELECT sale_time FROM sales WHERE sale_time IS NOT NULL AND store_id = ?", (store_id,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT e.event_id, e.event_time, e.camera_id, e.zone_id, e.track_id, e.store_id,
                   s.actor
            FROM events e
            LEFT JOIN sessions s
              ON s.store_id = e.store_id
             AND s.entry_camera_id = e.camera_id
             AND s.entry_track_id = e.track_id
            WHERE e.type = 'com.purplle.store.zone.entered.v1'
              AND e.zone_id LIKE '%customer-side%'
              AND (s.actor IS NULL OR s.actor != 'staff')
        """).fetchall()
        sale_rows = conn.execute("SELECT sale_time FROM sales WHERE sale_time IS NOT NULL").fetchall()

    if not rows:
        return 0

    sales_ts = []
    for r in sale_rows:
        try:
            sales_ts.append(datetime.fromisoformat(r["sale_time"]).timestamp())
        except Exception:
            pass
    sales_ts.sort()

    if not sales_ts:
        return 0

    window_sec = window_minutes * 60
    n_flagged = 0
    for r in rows:
        try:
            ev_ts = datetime.fromisoformat(r["event_time"]).timestamp()
        except Exception:
            continue
        matched = any(abs(s - ev_ts) <= window_sec for s in sales_ts)
        if not matched:
            sid_for_reason = r["store_id"]
            actor_note = r["actor"] if r["actor"] else "unmatched_session"
            reason = (str(sid_for_reason) + ": Customer at counter on " + r["camera_id"] +
                      " (track " + str(r["track_id"]) + ", actor=" + str(actor_note) + ") at " + r["event_time"] +
                      " but no sale within +/-" + str(window_minutes) + " min")
            h = _iso_to_hour_key(r["event_time"])
            _insert_anomaly(conn, "counter_visit_no_sale", "info", h, reason)
            n_flagged += 1
    return n_flagged


def rebuild_anomalies(conn,
                      footfall_z: float,
                      conversion_min_footfall: int,
                      conversion_drop_pct: float,
                      long_dwell_seconds: float,
                      store_id: Optional[str] = None) -> dict:
    if store_id is None:
        truncate_anomalies(conn)
    return {
        "scope": store_id or "all_stores",
        "footfall_spikes": detect_footfall_spikes(conn, footfall_z, store_id),
        "conversion_drops": detect_conversion_drops(conn, conversion_min_footfall, conversion_drop_pct, store_id),
        "long_dwell_no_movement": detect_long_dwell_no_movement(conn, long_dwell_seconds, store_id),
        "counter_visit_no_sale": detect_counter_activity_without_sale(conn, store_id=store_id),
    }


def get_anomalies(conn, limit: int = 50, store_id: Optional[str] = None) -> list:
    if store_id:
        rows = conn.execute("""
            SELECT anomaly_id, detected_at, anomaly_type, severity, hour,
                   reason, metric_value, baseline_value
            FROM anomalies
            WHERE reason LIKE ?
            ORDER BY detected_at DESC
            LIMIT ?
        """, (store_id + ":%", limit)).fetchall()
    else:
        rows = conn.execute("""
            SELECT anomaly_id, detected_at, anomaly_type, severity, hour,
                   reason, metric_value, baseline_value
            FROM anomalies
            ORDER BY detected_at DESC
            LIMIT ?
        """, (limit,)).fetchall()
    return [dict(r) for r in rows]

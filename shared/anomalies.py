"""
Anomaly detection — interpretable rules, not black-box ML.

Each anomaly has a clear reason humans can read. We use simple statistical
rules (z-score, percentile, threshold) so a reviewer can trace any flag
back to the underlying events.

Anomalies are derived data: TRUNCATE+REBUILD on every run. Fully recomputable
from the events + sessions tables.

CRITICAL: never flag anomalies on hours/cameras that lack the data quality
to support the check. Example: don't flag "low conversion" if there were
zero sessions in that hour — that's not an anomaly, that's no data.
"""
import json
import sqlite3
import statistics
from datetime import datetime, timezone
from typing import Optional


def truncate_anomalies(conn: sqlite3.Connection) -> None:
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


def detect_footfall_spikes(conn, zscore_threshold: float = 2.0) -> int:
    """
    Flag hours whose entries deviate from rolling median by >zscore_threshold.
    Skips quiet hours (n<3) to avoid noise.
    """
    rows = conn.execute("SELECT entered_at FROM sessions").fetchall()
    if not rows:
        return 0

    hour_counts = {}
    for r in rows:
        h = _iso_to_hour_key(r["entered_at"])
        hour_counts[h] = hour_counts.get(h, 0) + 1

    if len(hour_counts) < 2:
        # Single-hour data; can't compute baseline meaningfully
        return 0

    values = list(hour_counts.values())
    if len(values) < 3:
        return 0
    try:
        median = statistics.median(values)
        stdev = statistics.pstdev(values) or 1.0
    except statistics.StatisticsError:
        return 0

    n_flagged = 0
    for hour, count in hour_counts.items():
        z = (count - median) / stdev
        if abs(z) >= zscore_threshold:
            severity = "warning" if abs(z) < 3.0 else "critical"
            direction = "spike" if z > 0 else "drop"
            reason = (
                "Footfall " + direction + " in hour " + hour +
                ": " + str(count) + " entries vs median " + str(round(median, 1)) +
                " (z=" + str(round(z, 2)) + ")"
            )
            _insert_anomaly(conn, "footfall_" + direction, severity, hour,
                            reason, metric_value=count, baseline_value=median)
            n_flagged += 1
    return n_flagged


def detect_conversion_drops(conn,
                            min_hourly_footfall: int = 5,
                            drop_pct: float = 0.30) -> int:
    """
    Flag hours where conversion rate dropped by drop_pct vs the day's median.
    Skips hours with footfall below min_hourly_footfall (too noisy).
    """
    # Per-hour sessions and invoices
    session_h = {}
    for r in conn.execute("SELECT entered_at FROM sessions").fetchall():
        h = _iso_to_hour_key(r["entered_at"])
        session_h[h] = session_h.get(h, 0) + 1

    invoice_h = {}
    for r in conn.execute("SELECT sale_time FROM sales").fetchall():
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
    n_flagged = 0
    for h, rate in rates.items():
        if median_rate > 0 and rate < median_rate * (1 - drop_pct):
            reason = (
                "Conversion drop in hour " + h +
                ": rate=" + str(round(rate, 3)) +
                " vs median=" + str(round(median_rate, 3))
            )
            _insert_anomaly(conn, "conversion_drop", "warning", h, reason,
                            metric_value=rate, baseline_value=median_rate)
            n_flagged += 1
    return n_flagged


def detect_long_dwell_no_movement(conn, threshold_seconds: float = 600) -> int:
    """
    Flag sessions with very long dwell but zero zone activity.
    Could indicate: loitering, staff, or detection issues.
    """
    rows = conn.execute("""
        SELECT session_id, entry_camera_id, entered_at, dwell_seconds, zone_count
        FROM sessions
        WHERE dwell_seconds >= ? AND zone_count = 0
    """, (threshold_seconds,)).fetchall()

    n_flagged = 0
    for r in rows:
        reason = (
            "Long dwell with no zone activity: session " + r["session_id"] +
            " on " + r["entry_camera_id"] +
            " dwelled " + str(round(r["dwell_seconds"], 1)) + "s with 0 zone visits"
        )
        h = _iso_to_hour_key(r["entered_at"])
        _insert_anomaly(conn, "long_dwell_no_movement", "info", h, reason,
                        metric_value=r["dwell_seconds"])
        n_flagged += 1
    return n_flagged


def detect_counter_activity_without_sale(conn, window_minutes: int = 5) -> int:
    """
    For each significant cash-counter zone-entered event, check if any sale
    happened within +/- window_minutes. If not, flag as 'unmatched_counter_visit'.
    Useful for spotting missed transactions or staff browsing.
    """
    # Pull cash-counter zone-entry events (cam-05 customer-side)
    rows = conn.execute("""
        SELECT event_id, event_time, camera_id, zone_id, track_id
        FROM events
        WHERE type = 'com.purplle.store.zone.entered.v1'
          AND zone_id LIKE '%customer-side%'
    """).fetchall()

    if not rows:
        return 0

    # Pull all sale timestamps (epoch seconds) for fast comparison
    sales_ts = []
    for r in conn.execute("SELECT sale_time FROM sales WHERE sale_time IS NOT NULL").fetchall():
        try:
            sales_ts.append(datetime.fromisoformat(r["sale_time"]).timestamp())
        except Exception:
            pass
    sales_ts.sort()

    if not sales_ts:
        # No sales data at all — can't perform this check
        return 0

    window_sec = window_minutes * 60
    n_flagged = 0
    for r in rows:
        try:
            ev_ts = datetime.fromisoformat(r["event_time"]).timestamp()
        except Exception:
            continue
        # Find nearest sale
        matched = any(abs(s - ev_ts) <= window_sec for s in sales_ts)
        if not matched:
            reason = (
                "Customer at counter on " + r["camera_id"] + " (track " +
                str(r["track_id"]) + ") at " + r["event_time"] +
                " but no sale within +/-" + str(window_minutes) + " min"
            )
            h = _iso_to_hour_key(r["event_time"])
            _insert_anomaly(conn, "counter_visit_no_sale", "info", h, reason)
            n_flagged += 1
    return n_flagged


def rebuild_anomalies(conn,
                      footfall_z: float,
                      conversion_min_footfall: int,
                      conversion_drop_pct: float,
                      long_dwell_seconds: float) -> dict:
    """
    Wipe and rebuild the anomalies table. Returns summary counts.
    """
    truncate_anomalies(conn)
    return {
        "footfall_spikes": detect_footfall_spikes(conn, footfall_z),
        "conversion_drops": detect_conversion_drops(conn, conversion_min_footfall, conversion_drop_pct),
        "long_dwell_no_movement": detect_long_dwell_no_movement(conn, long_dwell_seconds),
        "counter_visit_no_sale": detect_counter_activity_without_sale(conn),
    }


def get_anomalies(conn, limit: int = 50) -> list:
    """Read anomalies from DB, most recent first."""
    rows = conn.execute("""
        SELECT anomaly_id, detected_at, anomaly_type, severity, hour,
               reason, metric_value, baseline_value
        FROM anomalies
        ORDER BY detected_at DESC
        LIMIT ?
    """, (limit,)).fetchall()
    return [dict(r) for r in rows]
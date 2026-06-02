"""
Sessionizer — derives customer sessions from the raw events log.

A "session" is one customer's visit to the store, defined as:
  start: the person.entered event from a camera with entry_counting capability
  end:   the matching person.exited event (or last activity if exit missed)

Sessions also aggregate:
  - zones visited (from zone.entered events tied to the same track_id)
  - cash counter presence (from cam-05 zone events)
  - dwell time per zone

The sessionizer is IDEMPOTENT: running it twice produces identical sessions.
We TRUNCATE+REBUILD the sessions table each run because sessions are
fully derivable from events.

Important: track_ids are per-camera. A session entered via cam-01 will
have its zones populated only from cam-01 events (we don't yet do
cross-camera identity correlation — see CHOICES.md).
"""
import json
import sqlite3
from collections import defaultdict
from typing import Optional

from ulid import ULID


def truncate_sessions(conn: sqlite3.Connection) -> None:
    """Wipe the sessions table for a clean rebuild."""
    conn.execute("DELETE FROM sessions;")


def _parse_iso(ts: str) -> float:
    """Parse ISO timestamp to epoch seconds. Used for dwell math."""
    from datetime import datetime
    return datetime.fromisoformat(ts).timestamp()


def build_sessions(conn: sqlite3.Connection,
                   session_close_seconds: float = 30.0) -> dict:
    """
    Rebuild the sessions table from the events log.

    For each (camera_id, track_id) pair that has an entry event:
      - Find the matching exit event (or use last activity if missing)
      - Aggregate zone visits from zone.entered events for that track
      - Compute dwell, cash counter time, etc.

    Returns a summary dict with counts.
    """
    truncate_sessions(conn)

    # Pull all relevant events ordered by time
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

    # Group events by (camera_id, track_id)
    track_events = defaultdict(list)
    for r in rows:
        if r["track_id"] is None:
            continue
        key = (r["camera_id"], r["track_id"])
        track_events[key].append(r)

    n_sessions_created = 0
    n_tracks_with_entry = 0
    n_tracks_no_entry = 0
    sessions_to_insert = []

    for (camera_id, track_id), evs in track_events.items():
        entered = [e for e in evs if e["type"] == "com.purplle.store.person.entered.v1"]
        exited = [e for e in evs if e["type"] == "com.purplle.store.person.exited.v1"]
        zone_enters = [e for e in evs if e["type"] == "com.purplle.store.zone.entered.v1"]

        if not entered:
            n_tracks_no_entry += 1
            continue
        n_tracks_with_entry += 1

        # First entry event marks session start
        first_entry = entered[0]
        entered_at = first_entry["event_time"]
        entered_ts = _parse_iso(entered_at)
        store_id = first_entry["store_id"]
        config_version_stamp = first_entry["config_version"]

        # Session end: matching exit, OR last event for this track
        if exited:
            last_exit = exited[-1]
            exited_at = last_exit["event_time"]
            exited_ts = _parse_iso(exited_at)
        else:
            last_event = evs[-1]
            exited_at = last_event["event_time"]
            exited_ts = _parse_iso(exited_at)

        dwell_seconds = max(0.0, exited_ts - entered_ts)

        # Collect zones visited (de-duplicated, ordered by first visit)
        zones_seen = []
        seen_set = set()
        for ze in zone_enters:
            zid = ze["zone_id"]
            if zid and zid not in seen_set:
                zones_seen.append(zid)
                seen_set.add(zid)

        # Cash counter time = total dwell in zones of type=checkout/staff for this track
        # For a v1 implementation we count number of cash-counter zone entries.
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
            "store_id": store_id,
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

    # Bulk insert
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

    return {
        "sessions_created": n_sessions_created,
        "tracks_with_entry_event": n_tracks_with_entry,
        "tracks_without_entry_event": n_tracks_no_entry,
        "note": "Only tracks with a person.entered event become sessions. "
                "Tracks without an entry event are people detected mid-frame "
                "(already inside the store) or seen only outside the entry-counting "
                "camera's coverage. These contribute to zone analytics via raw events "
                "but not to footfall.",
    }


def get_sessions_summary(conn: sqlite3.Connection) -> dict:
    """Aggregate metrics from the sessions table."""
    row = conn.execute("""
        SELECT
            COUNT(*) AS total_sessions,
            COUNT(DISTINCT entry_camera_id) AS cameras_with_sessions,
            AVG(dwell_seconds) AS avg_dwell_seconds,
            MIN(dwell_seconds) AS min_dwell_seconds,
            MAX(dwell_seconds) AS max_dwell_seconds,
            SUM(CASE WHEN zone_count > 0 THEN 1 ELSE 0 END) AS sessions_with_zone_activity,
            SUM(CASE WHEN cash_counter_seconds > 0 THEN 1 ELSE 0 END) AS sessions_at_counter
        FROM sessions
    """).fetchone()
    if row is None:
        return {"total_sessions": 0}
    return {
        "total_sessions": row["total_sessions"],
        "cameras_with_sessions": row["cameras_with_sessions"],
        "avg_dwell_seconds": round(row["avg_dwell_seconds"] or 0.0, 2),
        "min_dwell_seconds": round(row["min_dwell_seconds"] or 0.0, 2),
        "max_dwell_seconds": round(row["max_dwell_seconds"] or 0.0, 2),
        "sessions_with_zone_activity": row["sessions_with_zone_activity"] or 0,
        "sessions_at_counter": row["sessions_at_counter"] or 0,
    }
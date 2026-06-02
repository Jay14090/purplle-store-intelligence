"""
CloudEvents v1.0 envelope builder + event types.

Every event the pipeline produces uses this format. Reasons:
  - Standardized, debuggable, widely supported envelope
  - source + id pair provides natural idempotency
  - Reverse-DNS event types prevent collisions across systems
  - Versioned event types (e.g. v1) enable schema evolution

Event types are reverse-DNS namespaced under com.purplle.store.
"""
import json
from datetime import datetime, timezone
from typing import Optional

from ulid import ULID


EVENT_PERSON_DETECTED = "com.purplle.store.person.detected.v1"
EVENT_PERSON_ENTERED = "com.purplle.store.person.entered.v1"
EVENT_PERSON_EXITED = "com.purplle.store.person.exited.v1"
EVENT_ZONE_ENTERED = "com.purplle.store.zone.entered.v1"
EVENT_ZONE_EXITED = "com.purplle.store.zone.exited.v1"
EVENT_TRACK_LOST = "com.purplle.store.track.lost.v1"
EVENT_PIPELINE_STATUS = "com.purplle.store.pipeline.status.v1"
EVENT_CAMERA_SUMMARY = "com.purplle.store.camera.summary.v1"


def now_iso() -> str:
    """Current UTC time as ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat()


def make_event(
    *,
    event_type: str,
    source: str,
    event_time: str,
    store_id: str,
    camera_id: str,
    data: dict,
    model_version: str,
    tracker_version: str,
    config_version: str,
    subject: Optional[str] = None,
    track_id: Optional[int] = None,
    zone_id: Optional[str] = None,
    line_id: Optional[str] = None,
    confidence: Optional[float] = None,
    replay_key: Optional[str] = None,
) -> dict:
    """Build a CloudEvents v1.0 envelope as a dict ready for DB insert."""
    event_id = str(ULID())

    if replay_key is None:
        replay_key = ":".join(str(x) for x in [
            source,
            event_type,
            event_time,
            track_id if track_id is not None else "",
            line_id if line_id is not None else "",
            zone_id if zone_id is not None else "",
        ])

    if subject is None and track_id is not None:
        subject = "track/" + camera_id + "/" + str(track_id)

    return {
        "event_id": event_id,
        "specversion": "1.0",
        "type": event_type,
        "source": source,
        "subject": subject,
        "event_time": event_time,
        "processed_at": now_iso(),
        "store_id": store_id,
        "camera_id": camera_id,
        "track_id": track_id,
        "zone_id": zone_id,
        "line_id": line_id,
        "model_version": model_version,
        "tracker_version": tracker_version,
        "config_version": config_version,
        "replay_key": replay_key,
        "data": json.dumps(data, separators=(",", ":")),
        "confidence": confidence,
    }


def insert_event(conn, envelope: dict) -> bool:
    """
    Insert a CloudEvents envelope into the events table.
    Returns True if inserted, False if duplicate (replay_key already exists).
    """
    try:
        conn.execute(
            "INSERT INTO events ("
            "event_id, specversion, type, source, subject, "
            "event_time, processed_at, "
            "store_id, camera_id, track_id, zone_id, line_id, "
            "model_version, tracker_version, config_version, "
            "replay_key, data, confidence"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                envelope["event_id"],
                envelope["specversion"],
                envelope["type"],
                envelope["source"],
                envelope["subject"],
                envelope["event_time"],
                envelope["processed_at"],
                envelope["store_id"],
                envelope["camera_id"],
                envelope["track_id"],
                envelope["zone_id"],
                envelope["line_id"],
                envelope["model_version"],
                envelope["tracker_version"],
                envelope["config_version"],
                envelope["replay_key"],
                envelope["data"],
                envelope["confidence"],
            ),
        )
        return True
    except Exception as e:
        msg = str(e)
        if "UNIQUE" in msg and "replay_key" in msg:
            return False
        raise


def insert_dlq(conn, reason: str, raw_payload: dict) -> None:
    """Drop an invalid event into the dead letter queue with a reason."""
    conn.execute(
        "INSERT INTO events_dlq (received_at, reason, raw_payload) VALUES (?, ?, ?)",
        (now_iso(), reason, json.dumps(raw_payload, separators=(",", ":"))),
    )
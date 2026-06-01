"""
Main pipeline runner.

For each camera listed in store_profile.yaml (in processing_order):
  1. Open the video
  2. Run YOLO + ByteTrack frame by frame (subsampled)
  3. For each tracked person:
       a. Compute footpoint
       b. Run line-crossing detector → emit entered/exited events
       c. Run zone lookup → emit zone_entered / zone_exited events
  4. Write everything to SQLite as CloudEvents-shaped rows
  5. Print progress and a per-camera summary

This is an offline-batch pipeline: it reads pre-recorded video and writes
to the same DB the API reads from. The API is independent and serves
queries immediately even while this runs.
"""
import sys
import os
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

sys.path.insert(0, "/app")

import cv2
import yaml
from ultralytics import YOLO

from shared.database import connect, initialize_schema, health_summary, DEFAULT_DB_PATH
from shared.events import (
    make_event, insert_event,
    EVENT_PERSON_DETECTED, EVENT_PERSON_ENTERED, EVENT_PERSON_EXITED,
    EVENT_ZONE_ENTERED, EVENT_ZONE_EXITED, EVENT_PIPELINE_STATUS,
)
from shared.line_crossing import LineCrossingDetector
from shared.zones import find_zone


CONFIGS_DIR = Path("/app/configs")
VIDEO_BASE = "/app/data"

# Anchor: events stream at "wall-clock" derived from video timestamp.
# We pin every video's "start time" to the timestamp baked into the CCTV
# clips (10 April 2026, ~20:08 IST based on the visible timestamps in CAM 1 + 2).
# This makes events line up time-wise with the sales CSV (which is from
# the same day) so conversion math works.
VIDEO_START_TIME = datetime(2026, 4, 10, 20, 8, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))


def load_yaml(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def event_time_from(t_seconds):
    """Convert 'seconds into the video' to an ISO timestamp aligned to VIDEO_START_TIME."""
    dt = VIDEO_START_TIME + timedelta(seconds=t_seconds)
    return dt.isoformat()


def get_footpoint(box_xyxy):
    """Bottom-center of bbox = the person's foot point on the floor."""
    x1, y1, x2, y2 = box_xyxy
    return ((x1 + x2) / 2.0, float(y2))


def process_camera(camera_cfg, thresholds, models_cfg, store_profile, conn, model):
    """Run the full pipeline for one camera and write events to DB."""
    cam_id = camera_cfg["camera_id"]
    store_id = camera_cfg["store_id"]
    config_version = camera_cfg["config_version"]
    model_version = models_cfg["detector"]["model_version"]
    tracker_version = models_cfg["tracker"]["tracker_version"]

    video_path = camera_cfg["video"]["path"]
    process_every_n = camera_cfg["video"]["process_every_n_frames"]
    zones = camera_cfg.get("zones", [])

    source = "/purplle/" + store_id + "/camera/" + cam_id

    print("")
    print("=== Processing " + cam_id + " (" + camera_cfg.get("purpose", "?") + ") ===")
    print("Video: " + video_path)

    if not Path(video_path).exists():
        print("[ERROR] Video file not found at " + video_path)
        return {"camera_id": cam_id, "ok": False, "reason": "video_not_found"}

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        print("[ERROR] Could not open video")
        return {"camera_id": cam_id, "ok": False, "reason": "could_not_open"}

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    print("Video info: " + str(fps) + " fps, " + str(total_frames) + " frames")

    # Build the line-crossing detector for this camera
    entry = camera_cfg["entry_line"]
    line_det = LineCrossingDetector(
        line_p1=tuple(entry["points"][0]),
        line_p2=tuple(entry["points"][1]),
        in_direction=entry["in_direction"],
        hysteresis_frames=thresholds["line_crossing"]["hysteresis_frames"],
        min_track_age_frames=thresholds["line_crossing"]["min_track_age_frames"],
        cooldown_seconds=thresholds["line_crossing"]["cooldown_seconds"],
        line_id=entry["line_id"],
    )

    # Per-track current zone for zone enter/exit events
    track_current_zone = {}

    # Counters
    n_processed = 0
    n_detections = 0
    n_entered = 0
    n_exited = 0
    n_zone_events = 0
    unique_tracks = set()

    frame_idx = 0
    while True:
        ok, frame = cap.read()
        if not ok or frame is None:
            break

        if frame_idx % process_every_n != 0:
            frame_idx += 1
            continue

        t_seconds = frame_idx / fps
        ev_time = event_time_from(t_seconds)

        results = model.track(
            frame,
            classes=models_cfg["detector"]["classes_of_interest"],
            persist=True,
            tracker="bytetrack.yaml",
            verbose=False,
            conf=models_cfg["detector"]["confidence_threshold"],
            iou=models_cfg["detector"]["nms_iou_threshold"],
        )

        if results and len(results) > 0:
            r = results[0]
            if r.boxes is not None and len(r.boxes) > 0 and r.boxes.id is not None:
                boxes = r.boxes.xyxy.cpu().numpy().tolist()
                confs = r.boxes.conf.cpu().numpy().tolist()
                ids = [int(t) for t in r.boxes.id.cpu().numpy().tolist()]

                for box, conf, tid in zip(boxes, confs, ids):
                    unique_tracks.add(tid)
                    n_detections += 1

                    fx, fy = get_footpoint(box)

                    # --- Line crossing ---
                    if line_det.is_active():
                        lc_event = line_det.update(
                            track_id=tid,
                            footpoint=(fx, fy),
                            frame_idx=frame_idx,
                            t_seconds=t_seconds,
                        )
                        if lc_event is not None:
                            et = EVENT_PERSON_ENTERED if lc_event["type"] == "entered" else EVENT_PERSON_EXITED
                            envelope = make_event(
                                event_type=et,
                                source=source,
                                event_time=ev_time,
                                store_id=store_id,
                                camera_id=cam_id,
                                track_id=tid,
                                line_id=lc_event["line_id"],
                                confidence=conf,
                                model_version=model_version,
                                tracker_version=tracker_version,
                                config_version=config_version,
                                data={
                                    "footpoint": [fx, fy],
                                    "bbox_xyxy": box,
                                    "frame_idx": frame_idx,
                                    "t_seconds": t_seconds,
                                },
                            )
                            if insert_event(conn, envelope):
                                if et == EVENT_PERSON_ENTERED:
                                    n_entered += 1
                                else:
                                    n_exited += 1

                    # --- Zone tracking ---
                    zone_id = find_zone(fx, fy, zones)
                    prev_zone = track_current_zone.get(tid)
                    if zone_id != prev_zone:
                        # Exit previous zone if any
                        if prev_zone is not None:
                            envelope = make_event(
                                event_type=EVENT_ZONE_EXITED,
                                source=source,
                                event_time=ev_time,
                                store_id=store_id,
                                camera_id=cam_id,
                                track_id=tid,
                                zone_id=prev_zone,
                                confidence=conf,
                                model_version=model_version,
                                tracker_version=tracker_version,
                                config_version=config_version,
                                data={
                                    "footpoint": [fx, fy],
                                    "frame_idx": frame_idx,
                                    "t_seconds": t_seconds,
                                },
                            )
                            if insert_event(conn, envelope):
                                n_zone_events += 1
                        # Enter new zone if any
                        if zone_id is not None:
                            envelope = make_event(
                                event_type=EVENT_ZONE_ENTERED,
                                source=source,
                                event_time=ev_time,
                                store_id=store_id,
                                camera_id=cam_id,
                                track_id=tid,
                                zone_id=zone_id,
                                confidence=conf,
                                model_version=model_version,
                                tracker_version=tracker_version,
                                config_version=config_version,
                                data={
                                    "footpoint": [fx, fy],
                                    "frame_idx": frame_idx,
                                    "t_seconds": t_seconds,
                                },
                            )
                            if insert_event(conn, envelope):
                                n_zone_events += 1
                        track_current_zone[tid] = zone_id

        frame_idx += 1
        n_processed += 1

        if n_processed % 200 == 0:
            print("  " + str(n_processed) + " processed, dets=" + str(n_detections) +
                  ", entries=" + str(n_entered) + ", exits=" + str(n_exited) +
                  ", zone_events=" + str(n_zone_events))

    cap.release()

    summary = {
        "camera_id": cam_id,
        "ok": True,
        "frames_read": frame_idx,
        "frames_processed": n_processed,
        "detections": n_detections,
        "unique_tracks": len(unique_tracks),
        "entries": n_entered,
        "exits": n_exited,
        "zone_events": n_zone_events,
    }
    print("Summary " + cam_id + ": " + json.dumps(summary))

    # Emit a pipeline status event so we have a record of this camera's run
    status_env = make_event(
        event_type=EVENT_PIPELINE_STATUS,
        source=source,
        event_time=ev_time,
        store_id=store_id,
        camera_id=cam_id,
        model_version=model_version,
        tracker_version=tracker_version,
        config_version=config_version,
        data=summary,
    )
    insert_event(conn, status_env)

    return summary


def main():
    print("Pipeline starting at " + datetime.now(timezone.utc).isoformat())

    # 1. Initialize the database (idempotent — safe to re-run)
    initialize_schema(DEFAULT_DB_PATH)
    print("DB ready: " + json.dumps(health_summary(DEFAULT_DB_PATH)))

    # 2. Load all configs
    store_profile = load_yaml(CONFIGS_DIR / "store_profile.yaml")
    thresholds = load_yaml(CONFIGS_DIR / "thresholds.yaml")
    models_cfg = load_yaml(CONFIGS_DIR / "models.yaml")

    # 3. Determine processing order
    cameras_to_process = store_profile.get("processing_order") or store_profile["cameras"]

    # ENV override: PIPELINE_ONLY_CAMERA=cam-03 -> process just that one
    only = os.environ.get("PIPELINE_ONLY_CAMERA")
    if only:
        cameras_to_process = [only]
        print("Env override: PIPELINE_ONLY_CAMERA=" + only)

    print("Processing order: " + str(cameras_to_process))

    # 4. Load YOLO model once (cached weights baked into image)
    print("Loading YOLO model: " + models_cfg["detector"]["model_name"] + " ...")
    model = YOLO("yolo11n.pt")

    # 5. Open DB connection (one writer, persistent for the run)
    conn = connect(DEFAULT_DB_PATH)

    # 6. Process each camera
    summaries = []
    try:
        for cam_id in cameras_to_process:
            cam_path = CONFIGS_DIR / "cameras" / (cam_id + ".yaml")
            cam_cfg = load_yaml(cam_path)
            summaries.append(
                process_camera(cam_cfg, thresholds, models_cfg, store_profile, conn, model)
            )
    finally:
        conn.close()

    print("")
    print("=== Pipeline complete ===")
    print("Final DB state: " + json.dumps(health_summary(DEFAULT_DB_PATH)))
    for s in summaries:
        print(json.dumps(s))


if __name__ == "__main__":
    main()
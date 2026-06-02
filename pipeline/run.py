"""
Main pipeline runner — capabilities-aware.

For each camera in the store profile:
  1. Always: run detection + tracking, collect summary statistics
  2. If entry_counting capability is enabled: run line-crossing detector
  3. If zone_tracking capability is enabled: emit zone enter/exit events
  4. Always: emit a camera_summary event at the end

This design ensures the system produces input-dependent output for EVERY
camera, even cameras that aren't calibrated for geometry-based analytics.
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
    EVENT_PERSON_ENTERED, EVENT_PERSON_EXITED,
    EVENT_ZONE_ENTERED, EVENT_ZONE_EXITED,
    EVENT_CAMERA_SUMMARY,
)
from shared.line_crossing import LineCrossingDetector
from shared.zones import find_zone


CONFIGS_DIR = Path("/app/configs")

VIDEO_START_TIME = datetime(
    2026, 4, 10, 20, 8, 0,
    tzinfo=timezone(timedelta(hours=5, minutes=30)),
)


def load_yaml(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def event_time_from(t_seconds):
    return (VIDEO_START_TIME + timedelta(seconds=t_seconds)).isoformat()


def get_footpoint(box_xyxy):
    x1, y1, x2, y2 = box_xyxy
    return ((x1 + x2) / 2.0, float(y2))


def build_data_quality_flags(camera_cfg):
    caps = camera_cfg["capabilities"]
    return {
        "detection_enabled": caps["detection"]["enabled"],
        "tracking_enabled": caps["tracking"]["enabled"],
        "entry_counting_enabled": caps["entry_counting"]["enabled"],
        "zone_tracking_enabled": caps["zone_tracking"]["enabled"],
        "transaction_correlation_enabled": caps["transaction_correlation"]["enabled"],
    }


def process_camera(camera_cfg, thresholds, models_cfg, conn, model):
    cam_id = camera_cfg["camera_id"]
    store_id = camera_cfg["store_id"]
    config_version = camera_cfg["config_version"]
    model_version = models_cfg["detector"]["model_version"]
    tracker_version = models_cfg["tracker"]["tracker_version"]

    caps = camera_cfg["capabilities"]
    entry_enabled = caps["entry_counting"]["enabled"]
    zones_enabled = caps["zone_tracking"]["enabled"]
    data_quality = build_data_quality_flags(camera_cfg)

    video_path = camera_cfg["video"]["path"]
    process_every_n = camera_cfg["video"]["process_every_n_frames"]
    zones = caps["zone_tracking"].get("zones", []) if zones_enabled else []

    source = "/purplle/" + store_id + "/camera/" + cam_id

    print("")
    print("=== Processing " + cam_id + " (" + camera_cfg.get("camera_role", "?") + ") ===")
    print("  Capabilities: entry_counting=" + str(entry_enabled) +
          ", zone_tracking=" + str(zones_enabled))
    print("  Video: " + video_path)

    if not Path(video_path).exists():
        print("  [ERROR] Video file not found")
        return _emit_failure_summary(conn, cam_id, store_id, source, config_version,
                                     model_version, tracker_version, data_quality,
                                     reason="video_not_found")

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        print("  [ERROR] Could not open video")
        return _emit_failure_summary(conn, cam_id, store_id, source, config_version,
                                     model_version, tracker_version, data_quality,
                                     reason="could_not_open_video")

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    print("  Video info: " + str(round(fps, 1)) + " fps, " + str(total_frames) + " frames")

    line_det = None
    if entry_enabled:
        ec = caps["entry_counting"]
        line_det = LineCrossingDetector(
            line_p1=tuple(ec["points"][0]),
            line_p2=tuple(ec["points"][1]),
            in_direction=ec["direction"],
            hysteresis_frames=thresholds["line_crossing"]["hysteresis_frames"],
            min_track_age_frames=thresholds["line_crossing"]["min_track_age_frames"],
            cooldown_seconds=thresholds["line_crossing"]["cooldown_seconds"],
            line_id=ec["line_id"],
        )

    track_current_zone = {}
    track_first_seen_t = {}
    track_last_seen_t = {}

    n_processed = 0
    n_detections = 0
    n_entered = 0
    n_exited = 0
    n_zone_enter_events = 0
    n_zone_exit_events = 0
    unique_tracks = set()
    max_people_in_frame = 0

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

        people_this_frame = 0
        if results and len(results) > 0:
            r = results[0]
            if r.boxes is not None and len(r.boxes) > 0 and r.boxes.id is not None:
                boxes = r.boxes.xyxy.cpu().numpy().tolist()
                confs = r.boxes.conf.cpu().numpy().tolist()
                ids = [int(t) for t in r.boxes.id.cpu().numpy().tolist()]
                people_this_frame = len(boxes)

                for box, conf, tid in zip(boxes, confs, ids):
                    unique_tracks.add(tid)
                    n_detections += 1
                    if tid not in track_first_seen_t:
                        track_first_seen_t[tid] = t_seconds
                    track_last_seen_t[tid] = t_seconds

                    fx, fy = get_footpoint(box)

                    if line_det is not None:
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
                                    "data_quality": data_quality,
                                },
                            )
                            if insert_event(conn, envelope):
                                if et == EVENT_PERSON_ENTERED:
                                    n_entered += 1
                                else:
                                    n_exited += 1

                    if zones_enabled:
                        zone_id = find_zone(fx, fy, zones)
                        prev_zone = track_current_zone.get(tid)
                        if zone_id != prev_zone:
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
                                        "data_quality": data_quality,
                                    },
                                )
                                if insert_event(conn, envelope):
                                    n_zone_exit_events += 1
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
                                        "data_quality": data_quality,
                                    },
                                )
                                if insert_event(conn, envelope):
                                    n_zone_enter_events += 1
                            track_current_zone[tid] = zone_id

        if people_this_frame > max_people_in_frame:
            max_people_in_frame = people_this_frame

        frame_idx += 1
        n_processed += 1

        if n_processed % 200 == 0:
            print("  " + str(n_processed) + " processed, dets=" + str(n_detections) +
                  ", tracks=" + str(len(unique_tracks)) +
                  ", entries=" + str(n_entered) +
                  ", zone_enters=" + str(n_zone_enter_events))

    cap.release()

    durations = [track_last_seen_t[t] - track_first_seen_t[t]
                 for t in track_first_seen_t.keys()]
    avg_track_duration = sum(durations) / len(durations) if durations else 0.0
    max_track_duration = max(durations) if durations else 0.0

    summary_data = {
        "camera_id": cam_id,
        "camera_role": camera_cfg.get("camera_role", ""),
        "frames_read": frame_idx,
        "frames_processed": n_processed,
        "person_detections": n_detections,
        "unique_tracks": len(unique_tracks),
        "max_people_in_single_frame": max_people_in_frame,
        "avg_track_duration_seconds": round(avg_track_duration, 2),
        "max_track_duration_seconds": round(max_track_duration, 2),
        "entries_counted": n_entered if entry_enabled else None,
        "exits_counted": n_exited if entry_enabled else None,
        "zone_enter_events": n_zone_enter_events if zones_enabled else None,
        "zone_exit_events": n_zone_exit_events if zones_enabled else None,
        "data_quality": data_quality,
    }

    summary_envelope = make_event(
        event_type=EVENT_CAMERA_SUMMARY,
        source=source,
        event_time=event_time_from(frame_idx / fps),
        store_id=store_id,
        camera_id=cam_id,
        model_version=model_version,
        tracker_version=tracker_version,
        config_version=config_version,
        data=summary_data,
    )
    insert_event(conn, summary_envelope)

    print("  Summary: detections=" + str(n_detections) +
          ", unique_tracks=" + str(len(unique_tracks)) +
          ", entries=" + str(summary_data["entries_counted"]) +
          ", zone_enters=" + str(summary_data["zone_enter_events"]))

    return summary_data


def _emit_failure_summary(conn, cam_id, store_id, source, config_version,
                          model_version, tracker_version, data_quality, reason):
    summary_data = {
        "camera_id": cam_id,
        "status": "failed",
        "reason": reason,
        "frames_processed": 0,
        "person_detections": 0,
        "unique_tracks": 0,
        "entries_counted": None,
        "exits_counted": None,
        "zone_enter_events": None,
        "zone_exit_events": None,
        "data_quality": data_quality,
    }
    envelope = make_event(
        event_type=EVENT_CAMERA_SUMMARY,
        source=source,
        event_time=datetime.now(timezone.utc).isoformat(),
        store_id=store_id,
        camera_id=cam_id,
        model_version=model_version,
        tracker_version=tracker_version,
        config_version=config_version,
        data=summary_data,
    )
    insert_event(conn, envelope)
    return summary_data


def main():
    print("Pipeline starting at " + datetime.now(timezone.utc).isoformat())

    initialize_schema(DEFAULT_DB_PATH)
    print("DB ready: " + json.dumps(health_summary(DEFAULT_DB_PATH)))

    store_profile = load_yaml(CONFIGS_DIR / "store_profile.yaml")
    thresholds = load_yaml(CONFIGS_DIR / "thresholds.yaml")
    models_cfg = load_yaml(CONFIGS_DIR / "models.yaml")

    cameras_to_process = store_profile.get("processing_order") or store_profile["cameras"]

    only = os.environ.get("PIPELINE_ONLY_CAMERA")
    if only:
        cameras_to_process = [only]
        print("Env override: PIPELINE_ONLY_CAMERA=" + only)

    print("Processing order: " + str(cameras_to_process))

    print("Loading YOLO model: " + models_cfg["detector"]["model_name"] + " ...")
    model = YOLO("yolo11n.pt")

    conn = connect(DEFAULT_DB_PATH)
    summaries = []
    try:
        for cam_id in cameras_to_process:
            cam_path = CONFIGS_DIR / "cameras" / (cam_id + ".yaml")
            cam_cfg = load_yaml(cam_path)
            summaries.append(
                process_camera(cam_cfg, thresholds, models_cfg, conn, model)
            )
    finally:
        conn.close()

    print("")
    print("=== Pipeline complete ===")
    print("Final DB state: " + json.dumps(health_summary(DEFAULT_DB_PATH)))
    print("")
    print("Per-camera summaries:")
    for s in summaries:
        print("  " + json.dumps(s))


if __name__ == "__main__":
    main()
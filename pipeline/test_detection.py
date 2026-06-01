"""
Quick test of YOLO11n detection + ByteTrack on CAM 3 inside Docker.
Saves annotated frames to /app/data/debug/detection_test/ for inspection.
"""
from pathlib import Path
import cv2
from ultralytics import YOLO

VIDEO_PATH = Path("/app/data/videos/extracted/CCTV Footage/CAM 3.mp4")
OUTPUT_DIR = Path("/app/data/debug/detection_test")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

PROCESS_EVERY_N_FRAMES = 3
MAX_FRAMES_TO_PROCESS = 1500

# Save annotated frame every Nth PROCESSED frame (not raw frame idx)
SAVE_EVERY_N_PROCESSED = 200


def main():
    print("Loading YOLO11n model...")
    model = YOLO("yolo11n.pt")
    print("Model loaded. Detecting class: person (COCO 0)")

    print(f"\nOpening video: {VIDEO_PATH}")
    cap = cv2.VideoCapture(str(VIDEO_PATH))
    if not cap.isOpened():
        print(f"[ERROR] Could not open video at {VIDEO_PATH}")
        return

    fps = cap.get(cv2.CAP_PROP_FPS)
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    print(f"Video: {fps:.1f} FPS, {total_frames} frames, "
          f"{total_frames / fps:.1f}s duration")
    print(f"Will save annotated frame every {SAVE_EVERY_N_PROCESSED} processed frames")

    frame_idx = 0
    processed = 0
    saved = 0
    detections_total = 0
    unique_track_ids = set()

    print("\nProcessing...")
    while processed < MAX_FRAMES_TO_PROCESS:
        ok, frame = cap.read()
        if not ok or frame is None:
            break

        if frame_idx % PROCESS_EVERY_N_FRAMES != 0:
            frame_idx += 1
            continue

        results = model.track(
            frame,
            classes=[0],
            persist=True,
            tracker="bytetrack.yaml",
            verbose=False,
            conf=0.35,
            iou=0.45,
        )

        if results and len(results) > 0:
            r = results[0]
            n_boxes = len(r.boxes) if r.boxes is not None else 0

            if n_boxes > 0:
                detections_total += n_boxes
                if r.boxes.id is not None:
                    for tid in r.boxes.id.cpu().numpy().tolist():
                        unique_track_ids.add(int(tid))

            # Save a sample every N processed frames, even if 0 detections
            if processed % SAVE_EVERY_N_PROCESSED == 0:
                annotated = r.plot()
                t_sec = frame_idx / fps
                out_path = OUTPUT_DIR / f"cam-03_processed{processed:04d}_t{t_sec:.1f}s.png"
                cv2.imwrite(str(out_path), annotated)
                saved += 1
                print(f"  Saved {out_path.name} (detections={n_boxes})")

        frame_idx += 1
        processed += 1
        if processed % 100 == 0:
            print(f"  Processed {processed} frames, "
                  f"detections={detections_total}, "
                  f"unique_tracks={len(unique_track_ids)}")

    cap.release()

    print(f"\n=== Summary ===")
    print(f"Frames read: {frame_idx}")
    print(f"Frames processed: {processed}")
    print(f"Frames saved: {saved}")
    print(f"Total detections (person bboxes): {detections_total}")
    print(f"Unique track IDs assigned: {len(unique_track_ids)}")
    print(f"Output dir: {OUTPUT_DIR}")


if __name__ == "__main__":
    main()
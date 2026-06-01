"""
Debug visualizer: overlays all tracked footpoints from CAM 3 onto a
representative frame, with the entry line drawn on top.

Helps us see whether:
  (a) People are actually crossing the line, OR
  (b) Our entry line is positioned wrong
"""
import sys
sys.path.insert(0, "/app")

from pathlib import Path
import cv2
import yaml
from ultralytics import YOLO

VIDEO_PATH = Path("/app/data/videos/extracted/CCTV Footage/CAM 3.mp4")
CAM_CONFIG = Path("/app/configs/cameras/cam-03.yaml")
OUTPUT_PATH = Path("/app/data/debug/cam-03_track_overlay.png")
PROCESS_EVERY_N_FRAMES = 3


def main():
    with open(CAM_CONFIG, "r") as f:
        cfg = yaml.safe_load(f)

    print("Loading model...")
    model = YOLO("yolo11n.pt")

    cap = cv2.VideoCapture(str(VIDEO_PATH))
    fps = cap.get(cv2.CAP_PROP_FPS)
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    print("Video: " + str(fps) + " fps, " + str(total_frames) + " frames")

    # Grab a clean middle frame as the background
    cap.set(cv2.CAP_PROP_POS_FRAMES, total_frames // 2)
    ok, bg = cap.read()
    if not ok:
        print("[ERROR] Could not read middle frame")
        return

    overlay = bg.copy()

    # Re-open and run tracking over the whole video, collecting footpoints
    cap.release()
    cap = cv2.VideoCapture(str(VIDEO_PATH))

    footpoints_by_track = {}
    frame_idx = 0
    while True:
        ok, frame = cap.read()
        if not ok or frame is None:
            break
        if frame_idx % PROCESS_EVERY_N_FRAMES != 0:
            frame_idx += 1
            continue

        results = model.track(
            frame, classes=[0], persist=True, tracker="bytetrack.yaml",
            verbose=False, conf=0.35, iou=0.45,
        )
        if results and len(results) > 0:
            r = results[0]
            if r.boxes is not None and len(r.boxes) > 0 and r.boxes.id is not None:
                boxes = r.boxes.xyxy.cpu().numpy().tolist()
                ids = [int(t) for t in r.boxes.id.cpu().numpy().tolist()]
                for box, tid in zip(boxes, ids):
                    x1, y1, x2, y2 = box
                    fx = (x1 + x2) / 2.0
                    fy = float(y2)
                    footpoints_by_track.setdefault(tid, []).append((fx, fy))
        frame_idx += 1

    cap.release()
    print("Collected footpoints for " + str(len(footpoints_by_track)) + " tracks")

    # Draw a colored polyline per track (trajectory)
    import colorsys
    n_tracks = len(footpoints_by_track)
    for i, (tid, pts) in enumerate(footpoints_by_track.items()):
        hue = (i / max(1, n_tracks))
        r_, g_, b_ = colorsys.hsv_to_rgb(hue, 1.0, 1.0)
        color = (int(b_ * 255), int(g_ * 255), int(r_ * 255))
        # Polyline of the track's path
        if len(pts) > 1:
            for a, b in zip(pts[:-1], pts[1:]):
                cv2.line(overlay, (int(a[0]), int(a[1])), (int(b[0]), int(b[1])), color, 2)
        # Dot at the most recent point with track id label
        if pts:
            last = pts[-1]
            cv2.circle(overlay, (int(last[0]), int(last[1])), 6, color, -1)
            cv2.putText(overlay, str(tid), (int(last[0]) + 8, int(last[1])),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)

    # Draw the entry line in BRIGHT RED on top of all tracks
    entry = cfg["entry_line"]
    p1 = (int(entry["points"][0][0]), int(entry["points"][0][1]))
    p2 = (int(entry["points"][1][0]), int(entry["points"][1][1]))
    cv2.line(overlay, p1, p2, (0, 0, 255), 4)
    cv2.putText(overlay, "ENTRY LINE", (p1[0], p1[1] + 30),
                cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 2)

    # Header
    cv2.rectangle(overlay, (0, 0), (overlay.shape[1], 50), (0, 0, 0), -1)
    cv2.putText(overlay, "cam-03 | all track footpoint trajectories",
                (15, 35), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(OUTPUT_PATH), overlay)
    print("Saved overlay to " + str(OUTPUT_PATH))


if __name__ == "__main__":
    main()
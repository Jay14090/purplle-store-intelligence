"""
One-time frame extraction utility.

Extracts 3 sample frames (start / middle / end) from each video
in the CCTV footage folder. Saved as PNGs in data/debug/.

Used by humans (you and me) to pick calibration points and zone polygons.
Not part of the runtime pipeline — this is a setup utility.
"""
import cv2
from pathlib import Path

VIDEO_DIR = Path("data/videos/extracted/CCTV Footage")
OUTPUT_DIR = Path("data/debug")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# Map filename -> camera id (matches our YAML configs)
CAMERA_MAP = {
    "CAM 1.mp4": "cam-01",
    "CAM 2.mp4": "cam-02",
    "CAM 3.mp4": "cam-03",
    "CAM 5.mp4": "cam-05",
}


def extract_three_frames(video_path: Path, camera_id: str):
    """Extract start / middle / end frames from one video."""
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        print(f"  [ERROR] Could not open {video_path}")
        return

    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fps = cap.get(cv2.CAP_PROP_FPS)
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    duration_sec = total_frames / fps if fps > 0 else 0

    print(f"  Video info: {width}x{height}, {fps:.1f} FPS, "
          f"{total_frames} frames, {duration_sec:.1f}s")

    # Pick frames at 10%, 50%, 90% (skip very first/last frames — often black)
    sample_points = {
        "start": int(total_frames * 0.10),
        "middle": int(total_frames * 0.50),
        "end": int(total_frames * 0.90),
    }

    for label, frame_idx in sample_points.items():
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
        ok, frame = cap.read()
        if not ok or frame is None:
            print(f"  [ERROR] Could not read frame {frame_idx} ({label})")
            continue

        out_path = OUTPUT_DIR / f"{camera_id}_{label}_frame{frame_idx}.png"
        cv2.imwrite(str(out_path), frame)
        print(f"  Saved {out_path}")

    cap.release()


def main():
    print(f"Looking for videos in: {VIDEO_DIR}")
    if not VIDEO_DIR.exists():
        print(f"[ERROR] Video directory not found: {VIDEO_DIR}")
        return

    for filename, camera_id in CAMERA_MAP.items():
        video_path = VIDEO_DIR / filename
        if not video_path.exists():
            print(f"[WARN] Skipping {filename} (not found)")
            continue

        print(f"\nProcessing {filename} -> {camera_id}")
        extract_three_frames(video_path, camera_id)

    print(f"\nDone. Frames saved in {OUTPUT_DIR}/")


if __name__ == "__main__":
    main()
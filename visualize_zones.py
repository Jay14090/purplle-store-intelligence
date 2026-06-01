"""
Debug visualizer.

For each camera, overlays:
  - All zones (color-coded by type)
  - The entry line (in red)
  - Zone IDs and types as labels

onto the camera's middle-frame PNG. Saves the result to data/debug/.

Used to visually confirm zone polygons cover the right floor areas
BEFORE we trust them in the live pipeline.

Run locally: python visualize_zones.py
"""
from pathlib import Path
import cv2
import numpy as np
import yaml

CONFIGS_DIR = Path("configs/cameras")
DEBUG_DIR = Path("data/debug")

# Color per zone type (BGR for OpenCV)
ZONE_COLORS = {
    "transit":  (255, 200, 100),   # light blue
    "browse":   (100, 255, 100),   # green
    "brand":    (100, 200, 255),   # orange-ish
    "checkout": (200, 100, 255),   # pink/purple
    "staff":    (50, 50, 200),     # dark red
    "ignore":   (100, 100, 100),   # grey
}
ENTRY_LINE_COLOR = (0, 0, 255)     # bright red


def find_middle_frame(camera_id: str) -> Path | None:
    """Find the middle frame for a given camera."""
    matches = list(DEBUG_DIR.glob(f"{camera_id}_middle_*.png"))
    if matches:
        return matches[0]
    return None


def overlay_zones_on_frame(frame, camera_config: dict):
    """Draw zones + entry line + labels on the frame. Returns the modified frame."""
    h, w = frame.shape[:2]
    overlay = frame.copy()

    # Draw each zone as a filled polygon (semi-transparent) + outline + label
    for zone in camera_config.get("zones", []):
        polygon = np.array(zone["polygon"], dtype=np.int32)
        ztype = zone["type"]
        color = ZONE_COLORS.get(ztype, (200, 200, 200))

        # Filled semi-transparent polygon
        cv2.fillPoly(overlay, [polygon], color)

        # Outline
        cv2.polylines(frame, [polygon], isClosed=True, color=color, thickness=3)

        # Label at the polygon centroid
        cx = int(np.mean(polygon[:, 0]))
        cy = int(np.mean(polygon[:, 1]))
        label = f"{zone['zone_id']} [{ztype}]"
        # Black background rectangle for readability
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.7, 2)
        cv2.rectangle(frame, (cx - 5, cy - th - 5),
                      (cx + tw + 5, cy + 5), (0, 0, 0), -1)
        cv2.putText(frame, label, (cx, cy),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)

    # Blend overlay (transparency 25%)
    frame[:] = cv2.addWeighted(overlay, 0.25, frame, 0.75, 0)

    # Draw entry line (red, thick, with arrow showing 'in' direction)
    entry = camera_config.get("entry_line", {})
    if entry.get("in_direction") != "none":
        p1 = tuple(int(x) for x in entry["points"][0])
        p2 = tuple(int(x) for x in entry["points"][1])
        cv2.line(frame, p1, p2, ENTRY_LINE_COLOR, 4)

        # Arrow showing direction of "into store"
        mid = ((p1[0] + p2[0]) // 2, (p1[1] + p2[1]) // 2)
        direction = entry["in_direction"]
        offset = 80
        if direction == "negative_x":
            arrow_end = (mid[0] - offset, mid[1])
        elif direction == "positive_x":
            arrow_end = (mid[0] + offset, mid[1])
        elif direction == "negative_y":
            arrow_end = (mid[0], mid[1] - offset)
        elif direction == "positive_y":
            arrow_end = (mid[0], mid[1] + offset)
        else:
            arrow_end = mid
        cv2.arrowedLine(frame, mid, arrow_end, ENTRY_LINE_COLOR, 4, tipLength=0.4)
        cv2.putText(frame, f"ENTRY LINE -> {direction} = INTO STORE",
                    (p1[0] - 100, p1[1] + 30),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, ENTRY_LINE_COLOR, 2)

    # Header banner
    cam_id = camera_config.get("camera_id", "?")
    purpose = camera_config.get("purpose", "")
    banner = f"{cam_id} | {purpose}"
    cv2.rectangle(frame, (0, 0), (w, 50), (0, 0, 0), -1)
    cv2.putText(frame, banner, (15, 35),
                cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)

    return frame


def main():
    config_files = sorted(CONFIGS_DIR.glob("cam-*.yaml"))
    if not config_files:
        print(f"[ERROR] No camera configs found in {CONFIGS_DIR}")
        return

    for config_path in config_files:
        with open(config_path, "r", encoding="utf-8") as f:
            cam_cfg = yaml.safe_load(f)

        cam_id = cam_cfg["camera_id"]
        print(f"\nProcessing {cam_id}...")

        frame_path = find_middle_frame(cam_id)
        if frame_path is None:
            print(f"  [WARN] No middle frame found for {cam_id}, skipping")
            continue

        frame = cv2.imread(str(frame_path))
        if frame is None:
            print(f"  [ERROR] Could not read {frame_path}")
            continue

        annotated = overlay_zones_on_frame(frame, cam_cfg)

        out_path = DEBUG_DIR / f"{cam_id}_zones_overlay.png"
        cv2.imwrite(str(out_path), annotated)
        print(f"  Saved {out_path}")

    print("\nDone. Open the *_zones_overlay.png files to verify zone placement.")


if __name__ == "__main__":
    main()
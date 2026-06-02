# CALIBRATION

How to add a new camera to the system, or recalibrate an existing one for different footage.

This is the doc to read if you're a reviewer running the system on unseen footage, or if you're swapping in a new camera in production.

## Quick mental model

Two things are universal across cameras:
- **Detection** — finding people. Works on any video.
- **Tracking** — assigning stable IDs to detected people. Works on any video.

Two things are per-camera-mount specific:
- **Entry counting** — needs a line drawn at the doorway, in this camera's frame.
- **Zone tracking** — needs polygons drawn over the product areas, in this camera's frame.

The first two run automatically for every camera the pipeline processes, no calibration needed. The second two require a one-time YAML edit per camera, described below.

## Adding a new camera, step by step

Let's say you have a new video file `data/videos/new_footage.mp4` from a camera you'll call `cam-07`.

### Step 1: Get a representative frame

You need to see what the camera sees so you can draw the entry line and zones over it. The included script extracts middle-frame stills:

```bash
docker compose run --rm pipeline python -c "
import cv2
cap = cv2.VideoCapture('/app/data/videos/new_footage.mp4')
total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
cap.set(cv2.CAP_PROP_POS_FRAMES, total // 2)
ok, frame = cap.read()
cv2.imwrite('/app/data/debug/cam-07_frame.png', frame)
print('Frame saved.')
print('Resolution:', frame.shape[1], 'x', frame.shape[0])
"
```

Note the resolution — you'll need it for `calibration.image_width` and `image_height` in the YAML.

### Step 2: Decide what this camera is for

Ask three questions:

1. **Can I see the store entrance in this view?** If yes, this camera can do entry counting. Note which direction people moving "into the store" go in the frame — usually up (`negative_y` if your line is horizontal across the bottom), but it depends on the mount angle.

2. **Are there distinct product / area zones I want to track?** If yes, this camera can do zone tracking. Plan roughly which regions are interesting (e.g. "skincare shelf left", "checkout queue area", "outside the store").

3. **Does this camera see the cash counter?** If yes, enable `transaction_correlation`.

Be honest. If the doorway is partially obstructed, or you can only see a small slice of it, set `entry_counting.enabled: false` and use a different camera for entries.

### Step 3: Find pixel coordinates for the entry line

Open the frame PNG in any image viewer that shows pixel coordinates (Paint, GIMP, MS Paint, even just hovering in some browsers). Pick two points that span the doorway across the frame.

Example: for our `cam-01`, the line is roughly horizontal across the bottom of the frame: `[200, 980]` to `[1500, 980]`. People entering the store walk from the doorway (frame bottom) into the store interior (frame top), so their footpoints move upward — that's `negative_y`.

Rules of thumb:

- Pick the line so people in motion through the doorway will cross it cleanly. Not at the very edge of the frame (you lose them too early) and not so far inside that they hover ambiguously near it.
- Avoid lines that intersect heavy obstructions (display cases, mannequins) that the YOLO model might confuse with people.
- `in_direction` is one of `negative_x`, `positive_x`, `negative_y`, `positive_y`, or `none`. Pick the direction a person walking INTO the store moves in the image. Negative_y = upward. Positive_x = rightward.

### Step 4: Find pixel coordinates for zones

For each zone, list the polygon vertices in order (clockwise or counter-clockwise, doesn't matter, as long as they're sequential around the polygon perimeter).

Tips:

- Start with rectangles. Four points: top-left, top-right, bottom-right, bottom-left.
- List smaller / more specific zones first in the YAML. If two zones overlap, the first one wins.
- Cover only the floor area you care about. Don't bother painting the ceiling or distant background.
- For each zone, pick a `type` from: `transit`, `browse`, `brand`, `checkout`, `staff`, `ignore`. This is metadata for the dashboard; the pipeline treats them all the same.

### Step 5: Write the YAML

Create `configs/cameras/cam-07.yaml`:

```yaml
schema_version: "1.0"
config_version: "cam-07-v1"

camera_id: "cam-07"
store_id: "brigade-bangalore"
camera_role: "describe-the-mount-and-view"
description: "human-readable: where it's mounted and what it sees"

calibration:
  coordinate_space: "original_frame"
  image_width: 1920          # ← from step 1
  image_height: 1080

video:
  path: "/app/data/videos/new_footage.mp4"
  source_fps: 30             # check with ffprobe or the cap.get(cv2.CAP_PROP_FPS) above
  process_every_n_frames: 3  # process every 3rd frame; trade-off between speed and recall

frame_quality:
  min_brightness: 20
  max_brightness: 240
  blur_threshold: 50.0

capabilities:
  detection:
    enabled: true
  tracking:
    enabled: true

  entry_counting:
    # If this camera sees the doorway cleanly:
    enabled: true
    line_id: "entry-main"
    points:
      - [200, 980]    # ← from step 3
      - [1500, 980]
    direction: "negative_y"
    # If it doesn't, instead:
    # enabled: false
    # reason: "doorway not visible from this angle"

  zone_tracking:
    enabled: true
    zones:
      - zone_id: "skincare-left"
        type: "brand"
        polygon:
          - [50, 700]      # ← from step 4
          - [650, 700]
          - [650, 980]
          - [50, 980]
      # ...more zones

  transaction_correlation:
    enabled: false       # set true if this camera sees the counter
    reason: "no counter visible"

privacy_masks: []
```

### Step 6: Register the camera in the store profile

Open `configs/store_profile.yaml`. Add `"cam-07"` to the `cameras` list. Optionally add it to `processing_order` in the position you want it processed.

```yaml
cameras:
  - cam-01
  - cam-02
  - cam-03
  - cam-05
  - cam-07          # ← new

processing_order:
  - cam-01
  - cam-02
  - cam-03
  - cam-05
  - cam-07          # ← new
```

### Step 7: Validate the config

The API validates everything on startup. The simplest validation is to bring it up:

```bash
docker compose up api
```

Watch for `[startup] Loaded configs. Version stamp: ...`. If something's wrong, you'll see a clear Pydantic error like:

```
[startup] CONFIG LOAD FAILED:
cam-07.yaml validation failed:
1 validation error for CameraConfig
  zone 'skincare-left' polygon vertex 0 (50,700) is outside image bounds 1280x720
```

Fix and reload.

Common validation errors:

- `points outside image bounds` — you used a coordinate larger than `image_width` or `image_height`.
- `polygon must have at least 3 vertices` — typo, you only listed 2.
- `entry_counting.enabled=true requires a direction` — you forgot `direction: ...`.
- `camera_id 'cam-07' does not match filename-derived id` — `camera_id` in the YAML must equal the filename minus `.yaml`.

### Step 8: Run the pipeline on the new camera

```bash
docker compose run --rm -e PIPELINE_ONLY_CAMERA=cam-07 pipeline
```

This processes just `cam-07`. Watch the live counters. After it finishes you'll see a summary line like:

```
Summary: detections=4612, unique_tracks=42, entries=11, zone_enters=42
```

If `unique_tracks=0`, the model isn't detecting anyone — check video file path, frame brightness, or try a larger YOLO variant. If `entries=0` but you can see people walking through, your line is in the wrong place — re-do step 3 and look at the visualization in step 9.

### Step 9: Visualize the calibration (recommended)

Sanity-check that your line and zones are where you think they are. Use the included `visualize_zones.py` (or equivalent — run it with the camera ID):

```bash
docker compose run --rm pipeline python -c "
import cv2, yaml, sys
sys.path.insert(0, '/app')
cfg = yaml.safe_load(open('/app/configs/cameras/cam-07.yaml'))
cap = cv2.VideoCapture(cfg['video']['path'])
total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
cap.set(cv2.CAP_PROP_POS_FRAMES, total // 2)
ok, frame = cap.read()
caps = cfg['capabilities']

# Draw entry line in red
if caps['entry_counting']['enabled']:
    pts = caps['entry_counting']['points']
    cv2.line(frame, tuple(pts[0]), tuple(pts[1]), (0, 0, 255), 4)
    cv2.putText(frame, 'ENTRY LINE', (pts[0][0], pts[0][1] - 10),
                cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 255), 2)

# Draw zones in green
if caps['zone_tracking']['enabled']:
    import numpy as np
    for z in caps['zone_tracking']['zones']:
        poly = np.array(z['polygon'], dtype=np.int32)
        cv2.polylines(frame, [poly], True, (0, 255, 0), 2)
        cx = int(sum(p[0] for p in z['polygon']) / len(z['polygon']))
        cy = int(sum(p[1] for p in z['polygon']) / len(z['polygon']))
        cv2.putText(frame, z['zone_id'], (cx-50, cy),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)

cv2.imwrite('/app/data/debug/cam-07_calibration_overlay.png', frame)
print('Saved overlay.')
"
```

Open `data/debug/cam-07_calibration_overlay.png`. The red line should sit cleanly across the doorway. The green polygons should cover the product areas you care about. If they don't, edit the YAML and re-run.

### Step 10: Restart the API and verify

```bash
docker compose down
docker compose up api
```

Hit `http://localhost:8000/config/capabilities`. Your new camera should appear in `per_camera` with the capabilities you enabled. If you turned on `entry_counting`, it should be in `cameras_calibrated_for_entry_counting`.

Hit `http://localhost:8000/metrics`. The detection_metrics totals should now include cam-07's detections. If you have entry counting on, footfall should incorporate cam-07's entries.

## What to do if you don't have time to calibrate properly

You can still add a camera with `entry_counting` and `zone_tracking` both disabled. The pipeline will run detection + tracking and emit a `camera.summary` event with the totals. You'll see the camera in `per_camera_summaries` in the /metrics response but it won't contribute to footfall or zone counts.

Minimal valid YAML for a "no calibration yet" camera:

```yaml
schema_version: "1.0"
config_version: "cam-99-v0"
camera_id: "cam-99"
store_id: "brigade-bangalore"
camera_role: "uncalibrated"
description: "raw detection only"

calibration:
  coordinate_space: "original_frame"
  image_width: 1920
  image_height: 1080

video:
  path: "/app/data/videos/whatever.mp4"
  source_fps: 30
  process_every_n_frames: 3

frame_quality:
  min_brightness: 20
  max_brightness: 240
  blur_threshold: 50.0

capabilities:
  detection:                  { enabled: true }
  tracking:                   { enabled: true }
  entry_counting:
    enabled: false
    reason: "not yet calibrated"
  zone_tracking:
    enabled: false
    reason: "not yet calibrated"
  transaction_correlation:
    enabled: false
    reason: "n/a"

privacy_masks: []
```

This is the path to take if you're testing the system on new footage and just want to see it produce input-dependent metrics without spending 10 minutes on calibration first. The API will report `data_quality.entry_counting_enabled: false` for that camera and the system stays honest about what it's measuring.

## Recalibrating an existing camera

If the camera mount moved, lighting changed dramatically, or zones need adjustment:

1. Re-do steps 1-4 with a fresh frame.
2. Edit the existing YAML in place (don't create a new file). Bump the `config_version` (e.g. `cam-01-v3` → `cam-01-v4`).
3. Re-run the pipeline on that camera. Old events from the previous config remain in the DB stamped with the old `config_version`; new events get the new version stamp.

To start truly fresh:

```bash
docker compose down
rm data/store.db
docker compose run --rm pipeline python shared/init_db.py
docker compose run --rm pipeline
```

## Common gotchas

**The line is in the right place but no entries are counted.** Check `in_direction`. It's the direction a person ENTERING the store moves in. If your line is horizontal at the bottom of the frame and people walk upward into the store, `in_direction: negative_y`. If they walk down into the store, `positive_y`. If sideways, `negative_x` or `positive_x`. If unsure, run the pipeline once with `negative_y`, look at the events, and if entries and exits are swapped, flip it.

**Way too many entries are counted.** Probably the `hysteresis_frames` is too low for a noisy track. Or the line is in a busy area where people loiter and bbox jitter pushes them across repeatedly. Move the line to a clearer spot, or increase `hysteresis_frames` in `thresholds.yaml` (default 3 → try 5).

**Zones never fire.** Most likely the polygon doesn't actually cover where people's feet land. Run the visualization in step 9 with a few detected boxes drawn on top. Footpoints in the system are at the **bottom-center of the bbox**, not the centroid. If your zone is at chest height in the image, footpoints won't fall inside.

**Pipeline crashes with "video not found".** Check `video.path` in the YAML. The path is the path *inside the container*, which is `/app/data/...`. Files in `data/videos/` on your host are mounted at `/app/data/videos/` in the container.

**Numbers don't change between runs.** Pipeline is idempotent — re-running on the same video produces the same events (the `replay_key` UNIQUE constraint silently no-ops duplicates). To see numbers change, change the input (different video) or change the config (different line position, different conf threshold, etc.).

## Reference: thresholds you can tune without recalibrating

These live in `configs/thresholds.yaml` and apply to all cameras:

```yaml
line_crossing:
  hysteresis_frames: 3          # consecutive frames on new side before firing
  min_track_age_frames: 5       # ignore tracks younger than this
  cooldown_seconds: 2.0         # min seconds between events for same track

sessions:
  engagement_dwell_seconds: 30  # dwell threshold for "engaged" funnel stage
  high_intent_min_zones: 2      # zones visited for "high intent" stage
  session_close_seconds: 30     # how long after last activity to close a session

anomalies:
  footfall_zscore_threshold: 2.0
  min_hourly_footfall_for_conversion: 5
  conversion_drop_pct: 0.3
  long_dwell_no_zones_seconds: 600
```

Tweaks here don't need a pipeline re-run. Just edit, restart the API (which auto-rebuilds derived tables), and the new thresholds apply immediately to sessions/anomalies.

# CALIBRATION

How to add a new store or a new camera to the system, or recalibrate an existing one for different footage.

This is the doc to read if you're a reviewer running the system on unseen footage, or if you're swapping in a new camera in production.

## Quick mental model

Two things are universal across cameras:
- **Detection** — finding people. Works on any video.
- **Tracking** — assigning stable IDs to detected people. Works on any video.

Two things are per-camera-mount specific:
- **Entry counting** — needs a line drawn at the doorway, in this camera's frame.
- **Zone tracking** — needs polygons drawn over the product areas, in this camera's frame.

The first two run automatically for every camera the pipeline processes, no calibration needed. The second two require a one-time YAML edit per camera, described below.

## File layout for multi-store

```
configs/
  stores.yaml                       # top-level registry
  stores/
    store-1/
      profile.yaml                  # store info + sales CSV
      cameras/
        cam-01.yaml                 # one YAML per camera
        cam-02.yaml
        ...
    store-2/
      profile.yaml
      cameras/
        entry-1.yaml
        ...
```

To add a NEW store, you create a `stores/<store-id>/` directory with a `profile.yaml` and a `cameras/` folder, and register it in `stores.yaml`. To add a NEW camera to an existing store, you create a YAML inside that store's `cameras/` directory and append its camera_id to the store's `profile.yaml`.

## Adding a new STORE

### Step 1: Register the store

Edit `configs/stores.yaml` to add an entry:

```yaml
stores:
  - store_id: "store-3"
    profile_path: "stores/store-3/profile.yaml"
    enabled: true
    description: "New location - calibrated DD-MMM-YYYY"

processing_order:
  - store-1
  - store-2
  - store-3
```

### Step 2: Create the store profile

```
mkdir -p configs/stores/store-3/cameras
```

Then write `configs/stores/store-3/profile.yaml`:

```yaml
schema_version: "1.0"
config_version: "store-3-profile-v1"

store:
  store_id: "store-3"
  store_name: "Your Store Name Here"
  internal_store_code: "INTERNAL-001"
  city: "Bangalore"
  timezone: "Asia/Kolkata"

operating_hours:
  open: "10:00"
  close: "22:00"
  off_hours_action: "log_only"

sales:
  csv_path: "/app/data/store_3/sales.csv"     # path inside container
  columns:
    invoice_id: "invoice_number"
    order_id: "order_id"
    timestamp_date: "order_date"
    timestamp_time: "order_time"
    salesperson_id: "salesperson_id"
    salesperson_name: "salesperson_name"
    amount: "total_amount"
    store_id: "store_id"
  date_format: "%d-%m-%Y"
  time_format: "%H:%M:%S"

cameras:
  - cam-A
  - cam-B

processing_order:
  - cam-A
  - cam-B
```

If you have no sales CSV for this store, point `csv_path` at a file that does not exist (e.g. `/app/data/store_3/no_sales.csv`). The loader will return `csv_not_found` and skip silently. Conversion for this store will show as 0 with no error.

The column mapping must match your CSV's actual column names. If your CSV uses Title Case headers ("Invoice Number"), use that; if snake_case ("invoice_number"), use that.

`date_format` and `time_format` use Python strftime codes. Common ones:
- `%d-%m-%Y` = "10-04-2026" (numeric month)
- `%d-%b-%Y` = "10-Apr-2026" (abbreviated month name)
- `%H:%M:%S` = "20:08:00" (24-hour clock)

If the loader can't parse a row's date/time, that row is silently skipped. To diagnose, call `POST /internal/rebuild_derived` and watch the API log for `loaded N sales rows`.

### Step 3: Add cameras (see next section)

## Adding a new CAMERA

Let's say you're adding `cam-A` to `store-3`, from video `data/store_3/cam_A.mp4`.

### Step 1: Get a representative frame

You need to see what the camera sees so you can draw the entry line and zones over it. The included script extracts middle-frame stills:

```bash
docker compose run --rm pipeline python -c "
import cv2
cap = cv2.VideoCapture('/app/data/store_3/cam_A.mp4')
total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
cap.set(cv2.CAP_PROP_POS_FRAMES, total // 2)
ok, frame = cap.read()
cv2.imwrite('/app/data/debug/cam_A_frame.png', frame)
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

If you have two cameras pointed at the same doorway, ENABLE entry counting on ONLY ONE of them to avoid double-counting. Set `enabled: false` on the other and use it for zone tracking only, with a `reason` field like `"redundant_with_<other-cam-id>_for_same_doorway"`.

### Step 3: Find pixel coordinates for the entry line

Open the frame PNG in any image viewer that shows pixel coordinates (Paint, GIMP, MS Paint, even hovering in some browsers). Pick two points that span the doorway across the frame.

Example: for `store-1/cam-01`, the line is roughly horizontal across the bottom of the frame: `[200, 980]` to `[1500, 980]`. People entering the store walk from the doorway (frame bottom) into the store interior (frame top), so their footpoints move upward — that's `negative_y`.

Rules of thumb:

- Pick the line so people in motion through the doorway will cross it cleanly. Not at the very edge of the frame (you lose them too early) and not so far inside that they hover ambiguously near it.
- Avoid lines that intersect heavy obstructions (display cases, mannequins) that the YOLO model might confuse with people.
- `in_direction` is one of `negative_x`, `positive_x`, `negative_y`, `positive_y`, or `none`. Pick the direction a person walking INTO the store moves in the image. negative_y = upward. positive_x = rightward.

### Step 4: Find pixel coordinates for zones

For each zone, list the polygon vertices in order (clockwise or counter-clockwise, doesn't matter, as long as they're sequential around the polygon perimeter).

Tips:

- Start with rectangles. Four points: top-left, top-right, bottom-right, bottom-left.
- List smaller / more specific zones first in the YAML. If two zones overlap, the first one wins.
- Cover only the floor area you care about. Don't bother painting the ceiling or distant background.
- For each zone, pick a `type` from: `transit`, `browse`, `brand`, `checkout`, `staff`, `ignore`. This is metadata for the dashboard AND drives the actor classifier — zones of type `staff` count toward the staff-score heuristic.

### Step 5: Write the YAML

Create `configs/stores/store-3/cameras/cam-A.yaml`:

```yaml
schema_version: "1.0"
config_version: "cam-A-v1"

camera_id: "cam-A"
store_id: "store-3"
camera_role: "describe-the-mount-and-view"
description: "Human-readable: where it's mounted and what it sees"

calibration:
  coordinate_space: "original_frame"
  image_width: 1920          # match cv2.CAP_PROP_FRAME_WIDTH
  image_height: 1080         # match cv2.CAP_PROP_FRAME_HEIGHT

video:
  path: "/app/data/store_3/cam_A.mp4"
  source_fps: 25
  process_every_n_frames: 3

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
    enabled: true
    line_id: "entry-doorway"
    points:
      - [200, 980]
      - [1700, 980]
    direction: "negative_y"

  zone_tracking:
    enabled: true
    zones:
      - zone_id: "skincare-shelf"
        type: "brand"
        polygon:
          - [50, 700]
          - [650, 700]
          - [650, 980]
          - [50, 980]

      - zone_id: "checkout-area"
        type: "checkout"
        polygon:
          - [1200, 700]
          - [1700, 700]
          - [1700, 1080]
          - [1200, 1080]

  transaction_correlation:
    enabled: false
    reason: "this camera does not see the cash counter"

privacy_masks: []
```

If a capability is disabled, you MUST include a `reason` field. This shows up in `/config/capabilities` so reviewers can see WHY a capability is off (e.g. "redundant_with_other_camera" or "doorway_obstructed").

### Step 6: Add the camera to the store's profile

Edit `configs/stores/store-3/profile.yaml`:

```yaml
cameras:
  - cam-A
  - cam-B

processing_order:
  - cam-A
  - cam-B
```

### Step 7: Validate and run

Pydantic validates every YAML on API startup. If anything is wrong, the API logs the exact field that failed:

```bash
docker compose up api
# Watch for: "[startup] CONFIG LOAD FAILED" with field-level details
```

Common issues:
- Entry-line point outside image bounds (your image_width/height doesn't match the actual video)
- Zone polygon has < 3 vertices
- Two zones in the same camera with the same zone_id
- `entry_counting.enabled: true` but no `points`, or `direction` missing

If the config loads cleanly, run the pipeline scoped to that store:

```bash
docker compose run --rm -e STORE_IDS=store-3 pipeline
```

Then check the per-store metrics:

```bash
curl http://localhost:8000/metrics?store_id=store-3
curl http://localhost:8000/config/capabilities?store_id=store-3
curl http://localhost:8000/actors?store_id=store-3
```

### Step 8: Iterate

It's normal to recalibrate a few times. Look at:

- `entries_counted` in `/metrics` — does the number match your eyeball count of doorway crossings?
- `/metrics/zones` — do the busy zones match what you'd expect from watching the video?
- `/actors/sessions` — are short tracks getting labeled "unknown"? Are obviously-staff tracks getting labeled "customer"?

If the entry line is missing entries, move it. If a zone is too big and capturing the corridor, shrink it. Each YAML change is fast — just rebuild derived tables:

```bash
curl -X POST http://localhost:8000/internal/rebuild_derived
```

(You only need to re-run the pipeline if you change the entry line or zones THEMSELVES, since those affect the events that are written. Threshold and weight changes don't require re-running the pipeline.)

## Bumping a config_version

Every YAML has a `config_version` string. Bump it whenever you make a substantive calibration change (`cam-A-v1` -> `cam-A-v2`). This version gets stamped into every event the pipeline emits, so the DB is auditable: you can always tell which config produced which event.

Trivial changes (typos in description, comment edits) don't need a version bump. But moving the entry line, changing zone polygons, or changing direction — bump it.

## A common pitfall: video path

The `video.path` field is the path INSIDE the container, not your host filesystem. The default mount is `/app/data` <-> your project's `data/` folder. So if your video is at:

```
D:\study stuff\purplle-store-intelligence\data\store_3\cam_A.mp4
```

The path in the YAML is:

```
/app/data/store_3/cam_A.mp4
```

(Forward slashes; `/app/data` prefix; under store_3 subdirectory.)

If the pipeline says `[ERROR] Video file not found`, double-check this path.

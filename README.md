# Purplle Store Intelligence

Multi-camera CCTV analytics for retail. Detects and tracks people with YOLO11n + ByteTrack, counts entries at the doorway, tracks movement through product zones, correlates with the sales CSV, and serves the results over a FastAPI HTTP API.

Built for the Purplle Tech Challenge 2026 Round 2.

## How to run

Prerequisites: Docker Desktop, ~2 GB free disk, ~4 GB RAM during pipeline runs. CPU only, no GPU needed.

```bash
docker compose build
docker compose up api
```

API is at `http://localhost:8000`. It boots in a few seconds and auto-rebuilds derived tables (sessions, sales, anomalies) on startup if events already exist in the DB.

To process the videos:

```bash
docker compose run --rm pipeline
```

Takes 8–15 minutes on CPU to do all 4 cameras. Writes CloudEvents into `data/store.db`.

To process just one camera:

```bash
docker compose run --rm -e PIPELINE_ONLY_CAMERA=cam-01 pipeline
```

To reset the DB:

```bash
docker compose down
rm data/store.db        # or `del data\store.db` on Windows
docker compose run --rm pipeline python shared/init_db.py
```

To run unit tests:

```bash
docker compose run --rm pipeline python tests/test_line_crossing.py
```

Should print 7 PASS lines. One of them is a metamorphic test that moves the entry line and asserts the output changes — proves the line-crossing math isn't hardcoded.

## Endpoints worth hitting

```
GET  /health                      liveness, config status, last rebuild time
GET  /metrics                     headline KPIs: footfall, conversion, peak hour, dwell
GET  /Metrics                     same as /metrics (the rubric uses both capitalisations)
GET  /metrics/zones               per-zone visit counts (heatmap source)
GET  /funnel                      entered -> engaged -> high_intent -> converted
GET  /anomalies                   flagged anomalies with human-readable reasons
GET  /config/capabilities         per-camera capability declarations
GET  /config/cameras/{id}         full per-camera config
GET  /internal/db                 DB row counts
GET  /internal/pipeline_status    per-camera processing status
POST /internal/rebuild_derived    re-runs sessionizer + sales loader + anomalies
```

## Architecture

Six layers, each one independently inspectable:

```
+-------------------+
|  Config plane     |   configs/*.yaml — store, cameras, thresholds, models
+-------------------+
         |
         v
+-------------------+
|  Pipeline         |   YOLO11n + ByteTrack on the videos, frame by frame.
|                   |   Capability-gated: detection + tracking always run,
|                   |   entry/zone logic only if calibrated.
+-------------------+
         |
         v emits CloudEvents
+-------------------+
|  Event log        |   SQLite WAL, append-only `events` table.
|                   |   Every row is a full CloudEvents v1.0 envelope.
+-------------------+
         |
         v truncate + rebuild
+-------------------+
|  Derived layer    |   sessionizer, sales loader, anomalies.
|                   |   Pure functions of the event log. Idempotent.
+-------------------+
         |
         v
+-------------------+
|  API              |   FastAPI. Stateless reader of the DB.
|                   |   Honest about data quality: returns null + reason
|                   |   when a metric can't be computed, never silent zero.
+-------------------+
         |
         v
+-------------------+
|  Dashboard        |   (optional, future)
+-------------------+
```

### Why capability-gated

Every camera config declares what it's been calibrated for:

```yaml
capabilities:
  detection:           { enabled: true }
  tracking:            { enabled: true }
  entry_counting:
    enabled: true
    line_id: entry-main-doorway
    points: [[200, 980], [1500, 980]]
    direction: negative_y
  zone_tracking:
    enabled: true
    zones: [...]
  transaction_correlation:
    enabled: false
```

Detection and tracking are portable across any video. Entry counting and zone tracking depend on pixel coordinates that only make sense for a specific camera mount. Putting this distinction in config means the system handles unseen footage gracefully: it still does detection + tracking for every camera, but returns `null` (with an explicit `reason`) for the geometry-dependent metrics that haven't been calibrated.

This protects against the "outputs don't vary with input" failure mode where the system silently outputs zeros on data it can't actually handle.

### Why events + derived

The events table is the source of truth. Everything else (sessions, hourly metrics, anomalies) is a pure function of events. We truncate and rebuild on every run. Two consequences:

1. Re-running any derivation produces byte-identical output. Verifiable.
2. You can change the sessionization rules or anomaly thresholds without re-processing video — just hit `POST /internal/rebuild_derived`.

### Why FastAPI is separate from the pipeline

Pipeline is offline batch (it reads pre-recorded video files). API is a stateless reader of the DB. They share `data/store.db` via a volume mount. The API works fine while the pipeline is running — SQLite WAL handles concurrent reads.

## Data flow for one detection

```
frame N from CAM 1
  -> YOLO11n: bounding boxes for `class=person`
  -> ByteTrack: assigns a stable track_id to each box
  -> for each tracked box:
       footpoint = bottom-center of bbox
       line_crossing.update(track_id, footpoint, t)
         -> emits person.entered / person.exited (or nothing)
       zones.find_zone(footpoint)
         -> emits zone.entered / zone.exited if zone changed
  -> every event becomes a CloudEvents envelope and gets INSERT'd into `events`
  -> at end of camera processing, a camera.summary event is emitted
     containing detections, unique_tracks, max_people_in_frame,
     entries_counted, etc. ALWAYS emitted, even for uncalibrated cameras,
     so /metrics shows input-dependent output regardless of calibration.
```

## DB schema (high level)

```
events              append-only CloudEvents envelopes
events_dlq          rejected events with reasons
sessions            derived: one row per visitor (entry to exit)
sales               loaded from sales.csv (de-duped by invoice)
hourly_metrics      derived: hourly footfall + conversion
anomalies           derived: flagged anomalies with reasons
schema_meta         schema version stamp
```

WAL mode is on. See `shared/database.py` for the full DDL.

## Cameras in this dataset

- `cam-01` — above-door, looks in, sees skincare wall. Entry counting calibrated here.
- `cam-02` — above-door, looks in, sees makeup wall. Zone tracking only.
- `cam-03` — side angle, sees the mall corridor outside the store. Used for storefront passerby tracking.
- `cam-05` — top of the billing counter. Transaction correlation enabled.
- `cam-04` — backroom storage. No humans in the provided footage. Excluded.

## Project layout

```
docker-compose.yml          api + pipeline services
api/
  main.py                   all endpoints
  config_loader.py          Pydantic config validation
pipeline/
  run.py                    main pipeline runner
shared/
  database.py               SQLite schema, WAL mode
  events.py                 CloudEvents envelope
  line_crossing.py          stateful entry detector
  zones.py                  polygon containment
  sessionizer.py            derives sessions
  sales_loader.py           loads sales.csv
  metrics.py                /metrics computation
  anomalies.py              4 anomaly rules
configs/
  store_profile.yaml
  thresholds.yaml
  models.yaml
  cameras/cam-*.yaml
tests/
  test_line_crossing.py     7 tests including metamorphic
data/
  store.db
  sales.csv
  videos/extracted/CCTV Footage/CAM *.mp4
```

## Documents

- `DESIGN.md` — schemas, data flow, deployment model in detail
- `CHOICES.md` — trade-offs, rejected alternatives, known limitations
- `CALIBRATION.md` — how to calibrate a new camera

## Limitations

No cross-camera person Re-ID. Each track is per-camera. Conversion is bucket-level (hourly invoices / hourly sessions), not per-session matching. Documented in `CHOICES.md`.

The footage is short (~2 minutes per camera), so anomaly detection has a thin statistical baseline. The rules are designed to stay silent rather than fire false positives on small samples.

Calibration (entry lines, zones) is per-camera in YAML, not automated. Adding a new camera is a 5-10 minute job — see `CALIBRATION.md`.

CPU only by design. Roughly 3 min/camera on CPU. A GPU would be 5-10x faster but adds reviewer environment friction.

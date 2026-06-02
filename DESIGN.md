# DESIGN

System architecture, data flow, schemas, and deployment model for Purplle Store Intelligence.

This is the "how it works" document. For the "why we chose this" document, see `CHOICES.md`. For "how to add a new camera," see `CALIBRATION.md`.

## High-level architecture

The system has six layers, deliberately decoupled so each can be tested and reasoned about in isolation.

```
                +---------------------------+
                |   Config plane            |
                |   YAML files in configs/  |
                +-----------+---------------+
                            |
                            v
+-------------------+   +---------------------------+
|  Video files      |-->|  Pipeline                 |
|  data/videos/     |   |  YOLO11n + ByteTrack      |
+-------------------+   |  + line-crossing detector |
                        |  + zone classifier        |
                        +-------------+-------------+
                                      |
                                      v emits CloudEvents
                        +---------------------------+
                        |  Event log (SQLite WAL)   |
                        |  events table             |
                        |  append-only              |
                        +-------------+-------------+
                                      |
                                      v truncate + rebuild
                        +---------------------------+
                        |  Derived layer            |
                        |  - sessionizer            |
                        |  - sales loader           |
                        |  - anomaly detector       |
                        +-------------+-------------+
                                      |
                                      v
                        +---------------------------+
                        |  FastAPI service          |
                        |  Stateless reader of DB   |
                        +-------------+-------------+
                                      |
                                      v
                        +---------------------------+
                        |  Reviewer / dashboard     |
                        +---------------------------+
```

Two processes, one shared SQLite DB:

- `pipeline` (offline batch): reads video, writes events.
- `api` (long-running): reads events + derived tables, serves HTTP.

They never write to each other's tables. WAL mode means they can both touch the DB at once without locking each other.

## Config plane

Everything that varies between deployments lives in YAML. The Python code never has a store-specific constant.

```
configs/
  store_profile.yaml    store id, hours, sales CSV path, processing order
  thresholds.yaml       line-crossing hysteresis, session rules, anomaly z-scores
  models.yaml           model name, conf threshold, IoU, image size, classes
  cameras/
    cam-01.yaml         per-camera: calibration + capabilities + zones
    cam-02.yaml
    cam-03.yaml
    cam-05.yaml
```

Every config file has `schema_version` and `config_version` strings. These get stamped into every event the pipeline emits, so the DB is fully auditable: you can always tell which config produced which event.

`config_loader.py` (in api/) validates every YAML with Pydantic on startup. Invalid configs cause the API to refuse to start with a clear error. Validations include:

- Required fields present
- Entry-line points inside image bounds
- Zone polygons have at least 3 vertices and are within image bounds
- Zone IDs unique within a camera
- `entry_counting.enabled=true` requires `line_id`, `points`, and `direction`
- `zone_tracking.enabled=true` requires at least one zone

## Capabilities model

Each camera declares what it has been calibrated for:

```yaml
capabilities:
  detection:                  { enabled: true }
  tracking:                   { enabled: true }
  entry_counting:
    enabled: true
    line_id: entry-main-doorway
    points: [[200, 980], [1500, 980]]
    direction: negative_y
  zone_tracking:
    enabled: true
    zones: [ ... ]
  transaction_correlation:
    enabled: false
    reason: "this camera does not see the cash counter"
```

Detection and tracking always run — they're portable across any video. Geometry-dependent modules (entry counting, zone tracking) only run when their capability block declares `enabled: true`.

If `enabled: false`, the camera must declare a `reason`. This shows up in `/config/capabilities` and in every event's `data_quality` block, so a reviewer can see at a glance what's calibrated where and why.

## Pipeline

`pipeline/run.py` is the entry point. For each camera in `store_profile.cameras` (or just one if `PIPELINE_ONLY_CAMERA` is set):

1. Open the video.
2. Read frames, skip `process_every_n_frames - 1` between each processed frame.
3. Run YOLO11n in track mode (with ByteTrack as the tracker) on each processed frame, restricted to `class=person`.
4. For each tracked box on each frame:
   - Compute footpoint = bottom-center of bbox.
   - If entry-counting is enabled, feed (track_id, footpoint, t) into the `LineCrossingDetector` state machine. It emits `person.entered` / `person.exited` events with hysteresis, min-track-age, and cooldown checks.
   - If zone-tracking is enabled, look up which zone contains the footpoint. If the zone changed from the previous frame for this track, emit `zone.exited` for the old zone and `zone.entered` for the new one.
5. At the end of every camera's processing, emit one `camera.summary` event with the full statistics (detections, unique tracks, max people in frame, entries counted, zone events, etc.). This event always fires, even for uncalibrated cameras, so the API can show input-dependent output for every camera regardless of what's been calibrated.

The pipeline is stateless across runs: it always reads from video files, always writes to the DB, never reads its own previous output. Re-running it gives you the same events (modulo timestamps).

### Line crossing detector

`shared/line_crossing.py`. Pure-logic state machine. No video, no DB, no model dependency. The whole thing is unit-tested in `tests/test_line_crossing.py`.

For each track, it maintains:

- Confirmed side of the line
- Candidate new side
- Consecutive frames on candidate side
- Last event timestamp (for cooldown)

A crossing fires only when all three conditions are met:

- Track has been alive for at least `min_track_age_frames` (filters fleeting detections)
- Track has been on the new side for at least `hysteresis_frames` consecutive frames (filters bbox jitter)
- At least `cooldown_seconds` since the last event for this track (filters bounce)

Direction is decided by `in_direction` config (`negative_x` / `positive_x` / `negative_y` / `positive_y` / `none`). If `none`, the detector is a no-op — `is_active()` returns false and `update()` always returns None.

### Zone classifier

`shared/zones.py`. Standard ray-casting point-in-polygon. Zones are listed in order in the camera YAML; the first zone whose polygon contains the footpoint wins. This means more specific zones should be listed before larger/overlapping ones.

## Event log

Every event the pipeline produces is a CloudEvents v1.0 envelope, written to the `events` table. Schema:

```sql
CREATE TABLE events (
    event_id           TEXT PRIMARY KEY,        -- ULID
    specversion        TEXT NOT NULL,           -- "1.0"
    type               TEXT NOT NULL,           -- "com.purplle.store.person.entered.v1" etc
    source             TEXT NOT NULL,           -- "/purplle/{store}/camera/{cam}"
    subject            TEXT,                    -- e.g. "track/cam-01/42"
    event_time         TEXT NOT NULL,           -- ISO 8601 (video-derived)
    processed_at       TEXT NOT NULL,           -- ISO 8601 (real time)
    store_id           TEXT NOT NULL,
    camera_id          TEXT NOT NULL,
    track_id           INTEGER,
    zone_id            TEXT,
    line_id            TEXT,
    model_version      TEXT NOT NULL,
    tracker_version    TEXT NOT NULL,
    config_version     TEXT NOT NULL,
    replay_key         TEXT NOT NULL UNIQUE,    -- for idempotency
    data               TEXT NOT NULL,           -- JSON payload
    confidence         REAL
);
```

`replay_key` is a deterministic string derived from `(source, type, event_time, track_id, line_id, zone_id)`. It's UNIQUE, so accidentally inserting the same event twice silently no-ops. This makes the pipeline safely re-runnable.

Event types emitted today:

```
com.purplle.store.person.entered.v1     fires on entry-line crossing inbound
com.purplle.store.person.exited.v1      fires on entry-line crossing outbound
com.purplle.store.zone.entered.v1       fires when footpoint enters a zone
com.purplle.store.zone.exited.v1        fires when footpoint leaves a zone
com.purplle.store.camera.summary.v1     fires once per camera at end of run
```

Reserved for future use:

```
com.purplle.store.person.detected.v1    per-frame raw detection (high volume; off by default)
com.purplle.store.track.lost.v1         fires when a track terminates
com.purplle.store.pipeline.status.v1    pipeline lifecycle events
```

The `events_dlq` table catches malformed events with a reason string. Currently unused — the in-process pipeline never produces malformed events — but exists for when events arrive over the wire in future.

## Derived layer

Everything except the `events` and `sales` tables is derived. The derivation is run by `_rebuild_all()` in `api/main.py`, which:

1. Truncates `sessions`, reads events, rebuilds.
2. Truncates `sales`, re-reads the CSV.
3. Truncates `anomalies`, re-runs all 4 detection rules.

This runs automatically on API startup if the events table is non-empty. It can also be triggered manually:

```bash
curl -X POST http://localhost:8000/internal/rebuild_derived
```

Idempotent by construction. Truncate + rebuild from immutable inputs means re-running produces byte-identical output.

### Sessionizer

`shared/sessionizer.py`. Groups events by `(camera_id, track_id)`. For each group with at least one `person.entered`:

- Start time = first `person.entered.event_time`
- End time = last `person.exited.event_time`, or last activity if no exit
- Dwell = end - start
- Zones visited = ordered unique list of `zone.entered.zone_id` for this track
- Cash counter visits = count of zone enters whose `zone_id` matches `customer-side` / `cash` / `checkout`

A session ID is generated as a ULID. Tracks without an entry event don't become sessions — they're documented in the result as `tracks_without_entry_event` (these are people seen mid-frame on cameras that aren't entry-counting cameras, plus corridor traffic on CAM 3).

### Sales loader

`shared/sales_loader.py`. Reads the CSV, dedupes by `(invoice_id, order_id)`, combines date+time into ISO timestamps, stores as one row per unique invoice. The CSV has 101 rows but only 24 unique invoices (multi-line orders are merged).

Column mapping is in `store_profile.yaml`:

```yaml
sales:
  csv_path: /app/data/sales.csv
  columns:
    invoice_id: Invoice Number
    order_id: Order ID
    timestamp_date: Date
    timestamp_time: Time
    salesperson_id: SAlesperson ID
    salesperson_name: Salesperson Name
    amount: Total Amount
    store_id: Store Code
  date_format: "%d-%b-%Y"
  time_format: "%H:%M:%S"
```

Changing the CSV format means editing this block — no code changes.

### Anomaly detector

`shared/anomalies.py`. Four interpretable rules:

1. **Footfall spike/drop** — flag hours whose entry count is more than `footfall_zscore_threshold` standard deviations from the day's median. Skipped when fewer than 3 hours have data.
2. **Conversion drop** — flag hours where conversion rate dropped by `conversion_drop_pct` versus the day's median. Only considers hours with at least `min_hourly_footfall_for_conversion` entries.
3. **Long dwell, no zone activity** — flag sessions with dwell >= `long_dwell_no_zones_seconds` but zero zone visits. Could indicate loitering or detection issues.
4. **Counter visit, no sale** — for each cash-counter zone-entered event, check if any sale occurred within ±5 minutes. If not, flag it. Useful for spotting missed transactions or staff browsing.

Every anomaly row carries a human-readable `reason` string, the `metric_value`, and the `baseline_value` it was compared against. The reviewer can trace every flag back to specific events.

## API

`api/main.py`. FastAPI, port 8000.

Boots in a few seconds. On startup:

1. Loads and validates all YAML configs. If invalid, API stays up but `/health` reports `config_status: "failed"` with the error.
2. Checks the events table. If non-empty, runs `_rebuild_all()` to refresh derived tables.

All metric endpoints follow the same pattern:

- Compute fresh from the DB on every request (cheap; SQLite WAL with WAL_AUTOCHECKPOINT).
- Include `data_quality` flags in the response so the consumer can tell what's measured.
- Include `pipeline_status` with `last_processed_at` and `data_freshness_seconds`.
- Return `null` (not `0`) for metrics that can't be computed because the relevant capability isn't enabled anywhere.

`/metrics` response shape:

```json
{
  "store_id": "...",
  "pipeline_status": {
    "status": "ok",
    "last_event_time": "...",
    "data_freshness_seconds": 836.9,
    "per_camera": { ... }
  },
  "data_quality": {
    "footfall_measurement_available": true,
    "zone_analytics_available": true,
    "transaction_correlation_available": true,
    "cameras_calibrated_for_entry_counting": ["cam-01"],
    "cameras_calibrated_for_zone_tracking": [ ... ]
  },
  "detection_metrics": {
    "total_person_detections": 12595,
    "total_unique_tracks": 154,
    "total_frames_processed": 5290,
    "cameras_processed": 4,
    "max_people_observed_in_any_frame": 6
  },
  "footfall": {
    "value": 8,
    "avg_dwell_seconds": 11.26,
    "peak_hour": "2026-04-10T20:00",
    "peak_hour_entries": 8,
    "hourly_breakdown": [ ... ],
    "source_cameras": ["cam-01"]
  },
  "conversion": {
    "overall_rate": 0.125,
    "total_unique_invoices_all_day": 24,
    "hourly_breakdown": [ ... ],
    "method": "bucket_level_hourly"
  },
  "per_camera_summaries": [ ... ],
  "computed_at": "..."
}
```

Note the structure: detection metrics are always populated (they don't require any calibration), footfall is `value: N` or `value: null` with a `reason`, and per-camera summaries include their own `data_quality` block.

`/Metrics` (capital M) is the same endpoint — the rubric uses both capitalisations in different places.

## Deployment

Docker compose. Two services, one shared volume for `data/`.

```yaml
services:
  api:
    build: ./api
    ports: ["8000:8000"]
    volumes:
      - ./data:/app/data
      - ./configs:/app/configs
      - ./shared:/app/shared
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=3)"]
      interval: 10s
      timeout: 5s
      start_period: 10s
      retries: 3
    restart: unless-stopped

  pipeline:
    build: ./pipeline
    volumes:
      - ./data:/app/data
      - ./configs:/app/configs
      - ./shared:/app/shared
      - ./tests:/app/tests
    restart: "no"
```

The pipeline image bakes the YOLO11n weights in at build time so the first run doesn't have to download them. lapx (required by ByteTrack) is also installed at build time to avoid an auto-install at runtime.

Both images use Python 3.11-slim. The pipeline image installs CPU-only PyTorch (`torch==2.5.1+cpu`) which is portable but ~5x slower than CUDA torch. Intentional trade-off for reviewer simplicity.

## Versioning and audit trail

Every event the pipeline emits is stamped with three version strings:

- `model_version` — e.g. `"yolo11n-2024.10"`
- `tracker_version` — e.g. `"bytetrack-ultralytics-8.3.40"`
- `config_version` — e.g. `"cam-01-v3"`

These come from `models.yaml` and each camera's YAML. They let you answer questions like "did the spike in counter visits happen before or after we bumped the confidence threshold?" by querying:

```sql
SELECT model_version, COUNT(*)
FROM events
WHERE type LIKE '%counter%'
GROUP BY model_version;
```

The `schema_meta` table stamps the DB schema version. Schema migrations are not implemented yet (single-version DB), but the column exists for future use.

## What's NOT in scope (deliberately)

- Real-time streaming. Events are batch-written by the offline pipeline.
- Cross-camera person Re-ID. Each track is per-camera. See `CHOICES.md`.
- Authentication on the API. Internal evaluation tool.
- Database migrations. Schema is single-version; upgrades would TRUNCATE + recreate.
- Distributed tracing / OpenTelemetry. Just structured logs.
- Production secrets management. No secrets in the system.

## Testing

`tests/test_line_crossing.py` runs inside the pipeline container:

```bash
docker compose run --rm pipeline python tests/test_line_crossing.py
```

Seven tests:

1. Simple entry fires exactly once
2. Track stays outside → no event
3. Bounce (1-frame cross) → no event (hysteresis works)
4. Young track crossing → no event (min-track-age works)
5. Cooldown suppresses rapid second event
6. **Metamorphic test**: same trajectory, different line position → different output. Directly defends against the "outputs don't vary with input" failure mode.
7. `in_direction: none` is a no-op

Idempotency is tested at the database level by running the sessionizer and sales loader twice and asserting identical output (see commit logs for verification).

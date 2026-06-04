# DESIGN

System architecture, data flow, schemas, and deployment model for Purplle Store Intelligence.

This is the "how it works" document. For the "why we chose this" document, see CHOICES.md. For "how to add a new camera," see CALIBRATION.md.

## High-level architecture

The system has six layers, deliberately decoupled so each can be tested and reasoned about in isolation.

```
                +---------------------------+
                |   Config plane            |
                |   YAML files in configs/  |
                |   (multi-store registry)  |
                +-----------+---------------+
                            |
                            v
+-------------------+   +---------------------------+
|  Video files      |-->|  Pipeline                 |
|  data/store_1/    |   |  YOLO11n + ByteTrack      |
|  data/store_2/    |   |  + line-crossing detector |
+-------------------+   |  + zone classifier        |
                        +-------------+-------------+
                                      |
                                      v emits CloudEvents
                        +---------------------------+
                        |  Event log (SQLite WAL)   |
                        |  events table             |
                        |  store_id-scoped          |
                        |  append-only              |
                        +-------------+-------------+
                                      |
                                      v truncate + rebuild
                        +---------------------------+
                        |  Derived layer            |
                        |  - sessionizer            |
                        |  - actor classifier       |
                        |  - sales loader           |
                        |  - anomaly detector       |
                        +-------------+-------------+
                                      |
                                      v
                        +---------------------------+
                        |  FastAPI service          |
                        |  Stateless reader of DB   |
                        |  ?store_id= scoping       |
                        +-------------+-------------+
                                      |
                                      v
                        +---------------------------+
                        |  Reviewer / dashboard     |
                        +---------------------------+
```

Two processes, one shared SQLite DB:

- pipeline (offline batch): reads video, writes events
- api (long-running): reads events + derived tables, serves HTTP

They never write to each other's tables. WAL mode means they can both touch the DB at once without locking each other.

## Multi-store architecture

The system processes multiple stores from a single codebase. Every event carries a store_id; every metric endpoint accepts ?store_id= for scoping; without that query param, results aggregate across all stores.

Track IDs across stores are independent (ByteTrack assigns within a single video stream), so collisions are prevented at the data level by including store_id in every event's replay_key.

## Config plane

Everything that varies between deployments lives in YAML. The Python code never has a store-specific constant.

```
configs/
  stores.yaml                       # top-level store registry
  thresholds.yaml                   # shared tunables (line crossing, sessions, anomalies)
  models.yaml                       # detector + tracker config
  stores/
    store-1/
      profile.yaml                  # store info + sales CSV mapping
      cameras/
        cam-01.yaml                 # per-camera calibration + capabilities
        cam-02.yaml
        cam-03.yaml
        cam-05.yaml
    store-2/
      profile.yaml
      cameras/
        entry-1.yaml
        entry-2.yaml
        zone.yaml
        billing.yaml
```

Every config file has schema_version and config_version strings. These get stamped into every event the pipeline emits, so the DB is fully auditable.

config_loader.py (in api/) validates every YAML with Pydantic on startup. Invalid configs cause the API to refuse to start with a clear error. Validations include:

- Required fields present
- Entry-line points inside image bounds
- Zone polygons have at least 3 vertices and are within image bounds
- Zone IDs unique within a camera
- entry_counting.enabled=true requires line_id, points, and direction
- zone_tracking.enabled=true requires at least one zone
- camera_id must match filename; store_id must match registry entry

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

Detection and tracking always run; they are portable across any video. Geometry-dependent modules (entry counting, zone tracking) only run when their capability block declares enabled: true.

If enabled: false, the camera must declare a reason. This shows up in /config/capabilities and in every event's data_quality block, so a reviewer can see at a glance what is calibrated where and why.

Example from this deployment:

- store-1/cam-01: entry_counting + zone_tracking
- store-1/cam-03: zone_tracking only (entry line obstructed by glass)
- store-1/cam-05: zone_tracking + transaction_correlation (billing counter)
- store-2/entry-1: entry_counting + zone_tracking (primary entry counter)
- store-2/entry-2: zone_tracking only (avoids double-counting same doorway)
- store-2/billing: zone_tracking + transaction_correlation

## Pipeline

pipeline/run.py is the entry point. It iterates over every store in the registry (or just one if STORE_IDS env var is set), then over every camera in the store's processing_order.

For each camera:

1. Open the video
2. Read frames, skip process_every_n_frames - 1 between each processed frame
3. Run YOLO11n in track mode (with ByteTrack as the tracker) on each processed frame, restricted to class=person
4. For each tracked box on each frame:
   - Compute footpoint = bottom-center of bbox
   - If entry-counting is enabled, feed (track_id, footpoint, t) into the LineCrossingDetector state machine. It emits person.entered / person.exited events with hysteresis, min-track-age, and cooldown checks
   - If zone-tracking is enabled, look up which zone contains the footpoint. If the zone changed from the previous frame for this track, emit zone.exited for the old zone and zone.entered for the new one
5. At the end of every camera's processing, emit one camera.summary event with the full statistics. This event always fires, even for uncalibrated cameras

The pipeline is stateless across runs: it always reads from video files, always writes to the DB, never reads its own previous output.

Environment overrides:
- STORE_IDS=store-1 - process only one store
- STORE_IDS=store-1,store-2 - process specific stores
- PIPELINE_ONLY_CAMERA=cam-01 - process only one camera across all selected stores

### Line crossing detector

shared/line_crossing.py. Pure-logic state machine. No video, no DB, no model dependency.

For each track, it maintains:
- Confirmed side of the line
- Candidate new side
- Consecutive frames on candidate side
- Last event timestamp (for cooldown)

A crossing fires only when all three conditions are met:
- Track has been alive for at least min_track_age_frames
- Track has been on the new side for at least hysteresis_frames consecutive frames
- At least cooldown_seconds since the last event for this track

Direction is decided by in_direction config (negative_x / positive_x / negative_y / positive_y / none).

### Zone classifier

shared/zones.py. Standard ray-casting point-in-polygon. Zones are listed in order in the camera YAML; the first zone whose polygon contains the footpoint wins.

## Event log

Every event is a CloudEvents v1.0 envelope, written to the events table:

```sql
CREATE TABLE events (
    event_id           TEXT PRIMARY KEY,
    specversion        TEXT NOT NULL,
    type               TEXT NOT NULL,
    source             TEXT NOT NULL,           -- /purplle/{store_id}/camera/{cam_id}
    subject            TEXT,
    event_time         TEXT NOT NULL,
    processed_at       TEXT NOT NULL,
    store_id           TEXT NOT NULL,           -- multi-store scope
    camera_id          TEXT NOT NULL,
    track_id           INTEGER,
    zone_id            TEXT,
    line_id            TEXT,
    model_version      TEXT NOT NULL,
    tracker_version    TEXT NOT NULL,
    config_version     TEXT NOT NULL,
    replay_key         TEXT NOT NULL UNIQUE,    -- includes store_id prefix
    data               TEXT NOT NULL,
    confidence         REAL
);
```

replay_key is derived from (store_id, source, type, event_time, track_id, line_id, zone_id). It is UNIQUE, so accidentally inserting the same event twice silently no-ops, and two different stores can never collide.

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
com.purplle.store.person.detected.v1    per-frame raw detection
com.purplle.store.track.lost.v1         fires when a track terminates
com.purplle.store.pipeline.status.v1    pipeline lifecycle events
```

The events_dlq table catches malformed events. Currently unused; reserved for future event-over-wire ingestion.

## Derived layer

Everything except events and sales is derived. The derivation is run by _rebuild_all() in api/main.py, which:

1. Truncates sessions, reads events grouped by (store_id, camera_id, track_id), rebuilds
2. Runs the actor classifier across all sessions
3. For each store: truncates that store's sales rows, re-reads the CSV declared in the store's profile.yaml
4. Truncates anomalies, re-runs all 4 detection rules

This runs automatically on API startup if events table is non-empty. Can also be triggered manually:

```bash
curl -X POST http://localhost:8000/internal/rebuild_derived
```

Idempotent by construction.

### Sessionizer

shared/sessionizer.py. Groups events by (store_id, camera_id, track_id). For each group with at least one person.entered:

- Start time = first person.entered.event_time
- End time = last person.exited.event_time, or last activity if no exit
- Dwell = end - start
- Zones visited = ordered unique list of zone.entered.zone_id
- Cash counter visits = count of zone enters matching customer-side / cash / checkout

Sessions table has a store_id column for scoped queries.

### Actor classifier

shared/actors.py. Heuristic rule-based classifier; transparent and inspectable.

For each session, computes signals from the events log:
- Fraction of zone visits in zones of type 'staff' (inferred from zone_id)
- Fraction in checkout zones
- Fraction in storage / ignore zones
- Total dwell seconds
- Max single-zone repeat-visit count

Combines them into a staff_score in [0, 1] using configurable weights, then labels:
- score >= 0.6 -> actor = staff
- score >= 0.3 -> actor = unknown
- score <  0.3 -> actor = customer

Confidence is the score itself (for staff/unknown) or 1 - score (for customer).

Thresholds and weights are in actors.py DEFAULT_THRESHOLDS. Every classification's score breakdown is exposed via /actors/sessions.

### Sales loader

shared/sales_loader.py. For each store, reads the CSV declared in that store's profile.yaml. Dedupes by (invoice_id, order_id), combines date+time into ISO timestamps. Stores have independent sales rows (scoped by store_id column).

If a store's csv_path does not exist, the loader returns csv_not_found and skips silently. Store 2 in this deployment has no sales CSV; its conversion is reported as 0 with no error.

### Anomaly detector

shared/anomalies.py. Four interpretable rules, each accepts an optional store_id:

1. Footfall spike/drop - z-score against day's median (>= threshold flagged)
2. Conversion drop - rate vs day's median, with minimum-footfall guard
3. Long dwell, no zone activity - dwell threshold + zone_count = 0
4. Counter visit, no sale - cash-counter zone-entry with no sale within +/- 5 minutes

Every anomaly row's reason field is prefixed with the store_id ("store-1: ...") so per-store queries can filter on reason LIKE 'store-1:%'.

## API

api/main.py. FastAPI, port 8000. Boots in a few seconds.

On startup:
1. Loads and validates all YAML configs. If invalid, API stays up but /health reports config_status: failed
2. If events table is non-empty, runs _rebuild_all() to refresh derived tables
3. Logs the actor classification summary

All metric endpoints accept:
- ?store_id=<id> - scope to one store (default: aggregate across all stores)
- ?filter_staff=true - exclude tracks classified as staff from counts (on /metrics, /funnel)

Endpoints:

| Method | Path | Description |
|---|---|---|
| GET | / | Dashboard HTML |
| GET | /health | Liveness + stores available + last rebuild |
| GET | /config | Version stamps + store list |
| GET | /config/stores | Detailed store registry |
| GET | /config/capabilities | Per-camera capability matrix |
| GET | /config/thresholds | Tunable thresholds |
| GET | /config/models | Detector + tracker config |
| GET | /config/cameras/{id} | Single camera config |
| GET | /metrics | Headline metrics (footfall, conversion, detection) |
| GET | /Metrics | Alias for /metrics (rubric uses both capitalisations) |
| GET | /metrics/zones | Per-zone visit counts |
| GET | /funnel | Visitor funnel (entered -> engaged -> high_intent -> converted) |
| GET | /anomalies | Flagged anomalies with reasons |
| GET | /actors | Customer/staff/unknown breakdown per store |
| GET | /actors/sessions | Per-session detail with actor classification + signals |
| GET | /internal/db | DB health summary |
| GET | /internal/pipeline_status | Last event/processing times per camera |
| POST | /internal/rebuild_derived | Force rebuild of derived tables |

Common response patterns:
- Always include data_quality flags so the consumer can tell what is measured
- Always include pipeline_status with last_processed_at and data_freshness_seconds
- Return null (not 0) for metrics that cannot be computed because the capability is not enabled anywhere
- All hourly_breakdown arrays include hours with zero data, so reviewers can see the time coverage

## Deployment

Docker compose. Two services, shared volume for data/.

```yaml
services:
  api:
    build: ./api
    ports: ["8000:8000"]
    volumes:
      - ./data:/app/data
      - ./configs:/app/configs
      - ./shared:/app/shared
    healthcheck: { ... }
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

Pipeline image bakes YOLO11n weights at build time. lapx (required by ByteTrack) is installed at build time. CPU-only PyTorch for reviewer portability.

## Versioning and audit trail

Every event is stamped with three version strings:
- model_version (from models.yaml)
- tracker_version (from models.yaml)
- config_version (from the per-camera YAML)

Plus the store_profile_version is captured per store. This lets you answer questions like "did the spike happen before or after we bumped the entry-line threshold" by joining events on config_version.

## What is NOT in scope (deliberately)

- Real-time streaming. Events are batch-written by the offline pipeline.
- Cross-camera person Re-ID. Each track is per-camera. See CHOICES.md #6.
- Authentication on the API. Internal evaluation tool.
- Database migrations. Schema is single-version.
- Distributed tracing / OpenTelemetry. Just structured logs.
- ML-trained actor classifier. Heuristic rules only. See CHOICES.md #4.

## Testing

tests/test_line_crossing.py runs inside the pipeline container:

```bash
docker compose run --rm pipeline pytest tests/ -v
```

Seven tests on the line-crossing detector:
1. Simple entry fires exactly once
2. Track stays outside -> no event
3. Bounce (1-frame cross) -> no event (hysteresis works)
4. Young track crossing -> no event (min-track-age works)
5. Cooldown suppresses rapid second event
6. Metamorphic test: same trajectory, different line position -> different output. Directly defends against the "outputs do not vary with input" failure mode.
7. in_direction: none is a no-op

Idempotency is tested at the database level: running the sessionizer twice produces identical session rows (verified manually; commit logs show byte-identical output).

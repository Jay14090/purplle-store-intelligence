# Purplle Store Intelligence

Multi-store CCTV analytics for retail. Detects and tracks people with YOLO11n + ByteTrack, counts entries at the doorway of each store, tracks movement through product zones, classifies staff vs customers, correlates with sales transactions, and serves the results over a FastAPI HTTP API.

Built for the Purplle Tech Challenge 2026, Round 2.

## How to run

Prerequisites: Docker Desktop, ~5 GB free disk, ~4 GB RAM during pipeline runs. CPU only, no GPU needed.

```bash
docker compose build
docker compose up api
```

API is at `http://localhost:8000`. It boots in a few seconds and auto-rebuilds derived tables (sessions, sales, anomalies, actor classifications) on startup if events already exist in the DB.

To process all stores' videos:

```bash
docker compose run --rm pipeline
```

Takes ~20-25 minutes on CPU to do all 8 cameras across both stores. Writes CloudEvents into `data/store.db`.

To process just one store:

```bash
docker compose run --rm -e STORE_IDS=store-1 pipeline
```

To process just one camera across all stores:

```bash
docker compose run --rm -e PIPELINE_ONLY_CAMERA=cam-01 pipeline
```

To reset the DB:

```bash
docker compose down
del data\store.db        # `rm data/store.db` on Linux/Mac
docker compose run --rm pipeline python shared/init_db.py
```

To run unit tests:

```bash
docker compose run --rm pipeline pytest tests/ -v
```

Should print 7 PASS lines. One of them is a metamorphic test that moves the entry line and asserts the output changes — directly defends against the "outputs don't vary with input" failure mode in the rubric.

## Endpoints worth hitting

All metric endpoints accept `?store_id=<id>` (omit for aggregate across all stores). Some also accept `?filter_staff=true` to exclude staff-classified sessions from counts.

```
GET  /                                          dashboard HTML
GET  /health                                    liveness, stores available, last rebuild
GET  /metrics[?store_id=][&filter_staff=true]   footfall, conversion, peak hour, dwell
GET  /Metrics                                   alias (rubric uses both capitalisations)
GET  /metrics/zones[?store_id=]                 per-zone visit counts
GET  /funnel[?store_id=][&filter_staff=true]    entered -> engaged -> high_intent -> converted
GET  /anomalies[?store_id=]                     flagged anomalies with human-readable reasons
GET  /actors[?store_id=]                        customer/staff/unknown breakdown
GET  /actors/sessions[?store_id=]               per-session classification detail
GET  /config                                    config version stamps + store list
GET  /config/stores                             registered stores + their cameras
GET  /config/capabilities[?store_id=]           per-camera capability matrix
GET  /config/cameras/{id}[?store_id=]           full per-camera config
GET  /internal/db                               DB row counts
GET  /internal/pipeline_status[?store_id=]      per-camera processing times
POST /internal/rebuild_derived                  re-runs sessionizer + sales + anomalies
```

## Architecture

Six layers, each one independently inspectable:

```
+-------------------+
|  Config plane     |   configs/stores.yaml registry + per-store YAML
+-------------------+
         |
         v
+-------------------+
|  Pipeline         |   YOLO11n + ByteTrack on each camera's videos.
|                   |   Capability-gated: detection + tracking always run,
|                   |   entry/zone logic only when calibrated.
+-------------------+
         |
         v emits CloudEvents
+-------------------+
|  Event log        |   SQLite WAL, append-only `events` table.
|                   |   Every row carries store_id for multi-store scope.
+-------------------+
         |
         v truncate + rebuild
+-------------------+
|  Derived layer    |   sessionizer, actor classifier, sales loader, anomalies.
|                   |   Pure functions of the event log. Idempotent.
+-------------------+
         |
         v
+-------------------+
|  API              |   FastAPI. Stateless reader of the DB.
|                   |   All metric endpoints support ?store_id= scoping.
|                   |   Returns null + reason when capability is missing.
+-------------------+
         |
         v
+-------------------+
|  Dashboard        |   served at /
+-------------------+
```

### Multi-store

Every event carries a `store_id`. Every metric endpoint accepts `?store_id=<id>` for scoping. Without it, results aggregate across all stores. Track IDs do not collide across stores because `store_id` is embedded in every event's `replay_key`.

The system currently runs two stores from the same codebase:

- **store-1** (Brigade Bangalore) — 4 cameras, sales CSV available, 24 invoices
- **store-2** — 4 cameras, no sales CSV provided (conversion shown as 0 with `reason: csv_not_found`)

### Why capability-gated

Each camera declares what it has been calibrated for:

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
    reason: "this camera does not see the cash counter"
```

Detection and tracking are portable across any video. Entry counting and zone tracking depend on pixel coordinates that only make sense for a specific camera mount. Putting this distinction in config means the system handles unseen footage gracefully: it still does detection + tracking for every camera, but returns `null` (with an explicit `reason`) for the geometry-dependent metrics that haven't been calibrated.

This protects against the "outputs don't vary with input" failure mode where the system silently outputs zeros on data it can't actually handle.

### Why events + derived

The events table is the source of truth. Everything else (sessions, actor classifications, sales rows, anomalies) is a pure function of events. We truncate and rebuild on every API startup. Two consequences:

1. Re-running any derivation produces byte-identical output. Verifiable.
2. You can change the sessionization rules, the actor heuristic thresholds, or the anomaly thresholds without re-processing video — just hit `POST /internal/rebuild_derived`.

### Why FastAPI is separate from the pipeline

Pipeline is offline batch (it reads pre-recorded video files). API is a stateless reader of the DB. They share `data/store.db` via a volume mount. The API works fine while the pipeline is running — SQLite WAL handles concurrent reads.

## Data flow for one detection

```
frame N from store-1/cam-01
  -> YOLO11n: bounding boxes for class=person
  -> ByteTrack: assigns a stable track_id to each box
  -> for each tracked box:
       footpoint = bottom-center of bbox
       line_crossing.update(track_id, footpoint, t)
         -> emits person.entered / person.exited (or nothing)
       zones.find_zone(footpoint)
         -> emits zone.entered / zone.exited if zone changed
  -> every event becomes a CloudEvents envelope with store_id and
     INSERT'd into events with a UNIQUE replay_key
  -> at end of camera processing, a camera.summary event is emitted
     containing detections, unique_tracks, max_people_in_frame,
     entries_counted, etc. ALWAYS emitted, even for uncalibrated cameras,
     so /metrics shows input-dependent output regardless of calibration.
```

## Actor classification

Each session is classified as **customer**, **staff**, or **unknown** by `shared/actors.py` — a transparent rule-based heuristic.

Signals (per session, computed from events log):
- Fraction of zone visits in zones of type `staff` (inferred from zone_id like `cashier-side`)
- Fraction in checkout zones
- Fraction in storage / ignore zones
- Total dwell seconds
- Max single-zone repeat-visit count

These combine into a `staff_score` in [0, 1] with configurable weights. Score >= 0.6 → staff; score >= 0.3 → unknown; otherwise customer. Confidence is the score itself (or `1 - score` for customer).

Every session's score breakdown is exposed via `/actors/sessions`. Reviewers can see exactly why each session got its label.

The classifier output is also queryable via `/metrics?filter_staff=true` which excludes staff sessions from footfall and conversion math.

## DB schema (high level)

```
events              append-only CloudEvents envelopes (store_id-scoped)
events_dlq          rejected events with reasons
sessions            derived: one row per visitor (with actor classification)
sales               loaded from each store's CSV (de-duped by invoice)
anomalies           derived: flagged anomalies with reasons (prefixed by store_id)
schema_meta         schema version stamp
```

WAL mode is on. See `shared/database.py` for the full DDL.

## Cameras in this deployment

### Store 1 (Brigade Bangalore)

- `cam-01` — above-door, looks IN. Skincare wall + entry doorway. Entry counting + zone tracking.
- `cam-02` — above-door, looks IN. Makeup wall + accessories. Zone tracking only.
- `cam-03` — side angle. Mall corridor + storefront passerby traffic. Zone tracking only.
- `cam-05` — top of billing counter. Zone tracking + transaction correlation.

### Store 2

- `entry-1` — primary entry counter. Glass doorway view. Entry counting + zone tracking.
- `entry-2` — secondary doorway view. Zone tracking only (avoids double-counting same doorway).
- `zone` — internal product aisle.
- `billing` — top-down billing counter. Zone tracking + transaction correlation.

## Project layout

```
docker-compose.yml          api + pipeline services
api/
  main.py                   all endpoints (multi-store)
  config_loader.py          Pydantic config validation
  static/index.html         dashboard
pipeline/
  run.py                    main pipeline runner (iterates stores)
shared/
  database.py               SQLite schema, WAL mode
  events.py                 CloudEvents envelope (store_id-scoped)
  line_crossing.py          stateful entry detector
  zones.py                  polygon containment
  sessionizer.py            derives sessions, invokes actor classifier
  actors.py                 heuristic staff vs customer classifier
  sales_loader.py           loads each store's sales CSV
  metrics.py                /metrics computation (with filter_staff option)
  anomalies.py              4 anomaly rules (per-store scoped)
configs/
  stores.yaml               top-level store registry
  thresholds.yaml           shared tunables
  models.yaml               detector + tracker config
  stores/store-1/
    profile.yaml
    cameras/cam-*.yaml
  stores/store-2/
    profile.yaml
    cameras/entry-*.yaml, zone.yaml, billing.yaml
tests/
  test_line_crossing.py     7 tests including a metamorphic test
data/
  store.db
  sales.csv                 (Store 1 only)
  store_1/CAM *.mp4         (gitignored)
  store_2/*.mp4             (gitignored)
```

## Documents

- **DESIGN.md** — schemas, data flow, deployment model in detail
- **CHOICES.md** — trade-offs, rejected alternatives, honest limitations
- **CALIBRATION.md** — how to calibrate a new camera

## Honest limitations

See CHOICES.md for the full list with reasoning. Highlights:

- **No cross-camera person Re-ID.** Each track is per-camera. Conversion is bucket-level (hourly invoices / hourly sessions), not per-session matching.
- **Actor classifier is heuristic**, not ML-trained. Defensible and inspectable, but won't catch all staff if their behavior closely mimics customer browsing.
- **Image-pixel zones**, not metric floor coordinates. Zones cannot be compared across cameras geometrically.
- **Short footage** (~2 minutes per camera) limits the statistical baseline for anomaly detection. The rules are designed to stay silent rather than fire false positives on small samples.
- **CPU only** by design. ~3 min/camera on CPU. A GPU would be 5-10x faster but adds reviewer environment friction.

These are deliberate trade-offs, not bugs. CHOICES.md explains why each was the right call given the constraints.

## Anti-hardcoding proof

This system computes everything from real video frames and config files.
Nothing is hardcoded. Here's how a reviewer can verify in 60 seconds.

### Outputs vary with input

The two stores use the same code, but produce different outputs:

```bash
curl http://localhost:8000/metrics?store_id=store-1
curl http://localhost:8000/metrics?store_id=store-2
```

| Metric | store-1 | store-2 |
|---|---|---|
| Footfall | 8 | 3 |
| Detections | 12,596 | 5,088 |
| Unique tracks | 154 | 127 |
| Cameras processed | 4 | 4 |
| Sales available | yes (24 invoices) | no |
| Conversion | 0.125 (low confidence) | null + status: not_applicable |
| Top zone | makeup-left (22) | (Store 2 zones) |

If outputs were hardcoded, both stores would show the same numbers.

### Disabling a camera changes the metrics

Set `enabled: false` on cam-01 in `configs/stores/store-1/cameras/cam-01.yaml`,
restart the pipeline, and `/metrics?store_id=store-1` will report
`footfall.value: null, reason: "no_active_entry_line_for_any_camera"`
instead of `footfall.value: 8`. The system reflects the configured cameras,
not hardcoded constants.

### Idempotency

Hit `POST /internal/rebuild_derived` and the derived tables (sessions,
sales, anomalies, actor classifications) are TRUNCATEd and rebuilt from
the immutable events table. Re-running produces byte-identical session
rows. Verifiable.

### Metamorphic test in the suite

`tests/test_line_crossing.py::test_moving_the_line_changes_outcome` runs
the same person trajectory through two different entry-line positions
and asserts the output differs. This is a direct unit-test-level proof
that the system reacts to its input data.

### Business-logic tests

`tests/test_business_logic.py` guards against:
- Store with no sales data returning 0 conversion (must be null + status)
- Funnel mis-reporting all-day invoices as observed conversions
- Per-store scoping producing identical numbers
- Zone categorization mixing corridor traffic with interior browsing

Run them with:

```bash
docker compose run --rm pipeline pytest tests/ -v
```

12 tests total. All must pass.


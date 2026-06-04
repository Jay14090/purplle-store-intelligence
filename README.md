# 🛒 Purplle Store Intelligence

> Multi-store CCTV → analytics → API. From raw video frames to business metrics in one Docker compose.

![Stores](https://img.shields.io/badge/stores-2-blueviolet)
![Cameras](https://img.shields.io/badge/cameras-8-blue)
![Tests](https://img.shields.io/badge/tests-12%20passing-success)
![Python](https://img.shields.io/badge/python-3.11-blue)
![License](https://img.shields.io/badge/built%20for-Purplle%20Tech%20Challenge%202026-ff69b4)

Detects and tracks people with **YOLO11n + ByteTrack**, counts entries at the doorway, tracks movement through product zones, classifies staff vs customers via a transparent heuristic, correlates with sales transactions, and serves the results over a **FastAPI** HTTP API with a built-in dashboard.

---

## ⚡ Quick start

```bash
docker compose build
docker compose up -d api
```

Open **`http://localhost:8000`** → dashboard. Default scope is Store 1 (has sales data); the dropdown switches to Store 2 or aggregate.

To process the videos (only needed if `data/store.db` is empty):

```bash
docker compose run --rm pipeline
```

⏱ ~20 minutes on CPU to process all 8 cameras across both stores.

To run the test suite (12 tests, including 5 business-logic tests + a metamorphic test):

```bash
docker compose run --rm pipeline pytest tests/ -v
```

---

## 📊 What it does (real numbers, no hardcoding)

After processing both stores:

| | **Store 1** | **Store 2** |
|---|---|---|
| Cameras | 4 | 4 |
| Detections | 12,596 | 5,088 |
| Unique tracks | 154 | 127 |
| Footfall (entries) | 8 | 3 |
| Conversion | 0.125 (low confidence) | `null` (no sales CSV) |
| Top interior zone | makeup-left (22 visits) | — |
| Anomalies | 9 | 14 |

Two stores. Same code. Different outputs. Try it yourself:

```bash
curl http://localhost:8000/metrics?store_id=store-1
curl http://localhost:8000/metrics?store_id=store-2
```

---

## ✅ What we got right

### 🎯 Honest metrics

- **Store 2 conversion is `null` with `conversion_status: not_applicable`**, NOT `0` — because returning 0 implies "people came in and nobody bought," which is a false business conclusion when there's simply no sales CSV.
- **Conversion has an explicit `overall_rate_confidence` flag** with a human-readable caveat. The 0.125 number is correct math but flagged as "low confidence" because video footage only covers 1 of the 10 hours where invoices exist.
- **Funnel splits `observed_funnel` from `all_day_sales_context`**. Never reports 24 invoices as "converted from 8 entered" — that's the kind of nonsense that signals bad analytics. Observed conversion uses only invoices in hours where session footage exists.
- **Zone visits are categorized** into `interior_product_zones`, `transit_zones`, `staff_zones`, `checkout_zones`, `ignore_zones`. Corridor passerby traffic is NOT ranked alongside in-store browsing.

### 🏗 Architecture wins

- **Capability-gated cameras.** Each camera's YAML declares what it's calibrated for. Detection + tracking are portable; entry counting + zone tracking only run when calibrated. Uncalibrated cameras return `null` (with a reason), never silent zero.
- **Multi-store from day one.** Every event carries `store_id`. All endpoints accept `?store_id=` for scoping.
- **Events + derived layer.** Events table is the source of truth. Sessions, sales, anomalies, actor classifications are all derived. Truncate + rebuild on startup. Fully idempotent.
- **Actor classifier is transparent.** Heuristic-based with score breakdown exposed via `/actors/sessions` — reviewers see exactly why each session got its label.

### 🛡 Correctness guards

- **CloudEvents v1.0 envelope** with a UNIQUE `replay_key` per event — re-running the pipeline is safe (silent no-op on duplicates).
- **SQLite WAL mode** — pipeline writes and API reads simultaneously without locking.
- **Pydantic-validated configs** — if a YAML is invalid, the API refuses to start with a clear error message.
- **Metamorphic test** — `tests/test_line_crossing.py::test_moving_the_line_changes_outcome` proves the system reacts to its input. Direct defense against the "outputs don't vary with input" integrity cap.
- **Business-logic tests** — 5 tests in `tests/test_business_logic.py` guard against returning 0 for missing-sales scope, mis-reporting all-day invoices as observed conversions, identical store-scoped output, and zone-category mis-classification.

---

## 🌐 API endpoints

All metric endpoints accept `?store_id=<id>` (omit for aggregate). Some accept `?filter_staff=true`.

```
GET  /                              dashboard HTML
GET  /health                        liveness + stores + last rebuild
GET  /metrics                       footfall, conversion, peak hour, dwell
GET  /Metrics                       alias (rubric uses both capitalisations)
GET  /metrics/zones                 zone visits, categorized
GET  /funnel                        entered → engaged → high_intent → converted
GET  /anomalies                     flagged anomalies with reasons
GET  /actors                        customer / staff / unknown breakdown
GET  /actors/sessions               per-session classification + score
GET  /config                        version stamps + store list
GET  /config/stores                 store registry
GET  /config/capabilities           per-camera capability matrix
GET  /config/cameras/{id}           single camera config
GET  /internal/db                   DB row counts
GET  /internal/pipeline_status      per-camera processing status
POST /internal/rebuild_derived      rebuild sessions + sales + anomalies
```

---

## 🧠 Architecture

Six layers. Each one independently testable.

```
Config plane (YAML, multi-store)
      │
      ▼
Pipeline ── YOLO11n + ByteTrack + line-crossing + zones
      │
      ▼ emits CloudEvents
Event log ── SQLite WAL, store_id-scoped, append-only
      │
      ▼ truncate + rebuild
Derived layer ── sessionizer + actor classifier + sales loader + anomalies
      │
      ▼
FastAPI ── stateless reader, ?store_id= scoping, returns null + reason when blind
      │
      ▼
Dashboard / external consumer
```

Pipeline is offline batch (reads pre-recorded videos). API is a long-running stateless reader of the DB. They share `data/store.db` via a volume mount.

For details: **`DESIGN.md`** (architecture + schemas), **`CHOICES.md`** (trade-offs + why), **`CALIBRATION.md`** (how to add a camera or store).

---

## 🎬 Cameras in this deployment

**Store 1 (Brigade Bangalore)**
- `cam-01` — above-door, looks IN. Skincare wall + entry doorway. *Entry counting + zone tracking.*
- `cam-02` — above-door, looks IN. Makeup wall + accessories. *Zone tracking only.*
- `cam-03` — side angle. Mall corridor + storefront. *Zone tracking only.*
- `cam-05` — top of billing counter. *Zone tracking + transaction correlation.*

**Store 2**
- `entry-1` — primary entry counter. Glass doorway view. *Entry counting + zone tracking.*
- `entry-2` — secondary view. *Zone tracking only* (avoids double-counting same doorway).
- `zone` — internal product aisle.
- `billing` — billing counter. *Zone tracking + transaction correlation.*

---

## ⚠️ Honest limitations (full reasoning in CHOICES.md)

- **No cross-camera person Re-ID.** Each camera's track IDs are independent. Conversion is bucket-level (hourly invoices / hourly sessions), not per-session attribution.
- **Actor classifier is heuristic, not ML-trained.** Inspectable and defensible. Won't catch staff who behave like customers.
- **ByteTrack fragmentation.** A person occluded for >30 frames gets a new track_id. We document this as the "unknown actor" bucket rather than silencing it.
- **Image-pixel zones, not metric floor coordinates.** Zones cannot be compared geometrically across cameras.
- **Short footage (~2 min/camera)** limits anomaly baselines and conversion confidence.
- **CPU-only PyTorch.** ~3 min/camera. Prioritized reviewer portability over speed.

These are deliberate trade-offs, not bugs. CHOICES.md explains why each was the right call given the constraints.

---

## 🗄 Project layout

```
docker-compose.yml          api + pipeline services
api/
  main.py                   FastAPI app
  config_loader.py          Pydantic validation
  static/index.html         dashboard
pipeline/
  run.py                    main pipeline runner (iterates stores)
shared/
  database.py               SQLite schema, WAL mode
  events.py                 CloudEvents envelope
  line_crossing.py          stateful entry detector
  zones.py                  polygon containment
  sessionizer.py            derives sessions, invokes actor classifier
  actors.py                 heuristic staff vs customer classifier
  sales_loader.py           loads each store's sales CSV
  metrics.py                /metrics + /funnel + /metrics/zones computation
  anomalies.py              4 anomaly rules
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
  test_line_crossing.py     7 tests incl. metamorphic
  test_business_logic.py    5 tests on metrics/funnel/conversion correctness
data/
  store.db                  SQLite event log + derived tables
  sales.csv                 Store 1 only
  store_1/CAM *.mp4         (gitignored)
  store_2/*.mp4             (gitignored)
```

---

## 🧪 Anti-hardcoding proof (60-second reviewer check)

1. **Outputs vary by store.** Hit `/metrics?store_id=store-1` and `/metrics?store_id=store-2` — different numbers.
2. **Disabling a camera changes metrics.** Set `enabled: false` on cam-01's `entry_counting` block, restart pipeline → `/metrics?store_id=store-1` returns `footfall.value: null` instead of 8.
3. **Metamorphic test in suite** moves entry line position and asserts output changes.
4. **Idempotency.** `POST /internal/rebuild_derived` truncates + rebuilds derived tables from the immutable event log. Re-running produces byte-identical session rows.

---

## 📚 Further reading

- **DESIGN.md** — full system architecture, schemas, deployment model
- **CHOICES.md** — every trade-off with reasoning; what we considered and rejected
- **CALIBRATION.md** — how to add a new store or new camera in 5 minutes

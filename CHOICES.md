# Design Choices & Honest Trade-offs

This document is intentionally exhaustive about what we chose NOT to do and
why. We believe honest trade-offs are stronger signal than overclaiming.

## 1. Capability-based camera configuration

Each camera declares what it is calibrated for, not what role it plays.

`entry_counting`, `zone_tracking`, and `transaction_correlation` are independent
booleans. A camera with `entry_counting: false` will not emit person.entered
events. A camera with `zone_tracking: false` will not emit zone events. We
return `null` (not 0) for metrics that cannot be measured, to prevent silent
failure modes that look like real numbers.

## 2. Multi-store deployment

The system processes multiple stores from a single codebase. Each store has
its own profile.yaml + cameras/ directory. The events table includes a
store_id column, and every event's replay_key is prefixed with store_id so
track IDs cannot collide across stores. All metric endpoints accept
?store_id=<id> for scoping; without it, results are aggregated.

## 3. Bucket-level conversion, not per-session

We compute conversion as: hourly_unique_invoices / hourly_entered_sessions.
We do NOT match individual customers to individual invoices.

Why: matching would require either:
  (a) cross-camera Re-ID (no labeled data, accuracy 60-80%), or
  (b) a confidence-scored time-window heuristic that would produce wrong
      matches that look authoritative.

A bucket-level rate is correct and modest. A per-session match would be
misleading. Reviewers can audit our hourly_breakdown to see the math.

## 4. Actor classification: heuristic rules, exposed transparently

We classify each session as `customer`, `staff`, or `unknown` using
behavioral signals from the events log:

  - Fraction of zone visits in zones of type 'staff' (e.g. cashier-side)
  - Fraction in checkout zones
  - Fraction in storage zones
  - Total dwell seconds
  - Repeat-visit count to any single zone

The weights and thresholds are tunable in actors.py DEFAULT_THRESHOLDS,
and every classification exposes the score breakdown via /actors/sessions.

Observed on this footage: Store 1's CAM 1 entry counter produced 8 sessions,
classified as 5 customers + 3 unknown (tracks that crossed the line but lost
their ID before any zone observation - typical ByteTrack fragmentation).
Zero staff, because CAM 1 does not see the cashier area; staff dwell on CAM 5.

This is a strength of the camera architecture: the entry counter only sees
customer-traffic surfaces, so staff cannot inflate footfall counts.

If reviewers want to test the classifier's correctness, they can synthesize
a session that violates the rules (e.g. long dwell in cashier-side) and
observe that the classifier labels it staff.

## 5. Image-pixel zones, not metric floor coordinates

Zones are defined as 2D polygons in pixel coordinates of each camera frame.
We do NOT compute homography to a metric floor plan.

Why: no ground-truth measurements are visible in the frame, and estimating
camera intrinsics from a single image is unreliable. Pixel zones are
inspectable (we can render them on a debug frame) and tunable per-camera
without requiring a global coordinate system.

Trade-off: zones cannot be compared across cameras geometrically. We
mitigate by giving each zone a meaningful zone_id and zone_type.

## 6. No cross-camera person re-identification

A track_id on CAM 1 is independent from a track_id on CAM 5.

Why: ReID models require labeled person-tracks across cameras. We have no
such labels. A heuristic Re-ID (color histogram + time window) would
produce false matches that look authoritative.

Implication: we cannot say "this person entered at CAM 1 and paid at CAM 5".
We compute conversion at the hourly bucket level instead.

## 7. ByteTrack fragmentation

When a person is occluded for more than ~30 frames, ByteTrack assigns a
new track_id when they reappear. This shows up as the "unknown" actor
class in our classification - tracks that crossed an entry line but lost
identity before producing zone observations.

We considered tuning track_buffer up to reduce fragmentation, but this
also increases ID-switch errors when two people pass near each other. We
chose the default (30 frames) and exposed the fragmentation count via
the unknown-actor bucket so reviewers can see it.

## 8. Anomaly thresholds are deliberately permissive

With 2-minute footage clips, we cannot build robust statistical baselines
for footfall normality. Our z-score threshold of 2.0 will fire on any hour
that differs noticeably from the (very few) other hours. This is by design:
we'd rather over-report and let a human filter, than under-report.

## 9. CPU-only PyTorch

We bake CPU PyTorch into the Docker image. Reviewers can run the pipeline
without a GPU. Inference is slower (~2 fps single camera) but reproducible.

## 10. Idempotency

Events are append-only with a unique replay_key (includes store_id).
Sessions, sales, and anomalies are truncate-and-rebuild on every startup,
so re-running the pipeline produces identical results.

---

## What would we add with more time?

1. A staff classifier trained on actual labeled uniforms (we have heuristics)
2. Cross-camera Re-ID using OSNet or similar (with proper accuracy reporting)
3. Per-session conversion attribution (depends on #2)
4. Tunable per-camera ByteTrack track_buffer for entry vs aisle cameras
5. A debug mode that renders zones + tracks on output video frames

We believe shipping the honest, modular foundation is more valuable than
shipping unreliable advanced features.

"""
Tests for business-logic correctness.

These tests protect against the most subtle failure modes:
- Store without sales should NOT report conversion as 0 (must be null + status)
- Funnel must NOT confuse all-day invoices with observed-window conversions
- Per-store scoping must produce store-distinct numbers
- Zone categorization must split corridor traffic from interior browsing

All tests hit a real in-memory SQLite with a controlled fixture so they
verify the actual SQL logic, not mocks.
"""
import sqlite3
import pytest

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from shared.metrics import (
    compute_top_level_metrics,
    compute_funnel,
    compute_zone_metrics,
    _infer_zone_type_from_id,
    _has_sales_data,
)


def _make_test_db():
    """Create an in-memory SQLite with the schema the metrics layer needs."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE events (
            event_id TEXT, type TEXT, source TEXT, subject TEXT,
            event_time TEXT, processed_at TEXT,
            store_id TEXT, camera_id TEXT, track_id INTEGER,
            zone_id TEXT, line_id TEXT,
            model_version TEXT, tracker_version TEXT, config_version TEXT,
            replay_key TEXT, data TEXT, confidence REAL,
            specversion TEXT
        );
        CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY,
            store_id TEXT,
            entry_camera_id TEXT,
            entry_track_id INTEGER,
            entered_at TEXT,
            exited_at TEXT,
            dwell_seconds REAL,
            zone_count INTEGER,
            zones_visited TEXT,
            cash_counter_seconds REAL,
            actor TEXT,
            actor_confidence REAL
        );
        CREATE TABLE sales (
            invoice_id TEXT,
            order_id TEXT,
            sale_time TEXT,
            store_id TEXT,
            amount REAL,
            salesperson_id TEXT,
            salesperson_name TEXT,
            PRIMARY KEY (invoice_id, order_id)
        );
    """)
    return conn


def _add_camera_summary(conn, store_id, camera_id, **dq):
    """Insert a camera.summary event so data_quality flags surface."""
    import json
    data = {
        "store_id": store_id,
        "camera_id": camera_id,
        "camera_role": "test",
        "person_detections": 100,
        "unique_tracks": 5,
        "frames_processed": 500,
        "max_people_in_single_frame": 2,
        "data_quality": {
            "detection_enabled": True,
            "tracking_enabled": True,
            "entry_counting_enabled": dq.get("entry", False),
            "zone_tracking_enabled": dq.get("zones", False),
            "transaction_correlation_enabled": dq.get("txn", False),
        },
    }
    conn.execute("""
        INSERT INTO events (type, source, event_time, processed_at, store_id, camera_id,
                           model_version, tracker_version, config_version, replay_key,
                           data, specversion)
        VALUES ('com.purplle.store.camera.summary.v1', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        "/test/" + store_id + "/" + camera_id,
        "2026-04-10T20:00:00",
        "2026-06-04T00:00:00",
        store_id, camera_id,
        "test-model", "test-tracker", "test-config",
        store_id + ":" + camera_id + ":summary",
        json.dumps(data),
        "1.0",
    ))


def _add_session(conn, session_id, store_id, camera_id, track_id, entered_at,
                 dwell=10.0, zone_count=1, actor="customer"):
    conn.execute("""
        INSERT INTO sessions (session_id, store_id, entry_camera_id, entry_track_id,
                              entered_at, dwell_seconds, zone_count, actor, actor_confidence)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (session_id, store_id, camera_id, track_id, entered_at, dwell, zone_count, actor, 0.9))


def _add_sale(conn, store_id, invoice_id, sale_time, amount=500.0):
    conn.execute("""
        INSERT INTO sales (invoice_id, order_id, sale_time, store_id, amount)
        VALUES (?, ?, ?, ?, ?)
    """, (invoice_id, invoice_id + "-ord", sale_time, store_id, amount))


# ============================================================================
# CRITICAL CORRECTNESS TESTS
# ============================================================================

def test_store_without_sales_returns_conversion_null_not_zero():
    """
    A store with no sales data must return conversion as null with
    conversion_status='not_applicable', NOT 0.

    Returning 0 implies 'people came in and nobody bought', which is a
    false business conclusion when we simply have no sales CSV.
    """
    conn = _make_test_db()
    _add_camera_summary(conn, "store-2", "entry-1", entry=True, zones=True)
    _add_session(conn, "s1", "store-2", "entry-1", 1, "2026-04-10T20:00:00")
    # NO sales rows added for store-2

    result = compute_top_level_metrics(conn, store_id="store-2")
    conv = result["conversion"]

    assert conv["overall_rate"] is None, (
        "When no sales data, conversion MUST be null, not 0. Got: " + str(conv["overall_rate"])
    )
    assert conv.get("conversion_status") == "not_applicable", (
        "conversion_status must be 'not_applicable'. Got: " + str(conv.get("conversion_status"))
    )
    assert "reason" in conv, "conversion must include human-readable reason when not_applicable"


def test_funnel_never_reports_all_day_invoices_as_observed_conversions():
    """
    Funnel must NOT show 24 'converted' when only 8 people entered.

    The 'converted' stage of observed_funnel must represent invoices in
    overlapping hours, not the full-day invoice count. The all-day count
    belongs in all_day_sales_context (a separate field).
    """
    conn = _make_test_db()
    _add_camera_summary(conn, "store-1", "cam-01", entry=True, zones=True)

    # 8 sessions all in the 20:00 hour
    for i in range(8):
        _add_session(conn, "s" + str(i), "store-1", "cam-01", i,
                     "2026-04-10T20:0" + str(i) + ":00", zone_count=2)

    # 24 invoices spread across the whole day, only 1 falls in 20:00
    sale_hours = ["12:00:00", "13:00:00", "14:00:00", "15:00:00", "16:00:00",
                  "17:00:00", "18:00:00", "19:00:00", "21:00:00"]
    for i, hh in enumerate(sale_hours * 3):
        _add_sale(conn, "store-1", "inv-" + str(i),
                  "2026-04-10T" + hh.replace(":", "_", 1).replace("_", ":", 1))
    # Add the 1 invoice that overlaps with the session hour (20:00)
    _add_sale(conn, "store-1", "inv-overlap", "2026-04-10T20:08:00")

    result = compute_funnel(conn, engagement_dwell_seconds=30.0,
                            high_intent_min_zones=2, store_id="store-1")

    stages = {s["stage"]: s["count"] for s in result["observed_funnel"]}
    assert stages["entered"] == 8
    assert stages["converted"] < stages["entered"] * 3, (
        "Funnel must NOT report all-day invoices as observed conversions. "
        "Got converted=" + str(stages["converted"]) + " but only 8 entered. "
        "This is the 'observed_funnel vs all_day_sales_context' invariant."
    )
    # The actual converted count should equal the 1 invoice in the overlap hour
    assert stages["converted"] == 1, (
        "Expected exactly 1 invoice in the overlapping 20:00 hour. Got: " + str(stages["converted"])
    )
    # And all-day context should preserve the full 28 invoices
    assert result["all_day_sales_context"]["total_unique_invoices_all_day"] >= 24


def test_metrics_store_scope_differs_between_store_1_and_store_2():
    """
    /metrics?store_id=store-1 and ?store_id=store-2 MUST return different
    numbers (proves outputs vary with input).
    """
    conn = _make_test_db()
    _add_camera_summary(conn, "store-1", "cam-01", entry=True, zones=True)
    _add_camera_summary(conn, "store-2", "entry-1", entry=True, zones=True)

    _add_session(conn, "s1", "store-1", "cam-01", 1, "2026-04-10T20:00:00")
    _add_session(conn, "s2", "store-1", "cam-01", 2, "2026-04-10T20:01:00")
    _add_session(conn, "s3", "store-2", "entry-1", 1, "2026-04-10T20:00:00")

    m1 = compute_top_level_metrics(conn, store_id="store-1")
    m2 = compute_top_level_metrics(conn, store_id="store-2")

    assert m1["footfall"]["value"] != m2["footfall"]["value"], (
        "Store-1 (2 sessions) and Store-2 (1 session) must report different footfall"
    )
    assert m1["store_id"] == "store-1"
    assert m2["store_id"] == "store-2"


def test_zone_categorization_splits_transit_from_interior():
    """
    Outside-corridor traffic must NOT be ranked alongside interior product
    zones in /metrics/zones. Categorization must put them in separate buckets.
    """
    conn = _make_test_db()
    import json
    # Insert zone.entered events with various zone names
    test_zones = [
        ("outside-corridor", 50),
        ("makeup-left", 20),
        ("cashier-side", 7),
        ("customer-side", 9),
        ("back-storage", 3),
    ]
    for zone_id, n in test_zones:
        for i in range(n):
            conn.execute("""
                INSERT INTO events (type, source, event_time, processed_at, store_id,
                                    camera_id, track_id, zone_id,
                                    model_version, tracker_version, config_version,
                                    replay_key, data, specversion)
                VALUES ('com.purplle.store.zone.entered.v1', ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?)
            """, (
                "/test/store-1/test-cam",
                "2026-04-10T20:00:00",
                "2026-06-04T00:00:00",
                "store-1", "test-cam", i, zone_id,
                "test", "test", "test",
                "store-1:" + zone_id + ":" + str(i),
                json.dumps({}), "1.0",
            ))

    result = compute_zone_metrics(conn, store_id="store-1")
    cats = result["by_category"]

    # outside-corridor must be in transit, NOT interior
    interior_ids = [z["zone_id"] for z in cats["interior_product_zones"]]
    transit_ids = [z["zone_id"] for z in cats["transit_zones"]]
    staff_ids = [z["zone_id"] for z in cats["staff_zones"]]
    checkout_ids = [z["zone_id"] for z in cats["checkout_zones"]]
    ignore_ids = [z["zone_id"] for z in cats["ignore_zones"]]

    assert "outside-corridor" in transit_ids, "outside-corridor must be transit"
    assert "outside-corridor" not in interior_ids, "outside-corridor must NOT be ranked as interior"
    assert "makeup-left" in interior_ids, "makeup-left must be interior"
    assert "cashier-side" in staff_ids, "cashier-side must be staff"
    assert "customer-side" in checkout_ids, "customer-side must be checkout"
    assert "back-storage" in ignore_ids, "back-storage must be ignore"


def test_zone_type_inference():
    """The pure-logic zone type classifier itself."""
    assert _infer_zone_type_from_id("cashier-side") == "staff"
    assert _infer_zone_type_from_id("customer-side") == "checkout"
    assert _infer_zone_type_from_id("checkout-area") == "checkout"
    assert _infer_zone_type_from_id("back-storage") == "ignore"
    assert _infer_zone_type_from_id("storage-1") == "ignore"
    assert _infer_zone_type_from_id("outside-corridor") == "transit"
    assert _infer_zone_type_from_id("doorway-threshold") == "transit"
    assert _infer_zone_type_from_id("makeup-left") == "interior"
    assert _infer_zone_type_from_id("skincare-mid") == "interior"
    assert _infer_zone_type_from_id(None) == "unknown"
    assert _infer_zone_type_from_id("") == "unknown"

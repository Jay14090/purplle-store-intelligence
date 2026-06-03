"""
Purplle Store Intelligence API. Multi-store.

All metric endpoints accept an optional ?store_id=<store_id> query param.
If omitted, metrics aggregate across all stores.

Endpoints:
  /, /dashboard           - dashboard HTML
  /health                 - liveness
  /config                 - config summary + version stamps
  /config/stores          - registered stores
  /config/capabilities    - per-camera capability declarations
  /config/thresholds, /config/models, /config/cameras/{id}
  /metrics, /Metrics      - headline metrics  (?store_id=...)
  /metrics/zones          - per-zone visits   (?store_id=...)
  /funnel                 - visitor funnel    (?store_id=...)
  /anomalies              - flagged anomalies (?store_id=...)
  /internal/db, /internal/pipeline_status, /internal/rebuild_derived
"""
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse

from config_loader import SystemConfig, load_system_config, ConfigLoadError

import sys
sys.path.insert(0, "/app")
from shared.database import connect, health_summary, DEFAULT_DB_PATH
from shared.metrics import (
    compute_top_level_metrics,
    compute_zone_metrics,
    compute_funnel,
    get_pipeline_status,
)
from shared.sessionizer import build_sessions, get_sessions_summary
from shared.sales_loader import load_sales_csv, get_sales_summary
from shared.anomalies import rebuild_anomalies, get_anomalies


app = FastAPI(
    title="Purplle Store Intelligence API",
    description="Multi-store CCTV analytics",
    version="0.7.0",
)


STATIC_DIR = Path(__file__).parent / "static"


class AppState:
    config: Optional[SystemConfig] = None
    config_error: Optional[str] = None
    started_at: datetime = datetime.now(timezone.utc)
    last_rebuild_at: Optional[str] = None


state = AppState()


@app.on_event("startup")
def load_configs():
    try:
        state.config = load_system_config("/app/configs")
        print("[startup] Loaded configs. Version stamp: " + str(state.config.version_stamp()))

        try:
            conn = connect(DEFAULT_DB_PATH)
            try:
                ev = conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()
                if ev and ev["n"] > 0:
                    print("[startup] Found " + str(ev["n"]) + " events. Rebuilding derived tables...")
                    _rebuild_all(conn)
                    state.last_rebuild_at = datetime.now(timezone.utc).isoformat()
                    print("[startup] Derived rebuild complete.")
                else:
                    print("[startup] No events yet. Pipeline must run first.")
            finally:
                conn.close()
        except Exception as e:
            print("[startup] Warning: derived rebuild failed: " + str(e))
    except ConfigLoadError as e:
        state.config = None
        state.config_error = str(e)
        print("[startup] CONFIG LOAD FAILED:\n" + str(e))


def _db():
    return connect(DEFAULT_DB_PATH)


def _rebuild_all(conn):
    """Rebuild derived tables for ALL stores. Each store gets its own session/sales/anomaly slice."""
    if state.config is None:
        raise RuntimeError("Config not loaded; cannot rebuild derived data.")

    # Sessions: rebuild globally (groups by store_id internally)
    build_sessions(conn, session_close_seconds=state.config.thresholds.sessions.session_close_seconds)

    # Sales: load each store's CSV separately. Some stores may have no CSV - that is fine.
    for store_id, bundle in state.config.stores.items():
        s = bundle.profile.sales
        result = load_sales_csv(conn, s.csv_path, s.columns, s.date_format, s.time_format, store_id=store_id)
        if result.get("error") == "csv_not_found":
            print("[rebuild] " + store_id + ": no sales CSV at " + s.csv_path + " - skipped")
        else:
            print("[rebuild] " + store_id + ": loaded " + str(result.get("loaded", 0)) + " sales rows")

    # Anomalies: rebuild globally with all the data
    rebuild_anomalies(
        conn,
        footfall_z=state.config.thresholds.anomalies.footfall_zscore_threshold,
        conversion_min_footfall=state.config.thresholds.anomalies.min_hourly_footfall_for_conversion,
        conversion_drop_pct=state.config.thresholds.anomalies.conversion_drop_pct,
        long_dwell_seconds=state.config.thresholds.anomalies.long_dwell_no_zones_seconds,
    )


def _validate_store_id(store_id: Optional[str]):
    """Raise 404 if store_id is given but not registered."""
    if store_id is None:
        return
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    if store_id not in state.config.stores:
        raise HTTPException(status_code=404, detail="store '" + store_id + "' not found")


# -----------------------------------------------------------------------------
# Dashboard at /
# -----------------------------------------------------------------------------

@app.get("/")
def root():
    index_path = STATIC_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return JSONResponse({
        "message": "Purplle Store Intelligence API",
        "docs": "/docs",
        "endpoints": [
            "/health", "/config", "/config/stores", "/config/capabilities",
            "/metrics", "/metrics/zones", "/funnel", "/anomalies",
            "/internal/db", "/internal/pipeline_status", "/internal/rebuild_derived",
        ],
        "note": "all metric endpoints support ?store_id=store-1 etc.",
    })


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "purplle-store-intelligence-api",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "uptime_seconds": (datetime.now(timezone.utc) - state.started_at).total_seconds(),
        "config_status": "loaded" if state.config else "failed",
        "config_error": state.config_error,
        "last_derived_rebuild_at": state.last_rebuild_at,
        "stores_available": list(state.config.stores.keys()) if state.config else [],
    }


# -----------------------------------------------------------------------------
# Config endpoints
# -----------------------------------------------------------------------------

@app.get("/config")
def get_config_summary():
    if state.config is None:
        raise HTTPException(status_code=503, detail={"error": "config not loaded", "details": state.config_error})
    return {
        "versions": state.config.version_stamp(),
        "stores": [
            {
                "store_id": sid,
                "store_name": bundle.profile.store.store_name,
                "city": bundle.profile.store.city,
                "camera_count": len(bundle.cameras),
            }
            for sid, bundle in state.config.stores.items()
        ],
    }


@app.get("/config/stores")
def get_stores():
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    return {
        "stores": [
            {
                "store_id": sid,
                "store_name": bundle.profile.store.store_name,
                "internal_store_code": bundle.profile.store.internal_store_code,
                "city": bundle.profile.store.city,
                "timezone": bundle.profile.store.timezone,
                "cameras": list(bundle.cameras.keys()),
                "config_version": bundle.profile.config_version,
            }
            for sid, bundle in state.config.stores.items()
        ],
        "processing_order": state.config.processing_order(),
    }


@app.get("/config/capabilities")
def get_capabilities(store_id: Optional[str] = Query(default=None)):
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    _validate_store_id(store_id)

    if store_id:
        bundle = state.config.stores[store_id]
        caps = bundle.capability_summary()
        any_entry = any(c["entry_counting"]["enabled"] for c in caps.values())
        any_zones = any(c["zone_tracking"]["enabled"] for c in caps.values())
        any_txn = any(c["transaction_correlation"]["enabled"] for c in caps.values())
        return {
            "scope": store_id,
            "system_capabilities": {
                "footfall_measurement_available": any_entry,
                "zone_analytics_available": any_zones,
                "transaction_correlation_available": any_txn,
            },
            "per_camera": caps,
        }

    all_caps = state.config.capability_summary()
    return {"scope": "all_stores", "per_store": all_caps}


@app.get("/config/thresholds")
def get_thresholds():
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    return state.config.thresholds.model_dump()


@app.get("/config/models")
def get_models():
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    return state.config.models.model_dump()


@app.get("/config/cameras/{camera_id}")
def get_camera(camera_id: str, store_id: Optional[str] = Query(default=None)):
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    if store_id:
        _validate_store_id(store_id)
        bundle = state.config.stores[store_id]
        if camera_id not in bundle.cameras:
            raise HTTPException(status_code=404, detail="camera '" + camera_id + "' not found in store '" + store_id + "'")
        return bundle.cameras[camera_id].model_dump()
    # No store_id: search across all stores
    for sid, bundle in state.config.stores.items():
        if camera_id in bundle.cameras:
            return bundle.cameras[camera_id].model_dump()
    raise HTTPException(status_code=404, detail="camera '" + camera_id + "' not found in any store")


# -----------------------------------------------------------------------------
# Headline metrics
# -----------------------------------------------------------------------------

@app.get("/metrics")
def get_metrics(store_id: Optional[str] = Query(default=None)):
    _validate_store_id(store_id)
    conn = _db()
    try:
        return compute_top_level_metrics(conn, store_id=store_id)
    finally:
        conn.close()


@app.get("/Metrics")
def get_metrics_capital(store_id: Optional[str] = Query(default=None)):
    return get_metrics(store_id=store_id)


@app.get("/metrics/zones")
def get_zones(store_id: Optional[str] = Query(default=None)):
    _validate_store_id(store_id)
    conn = _db()
    try:
        return compute_zone_metrics(conn, store_id=store_id)
    finally:
        conn.close()


@app.get("/funnel")
def get_funnel(store_id: Optional[str] = Query(default=None)):
    _validate_store_id(store_id)
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    conn = _db()
    try:
        return compute_funnel(
            conn,
            engagement_dwell_seconds=state.config.thresholds.sessions.engagement_dwell_seconds,
            high_intent_min_zones=state.config.thresholds.sessions.high_intent_min_zones,
            store_id=store_id,
        )
    finally:
        conn.close()


@app.get("/anomalies")
def list_anomalies(limit: int = 50, store_id: Optional[str] = Query(default=None)):
    _validate_store_id(store_id)
    conn = _db()
    try:
        items = get_anomalies(conn, limit=limit, store_id=store_id)
        return {
            "scope": store_id or "all_stores",
            "anomalies": items,
            "count": len(items),
            "last_rebuild_at": state.last_rebuild_at,
            "pipeline_status": get_pipeline_status(conn, store_id=store_id),
        }
    finally:
        conn.close()


# -----------------------------------------------------------------------------
# Internal / observability
# -----------------------------------------------------------------------------

@app.get("/internal/db")
def get_db_health():
    return health_summary(DEFAULT_DB_PATH)


@app.get("/internal/pipeline_status")
def get_pipeline_status_endpoint(store_id: Optional[str] = Query(default=None)):
    _validate_store_id(store_id)
    conn = _db()
    try:
        return get_pipeline_status(conn, store_id=store_id)
    finally:
        conn.close()


@app.post("/internal/rebuild_derived")
def rebuild_derived_endpoint():
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    conn = _db()
    try:
        _rebuild_all(conn)
        state.last_rebuild_at = datetime.now(timezone.utc).isoformat()
        return {
            "status": "ok",
            "rebuilt_at": state.last_rebuild_at,
            "sessions_summary": get_sessions_summary(conn),
            "sales_summary": get_sales_summary(conn),
            "anomalies_count": len(get_anomalies(conn, limit=1000)),
            "per_store": {
                sid: {
                    "sessions": get_sessions_summary(conn, store_id=sid),
                    "sales": get_sales_summary(conn, store_id=sid),
                }
                for sid in state.config.stores.keys()
            },
        }
    finally:
        conn.close()

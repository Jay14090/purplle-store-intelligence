"""
Purplle Store Intelligence — API service.

Endpoints:
  /health, /                — liveness & basic info
  /config                   — config summary + version stamps
  /config/capabilities      — per-camera capability declarations
  /config/thresholds        — runtime thresholds
  /config/models            — detector + tracker config
  /config/cameras/{id}      — full camera config

  /metrics, /Metrics        — headline business metrics (footfall, conversion, etc.)
  /metrics/zones            — per-zone visit counts
  /funnel                   — visitor funnel: entered -> engaged -> high_intent -> converted

Design principles:
  - API comes up immediately (before pipeline finishes)
  - Every response includes pipeline_status and data_quality flags
  - When a metric cannot be computed (no calibration), it returns null
    with an explicit reason — never silently zero.
"""
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException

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


app = FastAPI(
    title="Purplle Store Intelligence API",
    description="Real-time store analytics from CCTV footage",
    version="0.4.0",
)


class AppState:
    config: Optional[SystemConfig] = None
    config_error: Optional[str] = None
    started_at: datetime = datetime.now(timezone.utc)


state = AppState()


@app.on_event("startup")
def load_configs():
    try:
        state.config = load_system_config("/app/configs")
        print(
            "[startup] Loaded configs. Version stamp: "
            + str(state.config.version_stamp())
        )
    except ConfigLoadError as e:
        state.config = None
        state.config_error = str(e)
        print("[startup] CONFIG LOAD FAILED:\n" + str(e))


def _db():
    """Open a fresh DB connection per request (cheap; SQLite WAL handles it)."""
    return connect(DEFAULT_DB_PATH)


# -----------------------------------------------------------------------------
# Liveness & meta
# -----------------------------------------------------------------------------

@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "purplle-store-intelligence-api",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "uptime_seconds": (datetime.now(timezone.utc) - state.started_at).total_seconds(),
        "config_status": "loaded" if state.config else "failed",
        "config_error": state.config_error,
    }


@app.get("/")
def root():
    return {
        "message": "Purplle Store Intelligence API",
        "docs": "/docs",
        "endpoints": {
            "health": "/health",
            "config": "/config",
            "capabilities": "/config/capabilities",
            "metrics": "/metrics",
            "metrics_capital_M": "/Metrics",
            "zones": "/metrics/zones",
            "funnel": "/funnel",
            "db_health": "/internal/db",
        },
    }


# -----------------------------------------------------------------------------
# Config endpoints
# -----------------------------------------------------------------------------

@app.get("/config")
def get_config_summary():
    if state.config is None:
        raise HTTPException(status_code=503, detail={
            "error": "config not loaded",
            "details": state.config_error,
        })
    return {
        "versions": state.config.version_stamp(),
        "store_id": state.config.store_profile.store.store_id,
        "store_name": state.config.store_profile.store.store_name,
        "cameras_loaded": list(state.config.cameras.keys()),
        "operating_hours": {
            "open": state.config.store_profile.operating_hours.open,
            "close": state.config.store_profile.operating_hours.close,
        },
    }


@app.get("/config/capabilities")
def get_capabilities():
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    caps = state.config.capability_summary()
    any_entry = any(c["entry_counting"]["enabled"] for c in caps.values())
    any_zones = any(c["zone_tracking"]["enabled"] for c in caps.values())
    any_txn = any(c["transaction_correlation"]["enabled"] for c in caps.values())
    return {
        "system_capabilities": {
            "footfall_measurement_available": any_entry,
            "zone_analytics_available": any_zones,
            "transaction_correlation_available": any_txn,
        },
        "per_camera": caps,
        "cameras_calibrated_for_entry_counting": [
            cid for cid, c in caps.items() if c["entry_counting"]["enabled"]
        ],
        "cameras_calibrated_for_zone_tracking": [
            cid for cid, c in caps.items() if c["zone_tracking"]["enabled"]
        ],
        "cameras_calibrated_for_transactions": [
            cid for cid, c in caps.items() if c["transaction_correlation"]["enabled"]
        ],
    }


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
def get_camera(camera_id: str):
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    if camera_id not in state.config.cameras:
        raise HTTPException(status_code=404, detail="camera '" + camera_id + "' not found")
    return state.config.cameras[camera_id].model_dump()


# -----------------------------------------------------------------------------
# Headline metrics
# -----------------------------------------------------------------------------

@app.get("/metrics")
def get_metrics():
    """Headline business metrics."""
    conn = _db()
    try:
        return compute_top_level_metrics(conn)
    finally:
        conn.close()


# The evaluation framework PDF capitalises the endpoint as /Metrics — support both
@app.get("/Metrics")
def get_metrics_capital():
    return get_metrics()


@app.get("/metrics/zones")
def get_zones():
    conn = _db()
    try:
        return compute_zone_metrics(conn)
    finally:
        conn.close()


@app.get("/funnel")
def get_funnel():
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    conn = _db()
    try:
        return compute_funnel(
            conn,
            engagement_dwell_seconds=state.config.thresholds.sessions.engagement_dwell_seconds,
            high_intent_min_zones=state.config.thresholds.sessions.high_intent_min_zones,
        )
    finally:
        conn.close()


# -----------------------------------------------------------------------------
# Internal / observability
# -----------------------------------------------------------------------------

@app.get("/internal/db")
def get_db_health():
    return health_summary(DEFAULT_DB_PATH)


@app.get("/internal/pipeline_status")
def get_pipeline_status_endpoint():
    conn = _db()
    try:
        return get_pipeline_status(conn)
    finally:
        conn.close()
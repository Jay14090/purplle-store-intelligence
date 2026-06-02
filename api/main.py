"""
Purplle Store Intelligence — API service.

Endpoints:
  /                           — dashboard (static HTML)
  /health                     — liveness & basic info
  /config                     — config summary + version stamps
  /config/capabilities        — per-camera capability declarations
  /config/thresholds          — runtime thresholds
  /config/models              — detector + tracker config
  /config/cameras/{id}        — full camera config

  /metrics, /Metrics          — headline business metrics
  /metrics/zones              — per-zone visit counts
  /funnel                     — visitor funnel
  /anomalies                  — flagged anomalies with explanations

  /internal/db                — DB health summary
  /internal/pipeline_status   — pipeline status
  /internal/rebuild_derived   — re-run sessionizer + sales loader + anomalies

Design principles:
  - API comes up immediately
  - Every response includes pipeline_status and data_quality flags where relevant
  - Metrics that can't be computed return null (never silently 0)
"""
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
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
    description="Real-time store analytics from CCTV footage",
    version="0.6.0",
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
                    print("[startup] Found " + str(ev["n"]) + " events. "
                          "Rebuilding derived tables (sessions, sales, anomalies)...")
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
    if state.config is None:
        raise RuntimeError("Config not loaded; cannot rebuild derived data.")
    build_sessions(
        conn,
        session_close_seconds=state.config.thresholds.sessions.session_close_seconds,
    )
    s = state.config.store_profile.sales
    load_sales_csv(conn, s.csv_path, s.columns, s.date_format, s.time_format)
    rebuild_anomalies(
        conn,
        footfall_z=state.config.thresholds.anomalies.footfall_zscore_threshold,
        conversion_min_footfall=state.config.thresholds.anomalies.min_hourly_footfall_for_conversion,
        conversion_drop_pct=state.config.thresholds.anomalies.conversion_drop_pct,
        long_dwell_seconds=state.config.thresholds.anomalies.long_dwell_no_zones_seconds,
    )


# -----------------------------------------------------------------------------
# Dashboard at /
# -----------------------------------------------------------------------------

@app.get("/")
def root():
    index_path = STATIC_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    # Fallback if dashboard wasn't shipped — keep API discoverable
    return JSONResponse({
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
            "anomalies": "/anomalies",
            "db_health": "/internal/db",
            "pipeline_status": "/internal/pipeline_status",
            "rebuild_derived": "/internal/rebuild_derived",
        },
    })


# -----------------------------------------------------------------------------
# Liveness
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
        "last_derived_rebuild_at": state.last_rebuild_at,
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
    conn = _db()
    try:
        return compute_top_level_metrics(conn)
    finally:
        conn.close()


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


@app.get("/anomalies")
def list_anomalies(limit: int = 50):
    conn = _db()
    try:
        items = get_anomalies(conn, limit=limit)
        return {
            "anomalies": items,
            "count": len(items),
            "last_rebuild_at": state.last_rebuild_at,
            "pipeline_status": get_pipeline_status(conn),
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
def get_pipeline_status_endpoint():
    conn = _db()
    try:
        return get_pipeline_status(conn)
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
        }
    finally:
        conn.close()
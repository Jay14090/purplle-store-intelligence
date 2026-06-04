"""
Purplle Store Intelligence API. Multi-store + actor classification.

All metric endpoints accept:
  ?store_id=<id>          - scope to one store, default = aggregate across all
  ?filter_staff=true      - exclude tracks classified as staff from counts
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
from shared.actors import get_actor_breakdown, get_sessions_with_actor_detail


app = FastAPI(
    title="Purplle Store Intelligence API",
    description="Multi-store CCTV analytics with actor classification",
    version="0.8.0",
)


STATIC_DIR = Path(__file__).parent / "static"


class AppState:
    config: Optional[SystemConfig] = None
    config_error: Optional[str] = None
    started_at: datetime = datetime.now(timezone.utc)
    last_rebuild_at: Optional[str] = None
    last_actor_summary: Optional[dict] = None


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
    if state.config is None:
        raise RuntimeError("Config not loaded; cannot rebuild derived data.")

    result = build_sessions(conn, session_close_seconds=state.config.thresholds.sessions.session_close_seconds)
    state.last_actor_summary = result.get("actor_classification")
    if state.last_actor_summary:
        print("[rebuild] Actor classification: " + str(state.last_actor_summary.get("customer", 0)) +
              " customer / " + str(state.last_actor_summary.get("staff", 0)) +
              " staff / " + str(state.last_actor_summary.get("unknown", 0)) + " unknown")

    for store_id, bundle in state.config.stores.items():
        s = bundle.profile.sales
        result = load_sales_csv(conn, s.csv_path, s.columns, s.date_format, s.time_format, store_id=store_id)
        if result.get("error") == "csv_not_found":
            print("[rebuild] " + store_id + ": no sales CSV at " + s.csv_path + " - skipped")
        else:
            print("[rebuild] " + store_id + ": loaded " + str(result.get("loaded", 0)) + " sales rows")

    rebuild_anomalies(
        conn,
        footfall_z=state.config.thresholds.anomalies.footfall_zscore_threshold,
        conversion_min_footfall=state.config.thresholds.anomalies.min_hourly_footfall_for_conversion,
        conversion_drop_pct=state.config.thresholds.anomalies.conversion_drop_pct,
        long_dwell_seconds=state.config.thresholds.anomalies.long_dwell_no_zones_seconds,
    )


def _validate_store_id(store_id: Optional[str]):
    if store_id is None:
        return
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    if store_id not in state.config.stores:
        raise HTTPException(status_code=404, detail="store '" + store_id + "' not found")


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
            "/metrics", "/metrics/zones", "/funnel", "/anomalies", "/actors", "/actors/sessions",
            "/internal/db", "/internal/pipeline_status", "/internal/rebuild_derived",
        ],
        "query_params": "?store_id=<id>&filter_staff=true",
    })


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "purplle-store-intelligence-api",
        "version": "0.8.0",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "uptime_seconds": (datetime.now(timezone.utc) - state.started_at).total_seconds(),
        "config_status": "loaded" if state.config else "failed",
        "config_error": state.config_error,
        "last_derived_rebuild_at": state.last_rebuild_at,
        "stores_available": list(state.config.stores.keys()) if state.config else [],
        "last_actor_classification": state.last_actor_summary,
    }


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
    for sid, bundle in state.config.stores.items():
        if camera_id in bundle.cameras:
            return bundle.cameras[camera_id].model_dump()
    raise HTTPException(status_code=404, detail="camera '" + camera_id + "' not found in any store")


@app.get("/metrics")
def get_metrics(store_id: Optional[str] = Query(default=None),
                filter_staff: bool = Query(default=False)):
    _validate_store_id(store_id)
    conn = _db()
    try:
        return compute_top_level_metrics(conn, store_id=store_id, filter_staff=filter_staff)
    finally:
        conn.close()


@app.get("/Metrics")
def get_metrics_capital(store_id: Optional[str] = Query(default=None),
                        filter_staff: bool = Query(default=False)):
    return get_metrics(store_id=store_id, filter_staff=filter_staff)


@app.get("/metrics/zones")
def get_zones(store_id: Optional[str] = Query(default=None)):
    _validate_store_id(store_id)
    conn = _db()
    try:
        return compute_zone_metrics(conn, store_id=store_id)
    finally:
        conn.close()


@app.get("/funnel")
def get_funnel(store_id: Optional[str] = Query(default=None),
               filter_staff: bool = Query(default=False)):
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
            filter_staff=filter_staff,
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


@app.get("/actors")
def actors_summary(store_id: Optional[str] = Query(default=None)):
    _validate_store_id(store_id)
    conn = _db()
    try:
        return get_actor_breakdown(conn, store_id=store_id)
    finally:
        conn.close()


@app.get("/actors/sessions")
def actor_sessions(store_id: Optional[str] = Query(default=None),
                   limit: int = Query(default=100, le=500)):
    _validate_store_id(store_id)
    conn = _db()
    try:
        return {
            "scope": store_id or "all_stores",
            "sessions": get_sessions_with_actor_detail(conn, store_id=store_id, limit=limit),
        }
    finally:
        conn.close()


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
            "actor_classification": state.last_actor_summary,
            "per_store": {
                sid: {
                    "sessions": get_sessions_summary(conn, store_id=sid),
                    "sales": get_sales_summary(conn, store_id=sid),
                    "actors": get_actor_breakdown(conn, store_id=sid),
                }
                for sid in state.config.stores.keys()
            },
        }
    finally:
        conn.close()

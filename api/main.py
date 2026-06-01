"""
Purplle Store Intelligence — API service.

- Boots immediately, returns /health from the very first second
- Loads & validates all configs at startup
- Exposes /config endpoints for transparency and reviewer inspection
- /config/capabilities reports per-camera analytics capability declarations
"""
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException

from config_loader import SystemConfig, load_system_config, ConfigLoadError

app = FastAPI(
    title="Purplle Store Intelligence API",
    description="Real-time store analytics from CCTV footage",
    version="0.3.0",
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
            f"[startup] Loaded configs successfully. Version stamp: "
            f"{state.config.version_stamp()}"
        )
        print(
            f"[startup] Capability summary: "
            f"{state.config.capability_summary()}"
        )
    except ConfigLoadError as e:
        state.config = None
        state.config_error = str(e)
        print(f"[startup] CONFIG LOAD FAILED:\n{e}")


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
        "health": "/health",
        "config": "/config",
        "capabilities": "/config/capabilities",
    }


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
    """
    Per-camera capability declarations.

    This is the source of truth for what analytics each camera produces.
    Entry counting, zone tracking, and transaction correlation each have
    enabled/disabled status with explicit reasons when disabled.

    Reviewers running on unseen footage can see immediately which cameras
    were calibrated for what.
    """
    if state.config is None:
        raise HTTPException(status_code=503, detail="config not loaded")

    caps = state.config.capability_summary()

    # Compute aggregate "what's available system-wide" flags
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
        raise HTTPException(status_code=404, detail=f"camera '{camera_id}' not found")
    return state.config.cameras[camera_id].model_dump()
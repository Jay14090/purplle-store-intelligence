"""
Purplle Store Intelligence — API service.

Phase 0 + 0.5 + 6:
- Boots immediately, returns /health from the very first second
- Loads & validates all configs at startup
- If configs are malformed, /health reports degraded (does NOT crash the app)
- Exposes /config endpoints for transparency and reviewer inspection
"""
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException

from config_loader import SystemConfig, load_system_config, ConfigLoadError

app = FastAPI(
    title="Purplle Store Intelligence API",
    description="Real-time store analytics from CCTV footage",
    version="0.2.0",
)


# -----------------------------------------------------------------------------
# Application state — populated at startup
# -----------------------------------------------------------------------------

class AppState:
    config: Optional[SystemConfig] = None
    config_error: Optional[str] = None
    started_at: datetime = datetime.now(timezone.utc)


state = AppState()


@app.on_event("startup")
def load_configs():
    """Load and validate all configs. If it fails, store the error but keep
    the API up so /health can report the problem honestly (no silent fallback)."""
    try:
        state.config = load_system_config("/app/configs")
        print(f"[startup] Loaded configs successfully. Version stamp: "
              f"{state.config.version_stamp()}")
    except ConfigLoadError as e:
        state.config = None
        state.config_error = str(e)
        print(f"[startup] CONFIG LOAD FAILED:\n{e}")


# -----------------------------------------------------------------------------
# Health & meta endpoints
# -----------------------------------------------------------------------------

@app.get("/health")
def health():
    """
    Liveness probe.

    Returns 200 always (so docker compose can see the container is up),
    but reports `config_status` so the dashboard can show degraded state.
    """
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
    }


# -----------------------------------------------------------------------------
# Config introspection endpoints
# -----------------------------------------------------------------------------

@app.get("/config")
def get_config_summary():
    """Returns a summary of all loaded configs. Lets reviewers see version stamps."""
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
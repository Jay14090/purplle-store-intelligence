"""
Purplle Store Intelligence — API service.
Phase 0: minimal FastAPI app that boots immediately and exposes /health.
"""
from datetime import datetime, timezone
from fastapi import FastAPI

app = FastAPI(
    title="Purplle Store Intelligence API",
    description="Real-time store analytics from CCTV footage",
    version="0.1.0",
)


@app.get("/health")
def health():
    """Liveness probe. Returns 200 as soon as the server is up."""
    return {
        "status": "ok",
        "service": "purplle-store-intelligence-api",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/")
def root():
    """Root endpoint — points to the docs."""
    return {
        "message": "Purplle Store Intelligence API",
        "docs": "/docs",
        "health": "/health",
    }
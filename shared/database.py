"""
Shared SQLite database module.

Used by both the pipeline (writes events) and the API (reads events).

Design principles:
  - WAL mode: enables concurrent readers + 1 writer on the same file
  - Append-only events table: never UPDATE or DELETE event rows
  - Idempotency: every event has a deterministic replay_key
  - Derived data (sessions, hourly_metrics) lives in separate tables
    and is fully recomputable from events

Schema versioning: every schema change bumps SCHEMA_VERSION.
On startup, we check the current schema version and migrate if needed.
"""
import sqlite3
from pathlib import Path
from typing import Optional

SCHEMA_VERSION = 1
DEFAULT_DB_PATH = "/app/data/store.db"


def connect(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection with WAL mode and sensible defaults.
    Safe to call from any thread/process — WAL allows concurrent reads."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None, timeout=30.0)
    # Enable WAL mode for concurrent readers
    conn.execute("PRAGMA journal_mode=WAL;")
    # Balance durability vs. speed
    conn.execute("PRAGMA synchronous=NORMAL;")
    # Foreign keys on
    conn.execute("PRAGMA foreign_keys=ON;")
    # Reasonable busy timeout
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.row_factory = sqlite3.Row
    return conn


# -----------------------------------------------------------------------------
# Schema DDL — all CREATE statements live here, idempotent, version-stamped
# -----------------------------------------------------------------------------

DDL_STATEMENTS = [
    # Schema version tracking
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,

    # -------------------------------------------------------------------------
    # events: the immutable, append-only fact log
    # Every detection-pipeline emission lands here.
    # CloudEvents v1.0 envelope fields + domain payload as JSON.
    # -------------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS events (
        -- CloudEvents required attributes
        event_id          TEXT PRIMARY KEY,        -- ULID, globally unique
        specversion       TEXT NOT NULL,           -- "1.0"
        type              TEXT NOT NULL,           -- e.g. com.purplle.store.person.entered.v1
        source            TEXT NOT NULL,           -- e.g. /purplle/brigade/camera/cam-03
        subject           TEXT,                    -- e.g. track/cam-03/12

        -- Timestamps: event_time = when it happened in the video,
        -- processed_at = wall clock when we processed it
        event_time        TEXT NOT NULL,           -- ISO 8601
        processed_at      TEXT NOT NULL,

        -- Context for fast filtering (denormalized for query speed)
        store_id          TEXT NOT NULL,
        camera_id         TEXT NOT NULL,
        track_id          INTEGER,                 -- per-camera track id from ByteTrack
        zone_id           TEXT,                    -- if event is zone-related
        line_id           TEXT,                    -- if event is line-crossing

        -- Version stamps (anti-hardcoding audit trail)
        model_version     TEXT NOT NULL,
        tracker_version   TEXT NOT NULL,
        config_version    TEXT NOT NULL,

        -- Idempotency: same replay_key = same logical event, never duplicate
        replay_key        TEXT NOT NULL UNIQUE,

        -- Full payload (bounding box, footpoint, direction, etc.) as JSON
        data              TEXT NOT NULL,           -- JSON blob

        -- Confidence of the underlying detection (0..1)
        confidence        REAL
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_camera_time ON events(camera_id, event_time);",
    "CREATE INDEX IF NOT EXISTS idx_events_type_time ON events(type, event_time);",
    "CREATE INDEX IF NOT EXISTS idx_events_track ON events(camera_id, track_id);",
    "CREATE INDEX IF NOT EXISTS idx_events_zone ON events(camera_id, zone_id);",

    # -------------------------------------------------------------------------
    # events_dlq: dead letter queue for invalid events
    # If schema validation fails, the event lands here instead of being dropped.
    # Useful for debugging and integrity checks.
    # -------------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS events_dlq (
        dlq_id            INTEGER PRIMARY KEY AUTOINCREMENT,
        received_at       TEXT NOT NULL,
        reason            TEXT NOT NULL,
        raw_payload       TEXT NOT NULL
    );
    """,

    # -------------------------------------------------------------------------
    # sessions: derived from events — one row per customer visit (entry to exit).
    # Recomputable. The sessionizer truncates and rebuilds this table.
    # -------------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id        TEXT PRIMARY KEY,
        store_id          TEXT NOT NULL,
        entry_camera_id   TEXT NOT NULL,
        entry_track_id    INTEGER NOT NULL,
        entered_at        TEXT NOT NULL,
        exited_at         TEXT,
        dwell_seconds     REAL,
        zones_visited     TEXT,                    -- JSON array of zone_ids
        zone_count        INTEGER DEFAULT 0,
        cash_counter_seconds REAL DEFAULT 0,
        actor             TEXT DEFAULT 'unknown',  -- unknown|customer|staff
        actor_confidence  REAL DEFAULT 0.0,
        logical_visitor_id TEXT,                   -- merged across re-entries
        purchase_likelihood REAL DEFAULT 0.0,
        matched_invoice_id TEXT,                   -- nullable
        config_version_stamp TEXT NOT NULL        -- which configs produced this
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessions_entered ON sessions(entered_at);",
    "CREATE INDEX IF NOT EXISTS idx_sessions_actor ON sessions(actor);",

    # -------------------------------------------------------------------------
    # sales: loaded from the provided CSV, kept in DB for joinable queries
    # -------------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS sales (
        invoice_id        TEXT,
        order_id          TEXT,
        store_id          TEXT,
        sale_time         TEXT NOT NULL,            -- ISO timestamp
        salesperson_id    TEXT,
        salesperson_name  TEXT,
        amount            REAL,
        PRIMARY KEY (invoice_id, order_id)
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_sales_time ON sales(sale_time);",

    # -------------------------------------------------------------------------
    # hourly_metrics: derived view, recomputable, used by /metrics endpoint
    # -------------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS hourly_metrics (
        hour              TEXT PRIMARY KEY,         -- e.g. 2026-04-10T20:00
        store_id          TEXT NOT NULL,
        footfall          INTEGER DEFAULT 0,        -- unique customer entries
        unique_customers  INTEGER DEFAULT 0,
        avg_dwell_seconds REAL DEFAULT 0,
        unique_sales      INTEGER DEFAULT 0,
        conversion_rate   REAL DEFAULT 0,           -- 0..1
        computed_at       TEXT NOT NULL
    );
    """,

    # -------------------------------------------------------------------------
    # anomalies: derived, recomputable
    # -------------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS anomalies (
        anomaly_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        detected_at       TEXT NOT NULL,
        anomaly_type      TEXT NOT NULL,             -- footfall_spike | conversion_drop | etc.
        severity          TEXT NOT NULL,             -- info | warning | critical
        hour              TEXT,                       -- bucket the anomaly applies to
        reason            TEXT NOT NULL,             -- human-readable explanation
        metric_value      REAL,
        baseline_value    REAL
    );
    """,
]


def initialize_schema(db_path: str = DEFAULT_DB_PATH) -> None:
    """Create all tables if they don't exist. Idempotent."""
    conn = connect(db_path)
    try:
        for stmt in DDL_STATEMENTS:
            conn.execute(stmt)
        # Stamp schema version
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
            ("schema_version", str(SCHEMA_VERSION)),
        )
    finally:
        conn.close()


def get_schema_version(db_path: str = DEFAULT_DB_PATH) -> Optional[int]:
    """Returns current schema version stored in the DB, or None if uninitialised."""
    conn = connect(db_path)
    try:
        cur = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'")
        row = cur.fetchone()
        return int(row["value"]) if row else None
    except sqlite3.OperationalError:
        # Table doesn't exist yet
        return None
    finally:
        conn.close()


def health_summary(db_path: str = DEFAULT_DB_PATH) -> dict:
    """Quick health report — counts per table. Used by the API for observability."""
    conn = connect(db_path)
    try:
        out = {"db_path": db_path, "schema_version": get_schema_version(db_path)}
        for table in ("events", "events_dlq", "sessions", "sales",
                      "hourly_metrics", "anomalies"):
            try:
                cur = conn.execute(f"SELECT COUNT(*) AS n FROM {table}")
                out[f"{table}_count"] = cur.fetchone()["n"]
            except sqlite3.OperationalError:
                out[f"{table}_count"] = None
        return out
    finally:
        conn.close()
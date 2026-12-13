"""SQLite storage for litterbot. All timestamps stored as UTC ISO-8601 strings."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

DB_PATH = os.environ.get("DB_PATH", "/data/litterbot.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS robots (
    serial        TEXT PRIMARY KEY,
    name          TEXT,
    model         TEXT,
    firmware      TEXT,
    updated_at    TEXT
);

-- one row per poll: the "gauges"
CREATE TABLE IF NOT EXISTS snapshots (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                 TEXT NOT NULL,
    serial             TEXT NOT NULL,
    status_code        TEXT,
    status_text        TEXT,
    is_online          INTEGER,
    is_sleeping        INTEGER,
    litter_level       REAL,
    waste_drawer_level REAL,
    drawer_full        INTEGER,
    cycle_count        INTEGER,
    pet_weight         REAL,
    night_light        INTEGER
);
CREATE INDEX IF NOT EXISTS ix_snap_ts ON snapshots(ts);

-- raw activity feed from the robot (cycles, cat detected, weights, etc.)
CREATE TABLE IF NOT EXISTS activity (
    ts      TEXT NOT NULL,
    serial  TEXT NOT NULL,
    action  TEXT NOT NULL,
    UNIQUE(ts, serial, action)
);
CREATE INDEX IF NOT EXISTS ix_act_ts ON activity(ts);

-- every cat weigh-in pulled out of the activity feed, with our own cat assignment
CREATE TABLE IF NOT EXISTS visits (
    ts       TEXT NOT NULL,
    serial   TEXT NOT NULL,
    weight   REAL NOT NULL,
    pet_id   TEXT,            -- NULL = couldn't confidently match a cat
    valid    INTEGER NOT NULL, -- 0 = junk reading (paw on the step, etc.)
    UNIQUE(ts, serial)
);
CREATE INDEX IF NOT EXISTS ix_visit_ts ON visits(ts);

CREATE TABLE IF NOT EXISTS pets (
    id               TEXT PRIMARY KEY,
    name             TEXT,
    estimated_weight REAL,
    last_weight      REAL,
    image_url        TEXT,
    updated_at       TEXT
);

-- Whisker's SmartScale-assigned weight history per cat (already cleaned by them)
CREATE TABLE IF NOT EXISTS pet_weights (
    pet_id  TEXT NOT NULL,
    ts      TEXT NOT NULL,
    weight  REAL NOT NULL,
    UNIQUE(pet_id, ts)
);
CREATE INDEX IF NOT EXISTS ix_pw_ts ON pet_weights(ts);

-- health alerts: one open row per (pet, kind) until the condition clears
CREATE TABLE IF NOT EXISTS alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    pet_id      TEXT,
    kind        TEXT NOT NULL,
    message     TEXT NOT NULL,
    opened_at   TEXT NOT NULL,
    resolved_at TEXT,
    dismissed   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_alert_open ON alerts(resolved_at);

-- weekly LLM-written cat reports
CREATE TABLE IF NOT EXISTS reports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    week_start  TEXT NOT NULL,     -- local date (Mon) the report covers
    created_at  TEXT NOT NULL,
    body        TEXT NOT NULL,
    stats_json  TEXT NOT NULL,
    model       TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def to_utc_iso(dt) -> str:
    """Normalize a datetime/date from pylitterbot to a UTC ISO string."""
    if not isinstance(dt, datetime):  # plain date
        dt = datetime(dt.year, dt.month, dt.day)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def db():
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# columns added after the first release; ALTER is a no-op if they already exist
MIGRATIONS = [
    "ALTER TABLE visits ADD COLUMN duration_s REAL",  # NULL = not computed yet, -1 = unknown
    "ALTER TABLE robots ADD COLUMN wait_minutes INTEGER",
]


def init() -> None:
    with db() as c:
        c.executescript(SCHEMA)
        for stmt in MIGRATIONS:
            try:
                c.execute(stmt)
            except sqlite3.OperationalError:
                pass  # column already there


def get_meta(key: str, default: str | None = None) -> str | None:
    with db() as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_meta(key: str, value: str) -> None:
    with db() as c:
        c.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

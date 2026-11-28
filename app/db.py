"""SQLite 连接与建表。

数据库文件路径由环境变量 ``TIMING_DB_PATH`` 指定，默认 ``timing.db``，
因此重启进程后成绩、过线记录与离场记录都从磁盘恢复。
"""

from __future__ import annotations

import os
import sqlite3

DEFAULT_DB_PATH = "timing.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    gun_at_ms     INTEGER NOT NULL,
    required_laps INTEGER NOT NULL,
    min_lap_ms    INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS readings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    bib          INTEGER NOT NULL,
    ts_ms        INTEGER NOT NULL,
    created_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_readings_bib_ts
    ON readings (bib, ts_ms, id);

CREATE TABLE IF NOT EXISTS results (
    bib          INTEGER PRIMARY KEY,
    laps         INTEGER NOT NULL,
    last_ts_ms   INTEGER,
    finish_ms    INTEGER,
    status       TEXT NOT NULL CHECK (status IN ('active', 'finished', 'review')),
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS departures (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    bib             INTEGER NOT NULL,
    confirmed_at_ms INTEGER NOT NULL,
    reason          TEXT NOT NULL DEFAULT 'finish'
);
CREATE INDEX IF NOT EXISTS idx_departures_bib
    ON departures (bib, id);

-- 颁奖台：奖项设置（按 priority 表示优先顺序）、每项有资格号码、已发奖牌。
CREATE TABLE IF NOT EXISTS awards (
    code     TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    priority INTEGER NOT NULL UNIQUE,
    quota    INTEGER NOT NULL CHECK (quota >= 1)
);

CREATE TABLE IF NOT EXISTS award_eligibility (
    award_code TEXT NOT NULL REFERENCES awards(code) ON DELETE CASCADE,
    bib        INTEGER NOT NULL,
    PRIMARY KEY (award_code, bib)
);

CREATE TABLE IF NOT EXISTS medal_issues (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    award_code   TEXT NOT NULL REFERENCES awards(code),
    bib          INTEGER NOT NULL,
    finish_ms    INTEGER NOT NULL,
    issued_at_ms INTEGER NOT NULL,
    UNIQUE (award_code, bib)
);
CREATE INDEX IF NOT EXISTS idx_medal_issues_bib
    ON medal_issues (bib, id);
"""


def db_path() -> str:
    return os.environ.get("TIMING_DB_PATH", DEFAULT_DB_PATH)


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # busy_timeout 先设，避免切换/确认 WAL 时与其他写事务互等。
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()

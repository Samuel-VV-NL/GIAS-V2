# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Metrics store (#125): one SQLite file for usage and resource records.

Framework-neutral: no UI imports, so any frontend (Shiny now, something else
later) writes the same records. Swapping SQLite for Postgres touches only
this file.

Path: $GIAS_METRICS_DB, else <project root>/metrics/gias_metrics.sqlite. Keep it
outside cache/: cache cleanup deletes whole folders there.

Several app processes may write at once (deploy/compose.yaml runs two). WAL
plus a busy timeout handles that on a local disk, not on a network file system.

Writes never raise: a monitoring failure is logged and the run goes on.
"""

import logging
import os
import sqlite3
import threading
from pathlib import Path

from core.utils.config_loader import get_project_root

logger = logging.getLogger(__name__)

BUSY_TIMEOUT_S = 30

# One entry per schema version (PRAGMA user_version = index + 1). A schema
# change appends an entry; never edit one that has shipped.
MIGRATIONS: list[tuple[str, ...]] = [
    (  # 1 (#125): one row per run (= one background job)
        """
        CREATE TABLE runs (
            run_id       TEXT PRIMARY KEY,
            session_id   TEXT NOT NULL,  -- workspace id (gias_cid): random, no link to a person
            user_id      TEXT,           -- NULL until accounts (#76)
            kind         TEXT NOT NULL,  -- job kind: species_search, report, ...
            species      TEXT,
            universal_id TEXT,
            host         TEXT,           -- app process host name (one per container)
            started_at   TEXT NOT NULL,  -- UTC, ISO 8601
            ended_at     TEXT,
            status       TEXT NOT NULL   -- running | done | failed | cancelled
        )
        """,
        "CREATE INDEX runs_started_at ON runs (started_at)",
    ),
    (  # 2 (#75): one row per Mistral call (chat, OCR, embeddings). Tokens, never money:
       # cost comes from core/config/model_prices.json at query time.
        """
        CREATE TABLE llm_calls (
            id              INTEGER PRIMARY KEY,
            run_id          TEXT,           -- NULL when called outside a job
            session_id      TEXT NOT NULL,  -- workspace id: links every call to an account (#76)
            ts              TEXT NOT NULL,  -- UTC, ISO 8601
            agent           TEXT NOT NULL,  -- agents.json name, or 'ocr' / 'embeddings'
            model_requested TEXT,           -- as configured, often a '-latest' alias
            model_served    TEXT,           -- as Mistral reports it
            input_tokens    INTEGER,
            output_tokens   INTEGER,
            cached_tokens   INTEGER,        -- part of input_tokens
            pages           INTEGER,        -- OCR only (billed per page)
            latency_ms      INTEGER NOT NULL,
            finish_reason   TEXT,
            error           TEXT            -- exception class name; no message, no prompt
        )
        """,
        "CREATE INDEX llm_calls_run ON llm_calls (run_id)",
        "CREATE INDEX llm_calls_session_ts ON llm_calls (session_id, ts)",
    ),
    (  # 3 (#67): compute. Process-wide values: one app process serves many runs at
       # once, so they are exact for a run only when no other run overlapped it.
        "ALTER TABLE runs ADD COLUMN process_cpu_s REAL",       # process CPU seconds during the run
        "ALTER TABLE runs ADD COLUMN process_rss_start_mb REAL",  # process memory (RSS) at start
        "ALTER TABLE runs ADD COLUMN process_rss_end_mb REAL",
        "ALTER TABLE runs ADD COLUMN process_rss_peak_mb REAL",   # highest RSS seen (5 s samples)
        """
        CREATE TABLE process_samples (  -- one row per app process per minute
            ts          TEXT NOT NULL,     -- UTC, ISO 8601
            host        TEXT NOT NULL,
            pid         INTEGER NOT NULL,
            rss_mb      REAL,              -- NULL off Linux
            cpu_s       REAL NOT NULL,     -- process CPU seconds since it started
            threads     INTEGER NOT NULL,
            active_runs INTEGER NOT NULL
        )
        """,
        "CREATE INDEX process_samples_ts ON process_samples (ts)",
    ),
    (  # 4 (#66): one row per external HTTP request. Path only: query strings
       # carry search terms and some API keys.
        """
        CREATE TABLE http_calls (
            id            INTEGER PRIMARY KEY,
            run_id        TEXT,
            session_id    TEXT NOT NULL,
            ts            TEXT NOT NULL,
            source        TEXT NOT NULL,   -- GBIF, WRiMS, Tavily, ... ('other' if unknown)
            host          TEXT NOT NULL,
            method        TEXT NOT NULL,
            endpoint_path TEXT NOT NULL,
            status_code   INTEGER,         -- NULL when no response arrived
            latency_ms    INTEGER NOT NULL,
            bytes_in      INTEGER,         -- NULL when unknown (streamed without Content-Length)
            retries       INTEGER,
            credits       REAL,            -- paid provider credits (Tavily, SerpAPI); NULL = not billed
            error         TEXT             -- exception class name
        )
        """,
        "CREATE INDEX http_calls_run ON http_calls (run_id)",
        "CREATE INDEX http_calls_ts ON http_calls (ts)",
    ),
]

_migrated_lock = threading.Lock()
_migrated: set[Path] = set()  # databases this process has brought up to date


def db_path() -> Path:
    return Path(os.environ.get("GIAS_METRICS_DB") or get_project_root() / "metrics" / "gias_metrics.sqlite")


def execute(sql: str, params: tuple = ()) -> None:
    """Run one write statement in its own transaction. Logs instead of raising."""
    try:
        con = _connect()
        try:
            with con:
                con.execute(sql, params)
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Metrics write failed (%s): %s", db_path(), exc)


def read_rows(sql: str, params: tuple = ()) -> list[dict]:
    """Run one read query; rows as dicts. Unlike writes, errors raise: a reader
    (the admin view) should show that it failed, not empty numbers."""
    con = _connect()
    try:
        con.row_factory = sqlite3.Row
        return [dict(row) for row in con.execute(sql, params)]
    finally:
        con.close()


def _connect() -> sqlite3.Connection:
    return connect(db_path(), MIGRATIONS)


def connect(path: Path, migrations: list[tuple[str, ...]]) -> sqlite3.Connection:
    """Open the SQLite file at `path`, bringing its schema up to `migrations`
    once per process. Shared with the accounts store (#90), which keeps its own
    file and migration list."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S)
    try:
        with _migrated_lock:
            if path not in _migrated:
                _migrate(con, migrations)
                _migrated.add(path)
    except BaseException:
        con.close()
        raise
    return con


def _migrate(con: sqlite3.Connection, migrations: list[tuple[str, ...]]) -> None:
    """Apply missing migrations. BEGIN IMMEDIATE takes the write lock first, so
    two processes starting at once do not both create the same table."""
    con.execute("PRAGMA journal_mode=WAL")  # stored in the file; must run outside a transaction
    con.isolation_level = None  # manual transaction control below
    con.execute("BEGIN IMMEDIATE")
    try:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        for number, statements in enumerate(migrations[version:], start=version + 1):
            for statement in statements:
                con.execute(statement)
            con.execute(f"PRAGMA user_version = {number}")
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    finally:
        con.isolation_level = ""  # back to the default, for `with con:` in execute()

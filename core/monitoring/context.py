# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Run context (#125): which run the code running now belongs to.

A run is one background job (shiny_app/jobs.py). The runner records its start
and end here and sets the run id; code inside the job reads current_run_id()
to tag its own records (LLM calls #75, HTTP calls #127, ...).

The run id is a ContextVar, like the workspace id in session_context: a thread
pool inside a job must submit with copy_context().run to carry it.
"""

import socket
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Optional

from core.monitoring import compute, store

_run_id: ContextVar[Optional[str]] = ContextVar("gias_run_id", default=None)


def current_run_id() -> Optional[str]:
    return _run_id.get()


def run_with_id(run_id: str, fn, *args, **kwargs):
    """Call fn with current_run_id() returning run_id for its duration."""
    token = _run_id.set(run_id)
    try:
        return fn(*args, **kwargs)
    finally:
        _run_id.reset(token)


def start_run(run_id: str, kind: str, session_id: str,
              species: Optional[str] = None, universal_id: Optional[str] = None) -> None:
    store.execute(
        "INSERT INTO runs (run_id, session_id, kind, species, universal_id, host, started_at, status)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 'running')",
        (run_id, session_id, kind, species, universal_id, socket.gethostname(), utc_now()),
    )
    compute.begin(run_id)


def end_run(run_id: str, status: str,
            species: Optional[str] = None, universal_id: Optional[str] = None) -> None:
    """Close the run with its process CPU and memory (#67). A species given here
    replaces the one recorded at start (a search only knows the accepted name once it is done)."""
    usage = compute.finish(run_id)
    store.execute(
        "UPDATE runs SET ended_at = ?, status = ?,"
        " species = COALESCE(?, species), universal_id = COALESCE(?, universal_id),"
        " process_cpu_s = ?, process_rss_start_mb = ?, process_rss_end_mb = ?, process_rss_peak_mb = ?"
        " WHERE run_id = ?",
        (utc_now(), status, species, universal_id, usage.get("process_cpu_s"), usage.get("process_rss_start_mb"),
         usage.get("process_rss_end_mb"), usage.get("process_rss_peak_mb"), run_id),
    )


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

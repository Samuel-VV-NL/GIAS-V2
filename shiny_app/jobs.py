# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Workspace job runner (#105). Framework-neutral: no Shiny imports.

Jobs belong to a workspace, not to a browser session, so a refresh, a second
tab or (later) a login sees the same job. Rules:
  - Workers only write to the store, under its lock. Frontends read snapshots.
  - Frontends subscribe per workspace and get a plain notify() call, from the
    worker thread, whenever a job of that workspace changes.
  - When the last subscriber of a workspace leaves, its active jobs are stopped
    after `grace_seconds` unless someone subscribes again (D7 in the wiki's
    Shiny Port Plan). A refresh is a new session, so the grace must outlast it.
  - A job function gets one `update(**progress)` callable. It merges progress,
    notifies, and is the job's cancel point: it raises JobCancelled once the
    stop flag is set.
  - Each job that starts is one monitoring run (#125): run id = job id.
"""

import copy
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from core.monitoring import end_run, run_with_id, start_run
from core.utils.session_context import run_in_workspace

logger = logging.getLogger(__name__)

ACTIVE = ("queued", "running")


class JobCancelled(Exception):
    """Raised by update() once the job's stop flag is set."""


@dataclass
class Job:
    id: str
    workspace_id: str
    kind: str
    status: str = "queued"  # queued | running | done | failed | cancelled
    progress: dict = field(default_factory=dict)
    result: Any = None
    error: str = ""
    stop: threading.Event = field(default_factory=threading.Event)


class JobRunner:
    def __init__(self, max_workers: int = 4, per_workspace: int = 1, grace_seconds: float = 600,
                 describe: Callable[[str], dict] | None = None):
        """`describe(workspace_id)` gives the workspace's current {species,
        universal_id} for the monitoring record of its jobs."""
        # One pool for the whole app; the per-workspace cap keeps one user from
        # taking every worker.
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="gias-job")
        self._per_workspace = per_workspace
        self._grace_seconds = grace_seconds
        self._describe = describe
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._subscribers: dict[str, set[Callable[[], None]]] = {}
        self._stop_timers: dict[str, threading.Timer] = {}

    # ── Jobs ────────────────────────────────────────────────────────────────

    def start(self, workspace_id: str, kind: str, fn: Callable[[Callable[..., None]], Any],
              species: str | None = None) -> Job:
        """Queue fn(update) for workspace_id.

        `species`: what the job works on, when it is not yet the workspace's
        selection (a new search); otherwise the selection is recorded.

        Raises RuntimeError if this kind already runs in the workspace, or at the
        workspace cap."""
        with self._lock:
            active = [j for j in self._jobs.values() if j.workspace_id == workspace_id and j.status in ACTIVE]
            if any(j.kind == kind for j in active):
                raise RuntimeError("This job is already running in this workspace.")
            if len(active) >= self._per_workspace:
                raise RuntimeError("This workspace already runs its maximum number of jobs.")
            job = Job(id=uuid.uuid4().hex, workspace_id=workspace_id, kind=kind)
            self._jobs[job.id] = job
        self.notify(workspace_id)
        self._pool.submit(self._run, job, fn, species)
        return job

    def cancel(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is not None:
            job.stop.set()

    def recent(self, workspace_id: str) -> list[Job]:
        """Light snapshots (status, result, error; no progress) of the workspace's jobs."""
        with self._lock:
            return [replace(j, progress={}) for j in self._jobs.values() if j.workspace_id == workspace_id]

    def latest(self, workspace_id: str, kind: str) -> Job | None:
        """Snapshot of the newest job of this kind in the workspace."""
        with self._lock:
            for job in reversed(list(self._jobs.values())):
                if job.workspace_id == workspace_id and job.kind == kind:
                    return replace(job, progress=copy.deepcopy(job.progress))
        return None

    def shutdown(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
            timers = list(self._stop_timers.values())
        for job in jobs:
            job.stop.set()
        for timer in timers:
            timer.cancel()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _run(self, job: Job, fn, species: str | None) -> None:
        def update(**progress) -> None:
            if job.stop.is_set():
                raise JobCancelled()
            with self._lock:
                job.progress.update(progress)
            self.notify(job.workspace_id)

        result, error, status = None, "", "done"
        if job.stop.is_set():
            status = "cancelled"
        else:
            self._set(job, status="running")
            subject = {"species": species} if species else self._subject(job.workspace_id)
            # "extract:<source id>" → "extract": the kind, without what it ran on.
            start_run(job.id, job.kind.split(":")[0], job.workspace_id, **subject)
            try:
                result = run_in_workspace(job.workspace_id, run_with_id, job.id, fn, update)
            except JobCancelled:
                pass
            except Exception as exc:  # the job's own failure, shown to the user
                error, status = str(exc), "failed"
            # Backend code may swallow JobCancelled (the species pipeline catches
            # every exception), so the stop flag decides, not the exception.
            if job.stop.is_set():
                result, error, status = None, "", "cancelled"
            # A finished search has made its species the selection: record that name.
            end_run(job.id, status, **(self._subject(job.workspace_id) if status == "done" else {}))
        self._set(job, status=status, result=result, error=error)

    def _subject(self, workspace_id: str) -> dict:
        """The workspace's {species, universal_id} for the run record; {} if unknown."""
        if self._describe is None:
            return {}
        try:
            return self._describe(workspace_id)
        except Exception as exc:  # monitoring must never fail the job
            logger.warning("Could not describe workspace %s for monitoring: %s", workspace_id, exc)
            return {}

    def _set(self, job: Job, **changes) -> None:
        with self._lock:
            for name, value in changes.items():
                setattr(job, name, value)
        self.notify(job.workspace_id)

    # ── Subscribers ─────────────────────────────────────────────────────────

    def subscribe(self, workspace_id: str, notify: Callable[[], None]) -> Callable[[], None]:
        """Register notify for workspace_id; returns the unsubscribe function."""
        with self._lock:
            self._subscribers.setdefault(workspace_id, set()).add(notify)
            timer = self._stop_timers.pop(workspace_id, None)
        if timer is not None:
            timer.cancel()

        def unsubscribe() -> None:
            with self._lock:
                subscribers = self._subscribers.get(workspace_id, set())
                subscribers.discard(notify)
                if subscribers or workspace_id in self._stop_timers:
                    return
                timer = threading.Timer(self._grace_seconds, self._stop_unwatched, args=(workspace_id,))
                timer.daemon = True
                self._stop_timers[workspace_id] = timer
            timer.start()

        return unsubscribe

    def _stop_unwatched(self, workspace_id: str) -> None:
        with self._lock:
            self._stop_timers.pop(workspace_id, None)
            if self._subscribers.get(workspace_id):
                return
            jobs = [j for j in self._jobs.values() if j.workspace_id == workspace_id and j.status in ACTIVE]
        for job in jobs:
            job.stop.set()

    def notify(self, workspace_id: str) -> None:
        with self._lock:
            subscribers = list(self._subscribers.get(workspace_id, ()))
        for notify in subscribers:
            notify()

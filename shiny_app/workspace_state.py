# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Per-workspace state store (#105). Framework-neutral: no Shiny imports.

Holds the workspace's routing state (selected species, its universal id,
synonyms searched, ...) under the same key names the Streamlit session used.
It is saved in the workspace's cache folder, so a refresh, a second tab, a
server restart or (later) a login sees the same state.

Changes are announced through `on_change(workspace_id)`; the app passes
JobRunner.notify, so a session has one subscription for jobs and state.
Two tabs writing at once: last write wins until D6 (one writer per
workspace) is decided.
"""

import json
import threading
from pathlib import Path
from typing import Any, Callable

from core.utils.json_io import write_json_atomic
from core.utils.session_context import get_session_cache_base, run_in_workspace

FILENAME = "shiny_workspace.json"


class WorkspaceState:
    def __init__(self, on_change: Callable[[str], None]):
        self._on_change = on_change
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}

    def get(self, workspace_id: str) -> dict[str, Any]:
        """A copy of the workspace's state ({} for a new workspace)."""
        with self._lock:
            return dict(self._load(workspace_id))

    def update(self, workspace_id: str, **changes: Any) -> None:
        with self._lock:
            state = self._load(workspace_id)
            state.update(changes)
            write_json_atomic(self._path(workspace_id), state)
        self._on_change(workspace_id)

    def _load(self, workspace_id: str) -> dict[str, Any]:
        """Cached state, read from disk on first use. Caller holds the lock."""
        if workspace_id not in self._states:
            path = self._path(workspace_id)
            self._states[workspace_id] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return self._states[workspace_id]

    @staticmethod
    def _path(workspace_id: str) -> Path:
        return run_in_workspace(workspace_id, get_session_cache_base) / FILENAME

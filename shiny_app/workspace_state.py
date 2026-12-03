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

import copy
import json
import threading
from pathlib import Path
from typing import Any, Callable

from core.utils.json_io import write_json_atomic
from core.utils.session_context import get_session_cache_base, run_in_workspace

FILENAME = "shiny_workspace.json"


class WorkspaceState:
    """One JSON file per workspace, or one `section` of it.

    With `section`, the store owns only data[section] and keeps the file's
    other sections as they are on disk; that is how the Shiny app shares the
    Streamlit workspace_snapshot.json ("routing", "research_state")."""

    def __init__(self, on_change: Callable[[str], None], filename: str = FILENAME, section: str | None = None,
                 serialize: Callable[[dict[str, Any], Path], dict[str, Any]] | None = None):
        """`serialize(state, folder)` turns the state into its stored form before
        each save (e.g. PDF bytes to files); the stored form is also what stays
        in memory."""
        self._on_change = on_change
        self._filename = filename
        self._section = section
        self._serialize = serialize
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}

    def get(self, workspace_id: str) -> dict[str, Any]:
        """A deep copy of the workspace's state ({} if none).

        Deep, because mutate() edits nested values in place: a shallow copy held
        by a session would change with them and hide every change from it."""
        with self._lock:
            return copy.deepcopy(self._load(workspace_id))

    def update(self, workspace_id: str, **changes: Any) -> None:
        self.mutate(workspace_id, lambda state: state.update(changes))

    def mutate(self, workspace_id: str, change: Callable[[dict[str, Any]], Any]) -> Any:
        """Apply change(state) in place under the lock, save, announce; returns its result.

        For read-modify-write from several threads (e.g. sources arriving from
        parallel API searches), so no update is lost."""
        with self._lock:
            state = self._load(workspace_id)
            result = change(state)
            path = self._path(workspace_id)
            if self._serialize:
                state = self._states[workspace_id] = self._serialize(state, path.parent)
            if self._section:
                data = self._read(path)
                data[self._section] = state
            else:
                data = state
            write_json_atomic(path, data)
        self._on_change(workspace_id)
        return result

    def _load(self, workspace_id: str) -> dict[str, Any]:
        """Cached state, read from disk on first use. Caller holds the lock."""
        if workspace_id not in self._states:
            data = self._read(self._path(workspace_id))
            self._states[workspace_id] = data.get(self._section) or {} if self._section else data
        return self._states[workspace_id]

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def _path(self, workspace_id: str) -> Path:
        return run_in_workspace(workspace_id, get_session_cache_base) / self._filename

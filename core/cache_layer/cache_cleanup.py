#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Cache Cleanup Utility
Provides functions to clear session-isolated cache data.
"""

import json
import shutil
import threading
import time
from pathlib import Path
from typing import Optional

from core.accounts import owned_workspaces
from core.utils.session_context import get_session_id
from core.utils.cache_manager import get_cache_manager
from core.utils.json_io import write_json_atomic

# Guard: GC thread is started at most once per process lifetime.
_GC_STARTED = False
_GC_LOCK = threading.Lock()


def clear_session_cache(session_id: Optional[str] = None) -> None:
    """
    Clear cache for current session only (multi-user safe).

    This is the recommended way to clear cache in multi-user environments.
    Only removes data for the specified session, leaving other users' data intact.

    The 'default' session (used by CLI scripts and test runners outside a
    workspace job) is never cleared, matching the protection
    already in the GC worker.

    Args:
        session_id: Session ID to clear. If None, uses the current workspace.

    Example:
        >>> # Clear current user's cache
        >>> clear_session_cache()

        >>> # Clear specific session's cache
        >>> clear_session_cache("abc123def456")
    """
    if session_id is None:
        session_id = get_session_id()

    # Never clear the 'default' session — it is used by CLI scripts and test
    # runners that fall back to this ID outside a workspace job; wiping it
    # would destroy test data.
    if session_id == 'default':
        print(f"Skipping cache clear for 'default' session (CLI/test context)")
        return

    # Get session cache base directory using cache_manager
    cache = get_cache_manager(session_id)
    session_dir = cache.cache_base

    if session_dir.exists():
        try:
            shutil.rmtree(session_dir)
            print(f"✓ Cleared cache for session: {session_id}")
        except Exception as e:
            print(f"✗ Error clearing session cache for {session_id}: {e}")
    else:
        print(f"No cache found for session: {session_id}")


def _gc_worker(cache_base: Path, ttl_minutes: int, interval_minutes: int) -> None:
    """Background daemon: every interval_minutes, remove stale session folders
    (see _sweep). Runs forever as a daemon thread."""
    while True:
        time.sleep(interval_minutes * 60)
        _sweep(cache_base, ttl_minutes)


def _sweep(cache_base: Path, ttl_minutes: int) -> None:
    """
    Remove stale guest session folders once.

    A session folder is stale when its .last_active file has not been touched
    for longer than ttl_minutes. Folders named 'default' are never expired
    (CLI / test usage), nor are workspaces an account owns (#93): they are kept
    until a retention rule is decided (#28 D4). If the accounts store cannot be
    read, the whole pass is skipped: deleting on an error would lose users' work.
    """
    try:
        if not cache_base.exists():
            return
        try:
            owned = owned_workspaces()
        except Exception as e:
            print(f"GC: skipped, accounts store unreadable: {e}")
            return
        cutoff = time.time() - ttl_minutes * 60
        for session_dir in cache_base.iterdir():
            if not session_dir.is_dir():
                continue
            if session_dir.name == 'default' or session_dir.name in owned:
                continue
            last_active_file = session_dir / '.last_active'
            mtime = (
                last_active_file.stat().st_mtime
                if last_active_file.exists()
                else session_dir.stat().st_mtime
            )
            if mtime < cutoff:
                try:
                    shutil.rmtree(session_dir)
                    print(f"GC: removed stale session cache {session_dir.name}")
                except Exception as e:
                    print(f"GC: error removing {session_dir.name}: {e}")
    except Exception as e:
        print(f"GC: scan error: {e}")


def start_session_gc(
    cache_base: Optional[Path] = None,
    ttl_minutes: int = 30,
    interval_minutes: int = 5,
) -> None:
    """
    Start the background GC daemon thread (at most once per process).

    Safe to call more than once — the global guard ensures
    only one thread is ever started. Subsequent calls are no-ops.

    Args:
        cache_base: Root cache directory to scan. Defaults to project-root/cache.
        ttl_minutes: Minutes of inactivity before a session folder is deleted.
        interval_minutes: How often the GC wakes up to scan.
    """
    global _GC_STARTED
    with _GC_LOCK:
        if _GC_STARTED:
            return
        if cache_base is None:
            from core.utils.config_loader import get_project_root
            cache_base = get_project_root() / 'cache'
        t = threading.Thread(
            target=_gc_worker,
            args=(cache_base, ttl_minutes, interval_minutes),
            daemon=True,
            name="session-cache-gc",
        )
        t.start()
        _GC_STARTED = True


def delete_source_cache(
    source_id: str,
    universal_id: str,
    session_id: Optional[str] = None,
) -> None:
    """
    Delete all extracted cache files for a single source.

    Removes every folder under extracted_data/{universal_id}/ whose name
    starts with {source_id}_, and removes the source's entry from
    sources_metadata.json.

    Args:
        source_id: Source identifier, e.g. 'manual_a25230d6'
        universal_id: Universal species ID, e.g. '20260409_151337_procambarus_clarkii'
        session_id: Explicit session ID. If None, uses the current workspace.
    """
    cache = get_cache_manager(session_id)
    extracted_dir = cache.cache_base / 'extracted_data' / universal_id

    if not extracted_dir.exists():
        return

    prefix = source_id + '_'
    for entry in extracted_dir.iterdir():
        if entry.is_dir() and entry.name.startswith(prefix):
            try:
                shutil.rmtree(entry)
                print(f"Deleted cache folder: {entry.name}")
            except Exception as e:
                print(f"Error deleting cache folder {entry.name}: {e}")

    # Remove source entry from sources_metadata.json
    metadata_path = extracted_dir / 'sources_metadata.json'
    if metadata_path.exists():
        try:
            with open(metadata_path, encoding='utf-8') as f:
                store = json.load(f)
            if source_id in store:
                del store[source_id]
                write_json_atomic(metadata_path, store)
        except Exception as e:
            print(f"Error updating sources_metadata.json: {e}")

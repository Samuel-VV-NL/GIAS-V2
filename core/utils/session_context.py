#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Workspace-scoped cache paths: each workspace keeps its files in cache/{workspace_id}/.

The Shiny app sets the workspace per job with run_in_workspace(); outside a job
(CLI, tests) the workspace is 'default'.

Usage:
    from core.utils.session_context import get_session_id, get_session_cache_base
    cache_base = get_session_cache_base()  # e.g., Path("cache/<workspace id>")
"""

import re
from contextvars import ContextVar
from pathlib import Path
from typing import Optional
from core.utils.config_loader import get_project_root

# The client token becomes a cache folder name (cache/<token>/) that
# clear_session_cache() deletes with rmtree, so only accept what uuid4().hex
# makes. A URL like ?gias_cid=.. would otherwise point that delete outside cache/.
CLIENT_TOKEN_RE = re.compile(r"[0-9a-f]{32}")

# Workspace id. A workspace, not a browser
# connection, owns the cache folder, so accounts can later map user → workspaces.
# Set per job via run_in_workspace(); threads started with asyncio.to_thread or
# contextvars.copy_context().run inherit it, plain ThreadPoolExecutor.submit does not.
_workspace_id: ContextVar[Optional[str]] = ContextVar("gias_workspace_id", default=None)


def run_in_workspace(workspace_id: str, fn, *args, **kwargs):
    """Call fn with get_session_id() returning workspace_id for its duration."""
    token = _workspace_id.set(workspace_id)
    try:
        return fn(*args, **kwargs)
    finally:
        _workspace_id.reset(token)


def get_session_id() -> str:
    """The workspace id set by run_in_workspace(), or 'default' outside a job (CLI, tests)."""
    return _workspace_id.get() or "default"


def get_session_cache_base(base_cache_dir: Optional[str] = None, create: bool = True) -> Path:
    """
    Get session-specific cache base directory.

    Returns the isolated cache directory for the current session.
    Directory structure: {base_cache_dir}/{session_id}/

    Args:
        base_cache_dir: Optional base cache directory. If None, uses default
                       'cache' directory in project root.
        create: Whether to create the directory if it doesn't exist (default True).
                Pass False when only resolving the path for existence checks.

    Returns:
        Path: Session-specific cache base directory
    """
    # Determine base cache directory
    if base_cache_dir is None:
        # Default: cache/ directory in project root
        base_cache_dir = get_project_root() / 'cache'
    else:
        base_cache_dir = Path(base_cache_dir)

    # Get current session ID
    session_id = get_session_id()

    # Build session-specific cache path
    session_cache = base_cache_dir / session_id

    if create:
        session_cache.mkdir(parents=True, exist_ok=True)

    return session_cache


def get_session_cache_subdirectory(subdirectory: str, base_cache_dir: Optional[str] = None, create: bool = True) -> Path:
    """
    Get a specific subdirectory within the session cache.

    Convenience function for accessing common cache subdirectories like
    'raw_api_data', 'categorized_data', 'extracted_data', 'search_results'.

    Args:
        subdirectory: Name of subdirectory (e.g., 'raw_api_data')
        base_cache_dir: Optional base cache directory
        create: Whether to create the directory if it doesn't exist (default True).
                Pass False when only checking for file existence to avoid creating
                empty 'default' session folders.

    Returns:
        Path: Session-specific subdirectory path (created if doesn't exist and create=True)

    Examples:
        >>> raw_data_dir = get_session_cache_subdirectory('raw_api_data')
        >>> raw_data_dir
        Path('/path/to/project/cache/abc123/raw_api_data')

        >>> categorized_dir = get_session_cache_subdirectory('categorized_data')
        >>> categorized_dir
        Path('/path/to/project/cache/abc123/categorized_data')
    """
    session_cache = get_session_cache_base(base_cache_dir, create=create)
    subdir_path = session_cache / subdirectory
    if create:
        subdir_path.mkdir(parents=True, exist_ok=True)
    return subdir_path

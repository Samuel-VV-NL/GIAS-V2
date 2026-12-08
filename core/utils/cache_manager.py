#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Centralized Cache Manager for Session-Isolated Multi-User Access

This module provides a single point of control for all cache operations.
All cache paths are session-aware by default.

Usage:
    from core.utils.cache_manager import CacheManager

    cache = CacheManager()
    raw_data_dir = cache.raw_api_data_dir()
    categorized_dir = cache.categorized_data_dir()
"""

from pathlib import Path
from typing import Optional
from core.utils.session_context import get_session_id, get_session_cache_base


class CacheManager:
    """
    Centralized cache path manager with session isolation.

    All paths are session-aware by default. This ensures multiple users
    can access GIAS simultaneously without cache conflicts.
    """

    def __init__(self, session_id: Optional[str] = None):
        """
        Initialize cache manager.

        Args:
            session_id: Optional session ID. If None, uses the current workspace.
        """
        self._session_id = session_id
        self._cache_base = None

    @property
    def session_id(self) -> str:
        """Get current session ID."""
        if self._session_id is None:
            self._session_id = get_session_id()
        return self._session_id

    @property
    def cache_base(self) -> Path:
        """Get session-specific cache base directory."""
        if self._cache_base is None:
            if self._session_id is not None:
                # Session ID was explicitly provided (e.g. captured on main thread before
                # dispatching to a background worker). Build the path directly so we never
                # call get_session_cache_base() — which would lose the ID by calling
                # get_session_id() from a thread that did not inherit the workspace id.
                from core.utils.config_loader import get_project_root
                base = get_project_root() / 'cache'
                session_cache = base / self._session_id
                session_cache.mkdir(parents=True, exist_ok=True)
                self._cache_base = session_cache
            else:
                self._cache_base = get_session_cache_base()
        return self._cache_base

    def raw_api_data_dir(self) -> Path:
        """Get session-specific raw API data directory."""
        path = self.cache_base / 'raw_api_data'
        path.mkdir(parents=True, exist_ok=True)
        return path

    def categorized_data_dir(self) -> Path:
        """Get session-specific categorized data directory."""
        path = self.cache_base / 'categorized_data'
        path.mkdir(parents=True, exist_ok=True)
        return path

    def extracted_data_dir(self) -> Path:
        """Get session-specific extracted data directory."""
        path = self.cache_base / 'extracted_data'
        path.mkdir(parents=True, exist_ok=True)
        return path

    def search_results_dir(self) -> Path:
        """Get session-specific search results directory."""
        path = self.cache_base / 'search_results'
        path.mkdir(parents=True, exist_ok=True)
        return path


    def species_context_dir(self) -> Path:
        """Get session-specific directory for species context data (contextual species examples used in extraction prompts)."""
        path = self.cache_base / 'species_context'
        path.mkdir(parents=True, exist_ok=True)
        return path


def get_cache_manager(session_id: Optional[str] = None) -> CacheManager:
    """
    Get a cache manager for the given (or current) session.

    Args:
        session_id: Optional session ID. If None, uses current session.

    Returns:
        CacheManager instance
    """
    # New instance per call: the workspace can change between calls,
    # so a shared instance would hand one user another user's paths.
    return CacheManager(session_id)


# Convenience functions for direct access
def get_raw_api_data_dir() -> Path:
    """Get session-specific raw API data directory."""
    return get_cache_manager().raw_api_data_dir()


def get_categorized_data_dir() -> Path:
    """Get session-specific categorized data directory."""
    return get_cache_manager().categorized_data_dir()


def get_extracted_data_dir() -> Path:
    """Get session-specific extracted data directory."""
    return get_cache_manager().extracted_data_dir()


def get_search_results_dir() -> Path:
    """Get session-specific search results directory."""
    return get_cache_manager().search_results_dir()

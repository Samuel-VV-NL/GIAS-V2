#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Centralized configuration loader for GIAS project.

Reads API keys from .streamlit/secrets.toml in the project root (see #154).

Usage:
    from core.utils.config_loader import get_api_key, get_project_root

    MISTRAL_API_KEY = get_api_key('MISTRAL_API_KEY')
    project_root = get_project_root()
"""

from pathlib import Path
from typing import Optional
from functools import lru_cache


def get_project_root() -> Path:
    """The GIAS project root: two folders up from this file (core/utils/).

    Anchored on __file__, not the working directory, so a Shiny app started
    from another folder still finds its cache and secrets.
    """
    return Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def _load_secrets() -> dict:
    """API keys from .streamlit/secrets.toml in the project root.

    The file keeps its Streamlit-era path until #154 decides where keys live.
    """
    import toml
    return toml.load(str(get_project_root() / ".streamlit" / "secrets.toml"))


def get_secret(key: str) -> Optional[str]:
    """Get a secret value by key. Returns None if not found."""
    return _load_secrets().get(key)


def get_contact_email() -> str:
    """Return the project contact email used in HTTP User-Agent strings.

    Reads CONTACT_EMAIL from secrets.toml (optional). Falls back to the
    project alias so deployments without the key still send a valid address.
    """
    return get_secret("CONTACT_EMAIL") or "contact@guardias.eu"


def get_api_key(key: str) -> str:
    """
    Get an API key by name, raising if not found.

    Args:
        key: The secret key name (e.g., 'MISTRAL_API_KEY')

    Returns:
        The API key string

    Raises:
        ValueError: If the key is not found in secrets
    """
    value = get_secret(key)
    if not value:
        raise ValueError(f"API key '{key}' not found in .streamlit/secrets.toml")
    return value

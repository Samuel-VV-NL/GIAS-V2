# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Vocabulary tables for the fact memory (#53): database words -> GIAS standard values.

Each table is JSON written once for all species (never per species). A word a
table does not list is returned as unmapped, so tables grow on purpose: the
original word always stays in the evidence record the observation points to.
"""

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional, Tuple

_DIR = Path(__file__).resolve().parent


@lru_cache(maxsize=None)
def table(name: str) -> dict:
    with open(_DIR / f"{name}.json", encoding="utf-8") as f:
        return json.load(f)


def lookup(name: str, section: str, word) -> Tuple[Optional[Any], Optional[str]]:
    """(standard value, unmapped word) from one section of a table.

    (None, None) for an empty or 'not specified' word. The value is whatever the
    table holds: a word (status axes) or a dict of axes (habitat schemes).
    """
    if word is None:
        return None, None
    key = str(word).strip().lower()
    t = table(name)
    if key in t.get("_empty", []):
        return None, None
    value = t[section].get(key)
    return (value, None) if value else (None, str(word).strip())

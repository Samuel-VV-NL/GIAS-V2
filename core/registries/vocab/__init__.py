# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Vocabulary tables (#53, #54): database words and codes -> GIAS standard values.

Each table is JSON written once for all species (never per species). A word a
table does not list is returned as unmapped, so tables grow on purpose: the
original word always stays in the evidence record the observation points to.

Tables: status (origin / establishment / invasiveness words), habitat (each
scheme's habitat terms -> water_body / salinity), place_codes (database place
codes that are not ISO, e.g. EASIN "8B" = Black Sea), water_words (words that
make a name a water body), units (units of paper measurements, #55), tolerance
(how the tolerance marker's answers normalise: variables, roles, settings, #143),
organisms (disease -> agent, broad-group words for interaction partners, #266). `decode_tool` lets an AI
agent read any of them instead of guessing what a code means.
"""

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional, Tuple

from haystack.tools import Tool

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
    words = t[section]  # a dict of word -> value, or a list of words (organisms' group words, #266)
    value = (key if key in words else None) if isinstance(words, list) else words.get(key)
    return (value, None) if value else (None, str(word).strip())


def sections() -> dict:
    """{table: [sections]} for every table in this folder (keys starting with _ are notes)."""
    return {p.stem: [k for k in table(p.stem) if not k.startswith("_")] for p in sorted(_DIR.glob("*.json"))}


def decode(table_name: str, section: str, code: str) -> dict:
    """What a database code or word means, from the tables: the same answer the code paths use."""
    if table_name not in sections() or section not in sections()[table_name]:
        return {"found": False, "error": f"unknown table/section; available: {sections()}"}
    value, miss = lookup(table_name, section, code)
    if value is None:
        return {"found": False, "code": code, "note": "empty or not specified" if miss is None
                else "not in the table: unmapped, do not guess"}
    return {"found": True, "code": code, "table": table_name, "section": section, "meaning": value}


decode_tool = Tool(
    name="decode_code",
    description=("Look up what a database code or word means in GIAS's vocabulary tables, instead of "
                 "guessing. Examples: place_codes/easin/8B -> Black Sea; habitat/iucn/5_1 -> river, "
                 f"freshwater; status/origin/NATURALISED -> introduced. Tables and sections: {sections()}"),
    parameters={"type": "object", "properties": {
        "table_name": {"type": "string", "description": "status, habitat, place_codes, water_words or units"},
        "section": {"type": "string", "description": "Section of that table, e.g. easin, iucn, origin"},
        "code": {"type": "string", "description": "The code or word as the database sent it"}},
        "required": ["table_name", "section", "code"]},
    function=decode,
)

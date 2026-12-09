#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""Helpers shared by the source-finding API modules: result fields (#52), species names in a query (#177)."""

import html
import re
from typing import List, Tuple
from urllib.parse import urlparse


def clean_title(raw: str) -> str:
    """Strip HTML tags and decode entities from API-returned titles."""
    return html.unescape(re.sub(r"<[^>]+>", "", raw or "")).strip()


def extract_domain(url: str) -> str:
    """Host of a result URL without a leading "www.", or "" when unparseable."""
    try:
        netloc = urlparse(url).netloc
        return netloc.replace("www.", "") if netloc else ""
    except Exception:
        return ""


# ── Species names in a query (#177) ─────────────────────────────────────────
# A species searched under its accepted name and the synonyms people use: one
# query with the names OR'd, so no extra API calls. names_query writes it;
# the Semantic Scholar and Europe PMC builders read it back with split_names.

_NAMES_GROUP = re.compile(r'^\(\s*("[^"]+"(?:\s+OR\s+"[^"]+")+)\s*\)\s*')


def names_query(names: List[str], search_term: str) -> str:
    """'"Species" term', or '("Species" OR "Synonym") term' when synonyms are in use."""
    quoted = [f'"{n}"' for n in names]
    clause = quoted[0] if len(quoted) == 1 else "(" + " OR ".join(quoted) + ")"
    return f"{clause} {search_term}"


def split_names(raw_query: str) -> Tuple[List[str], str]:
    """The leading names group of a query and the rest:
    '("A" OR "B") x' -> (['"A"', '"B"'], 'x'); no group -> ([], raw_query)."""
    match = _NAMES_GROUP.match(raw_query)
    if not match:
        return [], raw_query
    return re.findall(r'"[^"]+"', match.group(1)), raw_query[match.end():]


def species_label(names: List[str]) -> str:
    """The species as the relevance check reads it: a paper using a synonym is about it too."""
    return names[0] if len(names) == 1 else f"{names[0]} (also published as {', '.join(names[1:])})"

# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Stable ids for sources and facts (#53).

Ids must survive a re-run of the same search: the uuid4 `source_id` of a paper
changes per search, and field names are chosen by the LLM per run, so neither
can be part of an id. Papers are keyed by DOI, then URL, then PDF bytes;
database records by `<db>:<native id>`; facts by their position in the source.
"""

import hashlib
from pathlib import Path
from typing import Optional


def short_hash(text: str, n: int = 10) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:n]


def paper_source_id(doi: Optional[str], url: Optional[str], pdf_path: Optional[Path]) -> str:
    """`doi:` > `url:<sha1>` > `pdf:<sha256>` (manual uploads have a fake URL)."""
    if doi:
        return "doi:" + doi.strip().lower().removeprefix("https://doi.org/")
    if url and not url.startswith("manual_upload://"):
        return "url:" + short_hash(url.strip())
    if pdf_path and pdf_path.is_file():
        return "pdf:" + hashlib.sha256(pdf_path.read_bytes()).hexdigest()[:16]
    # Last resort for an upload whose PDF is gone: the upload name is all we have.
    return "upload:" + short_hash(url or "unknown")


def database_source_id(db: str, native_id) -> str:
    return f"{db.lower()}:{native_id}"


def fact_id(source_type: str, source_id: str, locator: str) -> str:
    """Position-based: the same record or passage gets the same id on every rebuild."""
    prefix = {"database": "db", "literature": "lit", "derived": "der"}[source_type]
    return f"F-{prefix}-{short_hash(source_id + '|' + locator)}"


def observation_id(fact_ids, kind: str, slots: dict) -> str:
    key = "|".join(sorted(fact_ids)) + "|" + kind + "|" + repr(sorted(slots.items()))
    return "O-" + short_hash(key)

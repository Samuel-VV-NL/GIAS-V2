# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Paper input -> evidence records (#53).

One evidence record per extracted passage, kept or removed by the verifier,
read from the extraction files the pipelines already write per source folder
(`extracted_data/{uid}/{source_id}_{slug}/`). When the prepared markdown of the
paper is in the workspace snapshot (both apps keep the prepared document there),
the passage gets exact character offsets in it, which the evidence package
(#57) highlights from.
"""

import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.fact_memory.ids import fact_id, observation_id, paper_source_id, short_hash
from core.services.gazetteer import find_places, place_status

# "<topic>_<YYYYMMDD>_<HHMMSS>_<micro>_extraction.json" and
# "removed_fields_<topic>_<YYYYMMDD>_<HHMMSS>.json"
_KEPT = re.compile(r"^(?P<topic>.+?)_(?P<ts>\d{8}_\d{6}(?:_\d+)?)_extraction\.json$")
_REMOVED = re.compile(r"^removed_fields_(?P<topic>.+?)_(?P<ts>\d{8}_\d{6})\.json$")


def _latest_per_topic(folder: Path, pattern: "re.Pattern") -> Dict[str, Path]:
    """A re-run topic writes a new file; the newest one is the current result."""
    latest: Dict[str, Tuple[str, Path]] = {}
    for path in folder.glob("*.json"):
        m = pattern.match(path.name)
        if m and (m["topic"] not in latest or m["ts"] > latest[m["topic"]][0]):
            latest[m["topic"]] = (m["ts"], path)
    return {topic: path for topic, (_, path) in latest.items()}


def _read(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def quote_offsets(markdown: Optional[str], quote: Optional[str]) -> Optional[Tuple[int, int]]:
    """Exact offsets of the quote in the stored markdown, or None.

    Computed once at build time and stored, so highlighting reads positions and
    never searches. Only an exact match counts: the resolver's normalised text
    (#57 audit) may not occur verbatim, and then no offsets are claimed.
    """
    if not markdown or not quote:
        return None
    start = markdown.find(quote)
    return (start, start + len(quote)) if start >= 0 else None


def _research_values(categorized_dir: Path) -> set:
    """Passage values that reached the knowledge base (merged after user review)."""
    values = set()
    for path in categorized_dir.glob("*.json"):
        fields = _read(path).get("fields") or {}
        for entries in fields.values():
            for e in entries if isinstance(entries, list) else []:
                if isinstance(e, dict) and e.get("is_research_data") and isinstance(e.get("value"), str):
                    values.add(e["value"].strip())
    return values


def _source_record(meta: dict, local_id: str, pdf_dir: Path) -> dict:
    pdf = pdf_dir / f"{local_id}.pdf"
    url = meta.get("source_url") or meta.get("url")
    upload = (url or "").startswith("manual_upload://")
    return {
        "source_id": paper_source_id(meta.get("doi"), url, pdf),
        "source_type": "literature", "label": meta.get("source_title") or meta.get("title"),
        "local_id": local_id, "doi": meta.get("doi"), "url": None if upload else url,
        "authors": meta.get("authors") or [], "year": meta.get("publication_year"),
        "journal": meta.get("journal_name"), "user_upload": upload,
        "upload_name": url.removeprefix("manual_upload://") if upload else None,
        # Nothing about licences is stored by the source finders yet (#57).
        "licence": None, "context": {},
    }


def literature_evidence(extracted_dir: Path, categorized_dir: Path, pdf_dir: Path,
                        markdown_by_id: Dict[str, str]) -> Tuple[list, list]:
    evidence, sources, ids = [], {}, set()
    if not extracted_dir.is_dir():
        return evidence, []
    in_kb = _research_values(categorized_dir)
    sources_meta = {}
    if (extracted_dir / "sources_metadata.json").is_file():
        sources_meta = _read(extracted_dir / "sources_metadata.json")

    for folder in sorted(p for p in extracted_dir.iterdir() if p.is_dir()):
        kept_files = _latest_per_topic(folder, _KEPT)
        removed_files = _latest_per_topic(folder, _REMOVED)
        any_file = next(iter(kept_files.values()), None) or next(iter(removed_files.values()), None)
        if not any_file:
            continue
        meta = _read(any_file).get("metadata") or {}
        local_id = meta.get("source_id") or folder.name.split("_")[0]
        meta = {**sources_meta.get(local_id, {}), **meta}
        src = _source_record(meta, local_id, pdf_dir)
        markdown = markdown_by_id.get(local_id) or None
        src["has_markdown"] = bool(markdown)
        # The same paper re-found under a new uuid is the same source (same DOI).
        src = sources.setdefault(src["source_id"], src)
        if src["local_id"] != local_id:
            # Offsets would point into this copy's markdown, which the package does not show.
            markdown = None

        def add(topic: str, field: str, item: dict, status: str, reason: Optional[str]):
            quote = item.get("source_quote") or item.get("candidate_source_quote")
            page = item.get("pdf_page_index")
            offsets = quote_offsets(markdown, quote)
            # Position, not the LLM-chosen field name: page plus the passage itself.
            locator = f"page {page}" + (f", chars {offsets[0]}-{offsets[1]}" if offsets
                                        else f", quote {short_hash(quote or field)}")
            value = item.get("value")
            fid = fact_id("literature", src["source_id"], f"{topic}|{locator}")
            if fid in ids:  # one passage under two field names (or kept and removed)
                fid = fact_id("literature", src["source_id"], f"{topic}|{locator}|{status}|{field}")
            ids.add(fid)
            evidence.append({
                "fact_id": fid,
                "source_id": src["source_id"], "source_type": "literature", "db": None,
                "found_by_names": [], "also_in_sources": [], "locator": locator,
                "field": field, "field_kind": "content",
                "method": "tool_call_extraction", "topic": topic, "tags": [],
                "value": value, "quote": quote, "page": page,
                "char_start": offsets[0] if offsets else None,
                "char_end": offsets[1] if offsets else None,
                "verdict": item.get("verification_verdict"),
                # Why the extraction picked this passage ("Morphology section | body structure").
                "reasoning": item.get("reasoning"),
                "status": status, "drop_reason": reason,
                "in_knowledge_base": isinstance(value, str) and value.strip() in in_kb,
            })

        for topic, path in sorted(kept_files.items()):
            data = _read(path).get("extracted_data") or {}
            if topic.startswith("context_"):
                # Study location, scale, period: context for the source, not facts.
                src["context"] = {k: v.get("value") for k, v in data.items() if isinstance(v, dict)}
                continue
            for field, item in data.items():
                if isinstance(item, dict):
                    add(topic, field, item, "kept", None)
        for topic, path in sorted(removed_files.items()):
            for field, item in (_read(path).get("removed_fields") or {}).items():
                if isinstance(item, dict):
                    add(topic, field, item, "removed", item.get("removal_reason") or "unverified")
    return evidence, list(sources.values())


def passage_occurrences(evidence: List[dict]) -> List[dict]:
    """Places named in kept paper passages, as derived occurrences (#54).

    Per fact, from every topic: "introduced to Japan in 1927" filed under
    pathways reaches the map too. Code finds and maps each place and reads its
    status from a cue in the same clause; names code cannot settle are marked
    `needs_judge` instead of guessed. The span is relative to the quote.
    """
    out = []
    for rec in evidence:
        if rec["source_type"] != "literature" or rec["status"] != "kept" or not rec.get("quote"):
            continue
        quote = rec["quote"]
        for place in find_places(quote):
            slots = {"country": place["iso2"], "admin1": place["admin1"], "place": place["name"],
                     "place_type": place["type"],
                     "origin": place_status(quote, place["start"], place["end"]),
                     "span": [place["start"], place["end"]]}
            if place["ambiguous"]:
                slots["needs_judge"] = True
            if place["type"] == "water_body":  # a named water body is a placement (#54)
                slots["water_system"], slots["water_type"] = place["name"], place["water_type"]
            elif not place["iso2"]:
                slots["unmapped"] = place["type"].replace("_", " ")
            slots = {k: v for k, v in slots.items() if v is not None}
            out.append({"obs_id": observation_id([rec["fact_id"]], "occurrence", slots),
                        "kind": "occurrence", "fact_ids": [rec["fact_id"]],
                        "source_id": rec["source_id"], "source_type": "derived",
                        "method": "gazetteer", "derived_from": rec["fact_id"], "slots": slots})
    return out

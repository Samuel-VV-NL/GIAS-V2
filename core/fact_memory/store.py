# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Build, store and load the fact memory of one species in one workspace (#53).

The memory is derived: `load_memory` rebuilds it whenever an input file is
newer than the last build, so a search or a merge never has to remember to
update it, and it can never drift from its inputs. Files are replaced
atomically, so a reader never sees half a build.
"""

import json
import os
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional

from core.cache_layer.raw_data_store import RawDataStore
from core.cache_layer.workspace_snapshot import STATE_FILENAME
from core.fact_memory.database import database_evidence, database_observations
from core.fact_memory.field_kinds import FACT_KINDS
from core.fact_memory.literature import literature_evidence, passage_occurrences
from core.fact_memory.tags import apply_tags
from core.utils.json_io import write_json_atomic

FILES = ("evidence.jsonl", "observations.jsonl", "sources.json", "build_log.json")


def memory_dir(workspace: Path, universal_id: str) -> Path:
    return Path(workspace) / "fact_memory" / universal_id


def _inputs(workspace: Path, uid: str) -> Iterable[Path]:
    for sub in ("raw_api_data", "extracted_data", "categorized_data"):
        folder = workspace / sub / uid
        if folder.is_dir():
            yield from (p for p in folder.rglob("*") if p.is_file())
    if (workspace / STATE_FILENAME).is_file():
        yield workspace / STATE_FILENAME
    resolution = _resolution_path(workspace, uid)
    if resolution.is_file():
        yield resolution


def _resolution_path(workspace: Path, uid: str) -> Path:
    return workspace / "species_context" / f"{uid}_species_resolution.json"


def _write_jsonl_atomic(path: Path, rows: List[dict]) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    os.replace(tmp, path)


def _read_jsonl(path: Path) -> List[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def paper_markdown(workspace: Path) -> dict:
    """Prepared paper markdown by source id, from the workspace snapshot.

    The text the extraction read (after OCR, translation and noise stripping),
    so offsets into it point at what was actually quoted.
    """
    path = workspace / STATE_FILENAME
    if not path.is_file():
        return {}
    with open(path, encoding="utf-8") as f:
        sources = ((json.load(f).get("research_state") or {}).get("all_sources") or {})
    out = {}
    for key, source in sources.items():
        document = source.get("document") if isinstance(source, dict) else None
        if isinstance(document, dict) and document.get("markdown_text"):
            out[source.get("id", key)] = document["markdown_text"]
    return out


def latest_runlog(workspace: Path, uid: str) -> List[dict]:
    """Latest line per (name, db): the run log is append-only (#52)."""
    raw = workspace / "raw_api_data"
    if not (raw / uid).is_dir():
        return []
    latest = {}
    for row in RawDataStore(cache_dir=str(raw), universal_id=uid).load_runlog(uid):
        key = (row.get("name"), row.get("db"))
        if key not in latest or str(row.get("ts")) >= str(latest[key].get("ts")):
            latest[key] = row
    return list(latest.values())


def build_memory(workspace: Path, universal_id: str) -> dict:
    """Rebuild both layers from the inputs on disk and write them. Returns the build log."""
    workspace = Path(workspace)
    resolution = {}
    if _resolution_path(workspace, universal_id).is_file():
        with open(_resolution_path(workspace, universal_id), encoding="utf-8") as f:
            resolution = json.load(f)

    raw_dir = workspace / "raw_api_data" / universal_id
    db_evidence, db_sources = (database_evidence(raw_dir, resolution.get("corrected_name"))
                               if raw_dir.is_dir() else ([], []))
    lit_evidence, lit_sources = literature_evidence(
        workspace / "extracted_data" / universal_id,
        workspace / "categorized_data" / universal_id,
        workspace / "research_pdfs",
        paper_markdown(workspace))
    evidence = db_evidence + lit_evidence
    observations = database_observations(db_evidence) + passage_occurrences(lit_evidence)
    apply_tags(evidence, observations)

    counted = Counter(e["fact_id"] for e in evidence)
    for e in db_sources + lit_sources:
        e["n_facts"] = sum(1 for r in evidence if r["source_id"] == e["source_id"]
                           and r["status"] == "kept" and r["field_kind"] in FACT_KINDS)

    log = {
        "universal_id": universal_id,
        "species_name": resolution.get("corrected_name"),
        "built_at": datetime.now().isoformat(timespec="seconds"),
        "n_evidence": len(evidence),
        "duplicate_fact_ids": sorted(k for k, n in counted.items() if n > 1),
        "by_status": dict(Counter(e["status"] for e in evidence)),
        "by_field_kind": dict(Counter(e["field_kind"] for e in evidence)),
        "drop_reasons": dict(Counter(e["drop_reason"] for e in evidence if e["drop_reason"])),
        "observations_by_kind": dict(Counter(o["kind"] for o in observations)),
    }
    out = memory_dir(workspace, universal_id)
    out.mkdir(parents=True, exist_ok=True)
    _write_jsonl_atomic(out / "evidence.jsonl", evidence)
    _write_jsonl_atomic(out / "observations.jsonl", observations)
    write_json_atomic(out / "sources.json", db_sources + lit_sources)
    # Written last: its mtime marks a complete build.
    write_json_atomic(out / "build_log.json", log)
    return log


def _is_stale(workspace: Path, uid: str) -> bool:
    marker = memory_dir(workspace, uid) / "build_log.json"
    if not marker.is_file():
        return True
    built = marker.stat().st_mtime
    return any(p.stat().st_mtime > built for p in _inputs(workspace, uid))


def load_memory(workspace: Path, universal_id: str, rebuild: Optional[bool] = None) -> dict:
    """The memory of one species: evidence, observations, sources, run log, resolution.

    Rebuilds first when an input is newer than the last build (or `rebuild=True`).
    """
    workspace = Path(workspace)
    if rebuild or (rebuild is None and _is_stale(workspace, universal_id)):
        build_memory(workspace, universal_id)
    out = memory_dir(workspace, universal_id)
    with open(out / "sources.json", encoding="utf-8") as f:
        sources = json.load(f)
    with open(out / "build_log.json", encoding="utf-8") as f:
        log = json.load(f)
    resolution = {}
    if _resolution_path(workspace, universal_id).is_file():
        with open(_resolution_path(workspace, universal_id), encoding="utf-8") as f:
            resolution = json.load(f)
    return {
        "evidence": _read_jsonl(out / "evidence.jsonl"),
        "observations": _read_jsonl(out / "observations.jsonl"),
        "sources": sources,
        "build_log": log,
        "runlog": latest_runlog(workspace, universal_id),
        "resolution": resolution,
    }

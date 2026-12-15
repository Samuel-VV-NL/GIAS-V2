# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Build, store and load the fact memory of one species in one workspace (#53).

The memory is derived: `load_memory` rebuilds it whenever its inputs differ
from the last build (a fingerprint of input paths, sizes and mtimes, the paper
markdown and the build code version), so a search, a merge or a deleted
source never has to remember to update it. Builds and reads of one species
in one workspace hold a lock, so a reader in this process never sees half a
build.

Databases switched off in a workspace (#238: GBIF, by the user) are left out
here, on read, so every screen, count, the report and the evidence package
obey the switch without code of their own. Nothing is deleted: the build keeps
every source, and switching back on shows it again. The AI judges read with
`all_sources=True` so their files stay complete.

`load_memory(..., for_sharing=True)` reads it as shared outputs may show it
(#248): the report and the "for sharing" package leave out what a source's
terms do not let GIAS pass on, and say so (`left_out`).
"""

import hashlib
import json
import threading
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List

from core.cache_layer.raw_data_store import RawDataStore
from core.cache_layer.workspace_snapshot import DOC_SUBDIR, STATE_FILENAME, load_document
from core.fact_memory.database import (MAPPING_FILE, apply_place_judgements, apply_topic_judgements,
                                       database_evidence, database_observations)
from core.services import partner_names, topic_judge
from core.services.place_judge import judgements_path, load_judgements
from core.fact_memory.field_kinds import FACT_KINDS
from core.fact_memory.literature import literature_evidence, passage_observations
from core.fact_memory.tags import apply_entity_tags, apply_tags
from core.utils.json_io import write_json_atomic, write_text_atomic

# Bump when the build logic or its tables (field kinds, gazetteer, topic
# mapping) change, so existing memories are rebuilt.
BUILD_VERSION = 27  # 27: the species' own names and non-organisms are no partners (#270); 26: interaction partners named, negations marked (#266); 25: WRiMS records GBIF passes on count once (#249); 24: AquaNIS by AquaNISID (#239)

_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()


def _lock(workspace: Path, uid: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault((str(Path(workspace).resolve()), uid), threading.Lock())


def memory_dir(workspace: Path, universal_id: str) -> Path:
    return Path(workspace) / "fact_memory" / universal_id


def _inputs(workspace: Path, uid: str) -> Iterable[Path]:
    for sub in ("raw_api_data", "extracted_data"):
        folder = workspace / sub / uid
        if folder.is_dir():
            yield from (p for p in folder.rglob("*") if p.is_file())
    resolution = _resolution_path(workspace, uid)
    if resolution.is_file():
        yield resolution
    for path in (judgements_path(workspace, uid), topic_judge.judgements_path(workspace, uid),
                 partner_names.names_path(workspace, uid)):
        if path.is_file():
            yield path
    yield MAPPING_FILE


def _fingerprint(workspace: Path, uid: str, markdown: dict, decisions: dict) -> str:
    """Changes when an input file is added, removed or rewritten, or the paper
    markdown, the user's paper decisions (`paper_decisions`) or the build code
    change. The workspace snapshot is rewritten on every navigation, so only
    what is read from it counts, not its mtime."""
    h = hashlib.sha1(f"v{BUILD_VERSION}".encode())
    h.update(json.dumps(decisions, sort_keys=True, default=sorted).encode())
    for p in sorted(_inputs(workspace, uid)):
        st = p.stat()
        h.update(f"{p}|{st.st_size}|{st.st_mtime_ns}".encode())
    for key in sorted(markdown):
        h.update(key.encode() + hashlib.sha1(markdown[key].encode()).digest())
    return h.hexdigest()


def _resolution_path(workspace: Path, uid: str) -> Path:
    return workspace / "species_context" / f"{uid}_species_resolution.json"


def _write_jsonl_atomic(path: Path, rows: List[dict]) -> None:
    write_text_atomic(path, "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in rows))


def _read_jsonl(path: Path) -> List[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _search_sources(workspace: Path, universal_id: str) -> dict:
    """The papers (`all_sources`) of one search's research state.

    The workspace snapshot holds the current search's research; a search the
    user moved away from keeps its research in research_archive/<universal_id>.json
    (written by research_service.archive_research_for_new_search). Reading only
    the snapshot gave a past search's rebuild no paper texts and no approvals.
    A snapshot state without a universal_id predates that tag (or was just
    cleared for a new search): it is read as before when there is no archive.
    """
    state = {}
    if (workspace / STATE_FILENAME).is_file():
        with open(workspace / STATE_FILENAME, encoding="utf-8") as f:
            state = json.load(f).get("research_state") or {}
    owner = state.get("universal_id")
    if owner != universal_id:
        archive = workspace / "research_archive" / f"{universal_id}.json"
        if archive.is_file():
            with open(archive, encoding="utf-8") as f:
                state = json.load(f)
        elif owner:
            state = {}  # another search's research; this search never had any
    return state.get("all_sources") or {}


def paper_markdown(workspace: Path, universal_id: str) -> dict:
    """Prepared paper markdown by source id, from the search's research state.

    The text the extraction read (after OCR, translation and noise stripping),
    so offsets into it point at what was actually quoted. Read from
    documents/<id>.md, or inline in snapshots saved before #125.
    """
    sources = _search_sources(workspace, universal_id)
    out = {}
    for key, source in sources.items():
        # The text is in documents/<id>.md since #125; older snapshots hold it inline.
        document = load_document(source.get("document"), workspace / DOC_SUBDIR) if isinstance(source, dict) else None
        if document and document.get("markdown_text"):
            out[source.get("id", key)] = document["markdown_text"]
    return out


def paper_decisions(workspace: Path, universal_id: str) -> dict:
    """The user's choices per paper, from the search's research state (`_search_sources`;
    both apps write it; the fact memory no longer infers approval from files):
    - `approvals`: {source id: {topic: unticked fields}} for each merged paper (#148);
    - `restored`: {source id: {topic: removed fields kept anyway}} (#194), merged or not,
      so a kept-anyway passage is drawn as kept before the merge too;
    - `topic_choices`: {source id: {"topic|field": {suggested topic: "added" | "dismissed"}}} (#196).
    Older snapshots saved a set as the string "set()": empty.
    """
    sources = {s.get("id", k): s for k, s in _search_sources(workspace, universal_id).items()
               if isinstance(s, dict)}

    def sets(s: dict, key: str) -> Dict[str, set]:
        return {topic: set(v) for topic, v in (s.get(key) or {}).items() if isinstance(v, list)}
    return {
        "approvals": {sid: sets(s, "rejected_facts") for sid, s in sources.items() if s.get("merged")},
        "restored": {sid: sets(s, "restored_facts") for sid, s in sources.items() if s.get("restored_facts")},
        "topic_choices": {sid: s["topic_choices"] for sid, s in sources.items()
                          if isinstance(s.get("topic_choices"), dict) and s["topic_choices"]},
    }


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


def _mark_summary(evidence: List[dict]) -> dict:
    tagged = [e["ai_marks"] for e in evidence if e.get("ai_marks")]
    return {"passages_tagged": len(tagged), "accepted": sum(m["accepted"] for m in tagged),
            "rejected": dict(Counter(r["reason"] for m in tagged for r in m["rejected"]))}


def _common_names(db_evidence: List[dict], resolution: dict) -> List[str]:
    """The species' common names (#270): every vernacular or common name a database
    sent, in any language, and the search the user typed when it was a common name."""
    out = []
    for e in db_evidence:
        if e["field"] in ("vernacular_names", "common_names"):
            v = e["value"]
            name = (v.get("name") or v.get("Name")) if isinstance(v, dict) else v
            if isinstance(name, str):
                out.append(name)
    if (resolution.get("name_match") or {}).get("category") == "common_name" and resolution.get("original_input"):
        out.append(resolution["original_input"])
    return out


def build_memory(workspace: Path, universal_id: str) -> dict:
    """Rebuild both layers from the inputs on disk and write them. Returns the build log."""
    workspace = Path(workspace)
    with _lock(workspace, universal_id):
        return _build(workspace, universal_id, paper_markdown(workspace, universal_id),
                      paper_decisions(workspace, universal_id))


def _build(workspace: Path, universal_id: str, markdown: dict, decisions: dict) -> dict:
    # Taken before reading: an input written during the build makes the next load rebuild.
    fingerprint = _fingerprint(workspace, universal_id, markdown, decisions)
    resolution = {}
    if _resolution_path(workspace, universal_id).is_file():
        with open(_resolution_path(workspace, universal_id), encoding="utf-8") as f:
            resolution = json.load(f)

    raw_dir = workspace / "raw_api_data" / universal_id
    db_evidence, db_sources = (database_evidence(raw_dir, resolution.get("corrected_name"))
                               if raw_dir.is_dir() else ([], []))
    n_ai_fallback = apply_topic_judgements(db_evidence, topic_judge.load_judgements(workspace, universal_id))
    lit_evidence, lit_sources, repeats = literature_evidence(
        workspace / "extracted_data" / universal_id,
        decisions["approvals"],
        workspace / "research_pdfs",
        markdown,
        decisions["restored"],
        decisions["topic_choices"])
    evidence = db_evidence + lit_evidence
    names = resolution.get("synonym_list") or [resolution.get("corrected_name")]
    observations = database_observations(db_evidence) + passage_observations(
        lit_evidence, lit_sources, names, _common_names(db_evidence, resolution))
    n_judged = apply_place_judgements(observations, load_judgements(workspace, universal_id))
    # Interaction partners: one name per organism, from saved GBIF matches and the crosswalk (#266).
    n_partners = partner_names.apply_partner_names(
        observations, partner_names.load_partner_names(workspace, universal_id))
    apply_tags(evidence, observations)
    apply_entity_tags(evidence, observations)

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
        # Facts read again from another copy of the same paper: skipped, each with its reason (#214).
        "repeated_passages": repeats,
        "by_status": dict(Counter(e["status"] for e in evidence)),
        "by_field_kind": dict(Counter(e["field_kind"] for e in evidence)),
        "drop_reasons": dict(Counter(e["drop_reason"] for e in evidence if e["drop_reason"])),
        "observations_by_kind": dict(Counter(o["kind"] for o in observations)),
        # Facts filed by the AI fallback's saved answers (#148): fields the table does not know.
        "ai_fallback": n_ai_fallback,
        # Occurrences placed by the place judge's saved answers (#54).
        "places_judged": n_judged,
        # Interaction rows whose partner is named otherwise than the paper wrote it (#266).
        "partners_renamed": n_partners,
        # The passage tagger's marks and the tolerance marks (#143) after the code checks (#55): what failed, and why.
        "ai_marks": _mark_summary(lit_evidence),
        "fingerprint": fingerprint,
    }
    out = memory_dir(workspace, universal_id)
    out.mkdir(parents=True, exist_ok=True)
    _write_jsonl_atomic(out / "evidence.jsonl", evidence)
    _write_jsonl_atomic(out / "observations.jsonl", observations)
    write_json_atomic(out / "sources.json", db_sources + lit_sources)
    # Written last: its mtime marks a complete build.
    write_json_atomic(out / "build_log.json", log)
    return log


SWITCH_FILE = "source_switch.json"
SWITCHABLE = ("GBIF",)


def databases_off(workspace: Path) -> List[str]:
    """The databases the user switched off in this workspace (#238); [] by default."""
    path = Path(workspace) / SWITCH_FILE
    if not path.is_file():
        return []
    with open(path, encoding="utf-8") as f:
        return sorted(set(json.load(f).get("off", [])) & set(SWITCHABLE))


def set_database_off(workspace: Path, db: str, off: bool) -> List[str]:
    """Switch one database off (or on again) for this workspace; returns the new list."""
    if db not in SWITCHABLE:
        raise ValueError(f"{db} cannot be switched off")
    now = (set(databases_off(workspace)) | {db}) if off else (set(databases_off(workspace)) - {db})
    write_json_atomic(Path(workspace) / SWITCH_FILE, {"off": sorted(now)})
    return sorted(now)


def _without(memory: dict, off: List[str]) -> dict:
    """The memory as the user sees it: rows of switched-off databases left out.
    Every row of a database source carries its `db`, and observations and the
    run log point to theirs, so nothing of it stays behind. `switched_off`
    names what is left out, for the notes each screen shows."""
    gone = {s["source_id"] for s in memory["sources"] if s.get("db") in off}
    log = dict(memory["build_log"] or {})
    if log:
        log["switched_off"] = off  # the counts above still cover every source
    return {**memory,
            "evidence": [e for e in memory["evidence"] if e.get("db") not in off],
            "observations": [o for o in memory["observations"] if o.get("source_id") not in gone],
            "sources": [s for s in memory["sources"] if s.get("db") not in off],
            "runlog": [r for r in memory["runlog"] if r.get("db") not in off],
            "build_log": log, "switched_off": off}


# IUCN's terms (v3.1, June 2024, #215): only the Red List category is free to
# pass on; every other IUCN value is licensed to the key holder alone. Shared
# outputs keep the category and the identifiers that cite it.
IUCN_LEFT_OUT = "IUCN data other than the Red List category is left out of shared outputs under IUCN's terms."


def shareable(memory: dict) -> dict:
    """The memory as a shared output may show it (#248): IUCN rows other than the
    Red List category, and the observations built on them, are left out, and the
    category row keeps only the category. `left_out` says what is gone, for the
    package README and the report's sources note; [] when nothing was."""
    evidence, gone = [], set()
    for e in memory["evidence"]:
        if e.get("db") != "IUCN" or e["field"] in ("metadata", "species_name"):  # ids, link, version
            evidence.append(e)
        elif e["field"] == "conservation_status" and isinstance(e.get("value"), dict):
            evidence.append({**e, "value": {"iucn_category": e["value"].get("iucn_category")}})
        else:
            gone.add(e["fact_id"])
    return {**memory, "evidence": evidence,
            "observations": [o for o in memory["observations"] if not gone & set(o["fact_ids"])],
            "left_out": [IUCN_LEFT_OUT] if gone else []}


def load_memory(workspace: Path, universal_id: str, rebuild: bool = False, all_sources: bool = False,
                for_sharing: bool = False) -> dict:
    """The memory of one species: evidence, observations, sources, run log, resolution.

    Rebuilds first when the inputs changed since the last build (or `rebuild=True`).
    Leaves out the databases switched off in the workspace unless `all_sources`
    (`switched_off` lists them; [] when none).
    `for_sharing`: as shared outputs may show it (`shareable`, #248).
    """
    workspace = Path(workspace)
    out = memory_dir(workspace, universal_id)
    with _lock(workspace, universal_id):
        log = None
        if (out / "build_log.json").is_file():
            with open(out / "build_log.json", encoding="utf-8") as f:
                log = json.load(f)
        markdown, decisions = paper_markdown(workspace, universal_id), paper_decisions(workspace, universal_id)
        if rebuild or not log or log.get("fingerprint") != _fingerprint(workspace, universal_id, markdown, decisions):
            log = _build(workspace, universal_id, markdown, decisions)
        with open(out / "sources.json", encoding="utf-8") as f:
            sources = json.load(f)
        evidence = _read_jsonl(out / "evidence.jsonl")
        observations = _read_jsonl(out / "observations.jsonl")
    resolution = {}
    if _resolution_path(workspace, universal_id).is_file():
        with open(_resolution_path(workspace, universal_id), encoding="utf-8") as f:
            resolution = json.load(f)
    memory = {
        "evidence": evidence,
        "observations": observations,
        "sources": sources,
        "build_log": log,
        "runlog": latest_runlog(workspace, universal_id),
        "resolution": resolution,
        "switched_off": [],
        "left_out": [],
    }
    off = [] if all_sources else databases_off(workspace)
    memory = _without(memory, off) if off else memory
    return shareable(memory) if for_sharing else memory

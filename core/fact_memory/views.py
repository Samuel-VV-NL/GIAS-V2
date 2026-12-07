# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Overviews read from the fact memory (#56, #59): plain data, no UI.

Each function takes the dict `load_memory` returns and gives rows that the
Shiny views, the PDF report and the evidence package render in their own way.
Counting rule everywhere: a fact is a kept evidence record of kind content or
listing, counted once under its primary topic.
"""

from collections import Counter, defaultdict
from typing import Dict, List

from core.fact_memory.field_kinds import FACT_KINDS

# Report chapters, in report order; metadata and unreviewed fields are not chapters.
NOT_CHAPTERS = ("data_metadata", "needs_review")


def facts(memory: dict) -> List[dict]:
    return [e for e in memory["evidence"] if e["status"] == "kept" and e["field_kind"] in FACT_KINDS]


def source_labels(memory: dict) -> Dict[str, str]:
    labels = {}
    for s in memory["sources"]:
        if s["source_type"] == "database":
            # GBIF under a synonym is its own taxon record: say which name found it.
            labels[s["source_id"]] = f"{s['label']} ({', '.join(s['found_by_names'])})"
        else:
            labels[s["source_id"]] = s.get("label") or s.get("upload_name") or s["source_id"]
    return labels


def key_numbers(memory: dict) -> dict:
    kept = facts(memory)
    lit = [e for e in memory["evidence"] if e["source_type"] == "literature"]
    return {
        "facts": len(kept),
        "database_facts": sum(1 for e in kept if e["source_type"] == "database"),
        "paper_facts": sum(1 for e in kept if e["source_type"] == "literature"),
        "not_facts": sum(1 for e in memory["evidence"] if e["source_type"] == "database"
                         and (e["status"] != "kept" or e["field_kind"] not in FACT_KINDS)),
        "passages_removed": sum(1 for e in lit if e["status"] == "removed"),
        "databases": len({s["db"] for s in memory["sources"] if s["source_type"] == "database"}),
        "papers": sum(1 for s in memory["sources"] if s["source_type"] == "literature"),
        "observations": len(memory["observations"]),
    }


def source_overview(memory: dict) -> List[dict]:
    """Facts per topic: from databases vs from papers (Sam's priority view, #56)."""
    counts = defaultdict(Counter)
    for e in facts(memory):
        if e["topic"] not in NOT_CHAPTERS:
            counts[e["topic"]][e["source_type"]] += 1
    return [{"topic": t, "database": c["database"], "literature": c["literature"]}
            for t, c in sorted(counts.items(), key=lambda kv: -sum(kv[1].values()))]


def synonym_grid(memory: dict) -> dict:
    """Name searched x database: data / no data / error, plus facts each name found (#52, #56).

    `only_this_name` counts facts no other name found: what a synonym added.

    Status comes from the run log; searches made before the run log existed
    show only what the raw files prove (data) and `not logged` otherwise.
    """
    names = list(memory["resolution"].get("synonym_list") or [])
    dbs = sorted({s["db"] for s in memory["sources"] if s["source_type"] == "database"}
                 | {r["db"] for r in memory["runlog"]})
    # Names from the run log and the raw files too: a name that found data is
    # never left out because the resolution file lacks it.
    seen = {n.lower() for n in names}
    for name in [r["name"] for r in memory["runlog"]] + [n for s in memory["sources"] for n in s.get("found_by_names", [])]:
        if name and name.lower() not in seen:
            names.append(name)
            seen.add(name.lower())
    status = {(r["name"].lower(), r["db"]): r["status"] for r in memory["runlog"]}
    n_facts, only = Counter(), Counter()
    for e in facts(memory):
        if e["source_type"] == "database":
            for name in e["found_by_names"]:
                n_facts[(name.lower(), e["db"])] += 1
            if len(e["found_by_names"]) == 1:  # no other name found this record
                only[(e["found_by_names"][0].lower(), e["db"])] += 1
    found = {(n.lower(), s["db"]) for s in memory["sources"] if s["source_type"] == "database"
             for n in s["found_by_names"]}
    rows = []
    for name in names:
        cells = []
        for db in dbs:
            st = status.get((name.lower(), db)) or ("data" if (name.lower(), db) in found else "not logged")
            cells.append({"db": db, "status": st, "facts": n_facts[(name.lower(), db)],
                          "only_this_name": only[(name.lower(), db)]})
        rows.append({"name": name, "cells": cells})
    return {"databases": dbs, "rows": rows, "logged": bool(memory["runlog"])}


def evidence_map(memory: dict) -> List[dict]:
    """Countries by who reports them: databases only / literature only / both (#56).

    Literature countries come from places named in paper passages (#54);
    database countries from occurrence and introduction observations.
    """
    by_country = defaultdict(lambda: {"database": set(), "literature": set(), "statuses": Counter()})
    for o in memory["observations"]:
        slots = o["slots"]
        country = slots.get("country") or slots.get("to_country")
        if not country or o["kind"] not in ("occurrence", "introduction_event") or slots.get("needs_judge"):
            continue
        side = "database" if o["source_type"] == "database" else "literature"
        by_country[country][side].add(o["source_id"])
        if slots.get("origin") in ("native", "introduced"):
            by_country[country]["statuses"][slots["origin"]] += 1
    rows = []
    for iso2, c in by_country.items():
        who = ("both" if c["database"] and c["literature"] else
               "databases only" if c["database"] else "literature only")
        statuses = c["statuses"]
        status = ("conflict" if len(statuses) > 1 else next(iter(statuses), "present"))
        rows.append({"iso2": iso2, "reported_by": who, "n_database_sources": len(c["database"]),
                     "n_papers": len(c["literature"]), "status": status})
    order = {"both": 0, "literature only": 1, "databases only": 2}
    return sorted(rows, key=lambda r: (order[r["reported_by"]], r["iso2"]))


def introductions(memory: dict) -> List[dict]:
    """Introduction events with a year, oldest first (AquaNIS, EASIN)."""
    labels = source_labels(memory)
    rows = []
    for o in memory["observations"]:
        s = o["slots"]
        if o["kind"] == "introduction_event" and (s.get("year_from") or s.get("year_to")):
            rows.append({"year": s.get("year_from") or s.get("year_to"), "year_to": s.get("year_to"),
                         "country": s.get("to_country"), "place": s.get("to_place"),
                         "source": labels.get(o["source_id"], o["source_id"]), "fact_ids": o["fact_ids"]})
    return sorted(rows, key=lambda r: (r["year"], r["country"] or ""))


def impacts(memory: dict) -> List[dict]:
    """EASIN impact by sector: negative and positive level as sent."""
    return [{"sector": o["slots"].get("sector"), "negative": o["slots"].get("negative"),
             "positive": o["slots"].get("positive")}
            for o in memory["observations"] if o["kind"] == "impact"]


def pathways(memory: dict) -> List[dict]:
    """Pathway records per database: one row per (category, subcategory, database).

    Never summed across databases (#142): AquaNIS and EASIN may describe the
    same introduction, so adding their counts could count one event twice.
    """
    counts = Counter()
    labels = source_labels(memory)
    for o in memory["observations"]:
        if o["kind"] == "pathway":
            db = labels.get(o["source_id"], o["source_id"]).split(" (")[0]
            counts[(o["slots"].get("category"), o["slots"].get("subcategory"), db)] += 1
    return [{"category": k[0], "subcategory": k[1], "source": k[2], "records": n}
            for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0][2]))]


def provenance(memory: dict) -> dict:
    """Section x source table with fact counts, plus the warnings it answers (#59).

    - sources contributing one fact or none;
    - sections resting on a single source;
    - facts that never reach the report (removed passages, dropped records).
    """
    labels = source_labels(memory)
    table = defaultdict(Counter)
    for e in facts(memory):
        if e["topic"] not in NOT_CHAPTERS:
            table[e["topic"]][e["source_id"]] += 1
    sources = sorted({sid for row in table.values() for sid in row} |
                     {s["source_id"] for s in memory["sources"]},
                     key=lambda sid: (not sid.split(":")[0] in {"doi", "url", "pdf", "upload"}, labels.get(sid, sid)))
    totals = Counter()
    for row in table.values():
        totals.update(row)
    not_reaching = Counter()
    for e in memory["evidence"]:
        if e["status"] != "kept":
            not_reaching[e["source_id"]] += 1
    return {
        "sources": [{"source_id": sid, "label": labels.get(sid, sid), "facts": totals[sid],
                     "not_reaching": not_reaching[sid]} for sid in sources],
        "rows": [{"topic": topic, "counts": {sid: row[sid] for sid in sources if row[sid]},
                  "total": sum(row.values()), "n_sources": len(row)}
                 for topic, row in sorted(table.items(), key=lambda kv: -sum(kv[1].values()))],
        "single_source_sections": sorted(t for t, row in table.items() if len(row) == 1),
        "thin_sources": [labels.get(sid, sid) for sid in sources if totals[sid] <= 1],
    }

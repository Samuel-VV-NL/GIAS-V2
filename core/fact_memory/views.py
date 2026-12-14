# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Overviews read from the fact memory (#56, #59): plain data, no UI.

Each function takes the dict `load_memory` returns and gives rows that the
Shiny views, the PDF report and the evidence package render in their own way.
Counting rule everywhere: a fact is a kept evidence record of kind content or
listing, counted once under its primary topic; a paper passage counts once the
user approved it (#108).
"""

import re
from collections import Counter, defaultdict
from typing import Callable, Dict, List, Optional, Tuple

from core.fact_memory.conflicts import country_status_records
from core.fact_memory.field_kinds import FACT_KINDS
from core.services.gazetteer import country_iso2, country_name
from core.utils.country_codes import EU_COUNTRIES_ISO2, EUROPE_NON_EU_ISO2

# Report chapters, in report order; metadata and unreviewed fields are not chapters.
NOT_CHAPTERS = ("data_metadata", "needs_review")

# Why the verifier or the extraction's code checks removed a paper passage (#194),
# in words a reader follows. Codes come from verification_agent.py and standard_pipeline.py.
REMOVAL_REASONS = {
    "unverified": "the passage does not support the field it was filed under",
    "partial": "the passage supports only part of the value",
    "partial-low": "the passage supports only part of the value",
    "wrong_species": "the passage is about another species",
    "synthesized": "the value was written by the AI, not copied from the paper",
    "figure_reference": "the passage only points to a figure or table",
    "passage_not_found": "the quoted passage was not found in the paper",
    "duplicate_source": "the same passage was already used for another field",
    "unexpected_field": "this topic has no such field",
    "empty_value": "the value was empty",
    "unsynthesized_value": "the value repeats a long passage instead of answering",
    # Database records (#249): a WRiMS record GBIF passes on, counted once.
    "via_wrims": "a WRiMS record GBIF passes on: counted once, under WRiMS",
}


def removal_reason_text(code: str | None) -> str:
    return REMOVAL_REASONS.get(code or "", (code or "unknown").replace("_", " "))


def facts(memory: dict) -> List[dict]:
    return [e for e in memory["evidence"] if e["status"] == "kept" and e["field_kind"] in FACT_KINDS
            and (e["source_type"] != "literature" or e.get("in_knowledge_base"))]


def facts_by_field(memory: dict, topic: str, tagged: bool = False, also_fields: tuple = ()) -> Dict[str, List[dict]]:
    """One chapter's facts grouped by field, as the Knowledge base and the report
    show them: {field: [{value, source, fact_ids, source_type, topic, is_research_data}]}.
    The items of one database list ("…/present_in_countries/3") are one entry
    per source holding the list; `fact_ids` names the records behind each entry.

    `tagged=True` gives the facts filed under another topic that this chapter's
    view also shows (#58); `also_fields` adds kept records of those fields
    whatever their kind (the identity card shows the authority, a housekeeping field).
    """
    labels = report_labels(memory)
    chosen = [e for e in facts(memory) if (topic in e["tags"] if tagged else e["topic"] == topic)]
    chosen += [e for e in memory["evidence"] if not tagged and e["field"] in also_fields and e["status"] == "kept"]
    out: Dict[str, List[dict]] = defaultdict(list)
    lists: Dict[tuple, dict] = {}
    for e in chosen:
        # A database list is kept one record per item ("…/present_in_countries/3");
        # the views read one entry per source holding the whole list, as before.
        item = _LIST_ITEM.match(e["locator"] or "") if e["source_type"] == "database" else None
        key = (e["field"], e["source_id"], item.group(1)) if item else None
        if key in lists:
            lists[key]["value"].append(e["value"])
            lists[key]["fact_ids"].append(e["fact_id"])
            continue
        entry = {"value": [e["value"]] if item else e["value"], "source": labels.get(e["source_id"], e["source_id"]),
                 "fact_ids": [e["fact_id"]], "source_type": e["source_type"], "topic": e["topic"],
                 "is_research_data": e["source_type"] == "literature",
                 "restored_reason": e.get("restored_reason"),
                 "user_tag": topic in (e.get("user_tags") or []) if tagged else False}
        if key:
            lists[key] = entry
        out[e["field"]].append(entry)
    return dict(out)


def report_labels(memory: dict) -> Dict[str, str]:
    """{source_id: the name a fact's source goes by in the report}: the database
    name, or the paper's title. The report's reference list is keyed by these."""
    return {s["source_id"]: (s.get("db") if s["source_type"] == "database" else None) or s.get("label")
            or s["source_id"] for s in memory["sources"]}


def holdings(memory: dict) -> dict:
    """What GIAS holds, by topic and source (#264, #258 P3): one matrix for the
    Knowledge base and the report, in place of the topic tiles, the Insights number
    tiles and charts and the section x source table.

    Columns: each database (its name variants merged; the split per name stays in
    the Evidence group) by facts held, then "Papers". A cell is one source's facts in
    one topic, with their ids (a click opens them), never merged with another
    source's. Totals count records and passages GIAS holds, not independent
    findings (#142): two sources can report the same thing.

    {"columns", "cells": {topic: {column: [fact_ids]}}, "per_source": {column: n},
     "not_counted": {column: n}, "total", "databases", "papers", "paper_labels",
     "single_source": [topic], "thin": [source label], "left_out": [note]}
    """
    def column(e: dict) -> str:
        return e["db"] if e["source_type"] == "database" else "Papers"

    cells: Dict[str, Dict[str, List[str]]] = defaultdict(lambda: defaultdict(list))
    for e in facts(memory):
        cells[e["topic"]][column(e)].append(e["fact_id"])
    per_source = Counter(col for per in cells.values() for col, ids in per.items() for _ in ids)
    # Not counted: as `key_numbers` counts them, so the footer adds up to its numbers.
    not_counted = Counter(column(e) for e in memory["evidence"]
                          if (e["source_type"] == "database" and (e["status"] != "kept" or e["field_kind"] not in FACT_KINDS))
                          or (e["source_type"] == "literature" and e["status"] == "removed"))
    dbs = sorted({s["db"] for s in memory["sources"] if s["source_type"] == "database"},
                 key=lambda db: (-per_source[db], db))
    papers = [s for s in memory["sources"] if s["source_type"] == "literature"]
    prov = provenance(memory)
    return {"columns": dbs + (["Papers"] if papers else []),
            "cells": {t: dict(per) for t, per in cells.items()},
            "per_source": dict(per_source), "not_counted": dict(not_counted),
            "total": sum(per_source.values()), "databases": len(dbs), "papers": len(papers),
            "paper_labels": [source_labels(memory)[s["source_id"]] for s in papers],
            "single_source": prov["single_source_sections"], "thin": prov["thin_sources"],
            # A shared output leaves some sources' rows out under their terms (#248): say so beside the total.
            "left_out": memory.get("left_out", [])}


def topic_notes(memory: dict) -> Dict[str, dict]:
    """What a topic holds besides facts filed under it (#259): Species Interactions
    has none of its own when every interaction sits in a passage filed under another
    topic, yet the papers name those interactions. {topic: {n, unit, papers}}."""
    rows = interactions(memory)
    if not rows:
        return {}
    return {"species_interactions": {"n": len(rows), "unit": "interaction" + ("s" if len(rows) != 1 else ""),
                                     "papers": len({r["source"] for r in rows})}}


def topic_note_text(note: dict) -> str:
    """"37 interactions from 1 paper, in passages filed under other topics" (#259)."""
    return (f"{note['n']} {note['unit']} from {note['papers']} paper{'s' if note['papers'] != 1 else ''}, "
            "in passages filed under other topics")


def topic_counts(memory: dict) -> Dict[str, Tuple[int, int]]:
    """{topic: (facts, sources)}: the numbers the search list and research page show."""
    n_facts, sources = Counter(), defaultdict(set)
    for e in facts(memory):
        n_facts[e["topic"]] += 1
        sources[e["topic"]].add(e["source_id"])
    return {t: (n, len(sources[t])) for t, n in n_facts.items()}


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


_LIST_ITEM = re.compile(r"^(.*)/(\d+)$")  # JSON pointer of one list item

# Map statuses, highest first; a source's origin word maps onto them as it is.
STATUS_PRIORITY = {"NATIVE": 3, "INTRODUCED": 2, "UNCERTAIN": 1}
_ORIGIN_STATUS = {"native": "NATIVE", "introduced": "INTRODUCED"}


def approved_paper_facts(memory: dict) -> set:
    """Paper passages the user approved: only these reach maps, counts and chapters (#108)."""
    return {e["fact_id"] for e in memory["evidence"]
            if e["source_type"] == "literature" and e["status"] == "kept" and e.get("in_knowledge_base")}


def row_source(memory: dict) -> Callable[[dict], Optional[str]]:
    """Who stands behind a typed row: the database's name ("WRiMS via GBIF" for a
    WRiMS record GBIF passes on, #249), "Papers" for a row from a paper passage the
    user approved, None for one not approved (left out, #108)."""
    db_of = {s["source_id"]: s.get("db") or s["label"] for s in memory["sources"] if s["source_type"] == "database"}
    approved = approved_paper_facts(memory)

    def who(o: dict) -> Optional[str]:
        if o["source_type"] == "database":
            db = db_of.get(o["source_id"], o["source_id"])
            return f"{o['slots']['via']} via {db}" if o["slots"].get("via") else db
        return "Papers" if o.get("derived_from") in approved else None
    return who


def base_source(who: str) -> str:
    """The source a row's data comes from: "WRiMS via GBIF" is WRiMS (#249)."""
    return who.split(" via ")[0]


def gbif_occurrences(memory: dict) -> dict:
    """GBIF's count of every occurrence record (#175): total, per country, top
    datasets, taxon key; {} before #175, in GBIF test mode, or with GBIF switched off (#238).

    The accepted name's file is read first (database._ordered_files): its taxon
    holds the records filed under every synonym, so the first summary is the one."""
    return next((e["value"] for e in memory["evidence"]
                 if e["field"] == "occurrence_summary" and e["status"] == "kept"), {})


def country_statuses(memory: dict) -> dict:
    """One country-status answer for the map, the Knowledge base and Insights (#111).

    - `per_country`: {iso2: {source: status}} from occurrence and introduction
      rows; the source is a database name, or "Papers" for approved passages. Each database keeps its own word (native -> NATIVE, introduced ->
      INTRODUCED, an introduction record -> INTRODUCED, anything else ->
      UNCERTAIN); GIAS adds no status of its own (EASIN "present" stays UNCERTAIN).
    - `statements`: {iso2: [{source, source_id, status, place, admin1, fact_ids}]},
      one per row: what each source says, with the facts behind it (the map's panel).
    - `conflicts`: the country-status records (`conflicts.country_status_records`,
      #25), one per country with two or more sources.
    - `statuses`: CONFLICT when that record's verdict is conflict (one source
      says native and another introduced); otherwise the highest status, also
      for native and introduced in different regions (#234).
    - `literature`: {iso2: papers} from approved paper passages, also drawn as
      an outline, so "papers report more countries" stays visible.
    - `unmapped`: places with no country (seas, rivers across borders).
    - `gbif_records`: GBIF's count of every occurrence record (#175): total,
      per country, top datasets and the taxon key the map's density layer uses;
      {} for a search made before it, or in GBIF test mode.
    - `is_part_native`: EASIN's flag, for the caption.
    """
    who_of = row_source(memory)
    per_country: Dict[str, Dict[str, str]] = defaultdict(dict)
    statements: Dict[str, List[dict]] = defaultdict(list)
    literature: Dict[str, set] = defaultdict(set)
    unmapped = []
    for o in memory["observations"]:
        slots = o["slots"]
        if o["kind"] not in ("occurrence", "introduction_event") or slots.get("needs_judge"):
            continue
        country = slots.get("country") or slots.get("to_country")
        # An introduction record says "introduced" by what it is; a bare "present" says nothing.
        status = _ORIGIN_STATUS.get(slots.get("origin")) or (
            "INTRODUCED" if o["kind"] == "introduction_event" else "UNCERTAIN")
        who = who_of(o)
        if who is None:
            continue  # a paper passage the user has not approved
        if who == "Papers" and country:
            literature[country].add(o["source_id"])
        if country:
            statements[country].append({"source": who, "source_id": o["source_id"], "status": status,
                                        "place": slots.get("place") or slots.get("to_place"),
                                        "admin1": slots.get("admin1"), "fact_ids": list(o["fact_ids"])})
            current = per_country[country].get(who)
            if current is None or STATUS_PRIORITY[status] > STATUS_PRIORITY[current]:
                per_country[country][who] = status
        elif o["kind"] == "occurrence" and (slots.get("water_system") or slots.get("place")):
            unmapped.append({"locality": slots.get("water_system") or slots["place"], "status": status, "source": who})
    conflicts = country_status_records(per_country, statements)
    conflicted = {r["place"] for r in conflicts if r["verdict"] == "conflict"}
    statuses = {iso2: "CONFLICT" if iso2 in conflicted else max(per.values(), key=STATUS_PRIORITY.get)
                for iso2, per in per_country.items()}
    gbif_records = gbif_occurrences(memory)
    seen = set()
    unmapped = [u for u in unmapped if (key := (u["locality"], u["source"])) not in seen and not seen.add(key)]
    return {"per_country": dict(per_country), "statements": dict(statements), "conflicts": conflicts,
            "statuses": statuses,
            "literature": {k: sorted(v) for k, v in literature.items()},
            "unmapped": sorted(unmapped, key=lambda u: u["locality"]), "gbif_records": gbif_records,
            "is_part_native": any(e["field"] == "is_part_native" and e.get("value") is True
                                  for e in memory["evidence"])}


# GBIF's distribution statuses come from curated checklists it aggregates
# (DAISIE, GRIIS); its occurrence records are another layer (#175). The source
# key stays "GBIF": the report links it to its reference by that name.
_SHOWN_AS = {"GBIF": "GBIF checklists"}


def shown_as(source: str) -> str:
    """A country-status source as the map names it ("GBIF checklists")."""
    return _SHOWN_AS.get(source, source)


def status_details(per_country: Dict[str, Dict[str, str]], short_labels: Dict[str, str]) -> Dict[str, str]:
    """{iso2: "EASIN: Introduced · GBIF checklists: Uncertain"}: who says what, for hover and tables."""
    return {iso2: " · ".join(f"{shown_as(db)}: {short_labels.get(st, st)}" for db, st in sorted(per.items()))
            for iso2, per in per_country.items()}


def member_states(memory: dict, short_labels: Dict[str, str]) -> dict:
    """The EU-27 Member States a source names, then the other European countries
    (#250, Article 24 (b): is it in my country, since when, is it established).

    Per country: what each database says, in the map's words (`status_details`,
    never merged across databases, #142); how many approved papers name it; the
    first dated introduction and the sources that date it; establishment words
    other than "present" (which the status already says); EASIN's Member State
    concern. `not_named`: EU-27 Member States no source names, by name;
    `outside`: the countries outside Europe a source names, with the map's status (#260).
    """
    cs = country_statuses(memory)
    who_of = row_source(memory)
    first: Dict[str, dict] = {}
    for r in introductions(memory):  # oldest first
        if not r["country"]:
            continue
        f = first.setdefault(r["country"], {"year": r["year"], "sources": []})
        source = r["source"].split(" (")[0]  # "AquaNIS (Procambarus clarkii)": the database, not the name
        if r["year"] == f["year"] and source not in f["sources"]:
            f["sources"].append(source)
    settled: Dict[str, Dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for o in memory["observations"]:
        word, country = o["slots"].get("establishment"), o["slots"].get("country")
        who = who_of(o) if o["kind"] == "occurrence" and country and word and word != "present" else None
        if who:
            settled[country][who].add(word)
    concern = {country_iso2(e["value"].get("MS")) for e in memory["evidence"]
               if e["field"] == "concerned_member_states" and e["status"] == "kept" and isinstance(e["value"], dict)}
    per_db = {iso2: {w: s for w, s in per.items() if w != "Papers"} for iso2, per in cs["per_country"].items()}
    says = status_details(per_db, short_labels)
    named = set(cs["per_country"]) | set(cs["literature"]) | concern

    def row(iso2: str) -> dict:
        f = first.get(iso2)
        return {"iso2": iso2, "country": country_name(iso2), "says": says.get(iso2, ""),
                "papers": len(cs["literature"].get(iso2, [])),
                "first": f"{f['year']} ({', '.join(f['sources'])})" if f else "",
                "establishment": " · ".join(f"{shown_as(w)}: {', '.join(sorted(v))}"
                                            for w, v in sorted(settled[iso2].items())),
                "ms_concern": iso2 in concern}
    # Outside Europe: each country once with the map's status, for a compact list (#260).
    word = {**short_labels, "CONFLICT": "sources disagree"}
    outside = [{"iso2": c, "country": country_name(c),
                "status": word.get(cs["statuses"].get(c, ""), "present").lower()}
               for c in named - EU_COUNTRIES_ISO2 - EUROPE_NON_EU_ISO2]
    return {"eu": sorted((row(c) for c in named & EU_COUNTRIES_ISO2), key=lambda r: r["country"]),
            "other": sorted((row(c) for c in named & EUROPE_NON_EU_ISO2), key=lambda r: r["country"]),
            "not_named": sorted(country_name(c) for c in EU_COUNTRIES_ISO2 - named),
            "outside": sorted(outside, key=lambda r: r["country"])}


def evidence_map(memory: dict) -> List[dict]:
    """Countries by who reports them: databases only / literature only / both (#56).

    Status is the map's status (`country_statuses`), so the table and the map
    always agree (#111); a country only papers name is "present".
    """
    cs = country_statuses(memory)
    rows = []
    for iso2 in set(cs["per_country"]) | set(cs["literature"]):
        # Each database once: "WRiMS via GBIF" is WRiMS; papers are counted apart (#249).
        n_db = len({base_source(w) for w in cs["per_country"].get(iso2, {}) if w != "Papers"})
        n_papers = len(cs["literature"].get(iso2, []))
        who = "both" if n_db and n_papers else "databases only" if n_db else "literature only"
        rows.append({"iso2": iso2, "reported_by": who, "n_database_sources": n_db, "n_papers": n_papers,
                     "status": cs["statuses"].get(iso2, "present").lower()})
    order = {"both": 0, "literature only": 1, "databases only": 2}
    return sorted(rows, key=lambda r: (order[r["reported_by"]], r["iso2"]))


def introductions(memory: dict) -> List[dict]:
    """Introduction events with a year, oldest first: databases (AquaNIS, EASIN)
    and approved paper passages ("Papers", #55). AquaNIS rows also carry where
    the introduction came from (`came_from`: the source of this introduction,
    not a native range), the record's own page and its references as AquaNIS
    lists them (#239)."""
    labels, who_of = source_labels(memory), row_source(memory)
    # The source of each introduction (AquaNIS SourceRegion, #239), by the record it is in.
    came_from: Dict[str, List[str]] = defaultdict(list)
    for o in memory["observations"]:
        if o["kind"] == "source_region" and o["slots"].get("from_region"):
            came_from[o["fact_ids"][0]].append(o["slots"]["from_region"])
    rows = []
    for o in memory["observations"]:
        s, who = o["slots"], who_of(o)
        if o["kind"] == "introduction_event" and (s.get("year_from") or s.get("year_to")) and who:
            rows.append({"year": s.get("year_from") or s.get("year_to"), "year_to": s.get("year_to"),
                         "country": s.get("to_country"), "place": s.get("to_place"),
                         "source": who if who == "Papers" else labels.get(o["source_id"], o["source_id"]),
                         "came_from": came_from.get(o["fact_ids"][0], []),
                         "link": s.get("link"), "references": s.get("references") or [],
                         "fact_ids": o["fact_ids"]})
    return sorted(rows, key=lambda r: (r["year"], r["country"] or ""))


def first_years(rows: List[dict]) -> Dict[str, Dict[str, int]]:
    """{iso2: {source: first year}} from `introductions` rows (#141): each source's own
    earliest introduction year in a country, never combined across sources (#142)."""
    out: Dict[str, Dict[str, int]] = defaultdict(dict)
    for r in rows:
        if r["country"] and isinstance(r["year"], int):
            source = base_source(r["source"]).split(" (")[0]  # "AquaNIS (Procambarus clarkii)": the database
            have = out[r["country"]].get(source)
            out[r["country"]][source] = r["year"] if have is None else min(have, r["year"])
    return dict(out)


# What a partner is, most specific first (#266): a merged row takes the first its names give.
_KIND_ORDER = ("species", "genus", "disease", "group", None)


def interactions(memory: dict) -> List[dict]:
    """Other organisms named in approved paper passages, each with its role to the
    species (#195): one row per partner, role and paper, by partner, with every
    page and topic it is named under (overlapping passages name it more than once).

    Names that are one organism are one partner (#266): "A. astaci", "Aphanomyces
    astaci" and "crayfish plague" are rows of *Aphanomyces astaci*; `names` keeps how
    the paper wrote them. `kind` says what the partner is (species, genus, group,
    disease, or None). A denied interaction ("does not prey on") is its own row,
    `negated`, never merged with the stated one."""
    labels, who_of = source_labels(memory), row_source(memory)
    by_fact = {e["fact_id"]: e for e in memory["evidence"]}
    rows: Dict[tuple, dict] = {}
    for o in memory["observations"]:
        if o["kind"] != "interaction" or not who_of(o):
            continue
        s = o["slots"]
        e = by_fact.get(o.get("derived_from"), {})
        name = s.get("partner") or s["organism"]
        key = (name.lower(), s["role"], bool(s.get("negated")), o["source_id"])
        row = rows.setdefault(key, {"organism": name, "kind": s.get("partner_kind"), "role": s["role"],
                                    "negated": bool(s.get("negated")),
                                    "source": labels.get(o["source_id"], o["source_id"]), "names": [], "pages": [],
                                    "topics": [], "quotes": [], "fact_ids": []})
        if _KIND_ORDER.index(s.get("partner_kind")) < _KIND_ORDER.index(row["kind"]):
            row["kind"] = s.get("partner_kind")  # the most specific a merged name says
        for field, value in (("names", s["organism"]), ("pages", e.get("page")), ("topics", e.get("topic")),
                             ("quotes", e.get("quote"))):
            if value and value not in row[field]:
                row[field].append(value)
        row["fact_ids"] += o["fact_ids"]
    for row in rows.values():
        row["pages"].sort(key=lambda p: int(p) if str(p).isdigit() else 10_000)
    return sorted(rows.values(), key=lambda r: (r["organism"].lower(), r["role"], r["negated"], r["source"]))


def interaction_statements(memory: dict) -> List[dict]:
    """Approved passages filed or tagged under Species Interactions that name no
    partner row (#266): free text the extraction kept ("Crayfish contributed at least
    22% to the diet of carp"), so the view loses nothing the tagger did not mark."""
    labels = source_labels(memory)
    with_rows = {o.get("derived_from") for o in memory["observations"] if o["kind"] == "interaction"}
    return [{"value": e["value"], "quote": e.get("quote"), "page": e.get("page"), "topic": e["topic"],
             "source": labels.get(e["source_id"], e["source_id"]), "fact_ids": [e["fact_id"]]}
            for e in facts(memory)
            if e["source_type"] == "literature" and e["fact_id"] not in with_rows
            and (e["topic"] == "species_interactions" or "species_interactions" in (e.get("user_tags") or []))]


def interactions_view(memory: dict) -> dict:
    """Everything the papers say about other organisms, in one place (#266): the
    partner rows and the statements that name no partner. The topic window,
    Insights and the report read this (#268)."""
    return {"partners": interactions(memory), "statements": interaction_statements(memory)}


# What the other organism is to the species, in plain words (roles: passage_tagger.ORGANISM_ROLES).
ROLE_TEXT = {"prey": "eaten by the species", "predator": "eats the species", "competitor": "competes with it",
             "parasite": "parasite of the species", "pathogen": "pathogen: infects it, or the species carries it",
             "host": "host: the species or what it carries lives on it", "hybridises": "hybridises with it",
             "mutualist": "both benefit", "other": "other interaction"}
# One management line per kind of interaction (#268, Sam's view D). The first four are
# said even when empty ("none named in the merged papers"); the others only when present.
INTERACTION_LINES = (("Eats", ("prey",)), ("Is eaten by", ("predator",)), ("Competes with", ("competitor",)),
                     ("Parasites and diseases it has or carries", ("parasite", "pathogen")),
                     ("Hosts of it or of what it carries", ("host",)), ("Hybridises with", ("hybridises",)),
                     ("Both benefit", ("mutualist",)), ("Other interactions", ("other",)))
_ALWAYS_SAID = 4


def interaction_lines(rows: List[dict]) -> List[dict]:
    """`interactions` rows as one line per kind (#268): its partners (name, kind; one
    name per partner however many papers name it), how many passages and papers
    name them, and the fact ids a click opens. A denied interaction goes on its own
    last line, "Said not to happen" (with how), never on its kind's line."""
    def line(label: str, chosen: List[dict], with_how: bool = False) -> dict:
        partners, seen = [], set()
        for r in chosen:
            key = (r["organism"].lower(), r["role"] if with_how else None)
            if key not in seen:
                seen.add(key)
                partners.append({"name": r["organism"], "kind": r["kind"],
                                 **({"how": ROLE_TEXT.get(r["role"], r["role"])} if with_how else {})})
        ids = sorted({f for r in chosen for f in r["fact_ids"]})
        return {"label": label, "partners": partners, "passages": len(ids),
                "papers": len({r["source"] for r in chosen}), "fact_ids": ids}

    out = []
    for i, (label, roles) in enumerate(INTERACTION_LINES):
        chosen = [r for r in rows if r["role"] in roles and not r["negated"]]
        if chosen or i < _ALWAYS_SAID:
            out.append(line(label, chosen))
    denied = [r for r in rows if r["negated"]]
    if denied:
        out.append(line("Said not to happen", denied, with_how=True))
    return out


def impacts(memory: dict) -> List[dict]:
    """EASIN impact by sector: negative and positive level as sent. GBIF's impact
    texts name no sector; they stay facts of the Impacts chapter, not rows here (#249)."""
    return [{"sector": o["slots"]["sector"], "negative": o["slots"].get("negative"),
             "positive": o["slots"].get("positive")}
            for o in memory["observations"] if o["kind"] == "impact" and o["slots"].get("sector")]


def pathways(memory: dict) -> List[dict]:
    """Pathway records per source: one row per (category, subcategory, source).

    Never summed across databases (#142): AquaNIS and EASIN may describe the
    same introduction, so adding their counts could count one event twice. The
    source is the database, or "Papers" for approved paper passages (#55, #108).
    `aquanis_pathways`: AquaNIS's own pathway and vectors behind the row (#239);
    `kind`: intentional release, accidental, or unaided (#251).
    """
    counts = Counter()
    own: Dict[tuple, set] = defaultdict(set)
    who_of = row_source(memory)
    for o in memory["observations"]:
        who = who_of(o)
        if o["kind"] == "pathway" and who:
            key = (o["slots"].get("category"), o["slots"].get("subcategory"), who)
            counts[key] += 1
            if o["slots"].get("aquanis_pathway"):
                own[key].add(o["slots"]["aquanis_pathway"])
    return [{"category": k[0], "subcategory": k[1], "kind": pathway_kind(k[0]), "source": k[2], "records": n,
             "aquanis_pathways": sorted(own[k])}
            for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0][2]))]


# CBD pathway categories by how the species moves (#251, Article 24 spread pattern):
# released on purpose, carried or escaped by accident, or spreading on its own.
PATHWAY_KIND = {
    "Release in nature": "intentional release",
    "Escape from confinement": "accidental, human-assisted",
    "Transport - contaminant": "accidental, human-assisted",
    "Transport - stowaway": "accidental, human-assisted",
    "Corridor": "accidental, human-assisted",
    "Unaided": "unaided (natural spread)",
}
PATHWAY_KINDS = ("intentional release", "accidental, human-assisted", "unaided (natural spread)", "not classified")


def pathway_kind(category: Optional[str]) -> str:
    """The kind of a CBD pathway category ("not classified" for one the table lacks)."""
    return PATHWAY_KIND.get((category or "").strip(), "not classified")


def water_types(memory: dict) -> List[dict]:
    """Water types the sources name for the species (#251): one row per (water
    body, salinity, source) from the `habitat` rows (two axes, #53), with how many
    records of that source name it. Never added across sources (#142). A row with
    one axis only keeps the other as None ("not given")."""
    who_of, counts = row_source(memory), Counter()
    for o in memory["observations"]:
        s, who = o["slots"], (who_of(o) if o["kind"] == "habitat" else None)
        if who and (s.get("water_body") or s.get("salinity")):
            counts[(s.get("water_body"), s.get("salinity"), base_source(who))] += 1
    return [{"water_body": k[0], "salinity": k[1], "source": k[2], "records": n}
            for k, n in sorted(counts.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]), kv[0][2]))]


# What a paper's number is, by its role (vocab/tolerance.json, #143): no role is a
# result (a control rate, a density, a share of boats); `context` is the study's
# set-up; `other_species` is about another species; any other role is a measured
# condition (a limit or range), for the conditions chart (#203).
_MEASURE_KIND = {None: "result", "context": "study set-up", "other_species": "about another species"}


def measurements(memory: dict) -> dict:
    """Numbers measured in the approved paper passages (#204), as the paper writes
    them: {"results": [row], "other": [row]}. A result is a `measure` row with no
    role; the other values (study set-up, another species, measured conditions)
    are kept apart, not dropped. The same value on the same page of one paper
    (filed under two topics, or named two ways) is one row with both facts, by its
    shortest name; `names` keeps every name. row: {topic, quantity, names, value,
    kind, source, page, quote, fact_ids}; `value` is the text as written."""
    labels, who_of = source_labels(memory), row_source(memory)
    by_fact = {e["fact_id"]: e for e in memory["evidence"]}
    rows: Dict[tuple, dict] = {}
    for o in memory["observations"]:
        if o["kind"] != "measure" or not who_of(o):
            continue
        s, e = o["slots"], by_fact.get(o.get("derived_from"), {})
        kind = _MEASURE_KIND.get(s.get("metric"), "measured condition")
        value = s.get("text") or f"{s.get('value')} {s.get('unit') or ''}".strip()
        row = rows.setdefault((kind, value, o["source_id"], e.get("page")), {
            "topic": e.get("topic"), "quantity": "", "names": [], "value": value, "kind": kind,
            "source": labels.get(o["source_id"], o["source_id"]), "page": e.get("page"),
            "quote": e.get("quote") or "", "fact_ids": []})
        name = s.get("quantity") or ""
        if name and name not in row["names"]:
            row["names"].append(name)
            row["quantity"] = min(row["names"], key=len)
        row["fact_ids"] += [f for f in o["fact_ids"] if f not in row["fact_ids"]]
    ordered = sorted(rows.values(), key=lambda r: (r["topic"] or "", r["quantity"].lower(), r["source"]))
    return {"results": [r for r in ordered if r["kind"] == "result"],
            "other": [r for r in ordered if r["kind"] != "result"]}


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

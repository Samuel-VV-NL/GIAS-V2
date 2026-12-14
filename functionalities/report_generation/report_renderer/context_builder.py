# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
context_builder.py — pipeline output -> `report` object for the template.

build_report_context() reshapes the cleaned pipeline data into the dict the
Jinja template renders (the contract in templates/report.html.jinja). It is the
only porting work between the pipeline and the renderer: everything here already
exists upstream in structured form; this module maps and orders it.

Transient cover images (species photo, distribution map) are written into
`assets_dir` (a per-run temp dir owned by the caller); the PhyloPic silhouette
is cached persistently by phylopic.py.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from functionalities.report_generation.display_utils import INTERNAL_SOURCE_LABELS
from functionalities.report_generation.distribution_map import SHORT_LABELS
from functionalities.report_generation.report_formatter import ReportDataBuilder
from functionalities.report_generation.report_renderer import phylopic

logger = logging.getLogger(__name__)

_PIPELINE_VERSION = "GuardIAS RGP v2.0"


# =====================================================================
# Public entry point
# =====================================================================
_DEFAULT_INCLUDE = {
    "provenance": True,
    "conflicts": True,
    "map": True,
    "phylopic": True,
}


def build_report_context(
    species_name: str,
    universal_id: str,
    cleaned_data: Dict[str, Any],
    remaining_data: Dict[str, Any],
    regulatory_status: List[Dict[str, Any]],
    summaries: Dict[str, Dict[str, Any]],
    distribution_records: List[Dict[str, Any]],
    all_sources: List[str],
    selected_categories: List[str],
    reference_style: str = "numbered",
    citation_map: Optional[Dict[str, str]] = None,
    include: Optional[Dict[str, bool]] = None,
    assets_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return the `report` dict the template renders.

    Args:
        cleaned_data: data_cleaner output (pre-extractor) — drives the cover
            verdict tiles and KPIs, which read fields the extractors later pop.
        remaining_data: regulatory_extractor.remaining_data — drives section
            facts (status + distribution already removed).
        summaries: {category: {summary, dropped, is_ai, error}} from
            narrative_generator; sentences cite fact ids (#159).
        distribution_records: structured rows from distribution_extractor.
        selected_categories: Layer-1 selection, in display order.
        assets_dir: per-run dir for transient cover photo + map PNG.
    """
    builder = ReportDataBuilder()
    assets_dir = Path(assets_dir) if assets_dir else Path.cwd()
    effective_include = {**_DEFAULT_INCLUDE, **(include or {})}

    species = _species_meta(species_name, cleaned_data)

    # --- cover images (best-effort; each falls back to a placeholder) ----
    photo_url, photo_credit = _cover_photo(species_name, universal_id, assets_dir)
    silhouette_url, silhouette_attr, silhouette_page_url = _silhouette(species_name)
    map_world_url, map_europe_url, distribution_conflicts, distribution_unmapped = _distribution_map(universal_id, assets_dir)

    # External database identifiers (EASIN id, …) → mono code-chip cloud on the
    # taxonomy section; rendered as a standalone section if taxonomy isn't selected.
    external_ids = builder.build_external_ids(universal_id)

    # References first: chapter citations and source chips link through them.
    references = builder.build_references(
        species_name, universal_id, all_sources, reference_style
    )
    if universal_id:
        builder.link_paper_pages(references, universal_id)
    cites = _source_citations(references, reference_style, citation_map)
    memory = _load_memory(universal_id)
    resolve = _fact_resolver(memory)
    figures = _figures(memory, assets_dir)
    chapter_links = _chapter_links(memory, cites)
    _link_database_replies(references, memory)
    interactions = _interactions(memory, cites)

    # --- sections (Layer-1 order) ----------------------------------------
    sections = []
    appendix_countries = None
    for cat in _ordered_categories(selected_categories, remaining_data, summaries):
        fields = remaining_data.get(cat, {})
        blocks = builder.build_section_blocks(cat, fields, accepted_name=species_name)
        if cat == "taxonomic_identity" and external_ids:
            blocks["clouds"].append(external_ids)
            external_ids = None
        written = summaries.get(cat) or {}
        # The citation goes before the sentence's closing stop: "… Saxifragales (GBIF, 2026)."
        summary = []
        for i in written.get("summary", []):
            text = _italic(i["text"], species_name)
            body = text.rstrip(".!?")
            summary.append({"text": body, "end": text[len(body):] or ".",
                            "cite": _cite(_by_source(i["fact_ids"], resolve), cites, reference_style)})
        covered = {fid for i in written.get("summary", []) for fid in i["fact_ids"]}
        # A short database value the summary already states is not printed again.
        blocks["facts"] = [f for f in blocks["facts"]
                           if not f.get("fact_ids") or not set(f["fact_ids"]) <= covered]
        blocks["notes"] += _summary_notes(written)
        countries = _shorten(blocks, figures)
        if countries:
            appendix_countries = countries
        if cat == "species_interactions" and interactions:
            # The tagger's rows (#268): the chapter shows even when no passage is filed under it.
            blocks["interaction_lines"] = interactions["lines"]
            blocks["tables"].append(interactions["table"])
        # Paper passages the summary does not cite: counted, and one click away in the package.
        uncited = [e for entries in fields.values() if isinstance(entries, list)
                   for e in entries if isinstance(e, dict)
                   and builder._is_research_only(e.get("sources", []))
                   and not set(e.get("fact_ids") or []) <= covered]
        unsummarised = {"facts": len(uncited), "papers": len({s for e in uncited for s in e.get("sources", [])})}
        if not summary and not uncited and not any(
                blocks[k] for k in ("facts", "classification", "clouds", "tables", "notes")):
            continue
        sections.append({
            "title": builder._humanize_category_name(cat),
            "topic": cat,
            # the chapter's topic page in the evidence package, its fact count and sources (#202)
            **chapter_links(cat),
            # flags the chapter the distribution maps (after the summary) and
            # the conflict table (at the end) render in.
            "is_distribution": cat == "distribution_and_status",
            # True when the summary came from the LLM → template shows an "AI-assisted" badge.
            "is_ai_generated": bool(written.get("is_ai")) and bool(summary),
            "summary": summary,
            "figures": [figures[k] for k in _CHAPTER_FIGURES.get(cat, ()) if k in figures],
            "unsummarised": unsummarised,
            **blocks,
        })

    # External IDs but no taxonomy section selected → emit a minimal section.
    if external_ids:
        sections.insert(0, {
            "title": "Taxonomic Identity", "topic": "taxonomic_identity", **chapter_links("taxonomic_identity"),
            "is_distribution": False, "is_ai_generated": False,
            "summary": [], "figures": [], "unsummarised": {"facts": 0, "papers": 0},
            "facts": [], "classification": None, "conflict": None,
            "clouds": [external_ids], "tables": [], "notes": [],
        })

    # The interactive report's overview shows the provenance graph of the chapters the report holds (#211).
    export = {"graph": _export_graph(memory, [sec["topic"] for sec in sections])}

    # At a glance (#201): each chapter's first summary sentence, with its citation.
    glance = [{"title": sec["title"], "anchor": f"sec-{i}", **sec["summary"][0]}
              for i, sec in enumerate(sections, start=1) if sec["summary"]]

    visible_sources = [s for s in all_sources if s not in INTERNAL_SOURCE_LABELS]
    from core.fact_memory import views
    kpis = builder.build_kpis(cleaned_data, len(visible_sources),
                              pathway_rows=views.pathways(memory) if memory else [],
                              gbif_records=views.gbif_occurrences(memory).get("records") if memory else None)

    return {
        "species": species,
        "universal_id": universal_id,
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "pipeline_version": _PIPELINE_VERSION,
        "source_count": len(visible_sources),
        "reference_style": reference_style,
        "include": effective_include,
        "regulatory_status": regulatory_status or [],
        "cover": {
            "photo_url": photo_url,
            "photo_credit": photo_credit,
            "silhouette_url": silhouette_url,
            "silhouette_credit": silhouette_attr,
            "silhouette_page_url": silhouette_page_url,
            "verdict": _verdict_tiles(builder.build_risk_indicators(cleaned_data)),
        },
        "kpis": kpis,
        "glance": glance,
        "sections": sections,
        "distribution_map_world_url": map_world_url,
        "distribution_map_europe_url": map_europe_url,
        "distribution_conflicts": distribution_conflicts,
        "distribution_unmapped": distribution_unmapped,
        "appendix": {"records": distribution_records or [], "countries": appendix_countries,
                     # The Insights table of EU Member States, from the same view (#250).
                     "member_states": views.member_states(memory, SHORT_LABELS) if memory else None},
        "references": references,
        # What a source's terms keep out of this report, said in Appendix C (#248).
        "left_out": (memory or {}).get("left_out", []),
        "source_citations": cites,
        "evidence_overview": _evidence_overview(memory, builder),
        # What GIAS holds, by topic and source: the Knowledge base's matrix, once, at a glance (#264).
        "holdings": _holdings(memory),
        "figures": figures,
        # index.html only (#209, #211): the overview's provenance graph
        "export": export,
        # Databases the user switched off (#238): left out of every part, said so up front.
        "switched_off": (memory or {}).get("switched_off", []),
    }


# =====================================================================
# Chapter summaries: citations that open the fact (#159)
# =====================================================================
def _load_memory(universal_id: str) -> Optional[dict]:
    """The species' fact memory, or None. Best-effort like the cover images: the
    report still renders without it, only without links, figures and Appendix B."""
    if not universal_id:
        return None
    try:
        from functionalities.report_generation.report_formatter import _memory
        return _memory(universal_id)
    except Exception as e:
        logger.warning("Fact memory unavailable for %s: %s", universal_id, e)
        return None


def _export_graph(memory: Optional[dict], report_topics: List[str]) -> str:
    """The provenance graph for index.html's overview (#211): the app's own figure
    (provenance_graph_html). Its click code (#197) follows a dot's link, so each
    source and topic dot links to index.html at that source or topic, which opens
    it in the evidence pane."""
    if memory is None:
        return ""
    from core.fact_memory.evidence_package import provenance_graph_html
    sources = {s["source_id"]: f"index.html#source/{s['source_id']}" for s in memory["sources"]}
    topics = {e["topic"]: f"index.html#topic/{e['topic']}" for e in memory["evidence"] if e.get("topic")}
    return provenance_graph_html(memory, links=sources, report_topics=report_topics, topic_links=topics)


# Insights charts (#142) per chapter (#199); the source overview sits on its own.
_CHAPTER_FIGURES = {
    "taxonomic_identity": ("synonyms",),
    "distribution_and_status": ("arrival",),
    "introduction_pathways": ("spread", "pathways"),  # spread pattern, #251
    "habitat_ecology": ("water_types",),  # #251
    "impacts": ("impacts",),
}


def _figures(memory: Optional[dict], assets_dir: Path) -> Dict[str, Dict[str, Any]]:
    """The dashboard's charts as static SVG files for the PDF: {id: {title, takeaway,
    gap, url}}. A chart with too little data has no url, only its gap note: never
    an empty chart."""
    if memory is None:
        return {}
    try:
        from core import figures
        from core.fact_memory import views
        built = {
            "synonyms": figures.synonyms(views.synonym_grid(memory)),
            "arrival": figures.arrival(views.introductions(memory), eu_named={
                r["iso2"] for r in views.member_states(memory, SHORT_LABELS)["eu"]}),  # coverage, #251
            "spread": figures.pathways(views.pathways(memory), by="kind"),
            "pathways": figures.pathways(views.pathways(memory)),
            "impacts": figures.impacts(views.impacts(memory)),
        }
        out = {}
        for key, fig in built.items():
            url = ""
            if fig.chart is not None:
                path = assets_dir / f"figure_{key}.svg"
                path.write_text(fig.svg(), encoding="utf-8")
                url = path.as_uri()
            out[key] = {"title": fig.title, "takeaway": fig.takeaway, "gap": fig.gap, "url": url}
        # Water types: the Insights matrix, drawn as a table, not a chart (#251, Sam).
        out["water_types"] = {**figures.water_matrix(views.water_types(memory)), "url": ""}
        return out
    except Exception as e:
        logger.warning("Report figures failed: %s", e)
        return {}


def _interactions(memory: Optional[dict], cites: Optional[Dict[str, Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    """Species Interactions in the report (#268, Sam's view D + A): one line per kind of
    interaction, then every partner grouped by kind, each with its paper as the reference
    list cites it ("Loureiro et al., 2015") and its pages. From the passage tagger's rows,
    whatever topic their passages are filed under."""
    from core.fact_memory import views
    rows = views.interactions(memory) if memory else []
    if not rows:
        return None
    order = {role: i for i, (_, roles) in enumerate(views.INTERACTION_LINES) for role in roles}
    rows = sorted(rows, key=lambda r: (r["negated"], order.get(r["role"], 99), r["organism"].lower()))
    return {
        "lines": views.interaction_lines(rows),
        "table": {
            "caption": "Every partner the papers name",
            "columns": ["Partner", "What it is", "How", "Paper, page"],
            "rows": [[r["organism"] + (" (said not to)" if r["negated"] else ""), r["kind"] or "",
                      views.ROLE_TEXT.get(r["role"], r["role"]),
                      ((cites or {}).get(r["source"], {}).get("short") or r["source"])
                      + (f", p. {', '.join(map(str, r['pages']))}" if r["pages"] else "")]
                     for r in rows],
            "total": len(rows),
        },
    }


def _chapter_links(memory: Optional[dict], cites: Dict[str, Dict[str, Any]]) -> Callable[[str], Dict[str, Any]]:
    """topic -> {topic_href, topic_count, sources_line} (#202): where the chapter's
    facts open in index.html (#topic/<key>), how many knowledge-base facts and
    sources it rests on, and one chip per source (◆ database, ¶ paper) with its
    fact count in this chapter: `href` where it opens in index.html (#source/<id>),
    `ref` its reference entry (the PDF). A database searched under several names
    is one chip, opening the name that gave the most facts here."""
    empty = {"topic_href": "#facts", "topic_count": None, "sources_line": []}
    if memory is None:
        return lambda topic: empty
    from core.fact_memory import views
    labels = views.report_labels(memory)
    kinds = {s["source_id"]: s["source_type"] for s in memory["sources"]}
    per_topic: Dict[str, Counter] = defaultdict(Counter)
    for e in views.facts(memory):
        per_topic[e["topic"]][e["source_id"]] += 1

    def links(topic: str) -> Dict[str, Any]:
        counts = per_topic.get(topic)
        if not counts:
            return {**empty, "topic_href": f"#topic/{topic}"}
        by_label: Dict[str, List[str]] = defaultdict(list)
        for sid, _ in counts.most_common():
            by_label[labels.get(sid, sid)].append(sid)
        chips = []
        for label, sids in sorted(by_label.items(), key=lambda kv: -sum(counts[s] for s in kv[1])):
            c = cites.get(label)
            chips.append({"label": c["short"] if c else label, "paper": kinds.get(sids[0]) == "literature",
                          "href": f"#source/{sids[0]}", "ref": c["anchor"] if c else "",
                          "n": sum(counts[s] for s in sids)})
        return {"topic_href": f"#topic/{topic}",
                "topic_count": {"facts": sum(counts.values()), "sources": len(counts)}, "sources_line": chips}

    return links


def _link_database_replies(references: List[Dict[str, Any]], memory: Optional[dict]) -> None:
    """Give each database reference's per-name links where that name's reply opens
    in index.html (`package_file`: #source/<id>, #202), as paper references open
    their paper."""
    if memory is None:
        return
    by_name = {(s.get("db"), name): s["source_id"] for s in memory["sources"] if s["source_type"] == "database"
               for name in s.get("found_by_names") or []}
    for ref in references:
        dbs = ("WRiMS", "WoRMS") if ref.get("key") in ("WRiMS", "WoRMS") else (ref.get("key"),)
        for v in ref.get("variant_links") or []:
            sid = next((by_name[(db, v.get("name"))] for db in dbs if (db, v.get("name")) in by_name), None)
            if sid:
                v["package_file"] = f"#source/{sid}"


def _fact_resolver(memory: Optional[dict]) -> Callable[[str], Optional[Dict[str, Any]]]:
    """fact id -> {source, paper, page, href}: the source's name as the reference
    list keys it, the paper page the passage is on, and where the fact opens in
    index.html (#fact/<id>: the passage in its paper, or the database record)."""
    if memory is None:
        return lambda fid: None
    from core.fact_memory import views
    labels = views.report_labels(memory)
    by_id = {e["fact_id"]: e for e in memory["evidence"]}

    def resolve(fid: str) -> Optional[Dict[str, Any]]:
        e = by_id.get(fid)
        if not e:
            return None
        sid, paper = e["source_id"], e["source_type"] == "literature"
        return {"source": labels.get(sid, sid), "paper": paper, "page": e.get("page") if paper else None,
                "href": f"#fact/{fid}"}

    return resolve


def _page_order(page: str):
    return (0, int(page), "") if page.isdigit() else (1, 0, page)


def _by_source(fact_ids: List[str], resolve) -> List[Dict[str, Any]]:
    """One entry per source the facts come from, in order, linking to that
    source's first fact. A paper's entry lists the pages its facts are on, each
    linking to the first of them on that page (#240: readers see "pp. 4, 7", never
    a fact id)."""
    out: Dict[str, Dict[str, Any]] = {}
    for fid in fact_ids:
        r = resolve(fid)
        if not r or r["source"] in INTERNAL_SOURCE_LABELS:
            continue
        entry = out.setdefault(r["source"], {**r, "pages": {}})
        if r.get("page") is not None:
            entry["pages"].setdefault(str(r["page"]), r["href"])
    return [{**e, "pages": [{"page": p, "href": e["pages"][p]} for p in sorted(e["pages"], key=_page_order)]}
            for e in out.values()]


def _cite(refs: List[Dict[str, Any]], cites: Dict[str, Dict[str, Any]], style: str) -> Optional[Dict[str, Any]]:
    """An inline citation in the reader's reference style, each part opening its fact:
    numbered "[1,3]", Vancouver superscript, APA "(GBIF, 2026; Becker et al., 2023)",
    Harvard "(GBIF 2026; Becker et al. 2023)". A paper's part adds its pages
    ("Becker et al., 2023, pp. 4, 7"; numbered parts then split by "; "). None when
    no source has a reference."""
    numbered = style in ("numbered", "vancouver_superscript")
    parts: Dict[int, Dict[str, Any]] = {}
    for r in refs:
        c = cites.get(r["source"])
        if not c:
            continue
        pages = r.get("pages") or []
        if c["n"] in parts:  # a paper found twice: one reference, its pages together
            have = parts[c["n"]]["pages"]
            have += [p for p in pages if p["page"] not in {h["page"] for h in have}]
            have.sort(key=lambda p: _page_order(p["page"]))
            continue
        # href: the fact (the interactive file); ref: its reference entry (the PDF, #202)
        parts[c["n"]] = {"n": c["n"], "text": str(c["n"]) if numbered else c["author_date"], "href": r["href"],
                         "ref": c["anchor"], "pages": list(pages)}
    if not parts:
        return None
    ordered = sorted(parts.values(), key=lambda p: p["n"]) if numbered else list(parts.values())
    paged = any(p["pages"] for p in ordered)
    return {"parts": ordered, "sup": style == "vancouver_superscript",
            "open": "[" if numbered else "(", "close": "]" if numbered else ")",
            "sep": ("; " if paged else ",") if numbered else "; "}


# Long lists (#200): the report shows the first rows and the count; the full list
# is one click away in the evidence package, so nothing leaves the reader's reach.
_MAX_ROWS = 6
_MAX_CELL = 120
# Database tables a chart draws in full (#199): the chart replaces the table.
_DRAWN_BY = {"impact_on_sectors": "impacts", "cbd_pathways": "pathways"}


def _shorten(blocks: Dict[str, Any], figures: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Shorten a chapter's long tables in place: at most _MAX_ROWS rows and
    _MAX_CELL characters a cell, each table saying how many rows it has and
    whether texts were cut. A table its chart draws in full keeps only its count.
    The country table is taken out and returned: the maps show it, Appendix A lists it."""
    countries, kept = None, []
    for t in blocks["tables"]:
        t["total"] = len(t["rows"])
        if t.get("field") == "countries":
            countries = t
            blocks["notes"].append(f"Status in {t['total']} countries: the full list is in Appendix A.")
            continue
        drawn = figures.get(_DRAWN_BY.get(t.get("field"), ""))
        if drawn and drawn["url"]:
            t["drawn"] = drawn["title"]
            t["rows"] = []
        else:
            rows = t["rows"][:_MAX_ROWS]
            t["cut"] = any(len(c) > _MAX_CELL for row in rows for c in row)
            t["rows"] = [[c if len(c) <= _MAX_CELL else c[:_MAX_CELL - 1].rstrip() + "…" for c in row]
                         for row in rows]
        kept.append(t)
    blocks["tables"] = kept
    return countries


def _italic(text: str, species_name: str) -> str:
    """Mark the species name for italics (the template's *…* filter); the model
    does not do it reliably."""
    if not species_name or f"*{species_name}*" in text:
        return text
    return text.replace(species_name, f"*{species_name}*")


def _summary_notes(written: Dict[str, Any]) -> List[str]:
    """What the code check removed from a chapter's AI summary, and why (no hidden filters)."""
    notes = []
    if written.get("error"):
        notes.append("The AI summary could not be written for this chapter. Its database values are "
                     "listed below; every fact is in the evidence package.")
    dropped = written.get("dropped") or []
    if dropped:
        reasons = "; ".join(dict.fromkeys(d["reason"] for d in dropped))
        notes.append(f"{len(dropped)} AI-written {'sentence was' if len(dropped) == 1 else 'sentences were'} "
                     f"removed by the code check: {reasons}.")
    return notes


# =====================================================================
# Source cross-references (fact chips → Sources page anchors)
# =====================================================================
def _source_citations(
    references: List[Dict[str, str]],
    reference_style: str,
    citation_map: Optional[Dict[str, str]],
) -> Dict[str, Dict[str, str]]:
    """Map each source key → {anchor, marker, n, author_date, short} so a fact's
    source chip can link to its Sources-page entry (#ref-N) and show the
    citation marker, and a chapter citation can be written in the reader's style.

    Marker formats by style:
      numbered            → "[3]"
      apa                 → "(2026)"          (year only, APA short form)
      harvard             → "(Gherardi 2006)"  (no comma, full author-year)
      vancouver_superscript → "<sup>3</sup>"  (HTML; template renders |safe)

    Anchors are positional (ref-1, ref-2…), matching the template's
    `id="ref-{loop.index}"` on the references list — identical across styles.
    """
    citation_map = citation_map or {}
    out: Dict[str, Dict[str, str]] = {}
    for i, ref in enumerate(references, start=1):
        key = ref.get("key")
        if not key:
            continue

        if reference_style == "apa":
            full = citation_map.get(key, "")
            # "GBIF, 2026" → "(2026)"; drop the redundant source-name prefix.
            tail = full[len(key):].lstrip(", ").strip() if full.startswith(key) else full
            marker = f"({tail})" if tail else ""
        elif reference_style == "harvard":
            full = citation_map.get(key, "")
            # "Gherardi, 2006" → "(Gherardi 2006)" — drop comma between name and year.
            harvard_form = full.replace(", ", " ", 1) if ", " in full else full
            marker = f"({harvard_form})" if harvard_form else ""
        elif reference_style == "vancouver_superscript":
            # HTML superscript — rendered with |safe in the template.
            marker = f"<sup>{i}</sup>"
        else:
            # "numbered" (default)
            marker = f"[{i}]"

        cited = citation_map.get(key, "")
        author_date = cited or key
        if reference_style == "harvard":
            author_date = author_date.replace(", ", " ", 1)
        entry = {"anchor": f"ref-{i}", "marker": marker, "n": i, "author_date": author_date,
                 # a chip's label: the database name ("GBIF, 2026" -> "GBIF"), or a paper's "Author et al., Year"
                 "short": key if not cited or cited.startswith(key) else cited}
        for name in (key, *(ref.get("aliases") or [])):  # a paper found twice has one reference
            out.setdefault(name, entry)
        if key == "WRiMS":            # facts may carry either spelling
            out.setdefault("WoRMS", entry)
    return out


# =====================================================================
# Section + fact shaping
# =====================================================================
def _ordered_categories(
    selected: List[str], remaining_data: Dict[str, Any], summaries: Dict[str, Any]
) -> List[str]:
    """Selected categories first (display order), then any extra categories
    that carry data but weren't in the selection list, de-duplicated."""
    seen = set()
    ordered = []
    for cat in list(selected) + list(remaining_data.keys()) + list(summaries.keys()):
        if cat in seen:
            continue
        seen.add(cat)
        ordered.append(cat)
    return ordered


# =====================================================================
# Cover derivations
# =====================================================================
def _species_meta(species_name: str, cleaned_data: Dict[str, Any]) -> Dict[str, str]:
    """Pull cover taxonomy fields best-effort from taxonomic_identity."""
    def first(field: str) -> str:
        """Return the first fact string for a taxonomic_identity field, or '' if absent."""
        entries = cleaned_data.get("taxonomic_identity", {}).get(field, [])
        if entries and isinstance(entries, list):
            val = entries[0].get("fact")
            if isinstance(val, str):
                return val.strip()
        return ""

    return {
        "name": species_name,
        "common_name": first("vernacular_name") or first("common_name"),
        "authority": first("scientific_name_authorship") or first("authority") or first("authorship"),
        "family": first("family"),
    }


_TONE_OK = {"LC", "LEAST CONCERN", "NOT LISTED", "NO"}
_TONE_BAD_HINTS = ("union concern",)


def _verdict_tiles(indicators: List) -> List[Dict[str, str]]:
    """Map up to 4 non-empty risk indicators to cover verdict tiles with tones."""
    tiles = []
    for label, value in indicators:
        if not value or value == "—":
            continue
        tiles.append({"label": label, "value": value, "tone_class": _tone_for(label, value)})
        if len(tiles) == 4:
            break
    return tiles


def _tone_for(label: str, value: str) -> str:
    v = value.lower()
    if any(h in v for h in _TONE_BAD_HINTS):
        return "tone-bad"
    if value.upper() in _TONE_OK or v.startswith("not listed"):
        return "tone-ok"
    if label in ("EICAT", "SEICAT") or v == "yes":
        return "tone-warn"
    return "tone-ink"


# Wikimedia thumbnails are well under this; anything bigger is not a cover photo.
_MAX_COVER_PHOTO_BYTES = 10 * 1024 * 1024


def _cover_photo(species_name: str, universal_id: str, assets_dir: Path) -> tuple[str, str]:
    """Download a CC species photo locally; return (file_uri, credit) or ('','')."""
    try:
        from core.dashboard.image_fetchers import get_species_image_url
        from core.utils.config_loader import get_contact_email
        import requests

        image_url = get_species_image_url(species_name, universal_id=universal_id or None)
        if not image_url:
            return "", ""
        dest = assets_dir / "species_photo.jpg"
        from core.monitoring.network import timed_request

        with timed_request(
            requests.request, "GET", image_url,
            headers={"User-Agent": f"GuardIAS/1.0 (contact: {get_contact_email()})",
                     "Accept": "image/*"},
            timeout=15,
            stream=True,
        ) as resp:
            resp.raise_for_status()
            # A 200 can still be an HTML error page; WeasyPrint would then get a
            # broken "jpg". Stream with a cap so a huge body never sits in memory.
            content_type = resp.headers.get("Content-Type", "")
            if not content_type.startswith("image/"):
                logger.warning("Cover photo for %r is %r, not an image", species_name, content_type)
                return "", ""
            data = bytearray()
            for chunk in resp.iter_content(64 * 1024):
                data += chunk
                if len(data) > _MAX_COVER_PHOTO_BYTES:
                    logger.warning("Cover photo for %r exceeds %d bytes", species_name, _MAX_COVER_PHOTO_BYTES)
                    return "", ""
        dest.write_bytes(bytes(data))
        return dest.as_uri(), "Wikimedia Commons (CC)"
    except Exception as e:
        logger.warning("Cover photo fetch failed for %r: %s", species_name, e)
        return "", ""


def _silhouette(species_name: str) -> tuple[str, str, str]:
    """Resolve a PhyloPic silhouette; return (file_uri, attribution, page_url) or ('','','')."""
    sil = phylopic.fetch_silhouette(species_name)
    if not sil:
        return "", "", ""
    return Path(sil["path"]).as_uri(), sil.get("attribution", ""), sil.get("page_url", "")


def _distribution_map(universal_id: str, assets_dir: Path) -> tuple[str, str, list, list]:
    """Render world + Europe choropleth PNGs; return
    (world_uri, europe_uri, conflicts, unmapped). conflicts is a list of
    {"country", "sources"} dicts; unmapped is a list of {"locality", "status", "source"}
    dicts for marine/open-ocean localities; all empty when missing."""
    if not universal_id:
        return "", "", [], []
    try:
        from functionalities.report_generation.map_renderer import render_distribution_map_png
        written, conflicts, unmapped = render_distribution_map_png(universal_id, assets_dir)
        world = written["world"].as_uri() if "world" in written else ""
        europe = written["europe"].as_uri() if "europe" in written else ""
        return world, europe, conflicts, unmapped
    except Exception as e:
        logger.warning("Distribution map render failed for %s: %s", universal_id, e)
    return "", "", [], []


def _holdings(memory: Optional[dict]) -> Optional[Dict[str, Any]]:
    """The Knowledge base's "What GIAS holds" matrix (#264) for the at-a-glance page."""
    if memory is None:
        return None
    from core import figures
    from core.fact_memory import views
    return figures.holdings_table(views.holdings(memory), notes=views.topic_notes(memory))


def _evidence_overview(memory: Optional[dict], builder: ReportDataBuilder) -> Optional[Dict[str, Any]]:
    """Appendix B (#59, #56): how the report rests on its sources, from the fact memory.

    The totals and the warnings the facts per topic and source answer; the table
    itself is the at-a-glance page's "What GIAS holds" matrix (#264).
    """
    if memory is None:
        return None
    from core.fact_memory import views
    prov = views.provenance(memory)
    label = builder._humanize_category_name
    return {
        "numbers": views.key_numbers(memory),
        "single_source_sections": [label(t) for t in prov["single_source_sections"]],
        "thin_sources": prov["thin_sources"],
    }

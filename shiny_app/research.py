# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Deep research view (#105), slice 1: read-only topics, filters, sources list
and study panel over the workspace's research_state.

research_state is the Streamlit snapshot format (core/cache_layer/
workspace_snapshot.py), kept in its serialized form: PDFs are files
(`_uploaded_pdf_file`), never bytes in memory. Pure helpers + UI builders;
the server logic stays in app.py.
"""

from shiny import ui

from core.cache_layer.categorized_data_helpers import count_topic_stats
from core.registries.topic_registry import StandardTopicRegistry
from shiny_app.shell import set_input_js

YEAR_BOUNDS = (1990, 2026)
YEAR_DEFAULT = (2000, 2026)

_API_LABELS = {
    "semantic_scholar": "Semantic Scholar", "openalex": "OpenAlex", "europe_pmc": "Europe PMC",
    "doaj": "DOAJ", "google_scholar": "Google Scholar", "tavily": "Tavily",
}


def topic_label(key: str) -> str:
    topic = StandardTopicRegistry.get_topic(key)
    return topic.display_name if topic else key.replace("_", " ").title()


def research_sources(research_state: dict) -> dict:
    """Literature and uploaded sources; the six database (DCP) entries are not listed."""
    return {k: v for k, v in research_state.get("all_sources", {}).items() if not v.get("is_dcp_source")}


def has_pdf(source: dict) -> bool:
    return bool(source.get("uploaded_pdf") or source.get("_uploaded_pdf_file"))


def status_badge(source: dict) -> tuple[str, str]:
    """(label, Bootstrap colour) — the Streamlit list's status rules."""
    if source.get("merged"):
        n = source.get("merged_fact_count")
        return (f"✓ merged · {n} facts" if n else "✓ merged"), "success"
    if source.get("extraction_results"):
        return "● ready to merge", "warning"
    if source.get("suggested_topics_analysis") is not None:
        return "● analyzed", "warning"
    if has_pdf(source):
        return "▶ PDF ready", "primary"
    return "▶ not started", "secondary"


def relevance_badge(source: dict) -> tuple[str, str] | None:
    score = source.get("score") or 0.0
    if score >= 0.7:
        return "● strong match", "success"
    if score > 0:
        return "● possible", "warning"
    return None


def is_low_relevance(source: dict) -> bool:
    """Hidden behind the toggle: judged unrelated and not worked on yet."""
    return (bool(source.get("is_low_confidence")) and not has_pdf(source)
            and not source.get("extraction_results") and not source.get("is_manual_upload"))


def _badge(label: str, colour: str):
    return ui.span(label, class_=f"badge rounded-pill text-bg-{colour} fw-normal")


def topics_ui(research_state: dict, fields: dict, selected: list[str]):
    """1 · Topics: one checkbox per topic with its knowledge-base counts.
    `selected` keeps the user's ticks when the list is redrawn."""
    researched = set(research_state.get("researched_topics", []))
    keys = list(research_state.get("anchor_topics", [])) + list(research_state.get("custom_topics", []))
    choices = {}
    for key in keys:
        points, sources = count_topic_stats(fields.get(key, {}))
        if key in researched:
            detail = "✓ researched — use Find more sources below"
        elif points:
            detail = f"{points} data points · {sources} sources"
        else:
            detail = "no data yet"
        choices[key] = ui.TagList(ui.strong(topic_label(key)), ui.div(detail, class_="gias-muted small"))
    return ui.input_checkbox_group("research_topics", None, choices=choices, selected=selected, width="100%")


def filters_ui():
    """2 · Filters (used by Run Research from slice 2)."""
    return ui.layout_columns(
        ui.input_slider("research_years", "Publication year", min=YEAR_BOUNDS[0], max=YEAR_BOUNDS[1],
                        value=YEAR_DEFAULT, sep=""),
        ui.input_numeric("research_min_citations", "Min citations", value=0, min=0),
        ui.input_checkbox("research_open_access", "Open access only"),
        col_widths={"sm": (12, 12, 12), "lg": (6, 3, 3)},
    )


def source_row_ui(key: str, source: dict, active: bool):
    title = source.get("title") or "Untitled source"
    badges = [_badge(*status_badge(source))]
    if (relevance := relevance_badge(source)):
        badges.append(_badge(*relevance))
    if source.get("is_manual_upload"):
        badges.append(_badge("manual", "info"))
    return ui.tags.button(
        ui.div(title, class_="gias-source-title"),
        ui.div(*badges, class_="d-flex flex-wrap gap-1"),
        type="button",
        class_="gias-source-row" + (" is-active" if active else ""),
        onclick=set_input_js("open_source", key),
        title=title,
    )


def sources_list_ui(sources: dict, active_key: str | None, show_low: bool):
    if not sources:
        return ui.p("No sources yet. Select topics and run research, or add a PDF.", class_="gias-muted")
    rows = [source_row_ui(k, v, k == active_key) for k, v in sources.items() if show_low or not is_low_relevance(v)]
    return ui.div(*rows, class_="gias-source-list")


def _meta_line(source: dict):
    authors = source.get("authors") or []
    if isinstance(authors, list):
        authors = ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else "")
    parts = [p for p in (authors, str(source.get("publication_year") or ""), source.get("journal_name")) if p]
    return ui.p(" · ".join(parts), class_="gias-muted") if parts else None


def study_panel_ui(source: dict | None):
    if source is None:
        return ui.p("← Select a source from the list to open it here and start analyzing.", class_="gias-muted")
    apis = source.get("source_api") or []
    apis = [apis] if isinstance(apis, str) else apis
    via = " · ".join(_API_LABELS.get(a, a) for a in apis)
    links = []
    if source.get("doi"):
        links.append(ui.tags.a(f"DOI {source['doi']}", href=f"https://doi.org/{source['doi']}", target="_blank", rel="noopener"))
    elif source.get("url") and not source.get("is_manual_upload"):
        links.append(ui.tags.a(source.get("domain") or "Open source ↗", href=source["url"], target="_blank", rel="noopener"))

    body = [
        ui.h4(source.get("title") or "Untitled source"),
        _meta_line(source),
        ui.p(*links) if links else None,
        ui.p(f"via {via}", class_="gias-muted small") if via else None,
        ui.p("📄 PDF attached" if has_pdf(source) else "No PDF yet.", class_="small"),
    ]
    if source.get("merged"):
        topics = [topic_label(t) for t, r in (source.get("extraction_results") or {}).items() if r.get("extraction_status") == "success"]
        body.append(ui.div(f"✓ {source.get('merged_fact_count') or 0} facts merged into the knowledge base.", class_="alert alert-success py-2"))
        if topics:
            body.append(ui.p("Topics merged: " + ", ".join(topics), class_="gias-muted small"))
    else:
        analysis = source.get("suggested_topics_analysis") or {}
        suggestions = analysis.get("suggestions") or {}
        if suggestions:
            body.append(ui.strong("Suggested topics"))
            body.append(ui.tags.ul(*[
                ui.tags.li(f"{topic_label(t)} — {s.get('score', 0):.0%}", ui.div(s.get("reasoning", ""), class_="gias-muted small"))
                for t, s in sorted(suggestions.items(), key=lambda kv: -(kv[1].get("score") or 0))
            ]))
        results = source.get("extraction_results") or {}
        if results:
            body.append(ui.strong("Extracted"))
            body.append(ui.tags.ul(*[
                ui.tags.li(f"{topic_label(t)} — {len(r.get('extracted_data') or {})} facts ({r.get('extraction_status')})")
                for t, r in results.items()
            ]))
    body.append(ui.p("Analyze, extract and merge arrive in the next slices.", class_="gias-muted small mt-3"))
    return ui.div(*body)

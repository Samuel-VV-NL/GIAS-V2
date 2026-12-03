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

from dataclasses import dataclass
from typing import Any

from shiny import ui

from core.cache_layer.categorized_data_helpers import count_topic_stats
from core.registries.topic_registry import StandardTopicRegistry
from shiny_app import research_service
from shiny_app.jobs import ACTIVE
from shiny_app.research_service import api_label
from shiny_app.shell import set_input_js

YEAR_BOUNDS = (1990, 2026)
YEAR_DEFAULT = (2000, 2026)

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
    """1 · Topics: a checkbox per topic still to research, with its
    knowledge-base counts; researched topics are listed but not tickable
    (as in Streamlit; Reset re-runs them). `selected` keeps the user's ticks
    when the list is redrawn."""
    researched = set(research_state.get("researched_topics", []))
    keys = list(research_state.get("anchor_topics", [])) + list(research_state.get("custom_topics", []))
    choices, done = {}, []
    for key in keys:
        points, sources = count_topic_stats(fields.get(key, {}))
        counts = f"{points} data points · {sources} sources" if points else "no data yet"
        if key in researched:
            done.append(ui.div(ui.strong(topic_label(key)), ui.div("✓ researched — use Find more sources below", class_="gias-muted small"),
                               class_="gias-topic-done"))
        else:
            choices[key] = ui.TagList(ui.strong(topic_label(key)), ui.div(counts, class_="gias-muted small"))
    return ui.TagList(
        ui.input_checkbox_group("research_topics", None, choices=choices, selected=[s for s in selected if s in choices], width="100%"),
        ui.div(*done, class_="gias-topic-grid mt-2") if done else None,
    )


def round_status_ui(job):
    """Progress of the research round job, or its outcome."""
    if job is None:
        return None
    p = job.progress
    if job.status in ("queued", "running"):
        if job.stop.is_set():
            return ui.p("Stopping after the current searches…", class_="gias-muted")
        if not p.get("topic"):
            return ui.p("Starting research…", class_="gias-muted")
        apis = p.get("apis_done") or []
        return ui.div(
            ui.p(ui.strong(f"Searching {topic_label(p['topic'])}"), f" — topic {p.get('topic_index')} of {p.get('topic_count')}"),
            ui.tags.progress(value=str(p.get("topic_index", 1) - 1), max=str(p.get("topic_count", 1)), style="width:100%;"),
            ui.p(f"{p.get('new_sources', 0)} new source(s) so far" + (f" · done: {', '.join(apis)}" if apis else ""), class_="gias-muted small"),
            class_="gias-card-paper border rounded-3 p-3",
        )
    result = job.result or {}
    if job.status == "done":
        errors = result.get("errors") or []
        return ui.div(
            ui.p(f"Research complete: {result.get('new', 0)} new source(s)."),
            ui.p("Some searches failed: " + "; ".join(errors), class_="text-warning small") if errors else None,
            class_="alert alert-success py-2",
        )
    if job.status == "failed":
        return ui.p(f"Research failed: {job.error}", class_="text-danger")
    return ui.p("Research stopped.", class_="gias-muted")


def filters_ui():
    """2 · Filters for Run Research."""
    return ui.layout_columns(
        ui.input_slider("research_years", "Publication year", min=YEAR_BOUNDS[0], max=YEAR_BOUNDS[1],
                        value=YEAR_DEFAULT, sep=""),
        ui.input_numeric("research_min_citations", "Min citations", value=0, min=0),
        ui.input_checkbox("research_open_access", "Open access only"),
        col_widths={"sm": (12, 12, 12), "lg": (6, 3, 3)},
    )


def source_row_ui(key: str, source: dict, active: bool, latest_round: str | None = None):
    title = source.get("title") or "Untitled source"
    badges = [_badge(*status_badge(source))]
    if latest_round and source.get("found_in_round") == latest_round:
        badges.insert(0, _badge("new", "info"))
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


def sources_list_ui(sources: dict, active_key: str | None, show_low: bool, latest_round: str | None = None):
    """Sources in arrival order: new ones are appended, nothing re-sorts under the user."""
    if not sources:
        return ui.p("No sources yet. Select topics and run research, or add a PDF.", class_="gias-muted")
    hidden = sum(1 for v in sources.values() if is_low_relevance(v))
    rows = [source_row_ui(k, v, k == active_key, latest_round) for k, v in sources.items() if show_low or not is_low_relevance(v)]
    note = ui.p(f"{hidden} low-relevance source(s) hidden.", class_="gias-muted small mb-1") if hidden and not show_low else None
    return ui.div(note, ui.div(*rows, class_="gias-source-list"))


def _meta_line(source: dict):
    authors = source.get("authors") or []
    if isinstance(authors, list):
        authors = ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else "")
    parts = [p for p in (authors, str(source.get("publication_year") or ""), source.get("journal_name")) if p]
    return ui.p(" · ".join(parts), class_="gias-muted") if parts else None


@dataclass
class StudyView:
    """What the study panel shows for the opened source."""
    key: str
    source: dict
    pdf_src: str | None = None      # iframe URL of the source's PDF, if it has one
    fetch_job: Any = None           # latest jobs for this source (shiny_app.jobs.Job)
    analyze_job: Any = None
    ticked: list[str] | None = None  # extraction topics the user ticked, kept across redraws


def action_js(action: str, key: str) -> str:
    """onclick for a study-panel button: one event input for every source action."""
    return set_input_js("study_action", {"action": action, "key": key})


def extract_topics_id(source: dict) -> str:
    """Per-source input id, so one paper's ticks never carry over to another."""
    return "extract_topics_" + "".join(c for c in str(source.get("id", "")) if c.isalnum())


def _running(job) -> bool:
    return job is not None and job.status in ACTIVE


def _button(label: str, action: str, key: str, primary: bool = False, disabled: bool = False):
    return ui.tags.button(label, type="button", disabled=disabled or None,
                          class_="btn btn-sm " + ("btn-primary" if primary else "btn-outline-secondary"),
                          onclick=action_js(action, key))


def _pdf_section(view: StudyView):
    source, key = view.source, view.key
    if view.pdf_src:
        return ui.div(
            ui.div(ui.span("📄 PDF attached", class_="small"), _button("Clear PDF", "clear_pdf", key),
                   class_="d-flex flex-wrap align-items-center gap-2"),
            ui.tags.details(
                ui.tags.summary("View source PDF"),
                ui.tags.iframe(src=view.pdf_src, title="Source PDF", loading="lazy", style="width:100%;height:75vh;border:0;"),
                class_="mt-2",
            ),
            class_="mb-3",
        )
    job = view.fetch_job
    if _running(job):
        status = ui.p("⏳ Fetching PDF…", class_="small")
    elif job is not None and job.status == "failed":
        status = ui.p(f"⚠ Auto fetch failed — upload the PDF. ({job.error})", class_="small text-warning")
    else:
        status = ui.p("No PDF yet." if not source.get("is_dcp_source") else "Database source: no PDF.", class_="small")
    actions = []
    if not _running(job) and research_service.can_fetch_pdf(source):
        actions.append(_button("Fetch PDF" if job is None else "Retry fetch", "fetch_pdf", key))
    return ui.div(
        status,
        ui.div(*actions, class_="d-flex gap-2 mb-2") if actions else None,
        ui.input_file("study_pdf_upload", "Upload the PDF yourself", accept=[".pdf"]),
        class_="mb-3",
    )


def _analysis_section(view: StudyView):
    source, key, job = view.source, view.key, view.analyze_job
    analysis = source.get("suggested_topics_analysis")
    if _running(job):
        return ui.p("⏳ " + (job.progress.get("stage") or "Analyzing study…"), class_="small")
    failed = ui.p(f"Analysis failed: {job.error}", class_="text-danger small") if job is not None and job.status == "failed" else None
    if analysis is None:
        return ui.div(failed, _button("Analyze study", "analyze", key, primary=True, disabled=not view.pdf_src),
                      ui.p("Upload or fetch a PDF first.", class_="gias-muted small") if not view.pdf_src else None)
    parts = []
    if source.get("translated_from"):
        lang = source["translated_from"]
        parts.append(ui.p(f"⚠ Translation from {lang} failed — data extracted from the original text. Verify data quality carefully."
                          if source.get("translation_failed") else f"This document was automatically translated from {lang} before extraction.",
                          class_="small " + ("text-warning" if source.get("translation_failed") else "gias-muted")))
    if analysis.get("status") == "failed" or not analysis.get("has_structure"):
        parts.append(ui.p(f"Analysis: {analysis.get('error_message') or 'Analysis failed'}", class_="small"))
        parts.append(_button("Re-analyze", "reanalyze", key))
        return ui.div(*parts)
    suggestions = analysis.get("suggestions") or {}
    base = list(source.get("pre_analysis_topics", source.get("topics", [])))
    ranked = sorted(((t, d) for t, d in suggestions.items() if t not in base), key=lambda kv: -(kv[1].get("score") or 0))
    if not base and not ranked:
        parts.append(ui.p("No topics found.", class_="gias-muted small"))
    else:
        def confidence(score: float) -> str:
            return "Strong match" if score >= 0.9 else "Likely" if score >= 0.7 else "Possible"
        choices = {t: ui.TagList(topic_label(t), " — ", ui.em(confidence(d.get("score") or 0)),
                                 ui.div(d.get("reasoning", ""), class_="gias-muted small"))
                   for t, d in ranked}
        default = [t for t, d in ranked if (d.get("score") or 0) >= 0.9]
        selected = [t for t in view.ticked if t in choices] if view.ticked is not None else default
        parts.append(ui.p("Topics to extract — check to include:", class_="small mb-1"))
        if base:
            parts.append(ui.p("Always included (research topics): " + ", ".join(topic_label(t) for t in base), class_="gias-muted small"))
        if choices:
            parts.append(ui.input_checkbox_group(extract_topics_id(source), None, choices=choices, selected=selected, width="100%"))
    parts.append(_button("Re-analyze", "reanalyze", key))
    return ui.div(*parts)


def study_panel_ui(view: StudyView | None):
    if view is None:
        return ui.p("← Select a source from the list to open it here and start analyzing.", class_="gias-muted")
    source = view.source
    apis = source.get("source_api") or []
    apis = [apis] if isinstance(apis, str) else apis
    via = " · ".join(api_label(a) for a in apis)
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
        _pdf_section(view),
    ]
    if source.get("merged"):
        topics = [topic_label(t) for t, r in (source.get("extraction_results") or {}).items() if r.get("extraction_status") == "success"]
        body.append(ui.div(f"✓ {source.get('merged_fact_count') or 0} facts merged into the knowledge base.", class_="alert alert-success py-2"))
        if topics:
            body.append(ui.p("Topics merged: " + ", ".join(topics), class_="gias-muted small"))
    else:
        body.append(_analysis_section(view))
    return ui.div(*body)

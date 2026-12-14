# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Deep research view (#105), slice 1: read-only topics, filters, sources list
and study panel over the workspace's research_state.

research_state is the workspace snapshot format (core/cache_layer/
workspace_snapshot.py), kept in its serialized form: PDFs are files
(`_uploaded_pdf_file`), never bytes in memory. Pure helpers + UI builders;
the server logic stays in app.py.
"""

import html
import json
from urllib.parse import quote
from dataclasses import dataclass, field
from typing import Any

from shiny import ui

from core.fact_memory.evidence_package import short_label
from core.fact_memory.views import topic_note_text
from core.registries.topic_registry import StandardTopicRegistry
from shiny_app import research_service
from shiny_app.jobs import ACTIVE
from shiny_app.research_service import api_label, has_pdf, topic_label
from shiny_app import shell
from shiny_app.shell import set_input_js

YEAR_BOUNDS = (1990, 2026)
YEAR_DEFAULT = (2000, 2026)

ABOUT_DEEP_RESEARCH = """Deep Research finds **additional scientific sources** for your species beyond the six
biodiversity databases already searched.

**How it works:**
1. Pick the topics you want to find more evidence for.
2. Set filters (year range, citation threshold, open access).
3. Click **Run Research** — GIAS queries academic databases and the web in parallel.
4. Click a source in the results list to open it, then analyze and extract facts.
5. After review, merge the extracted facts into your knowledge base."""

ABOUT_EXTRACTION = """When you open a source, GIAS tries to **automatically fetch the PDF** from the publisher.
If that fails — paywalled or bot-protected — upload it yourself in the source panel.

**Once a PDF is available:**
1. **Analyze** — AI reads the paper and suggests which topics it can contribute to.
2. **Extract** — an AI pipeline pulls specific facts from the paper, one topic at a time.
3. **Review** — extracted facts are shown individually; untick any you want to discard.
4. **Merge** — accepted facts are added to the knowledge base, filed under their topic and tagged with the paper."""

def research_sources(research_state: dict) -> dict:
    """Literature and uploaded sources; the six database (DCP) entries are not listed."""
    return {k: v for k, v in research_state.get("all_sources", {}).items() if not v.get("is_dcp_source")}


def status_badge(source: dict) -> tuple[str, str]:
    """(label, Bootstrap colour) for a source's research status."""
    if source.get("merged"):
        n = source.get("merged_fact_count")
        return (f"✓ merged · {n} facts" if n else "✓ merged"), "success"
    if source.get("extraction_results"):
        return "● ready to merge", "warning"
    if source.get("suggested_topics_analysis") is not None:
        return "● analyzed", "warning"
    if has_pdf(source):
        return "PDF ready", "primary"
    return "not started", "secondary"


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


def topics_ui(research_state: dict, counts: dict, selected: list[str], notes: dict | None = None):
    """1 · Topics: a checkbox per topic still to research, with its
    knowledge-base counts; researched topics are listed but not tickable
    (Reset re-runs them). `selected` keeps the user's ticks
    when the list is redrawn. `notes`: what a topic holds besides its own facts
    (Species Interactions: its interactions, #259)."""
    researched = set(research_state.get("researched_topics", []))
    keys = list(research_state.get("anchor_topics", [])) + list(research_state.get("custom_topics", []))
    choices, done = {}, []
    for key in keys:
        points, sources = counts.get(key, (0, 0))
        note = (notes or {}).get(key)
        label = (f"{points} facts · {sources} sources" if points
                 else topic_note_text(note) if note else "no data yet")
        if key in researched:
            done.append(ui.div(ui.strong(topic_label(key)), ui.div("✓ researched — use Find more sources below", class_="gias-muted small"),
                               class_="gias-topic-done"))
        else:
            description = StandardTopicRegistry.get_short_descriptions().get(key)
            choices[key] = ui.TagList(ui.strong(topic_label(key)), " ", shell.help_icon(description) if description else None,
                                      ui.div(label, class_="gias-muted small"))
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
    """2 · Filters for Run Research (stacked: they live in the research sidebar)."""
    return ui.div(
        ui.input_slider("research_years", "Publication year", min=YEAR_BOUNDS[0], max=YEAR_BOUNDS[1],
                        value=YEAR_DEFAULT, sep="", width="100%"),
        ui.input_numeric("research_min_citations", shell.with_help(
            "Min citations", "Only show papers with at least this many citations. Papers with no citation data always pass through."),
            value=0, min=0, width="100%"),
        ui.input_checkbox("research_open_access", shell.with_help(
            "Open access only", "Only return papers with a freely available PDF (Semantic Scholar) or marked Open Access (Europe PMC).")),
    )


def filter_ui(sources: dict, selected: dict):
    """The Filter popover: topics, source type and status facets (only options that occur)."""
    topics = sorted({t for v in sources.values() for t in v.get("topics", [])})
    types = [t for t in ("Academic", "Web", "Manual") if any(research_service.source_type(v) == t for v in sources.values())]
    statuses = [s for s, test in research_service.STATUS_FACETS.items() if any(test(v) for v in sources.values())]
    if not (topics or types or statuses):
        return ui.p("No sources to filter yet.", class_="gias-muted small")
    return ui.div(
        ui.input_checkbox_group("filter_topics", "Topics", {t: topic_label(t) for t in topics}, selected=selected.get("topics") or []),
        ui.input_checkbox_group("filter_types", "Source type", types, selected=selected.get("types") or [], inline=True),
        ui.input_checkbox_group("filter_status", "Status", statuses, selected=selected.get("status") or []),
        class_="gias-filter",
    )


def custom_topic_ui(state: dict, chat: dict | None, busy: bool):
    """BETA custom topic: describe it, clarify with the AI, then confirm."""
    confirmed = [
        ui.div(
            ui.div(ui.strong(t), ui.div((state.get("custom_topic_interpretations", {}).get(t) or {}).get("interpretation", ""),
                                        class_="gias-muted small")),
            ui.tags.button("Delete", type="button", class_="btn btn-sm btn-outline-danger",
                           onclick=set_input_js("custom_topic_action", {"action": "delete", "topic": t})),
            class_="d-flex justify-content-between align-items-start gap-2 py-2 border-bottom",
        )
        for t in state.get("custom_topics", [])
    ]
    if chat is None:
        form = ui.div(
            ui.input_text("custom_topic_text", None, placeholder="Describe a custom topic…", width="100%"),
            ui.input_action_button("custom_topic_add", "+ Add", class_="btn-sm btn-outline-primary", disabled=busy),
            class_="d-flex gap-2 align-items-start",
        )
    else:
        done = chat["exchange_count"] >= research_service.MAX_CHAT_EXCHANGES
        reply = None
        if done:
            reply = ui.p("Exchange limit reached. Confirm or cancel.", class_="gias-muted small")
        else:
            options = [ui.tags.button(o, type="button", class_="btn btn-sm btn-outline-secondary text-start", disabled=busy or None,
                                      onclick=set_input_js("custom_topic_action", {"action": "reply", "text": o}))
                       for o in chat.get("options", [])]
            reply = ui.div(
                ui.div(*options, class_="d-grid gap-1 mb-2") if options else None,
                ui.div(ui.input_text("custom_topic_reply", None, placeholder="Type a reply…", width="100%"),
                       ui.input_action_button("custom_topic_send", "Send", class_="btn-sm btn-outline-primary", disabled=busy),
                       class_="d-flex gap-2 align-items-start"),
            )
        form = ui.div(
            ui.strong(chat["topic"]), ui.span(f" · {chat['exchange_count']} / {research_service.MAX_CHAT_EXCHANGES} exchanges", class_="gias-muted small"),
            ui.div(ui.markdown(chat["ai_text"]), class_="gias-card-paper border rounded-3 p-2 my-2"),
            ui.p("Thinking…", class_="gias-muted small") if busy else reply,
            ui.div(
                ui.tags.button("✓ Confirm", type="button", class_="btn btn-sm btn-primary", disabled=busy or None,
                               onclick=set_input_js("custom_topic_action", {"action": "confirm"})),
                ui.tags.button("Cancel", type="button", class_="btn btn-sm btn-outline-secondary",
                               onclick=set_input_js("custom_topic_action", {"action": "cancel"})),
                class_="d-flex gap-2",
            ),
        )
    return ui.div(form, ui.div(*confirmed, class_="mt-2") if confirmed else ui.p("No custom topics yet.", class_="gias-muted small mt-2"))


def _upload_name(source: dict):
    """An upload's file name, small under its real title (#105), so the user can
    still match it to their file. Nothing while the file name is the title."""
    name = source.get("pdf_filename")
    if not source.get("is_manual_upload") or not name or name == source.get("title"):
        return None
    return ui.div(name, class_="gias-upload-name")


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
        _upload_name(source),
        ui.div(*badges, class_="d-flex flex-wrap gap-1"),
        type="button",
        class_="gias-source-row" + (" is-active" if active else ""),
        # On narrow screens the study panel sits below the list: bring it into view.
        onclick=set_input_js("open_source", key) + "; if (window.innerWidth < 992) setTimeout(function () "
                "{ document.getElementById('study_panel').scrollIntoView({behavior: 'smooth'}); }, 300);",
        title=title,
    )


def sources_list_ui(sources: dict, active_key: str | None, show_low: bool, latest_round: str | None = None):
    """Sources in arrival order: new ones are appended, nothing re-sorts under the user."""
    if not sources:
        return ui.p("No sources yet. Select topics and run research, or add a PDF.", class_="gias-muted")
    hidden = sum(1 for v in sources.values() if is_low_relevance(v))
    rows = [source_row_ui(k, v, k == active_key, latest_round) for k, v in sources.items() if show_low or not is_low_relevance(v)]
    note = ui.p(f"{hidden} low-relevance source(s) hidden.", class_="gias-muted small mb-1") if hidden and not show_low else None
    # The scroll box is the output's wrapper (app.py), so a redraw keeps its position (#167).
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
    extract_job: Any = None
    figures_job: Any = None
    merge_job: Any = None
    file_route: str | None = None    # route serving this workspace's research files (figure images)
    ticked: list[str] | None = None  # extraction topics the user ticked, kept across redraws
    # Unticked facts. Not compared: a fact toggle is saved, but must not redraw
    # the panel (the checkbox already shows it; the open tab stays put).
    rejected: dict = field(default_factory=dict, compare=False)
    tab: str | None = field(default=None, compare=False)  # open results tab, kept across redraws
    # Ticked figure values (#150); not compared, like `rejected`.
    figures_approved: list = field(default_factory=list, compare=False)


def action_js(action: str, key: str) -> str:
    """onclick for a study-panel button: one event input for every source action."""
    return set_input_js("study_action", {"action": action, "key": key})


def extract_topics_id(source: dict) -> str:
    """Per-source input id, so one paper's ticks never carry over to another."""
    return "extract_topics_" + "".join(c for c in str(source.get("id", "")) if c.isalnum())


def default_ticks(source: dict) -> list[str]:
    """Suggested topics ticked by default: strong matches (score >= 0.9)."""
    base = set(source.get("pre_analysis_topics", source.get("topics", [])))
    suggestions = (source.get("suggested_topics_analysis") or {}).get("suggestions") or {}
    return [t for t, d in suggestions.items() if t not in base and (d.get("score") or 0) >= 0.9]


def _running(job) -> bool:
    return job is not None and job.status in ACTIVE


def _busy(text: str):
    """A running step: small spinner and what is happening."""
    return ui.p(ui.span(class_="spinner-border spinner-border-sm me-2", role="status", aria_hidden="true"), text, class_="small")


def _button(label: str, action: str, key: str, primary: bool = False, disabled: bool = False, tip: str | None = None):
    button = ui.tags.button(label, type="button", disabled=disabled or None,
                            class_="btn btn-sm " + ("btn-primary" if primary else "btn-outline-secondary"),
                            onclick=action_js(action, key))
    # Disabled buttons get no pointer events, so the tooltip sits on a wrapper.
    # No fade: a click often redraws the panel and removes the button while its
    # tooltip fades, and Bootstrap's fade callback then throws on the disposed
    # tooltip (#171).
    return ui.tooltip(ui.span(button, class_="d-inline-block", tabindex="0"), tip,
                      options={"animation": False}) if tip else button


def _pdf_section(view: StudyView):
    source, key = view.source, view.key
    if view.pdf_src:
        return ui.div(
            ui.div(ui.span(shell.icon("document"), " PDF attached", class_="small"), _button("Clear PDF", "clear_pdf", key),
                   class_="d-flex flex-wrap align-items-center gap-2"),
            class_="mb-3",
        )
    job = view.fetch_job
    if _running(job):
        status = _busy("Fetching PDF…")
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
        return _busy(job.progress.get("stage") or "Analyzing study…")
    failed = ui.p(f"Analysis failed: {job.error}", class_="text-danger small") if job is not None and job.status == "failed" else None
    if analysis is None:
        return ui.div(failed, _button("Analyze study", "analyze", key, primary=True, disabled=not view.pdf_src,
                                      tip="Upload a PDF first" if not view.pdf_src else
                                      "Scans the document for relevant topics and extracts the study context"),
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
        selected = [t for t in view.ticked if t in choices] if view.ticked is not None else default_ticks(source)
        parts.append(ui.p(shell.with_help("Topics to extract — check to include:", CONFIDENCE_HELP), class_="small mb-1"))
        if base:
            parts.append(ui.p(shell.with_help("Always included: " + ", ".join(topic_label(t) for t in base),
                                              "Selected as research topics in step 1"), class_="gias-muted small"))
        if choices:
            parts.append(ui.input_checkbox_group(extract_topics_id(source), None, choices=choices, selected=selected, width="100%"))
    parts.append(_button("Re-analyze", "reanalyze", key))
    return ui.div(*parts)


def _fact_value_text(value) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value) if value else "—"
    return "—" if value in (None, "") else str(value)


def _fact_toggle_js(key: str, topic: str, field_name: str) -> str:
    target = json.dumps({"key": key, "topic": topic, "field": field_name})
    return f"Shiny.setInputValue('fact_toggle', Object.assign({target}, {{included: this.checked}}), {{priority: 'event'}})"


def _topic_facts(view: StudyView, topic: str, result: dict):
    status = result.get("extraction_status", "failed")
    if status == "no_data":
        return ui.p("No relevant facts found for this topic in this document.", class_="gias-muted")
    if status != "success":
        return ui.p(f"Extraction failed: {result.get('error_message') or 'Unknown error'}", class_="text-danger")
    data = result.get("extracted_data") or {}
    if not data:
        return ui.p("No relevant data found for this topic in this document.", class_="gias-muted")
    rejected = set(view.rejected.get(topic) or []) if isinstance(view.rejected.get(topic), list) else set()
    rows = []
    for name, fact in sorted(data.items(), key=lambda kv: (kv[1].get("pdf_page_index") or 10_000) if isinstance(kv[1], dict) else 10_000):
        value = fact.get("value", "") if isinstance(fact, dict) else fact
        page = fact.get("pdf_page_index") if isinstance(fact, dict) else None
        merged = bool(view.source.get("merged"))
        has_text = bool(view.source.get("document"))
        rows.append(ui.div(
            ui.tags.label(
                # After a merge the facts are history: listed, not tickable.
                None if merged else ui.tags.input(type="checkbox", class_="form-check-input me-2",
                                                  checked=None if name in rejected else True,
                                                  onchange=_fact_toggle_js(view.key, topic, name)),
                ui.span("✗ ", title="Left out of the merge", class_="text-danger") if merged and name in rejected else None,
                ui.strong(name.replace("_", " ").title() + ": "), _fact_value_text(value),
                class_="form-check-label",
            ),
            (ui.tags.a(f"p. {page}", href="#", class_="small ms-2", data_show_page=str(page)) if has_text
             else ui.span(f"p. {page}", class_="gias-muted small ms-2")) if page else None,
            # Scrolls the paper text below to this fact's highlight (#102); shell.HEAD's script.
            ui.tags.a("show in text", href="#", class_="small ms-2", data_show_in_text=f"{topic}|{name}")
            if has_text else None,
            class_="gias-fact", data_key=f"{topic}|{name}",
            data_unticked="1" if merged and name in rejected else None,
        ))
    hint = f"{len(data)} facts" + ("." if view.source.get("merged") else " — untick any that are wrong.")
    return ui.div(ui.p(hint, class_="gias-muted small"), *rows, class_="gias-fact-list")


def _figure_toggle_js(key: str, value_id: str) -> str:
    target = json.dumps({"key": key, "value_id": value_id})
    return f"Shiny.setInputValue('figure_toggle', Object.assign({target}, {{approved: this.checked}}), {{priority: 'event'}})"


def _figure_value(view: StudyView, value: dict, value_id: str):
    """One printed value: unticked until the user approves it next to the image (#150)."""
    approved, merged = value_id in view.figures_approved, bool(view.source.get("merged"))
    topic = value.get("topic")
    if merged:
        box = ui.span("✓ ", title="Merged") if approved else None
    else:
        box = ui.tags.input(type="checkbox", class_="form-check-input me-2", checked=True if approved else None,
                            disabled=None if topic else True, onchange=_figure_toggle_js(view.key, value_id),
                            title=None if topic else "No topic: this value can't be merged")
    text = f"{value.get('value')} {value.get('unit') or ''}".strip()
    return ui.div(ui.tags.label(box, ui.strong((value.get("refers_to") or "Value") + ": "), text,
                                ui.span(" · " + (topic_label(topic) if topic else "no topic"), class_="gias-muted small"),
                                class_="form-check-label"), class_="gias-fact")


def _figures_panel(view: StudyView):
    """Each figure with its image, caption and the values printed in it; logos are left out."""
    readings = [r for r in view.source.get("figure_readings") or [] if r.get("figure_type") != "logo"]
    if not readings:
        return ui.p("No figures with data were found.", class_="gias-muted")
    cards = []
    for r in readings:
        page = r.get("page")
        file_name = f"{view.source.get('id', view.key)}_figures/{research_service.figure_file_name(r)}"
        values = [_figure_value(view, v, research_service.figure_value_id(r, i))
                  for i, v in enumerate(r.get("printed_values") or [])]
        cards.append(ui.div(
            ui.tags.img(src=f"{view.file_route}&file={quote(file_name)}", alt=r.get("caption") or "Figure",
                        loading="lazy", class_="gias-figure-img") if view.file_route else None,
            ui.div(
                ui.p(ui.strong(r.get("caption") or f"Figure {r.get('id')}"), " ",
                     ui.tags.a(f"page {page} ", shell.icon("external", 12), href=f"{view.pdf_src}#page={page}",
                               target="_blank", rel="noopener", class_="small") if page and view.pdf_src else None),
                ui.p(r.get("error") or r.get("description") or "", class_="gias-muted small"),
                *values,
                ui.p("No values printed in this figure.", class_="gias-muted small") if not values and not r.get("error") else None,
                class_="gias-figure-text"),
            class_="gias-figure"))
    hint = ("Values read from figures by AI, not copied from the text. They are unticked: tick only the ones you "
            "checked against the image.") if not view.source.get("merged") else "Values read from figures."
    return ui.div(ui.p(hint, class_="gias-muted small"), *cards)


def _figures_section(view: StudyView):
    """The Read figures button: after extraction, before merge (#150)."""
    source, key, job = view.source, view.key, view.figures_job
    if source.get("merged") or not research_service.extracted_topics(source):
        return None
    if _running(job):
        return _busy((job.progress or {}).get("stage") or "Reading figures…")
    failed = ui.p(f"Reading figures failed: {job.error}", class_="text-danger small") if job is not None and job.status == "failed" else None
    if source.get("figure_readings") is not None:
        return failed
    return ui.div(failed, _button("Read figures", "read_figures", key,
                                  tip="AI reads the values printed in this paper's figures; you approve each one"),
                  class_="my-2")


def _context_summary(context: dict):
    if context.get("context_status") == "failed":
        return ui.p(f"Context extraction failed: {context.get('error_message') or 'Unknown error'}", class_="text-warning")
    results = context.get("context_results") or {}
    if not results:
        return ui.p("No context data extracted.", class_="gias-muted")
    parts = []
    for name, data in results.items():
        label = name.replace("_", " ").title()
        if data.get("extraction_status") == "success" and data.get("fields_extracted"):
            parts.append(ui.strong(f"{label} ({data['fields_extracted']} fields)"))
            parts.append(ui.tags.ul(*[ui.tags.li(ui.strong(f.replace("_", " ").title() + ": "),
                                                 str(v.get("value", "N/A") if isinstance(v, dict) else v))
                                      for f, v in (data.get("extracted_data") or {}).items()]))
        else:
            parts.append(ui.p(f"{label}: no data extracted", class_="gias-muted small"))
    return ui.div(*parts, class_="gias-fact-list")


def _results_tabs(view: StudyView):
    source = view.source
    context, results = source.get("context_results"), source.get("extraction_results") or {}
    if not context and not results:
        return None
    panels = []
    if context:
        panels.append(ui.nav_panel("Paper summary", _context_summary(context), value="__summary__"))
    for topic, result in results.items():
        status = result.get("extraction_status")
        n = len(result.get("extracted_data") or {})
        label = f"{topic_label(topic)} ({n})" if status in ("success", "no_data") else f"{topic_label(topic)} ✕"
        panels.append(ui.nav_panel(label, _topic_facts(view, topic, result), value=topic))
    if source.get("figure_readings") is not None:
        n = sum(len(r.get("printed_values") or []) for r in source["figure_readings"])
        panels.append(ui.nav_panel(f"Figures ({n})", _figures_panel(view), value="__figures__"))
    values = ["__summary__"] * bool(context) + list(results) + ["__figures__"] * (source.get("figure_readings") is not None)
    return ui.navset_card_tab(*panels, id=results_tabs_id(source), selected=view.tab if view.tab in values else None)


def results_tabs_id(source: dict) -> str:
    return "study_tabs_" + extract_topics_id(source).removeprefix("extract_topics_")


def _extract_section(view: StudyView):
    source, key, job = view.source, view.key, view.extract_job
    if _running(job):
        p = job.progress
        return ui.div(_busy(f"{p.get('stage') or 'Extracting…'} ({p.get('done', 0)}/{p.get('total', '?')} topics done)"),
                      ui.tags.progress(value=str(p.get("done", 0)), max=str(p.get("total") or 1), style="width:100%;"))
    failed = ui.p(f"Extraction failed: {job.error}", class_="text-danger small") if job is not None and job.status == "failed" else None
    # The button is its own output: its count follows the ticks without redrawing the panel (#103, #167).
    return ui.div(failed, ui.output_ui("study_extract_button"), class_="my-2")


def extract_button_ui(view: StudyView, ticked: list[str] | None):
    """'Extract data for N topics' for the ticks as they are now (None: not drawn yet)."""
    source, key = view.source, view.key
    pending = research_service.topics_to_extract(source)
    ticked = ticked if ticked is not None else (view.ticked if view.ticked is not None else default_ticks(source))
    # Ticked topics already assigned to the source are counted once, as pending.
    n = len(set(pending) | {t for t in ticked if t not in source.get("topics", [])})
    if n == 0:
        return None
    return _button(f"Extract data for {n} topic{'s' if n != 1 else ''}", "extract", key, primary=True,
                   tip="Run AI extraction for these topics using this source's PDF")


def _merge_section(view: StudyView):
    source, key, job = view.source, view.key, view.merge_job
    results = source.get("extraction_results") or {}
    n = sum(len(r.get("extracted_data") or {}) for r in results.values() if r.get("extraction_status") == "success")
    if not n:
        return None
    if _running(job):
        return _busy("Merging into the knowledge base…")
    failed = ui.p(f"Merge failed: {job.error}", class_="text-danger small") if job is not None and job.status == "failed" else None
    return ui.div(
        failed,
        ui.div(f"{n} fact{'s' if n != 1 else ''} proposed by AI · review the tabs above and untick what's wrong, then merge.",
               class_="alert alert-info py-2 small"),
        _button("✓ Merge into knowledge base", "merge", key, primary=True, disabled=_running(view.extract_job),
                tip="Merge becomes available once all topics are extracted" if _running(view.extract_job)
                else "Add the ticked facts from this source to the knowledge base"),
    )


CONFIDENCE_HELP = ("Confidence is an AI estimate of how likely each topic is covered, based on the document's table of "
                   "contents. Strong match: the section is named after or explicitly covers the topic. Likely: the section "
                   "clearly relates to it. Possible: only a tangential mention is likely. Always review extracted facts before merging.")


def _provenance(source: dict, via: str):
    """How the source was found: APIs (search terms on hover), and for web results
    their badges and search relevance."""
    if not via:
        return None
    apis = source.get("source_api") or []
    is_web = "tavily" in ([apis] if isinstance(apis, str) else apis)
    terms = list(dict.fromkeys(t for t in source.get("search_terms_used", []) if t))
    line = (ui.p(shell.with_help(f"via {via}", "Search terms: " + " · ".join(terms)), class_="gias-muted small")
            if terms and not is_web else ui.p(f"via {via}", class_="gias-muted small"))
    if not is_web:
        return line
    score = source.get("score") or 0
    institution = source.get("journal_name") or source.get("domain") or "institutional source"
    return ui.div(
        line,
        ui.div(ui.span("Web search result", class_="badge text-bg-info fw-normal"),
               ui.span("From GuardIAS", class_="badge text-bg-warning fw-normal") if "guardias.eu" in (source.get("domain") or "") else None,
               class_="d-flex gap-1 mb-1"),
        ui.div(f"Search relevance: {int(score * 100)}% ", shell.help_icon(
            f"Found via AI-powered web search on institutional sources ({institution}). The score reflects how closely "
            "this document matched the web search query for this topic."), class_="small gias-muted mb-2") if score > 0 else None,
    )


def _text_legend(tints: dict):
    """Which colour is which topic in this paper, and what faded and struck mean."""
    return ui.p(
        *[ui.span(ui.span(short_label(topic_label(t)), class_="hl-code"), topic_label(t), class_="hl-tag",
                  style=f"--hl:{tint}") for t, tint in tints.items()],
        " · striped: several topics · ", ui.tags.mark("faded", class_="unticked"), " unticked or not merged · ",
        ui.tags.mark("struck", class_="removed"), " removed by the verifier (the list above says why). Click a "
        "highlight to find its fact; \"show in text\" or \"p. N\" on a fact jumps into the text.", class_="gias-muted small")


def _restore_js(key: str, topic: str, field_name: str) -> str:
    target = json.dumps({"key": key, "topic": topic, "field": field_name})
    return f"Shiny.setInputValue('fact_restore', Object.assign({target}, {{restored: this.checked}}), {{priority: 'event'}})"


def _removed_list(rows: list[dict], tints: dict, key: str | None, merged: bool):
    """Passages the verifier removed, each with why, and a "Keep anyway" box before
    the merge (#194). The box redraws nothing: the browser un-strikes the highlight."""
    if not rows:
        return None
    kept = sum(1 for r in rows if r["kept"])
    items = []
    for r in rows:
        value = str(r["value"] or "")
        if merged:
            choice = ui.span("Kept by you", class_="badge text-bg-light border fw-normal") if r["kept"] else None
        else:
            choice = ui.tags.label(ui.tags.input(type="checkbox", class_="form-check-input me-1",
                                                 checked=True if r["kept"] else None,
                                                 onchange=_restore_js(key, r["topic"], r["field"])),
                                   "Keep anyway", class_="small gias-keep-anyway") if key else None
        items.append(ui.div(
            ui.div(ui.span(topic_label(r["topic"]), class_="hl-tag", style=f"--hl:{tints.get(r['topic'], '')}"), " ",
                   ui.strong(r["field"].replace("_", " ").capitalize() + ": "), value[:300] + ("…" if len(value) > 300 else ""),
                   ui.span(f" p. {r['page']}", class_="gias-muted small") if r["page"] else None),
            ui.div("Removed: ", r["reason"], "." + ("" if r["placed"] else " Not found in the text, so not highlighted."),
                   class_="gias-muted small"),
            choice,
            class_="gias-removed-row", data_fact=r["fact_id"], data_kept="1" if r["kept"] else None,
        ))
    note = ("Tick \"Keep anyway\" where you disagree: a kept passage counts once you merge, marked as kept by you. "
            "It keeps the field name the extraction gave it."
            if not merged else "The paper is merged: these choices are final.")
    return ui.tags.details(
        ui.tags.summary(f"Removed by the verifier ({len(rows)})" + (f" · {kept} kept by you" if kept else ""),
                        class_="small fw-semibold"),
        ui.p(note, class_="gias-muted small mb-1"),
        *items,
        class_="gias-removed mb-2",
    )


def _topic_choice_js(key: str, row: dict, choice: str | None) -> str:
    target = json.dumps({"key": key, "topic": row["topic"], "field": row["field"], "suggested": row["suggested"],
                         "choice": choice})
    # The row shows the answer at once; nothing redraws (like a fact tick).
    return (f"this.closest('.gias-suggest-row').dataset.choice={json.dumps(choice or '')};"
            f"Shiny.setInputValue('topic_choice', {target}, {{priority: 'event'}})")


def _suggestion_list(rows: list[dict], tints: dict, key: str | None):
    """Passages the tagger says fit another topic better (#196), with Add tag / Dismiss.
    A tag puts the fact in that chapter too; it still counts once, under its own topic."""
    if not rows or not key:
        return None
    items = []
    for r in rows:
        value = str(r["value"] or "")
        tag = ui.span(topic_label(r["suggested"]), class_="hl-tag", style=f"--hl:{tints.get(r['suggested'], 'var(--line)')}")
        items.append(ui.div(
            ui.div(ui.span(topic_label(r["topic"]), class_="hl-tag", style=f"--hl:{tints.get(r['topic'], 'var(--line)')}"),
                   " may also fit ", tag),
            ui.div(ui.strong(r["field"].replace("_", " ").capitalize() + ": "), value[:300] + ("…" if len(value) > 300 else ""),
                   ui.span(f" p. {r['page']}", class_="gias-muted small") if r["page"] else None, class_="small"),
            ui.div(
                ui.tags.button("Add tag", type="button", class_="btn btn-sm btn-outline-primary gias-if-open",
                               onclick=_topic_choice_js(key, r, "added")),
                ui.tags.button("Dismiss", type="button", class_="btn btn-sm btn-outline-secondary gias-if-open",
                               onclick=_topic_choice_js(key, r, "dismissed")),
                ui.span("Tag added", class_="small gias-if-added"),
                ui.span("Dismissed", class_="small gias-muted gias-if-dismissed"),
                ui.tags.button("Undo", type="button", class_="btn btn-sm btn-link gias-if-done",
                               onclick=_topic_choice_js(key, r, None)),
                class_="d-flex flex-wrap align-items-center gap-1 mt-1"),
            class_="gias-suggest-row", data_fact=r["fact_id"], data_choice="added" if r["added"] else "",
        ))
    return ui.tags.details(
        ui.tags.summary(f"May also fit another topic ({len(rows)})", class_="small fw-semibold"),
        ui.p("Suggested by AI. Add tag shows the fact in that topic too (it still counts once, under its own topic); "
             "Dismiss hides the suggestion.", class_="gias-muted small mb-1"),
        *items,
        class_="gias-removed gias-suggest mb-2",
    )


def paper_text_ui(data: dict | None, translated_from: str | None = None, key: str | None = None,
                  merged: bool = False):
    """The paper as the text the extraction read, every passage highlighted (#102).
    Built by research_service.paper_text from the fact memory, with the evidence
    package's highlighting, so the app and the export show the same marks."""
    if not data:
        return None
    unplaced = data["unplaced"]
    keys = html.escape(json.dumps(data["keys"]), quote=True)
    removed = html.escape(json.dumps(data["removed"]), quote=True)
    tints = html.escape(json.dumps(data["tints"]), quote=True)
    return ui.tags.details(
        ui.tags.summary(shell.icon("document"), f" Paper text · {data['placed']} passage"
                        f"{'s' if data['placed'] != 1 else ''} highlighted", class_="gias-paper-summary"),
        _removed_list(data.get("removed_rows") or [], data["tints"], key, merged),
        _suggestion_list(data.get("suggestions") or [], data["tints"], key),
        _text_legend(data["tints"]),
        ui.p(f"Translated from {translated_from}: this is the English text the extraction read.",
             class_="gias-muted small") if translated_from else None,
        ui.HTML(f'<div class="gias-paper-text" data-keys="{keys}" data-removed="{removed}" data-tints="{tints}">'
                f'{data["html"]}</div>'),
        ui.div(
            ui.p(f"Not placed in the text ({len(unplaced)}): the quote was not found word for word, or the value "
                 "was read from a figure.", class_="gias-muted small mb-1"),
            ui.tags.ul(*[ui.tags.li(ui.strong(u["field"].replace("_", " ") + ": "), str(u["text"] or "")[:300])
                         for u in unplaced], class_="small"),
            class_="mt-2") if unplaced else None,
        open=True, class_="gias-paper mt-3",
    )


def study_panel_ui(view: StudyView | None):
    if view is None:
        return ui.div(shell.icon("document", 32), ui.p("Select a source from the list to open it here.", class_="mb-0"),
                      class_="gias-empty")
    source = view.source
    apis = source.get("source_api") or []
    apis = [apis] if isinstance(apis, str) else apis
    via = " · ".join(api_label(a) for a in apis)
    links = []
    if source.get("doi"):
        links.append(ui.tags.a(f"DOI {source['doi']} ", shell.icon("external", 14), href=f"https://doi.org/{source['doi']}", target="_blank", rel="noopener"))
    elif source.get("url") and not source.get("is_manual_upload"):
        links.append(ui.tags.a(source.get("domain") or "Open source", " ", shell.icon("external", 14), href=source["url"],
                               target="_blank", rel="noopener"))

    body = [
        ui.h2(source.get("title") or "Untitled source", class_="gias-study-title"),
        _upload_name(source),
        _meta_line(source),
        ui.p(*links) if links else None,
        _provenance(source, via),
        _pdf_section(view),
    ]
    if source.get("is_manual_upload"):
        body.append(_button("Delete this source", "delete", view.key))
    if source.get("merged"):
        topics = [topic_label(t) for t, r in (source.get("extraction_results") or {}).items() if r.get("extraction_status") == "success"]
        body.append(ui.div(f"✓ {source.get('merged_fact_count') or 0} facts merged into the knowledge base.", class_="alert alert-success py-2"))
        if topics:
            body.append(ui.p("Topics merged: " + ", ".join(topics), class_="gias-muted small"))
    else:
        body.append(_analysis_section(view))
        if source.get("suggested_topics_analysis") is not None or source.get("extraction_results"):
            body.append(_extract_section(view))
    body.append(_figures_section(view))
    body.append(_results_tabs(view))
    if not source.get("merged"):
        body.append(_merge_section(view))
    return ui.div(*body)

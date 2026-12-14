# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
GIAS — the Shiny app (#105, epic #77).

Workspace model: every piece of state belongs to a workspace id, never to
Shiny's per-connection session.id, so accounts (#76) can later map one user to
many workspaces. The id is the URL token `gias_cid`, which names the
workspace's cache folder.

Long work runs on the workspace JobRunner (jobs.py). A session only watches:
the runner notifies it from the worker thread, and the session bumps a
reactive counter on its own event loop (the reactive graph is not thread-safe).

Run from the repo root:  PYTHONPATH=. shiny run shiny_app/app.py
"""

import asyncio
import copy
import dataclasses
import os
import base64
import itertools
import logging
import re
import socket
import uuid
from datetime import datetime
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, quote

from shiny import App, reactive, render, req, ui
from starlette.responses import FileResponse, PlainTextResponse

from core.accounts import open_workspace
from core.cache_layer.cache_cleanup import delete_source_cache, start_session_gc
from core.cache_layer.workspace_snapshot import PDF_SUBDIR, serialize_research_state
from core.cache_layer.workspace_snapshot import STATE_FILENAME as SNAPSHOT_FILENAME
from core.dashboard.image_fetchers import get_species_image_url
from core import figures
from core.dashboard.species_data import get_taxonomic_data
from core.registries.topic_registry import StandardTopicRegistry
from core.utils.country_codes import ISO2_TO_ISO3
from core.utils.session_context import (
    CLIENT_TOKEN_RE,
    get_session_cache_base,
    get_session_cache_subdirectory,
    get_session_id,
    run_in_workspace,
)
from functionalities.data_aggregation.pipeline import DATABASE_NAMES
from functionalities.report_generation.report_renderer.phylopic import fetch_silhouette
from core.fact_memory import databases_off, load_memory, set_database_off, views
from core.services.topic_judge import judge_unplaced_facts
from core.fact_memory.evidence_package import build_package, own_use_adds
from core.monitoring import compute
from shiny_app import insights, knowledge_base, research, research_service, searches, shell, water_map
from shiny_app.jobs import ACTIVE, JobRunner
from shiny_app.species_search import species_search_job
from shiny_app.workspace_state import WorkspaceState

SEARCH = "species_search"
REPORT = "report"


def _set_changed(value: reactive.Value, new) -> None:
    """Set a reactive value only when its content changed.

    Shiny's Value.set skips only the identical object, so setting a fresh copy
    of equal data still redraws every output that reads it, on every job
    progress tick in the workspace (#167)."""
    with reactive.isolate():
        if value() == new:
            return
    value.set(new)


def _job_snapshot(job):
    """A job as it is now: its progress dict changes in place, so a view that
    holds the job itself would compare equal to the next one and never redraw."""
    return None if job is None else dataclasses.replace(job, progress=copy.deepcopy(job.progress))
RESEARCH_ROUND = "research_round"
REPORT_HELP = """**Build Report** assembles a citable PDF from the facts already in your knowledge base.

**How it works:**
1. Tick the topics you want to include in the report.
2. Choose a citation style for the references.
3. Click **Build report** — GIAS renders the PDF and shows it below.
4. Download it directly, or change selections and build again.

To inspect the underlying facts, return to the **Knowledge base** — this page is only for assembling the final report."""
# One merge per workspace at a time: it rewrites the species' knowledge base.
MERGE = "merge"
FIND_MORE = "find_more"
REFERENCE_STYLES = {
    "numbered": "Numbered [1][2] — inline brackets",
    "apa": "APA 7th (Author, Year)",
    "harvard": "Harvard (Author Year)",
    "vancouver_superscript": "Vancouver superscript¹",
}

MAP_EXTENTS = ("world", "europe")
# Longer than any species or common name; a pasted paragraph would only cost AI tokens.
MAX_QUERY_CHARS = 200


def _selected_species(ws: str) -> dict:
    """The workspace's selected species, for the monitoring record of its jobs (#125)."""
    state = STATE.get(ws)
    return {"species": state.get("selected_species"), "universal_id": state.get("universal_id")}


# Up to four jobs per workspace, one per kind (search, map, report, research
# round, per-source work), so one user cannot take every worker.
RUNNER = JobRunner(max_workers=8, per_workspace=4, grace_seconds=600, describe=_selected_species)
# One subscription per session covers jobs and state: the store announces
# changes through the runner.
STATE = WorkspaceState(on_change=RUNNER.notify)
logger = logging.getLogger(__name__)
# Signs every visitor in as this user, for trying accounts (#28) without a
# sign-in proxy. Never set it on a shared server.
_DEV_USER = os.environ.get("GIAS_DEV_USER") or None
if _DEV_USER:
    logger.warning("GIAS_DEV_USER is set: every visitor is signed in as %r", _DEV_USER)
# The workspace snapshot file: research_state is read and written here.
RESEARCH = WorkspaceState(on_change=RUNNER.notify, filename=SNAPSHOT_FILENAME, section="research_state",
                          # PDF bytes and OCR figures go to files next to the snapshot.
                          serialize=lambda state, folder: serialize_research_state(state, folder / PDF_SUBDIR))


def _search_and_select(species_name: str, update) -> dict:
    """Search job that makes the found species the workspace's selection.

    Done inside the job, not in a session, because the job may finish while no
    tab is open."""
    result = species_search_job(species_name, update)
    ws = get_session_id()  # the job's workspace, set by run_in_workspace
    previous = STATE.get(ws).get("universal_id")
    previous = previous if searches.is_plain_id(previous) else None  # its research is archived under this name
    RESEARCH.mutate(ws, lambda s: research_service.archive_research_for_new_search(
        s, result.get("universal_id"), previous, get_session_cache_base()))
    STATE.update(
        ws,
        selected_species=result.get("corrected_name"),
        universal_id=result.get("universal_id"),
        gbif_key=result.get("gbif_key"),
        original_query=result.get("original_query"),
        synonyms_searched=result.get("all_synonyms_searched", []),
        synonym_sources_failed=result.get("synonym_sources_failed", []),
    )
    return result


def _job_notice(job) -> tuple[str | None, str]:
    """(message, notification type) for a finished job; None for quiet kinds."""
    kind = job.kind.split(":")[0]
    if job.status == "failed":
        quiet = kind in ("distribution_map", "fetch_pdf")  # their panels show the error
        return (None if quiet else f"{kind.replace('_', ' ').capitalize()} failed: {job.error}", "error")
    if job.status == "cancelled":
        return (None if kind == "distribution_map" else "Stopped.", "message")
    # Every message below is built, so a non-dict result (fetch_pdf returns a
    # status string) must not reach .get(): that error closed the session.
    result = job.result if isinstance(job.result, dict) else {}
    return {
        "species_search": (f"Search finished: {result.get('corrected_name', '')}", "message"),
        "research_round": (f"Research complete: {result.get('new', 0)} new source(s).", "message"),
        "find_more": (f"Found {result.get('new', 0)} more source(s).", "message"),
        "analyze": ("Analysis finished — pick the topics to extract.", "message"),
        "extract": ("Extraction finished — review the facts, then merge.", "message"),
        "merge": (f"Merged {result.get('added', 0)} facts into the knowledge base.", "message"),
        "read_figures": (f"Read {result.get('figures', 0)} figures: {result.get('values', 0)} values to review.", "message"),
        "report": ("Report ready.", "message"),
    }.get(kind, (None, "message"))


def _merge_with_key(key: str, universal_id: str, update) -> dict:
    """Merge job; records which source it merges so only that source's panel shows it."""
    update(key=key)
    return research_service.merge_source_job(RESEARCH, STATE, key, universal_id, update)


def _reports_dir() -> Path:
    """The current workspace's report folder."""
    return get_session_cache_subdirectory("shiny_reports")


def _build_evidence_package(species_name: str, universal_id: str, report_filename: str, full_text: bool,
                            report_topics: list[str], report_files: dict | None = None) -> str | None:
    """The report package zip (#57, #208): the folder index.html navigates, with the
    PDF inside; returns its file name. None if it fails: the PDF is still kept.
    `full_text`: the user's own-use package (#213), named so it is not shared by mistake."""
    use = "_own-use" if full_text else ""
    stem = _UNSAFE_NAME_CHARS.sub("_", f"{species_name}_GIAS_{datetime.now():%Y-%m-%d_%H%M}{use}").strip("._")
    try:
        build_package(get_session_cache_base(create=False), universal_id, _reports_dir() / f"{stem}.zip",
                      _reports_dir() / report_filename, full_text, report_topics, report_files)
    except Exception:
        logger.exception("Evidence package failed")
        return None
    return f"{stem}.zip"


def _build_report(species_name: str, universal_id: str, categories: list[str], reference_style: str,
                  update) -> dict:
    """Report job: the report pipeline, PDF saved in the workspace, then the
    report package built with it (#104, #208): one to share, and one for the
    user's own use when that would hold more (a paper's full text or PDF, #213).

    The PDF and its build inputs go into workspace state, so a refresh, a second
    tab or a restart still finds the last report (#94).
    The pipeline reports progress only at 2 % and 85 %, so a cancel lands just
    before the PDF render, after the AI narrative calls. No progress call after
    the render: it is the cancel point, and a late cancel must not lose the PDF."""
    from functionalities.report_generation.pipeline import run_report_generation_pipeline

    update(fraction=0.0, message="Starting…")
    result = run_report_generation_pipeline(
        species_name=species_name,
        universal_id=universal_id,
        # The AI needs taxonomic context even though it is no topic choice
        selected_categories=["taxonomic_identity", *categories],
        reference_style=reference_style,
        progress_callback=lambda fraction, message: update(fraction=fraction, message=message),
    )
    if not result.get("success"):
        raise RuntimeError(result.get("error", "Report generation failed"))
    filename = _UNSAFE_NAME_CHARS.sub("_", result["report_filename"]).strip("._") or "report.pdf"
    (_reports_dir() / filename).write_bytes(result["pdf_bytes"])
    # index.html for the package (#209). When it failed, the reason is logged and
    # kept, and the Report page shows it: never a silent package without it.
    if not result.get("html_files"):
        logger.warning("index.html failed for %s: %s", universal_id, result.get("html_error"))
    report = {
        "filename": filename,
        "html_error": None if result.get("html_files") else result.get("html_error"),
        "package": _build_evidence_package(species_name, universal_id, filename, False,
                                           result.get("categories_included", []), result.get("html_files")),
        "package_own": _build_evidence_package(species_name, universal_id, filename, True,
                                               result.get("categories_included", []), result.get("html_files"))
                       if own_use_adds(get_session_cache_base(create=False), universal_id) else None,
        "universal_id": universal_id,
        "categories": list(categories),
        "reference_style": reference_style,
        "categories_included": result.get("categories_included", []),
    }
    # Kept per search, so reopening a past search shows its own last report.
    STATE.mutate(get_session_id(), lambda s: s.setdefault("reports", {}).__setitem__(universal_id, report))
    return report


app_ui = ui.page_sidebar(
    # "Served by" names the app copy, which shows nginx's routing by workspace.
    shell.sidebar(served_by=socket.gethostname()),
    shell.HEAD,
    shell.PLOTLY,  # Plotly maps: #106 country map, #221 water map
    ui.div(
        ui.output_ui("species_bar"),
        # Hidden tabs: the sidebar spine is the navigation.
        ui.navset_hidden(
            ui.nav_panel("Home", shell.home_ui(), value="home"),
            ui.nav_panel(
                "Search",
                shell.page_header(
                    "Search",
                    "Enter a species name. GIAS matches it to an accepted Latin name, then searches six "
                    "biodiversity databases across every known synonym.",
                ),
                ui.div(
                    ui.input_text("species", None, placeholder="e.g. red swamp crayfish, Procambarus clarkii, écrevisse rouge…",
                                  width="100%"),
                    ui.input_action_button("search", "Fetch species data", icon=shell.icon("search"), class_="btn-primary"),
                    ui.input_action_button("cancel", "Cancel", disabled=True, class_="btn-outline-secondary"),
                    class_="gias-search-box",
                ),
                ui.output_ui("search_progress"),
                ui.output_ui("search_tip"),
                value="search",
            ),
            ui.nav_panel("Knowledge base", ui.output_ui("knowledge_base_view"), value="knowledge_base"),
            ui.nav_panel(
                "Deep research",
                ui.output_ui("research_header"),
                ui.layout_sidebar(
                    ui.sidebar(
                        ui.div("1 · Topics", class_="gias-step-title"),
                        ui.output_ui("research_topics_ui"),
                        ui.accordion(
                            ui.accordion_panel(
                                "BETA · Custom topic",
                                ui.p("Last resort: extraction quality for custom topics is not guaranteed. "
                                     "Prefer the predefined topics where possible.", class_="small text-warning"),
                                ui.output_ui("custom_topic_ui"),
                            ),
                            open=False, class_="gias-beta",
                        ),
                        ui.div("2 · Filters", class_="gias-step-title"),
                        research.filters_ui(),
                        ui.div(
                            # Disabled buttons get no pointer events, so the tip sits on a wrapper.
                            ui.tooltip(
                                ui.span(ui.input_action_button("research_run", "Run Research", class_="btn-primary w-100"),
                                        class_="d-block flex-grow-1", tabindex="0"),
                                "Finds sources for the ticked topics. For topics already researched, use Find more sources.",
                            ),
                            ui.input_action_button("research_stop", "Stop", disabled=True, class_="btn-outline-secondary"),
                            class_="d-flex gap-2",
                        ),
                        ui.output_ui("research_round_status"),
                        ui.popover(
                            ui.tags.button(shell.icon("refresh"), ui.span("Reset & retry search"), type="button",
                                           class_="btn btn-sm gias-btn-quiet align-self-start"),
                            ui.p("Only use this if source finding hit errors (e.g. ran out of API credits). It re-searches your "
                                 "researched topics from scratch and adds any new results.", class_="small"),
                            ui.input_action_button("research_reset", "Reset & retry search", class_="btn-outline-secondary btn-sm"),
                            title="Reset & retry",
                        ),
                        width=340, open={"desktop": "open", "mobile": "always-above"}, max_height_mobile="none",
                        gap="0.75rem", class_="gias-research-sidebar",
                    ),
                    ui.div(
                        ui.div(
                            ui.div("3 · Sources", class_="gias-step-title"),
                            shell.help_button("extraction", "How extraction works"),
                            class_="gias-step-head",
                        ),
                        ui.layout_columns(
                            ui.div(
                                ui.div(
                                    ui.popover(
                                        ui.input_action_button("add_pdf_open", "Add PDF", icon=shell.icon("upload"), class_="btn-outline-primary btn-sm w-100"),
                                        ui.p("Upload PDFs from trusted sources. Topics are detected after you analyze them.", class_="small"),
                                        ui.input_file("manual_pdfs", None, accept=[".pdf"], multiple=True),
                                        title="Add papers",
                                    ),
                                    ui.popover(
                                        ui.input_action_button("filter_open", "Filter", icon=shell.icon("filter"), class_="btn-outline-primary btn-sm w-100"),
                                        ui.output_ui("research_filter_ui"),
                                        title="Filter sources",
                                    ),
                                    class_="d-grid gap-2 mb-2", style="grid-template-columns:1fr 1fr;",
                                ),
                                ui.input_switch("research_show_low", shell.with_help(
                                    "Show low relevance",
                                    "GIAS's relevance check found these papers mostly unrelated to the species or topic.")),
                                ui.div(ui.output_ui("research_sources_ui"), class_="gias-source-scroll"),
                                ui.tooltip(
                                    ui.input_action_button("find_more", "Find more sources", icon=shell.icon("search"),
                                                           class_="btn-outline-primary btn-sm w-100 mt-2"),
                                    "Searches again on the topics you already researched.",
                                ),
                                ui.output_ui("find_more_status"),
                            ),
                            # The paper text has its own output: the panel redraws on its jobs'
                            # progress, the text only when the paper's facts change (#102).
                            ui.card(ui.output_ui("study_panel"), ui.output_ui("paper_text"), full_screen=True,
                                    class_="gias-study-card"),
                            col_widths={"sm": (12, 12), "lg": (5, 7)},
                        ),
                    ),
                    fillable=False, border=False, bg="transparent",
                ),
                value="research",
            ),
            ui.nav_panel(
                "Report",
                shell.page_header(
                    "Build report",
                    "Pick the topics and a reference style, then build a citable PDF from your knowledge base.",
                    actions=(shell.nav_button("knowledge_base", "Knowledge base", "dashboard",
                                              tip="Inspect the data extracted during Deep research"),
                             shell.help_button("report")),
                ),
                ui.output_ui("report_merge_banner"),
                ui.output_ui("report_switch_note"),  # #238
                ui.layout_sidebar(
                    ui.sidebar(
                        ui.div("1 · Topics in report", class_="gias-step-title"),
                        ui.output_ui("report_topics"),
                        ui.div("2 · Reference style", class_="gias-step-title"),
                        ui.input_radio_buttons("report_style", None, choices=REFERENCE_STYLES),
                        ui.div("3 · Evidence package", class_="gias-step-title"),
                        insights.package_ui(),
                        ui.div(
                            ui.input_action_button("report_build", "Build report", class_="btn-primary flex-grow-1"),
                            ui.input_action_button("report_cancel", "Cancel", disabled=True, class_="btn-outline-secondary"),
                            class_="d-flex gap-2",
                        ),
                        ui.output_ui("report_status"),
                        ui.output_ui("report_stale"),
                        width=340, open={"desktop": "open", "mobile": "always-above"}, max_height_mobile="none",
                        gap="0.75rem", class_="gias-research-sidebar",
                    ),
                    ui.card(
                        ui.card_header("Preview"),
                        ui.output_ui("report_ready"),
                        full_screen=True, class_="gias-report-preview",
                    ),
                    fillable=False, border=False, bg="transparent",
                ),
                value="report",
            ),
            id="view",
            selected="home",
        ),
        class_="gias-main",
    ),
    theme=shell.THEME,
    window_title="GIAS · GuardIAS Intelligence Analyst System",
)


def _map_dir(universal_id: str, kb_revision: str):
    """The current workspace's folder for this species' map figures, per knowledge-base
    revision: a merge changes the distribution data, so the map is drawn again."""
    return get_session_cache_subdirectory(f"shiny_assets/{universal_id}/{kb_revision}")


def _map_files(universal_id: str, kb_revision: str) -> tuple[str, ...]:
    folder = _map_dir(universal_id, kb_revision)
    return tuple(str(p) for p in (folder / f"distribution_map_{e}.json" for e in MAP_EXTENTS) if p.exists())


def _kb_memory_data(species_name: str, universal_id: str) -> dict:
    """The Knowledge base's data from the fact memory (#145).

    `fields`: each topic's own facts as {field: [entry]} (the shape the views
    already draw); `tagged`: facts filed under another topic that a chapter
    also shows (#58); `counts`: {topic: (facts, sources)}; `sources`: databases
    with data. The identity card also gets the authority and name records.
    """
    # A search made before the AI fallback (#148) gets its unknown fields filed on first open.
    judge_unplaced_facts(get_session_cache_base(create=False), universal_id)
    memory = load_memory(get_session_cache_base(create=False), universal_id)
    topics = {e["topic"] for e in views.facts(memory)} | {t for e in views.facts(memory) for t in e["tags"]}
    fields = {t: views.facts_by_field(memory, t) for t in topics}
    fields["taxonomic_identity"] = views.facts_by_field(memory, "taxonomic_identity",
                                                      also_fields=("authority", "authorship", "species_name"))
    return {
        "fields": {t: f for t, f in fields.items() if f},
        "tagged": {t: f for t in topics if (f := views.facts_by_field(memory, t, tagged=True))},
        "counts": views.topic_counts(memory),
        # Species Interactions counts its interactions too (#259); the tile opens them.
        "notes": views.topic_notes(memory),
        # What GIAS holds, by topic and source (#264): the matrix and the species bar's total.
        "holdings": views.holdings(memory),
        "sources": sorted({s["db"] for s in memory["sources"] if s["source_type"] == "database"}),
        "tax_data": get_taxonomic_data(species_name, fields["taxonomic_identity"]),
        # Which name was searched and why, decided by code from GBIF (#112); None for older searches.
        "name_match": (memory.get("resolution") or {}).get("name_match"),
        # EASIN's EU IAS Regulation flag, as the database sent it.
        "eu_concern": any(e["field"] == "is_eu_concern" and e["value"] is True and e["status"] == "kept"
                          for e in memory["evidence"]),
        "switched_off": memory.get("switched_off", []),  # databases the user switched off (#238)
    }


def _render_map(universal_id: str, kb_revision: str, update) -> dict:
    """Map job: the live map's figures (#106), the report's map figures drawn
    interactive, once per species and knowledge-base revision."""
    update(stage="render")
    return knowledge_base.write_map_figures(universal_id, _map_dir(universal_id, kb_revision))


_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def _research_pdf_dir() -> Path:
    """The current workspace's research PDFs (written by the snapshot serializer)."""
    return get_session_cache_subdirectory(PDF_SUBDIR)


_SERVED_TYPES = {".pdf": "application/pdf", ".zip": "application/zip",
                 ".jpeg": "image/jpeg", ".jpg": "image/jpeg", ".png": "image/png"}


def _served_name(name: str) -> bool:
    """A plain file name, or <source id>_figures/<file name> for a figure image (#150)."""
    parts = Path(name).parts
    plain = all(part not in ("", ".", "..") and Path(part).name == part for part in parts)
    return plain and (len(parts) == 1 or (len(parts) == 2 and parts[0].endswith("_figures")))


def _file_handler(folder: Path):
    """Dynamic-route handler serving ?file=<name>.pdf (or the evidence .zip, or a figure image)
    from one workspace folder.

    Only a plain file name inside that folder, or one in a <source id>_figures/ subfolder;
    ?download=1 asks the browser to save it."""

    def serve(request):
        name = request.query_params.get("file", "")
        path = folder / name
        media_type = _SERVED_TYPES.get(Path(name).suffix)
        if not _served_name(name) or not media_type or not path.is_file():
            return PlainTextResponse("Not found", status_code=404)
        disposition = "attachment" if request.query_params.get("download") else "inline"
        return FileResponse(path, media_type=media_type, filename=name, content_disposition_type=disposition)

    return serve


def _pdf_iframe(route: str, name: str):
    return ui.tags.iframe(src=f"{route}&file={quote(name)}", title=name, style="width:100%;height:80vh;border:0;")


def _search_progress_ui(job):
    """Render a species-search job snapshot. Tags escape every value."""
    if job is None:
        return None
    progress = job.progress
    if job.status in ACTIVE and job.stop.is_set():
        status = "Cancelling… (waiting for the current database calls)"
    else:
        status = {
            "queued": "Queued",
            "running": "Running",
            "done": "Done",
            "failed": f"Failed: {job.error}",
            "cancelled": "Cancelled",
        }[job.status]

    synonyms = progress.get("synonyms") or []
    synonym = progress.get("synonym") or {}
    databases = progress.get("databases", {})
    total = len(synonyms) or 1
    queried_all = bool(databases) and all(row["queried"] >= total for row in databases.values())
    stage = progress.get("stage")

    def state(done: bool, running: bool) -> str:
        return "done" if done else "running" if running and job.status in ACTIVE else "queued"

    stages = [
        ("Resolve species name", state(bool(progress.get("corrected_name")), stage == "resolve"),
         progress.get("corrected_name") or (f"{progress['resolve_step']}…" if progress.get("resolve_step") else "")),
        ("Expand synonyms", state(bool(synonyms), False), f"{len(synonyms)} variant(s): " + " · ".join(synonyms) if synonyms else ""),
        ("Query databases", state(queried_all, stage == "query"),
         f"synonym {synonym['current']} of {synonym['total']}: {synonym['name']}" if synonym and not queried_all else ""),
        ("Categorize fields", state(stage == "done", queried_all), ""),
    ]
    pipeline = ui.div(
        ui.strong("Pipeline"),
        *[
            # The detail line is always there and one line high, so the card never changes height (#167).
            ui.div(ui.span(class_="gias-stage-dot"),
                   ui.div(ui.div(label), ui.div(detail or "\u00a0", class_="gias-stage-detail", title=detail or None),
                          style="min-width:0;"),
                   class_=f"gias-stage is-{st}")
            for label, st, detail in stages
        ],
    )

    def db_tile(name: str, row: dict | None):
        """One stat tile per database: its outcome so far across the name variants.
        Plain fixed-size markup: a bslib value box re-laid itself out on every
        redraw, which the page showed as a jump (#167)."""
        if row is None:
            return tile(name, "waiting…", "waiting", 0)
        final = row["queried"] >= total
        if row["found"]:
            value, state = f"found in {row['found']}/{total}", "found"
        elif final and row["last"] == "fail":
            value, state = "failed", "failed"
        elif final:
            value, state = "no data", "nodata"
        else:
            value, state = f"querying {row['queried'] + 1}/{total}…", "querying"
        return tile(name, value, state, min(row["queried"] / total, 1.0))

    def tile(name: str, value: str, state: str, done: float):
        return ui.div(ui.div(name, class_="gias-db-tile-name"), ui.div(value, class_="gias-db-tile-value"),
                      ui.div(ui.div(class_="progress-bar", style=f"width:{done * 100:.0f}%"), class_="progress gias-thin-progress"),
                      class_=f"gias-db-tile is-{state}")

    # Every database has its tile from the start, in a fixed order: tiles that
    # appeared as each database answered reflowed the grid (#101, #167).
    names = list(DATABASE_NAMES) + [n for n in databases if n not in DATABASE_NAMES]
    sources = ui.div(*[db_tile(n, databases.get(n)) for n in names], class_="gias-db-grid")
    header = ui.div(
        ui.div(ui.span(f"“{progress.get('query', '')}”", class_="gias-query"),
               *([ui.span(shell.icon("arrow-right", 22), class_="gias-arrow"), ui.em(progress["corrected_name"], class_="gias-resolved")]
                 if progress.get("corrected_name") else []),
               class_="gias-resolve-line"),
        ui.p(status, class_="gias-muted small mb-2"),
    )
    # Plain grid, not bslib columns and card: those re-laid themselves out on every
    # redraw, which showed as a jump (#167).
    return ui.div(header, ui.div(ui.div(pipeline, class_="gias-search-pipeline"), sources, class_="gias-search-layout"),
                  class_="gias-search-progress")


# Help dialogs opened by shell.help_button(key): (title, markdown).
PAGE_HELP = {
    "knowledge_base": ("About the knowledge base", knowledge_base.ABOUT),
    "research": ("About Deep research", research.ABOUT_DEEP_RESEARCH),
    "extraction": ("How source extraction works", research.ABOUT_EXTRACTION),
    "report": ("About building a report", REPORT_HELP),
}


def server(input, output, session):
    # A network blip rejoins this live session instead of "Disconnected".
    session.allow_reconnect(True)
    # Every page load (a new session) asks the user to acknowledge the
    # disclaimer; a reconnect keeps the session, so it is not asked again.
    ui.modal_show(shell.disclaimer_modal())
    workspace_id = reactive.value(None)
    workspace_version = reactive.value(0)
    counter = itertools.count(1)
    loop = asyncio.get_running_loop()

    def _bump() -> None:
        workspace_version.set(next(counter))

    def _notify() -> None:
        # Called from worker threads: hop onto this session's loop and change
        # reactive state only between reactive cycles.
        loop.call_soon_threadsafe(session.run_once_when_idle, _bump)

    @reactive.effect
    async def _resolve_workspace():
        query = parse_qs(session.clientdata.url_search().lstrip("?"))
        token = query.get("gias_cid", [""])[0]
        # The token becomes a cache folder name, so anything else (e.g. "../")
        # gets a fresh workspace; an owned workspace opens only for its owner (#91).
        workspace = await asyncio.to_thread(open_workspace, token, _DEV_USER or session.user)
        if workspace == token:
            workspace_id.set(workspace)
        elif CLIENT_TOKEN_RE.fullmatch(token):
            # A different valid workspace loads as a new page, so a proxy that
            # routes by workspace (deploy/nginx.conf) sends it to the right copy.
            await session.send_custom_message("gias_open_workspace", workspace)
        else:
            await session.bookmark.update_query_string(f"?gias_cid={workspace}")
            workspace_id.set(workspace)

    @reactive.effect
    def _watch_workspace():
        ws = workspace_id()
        req(ws)
        unsubscribe = RUNNER.subscribe(ws, _notify)
        session.on_ended(unsubscribe)
        _bump()  # show jobs that were already running when this tab opened

    # Jobs this tab saw running: when one ends, a short notice says so.
    watched_jobs: set[str] = set()

    @reactive.effect
    def _job_notices():
        workspace_version()
        ws = workspace_id()
        req(ws)
        for job in RUNNER.recent(ws):
            if job.status in ACTIVE:
                watched_jobs.add(job.id)
            elif job.id in watched_jobs:
                watched_jobs.discard(job.id)
                message, kind = _job_notice(job)
                if message:
                    ui.notification_show(message, type=kind, duration=6)

    @reactive.calc
    def search_job():
        workspace_version()
        ws = workspace_id()
        req(ws)
        return RUNNER.latest(ws, SEARCH)

    def _job_view(job_calc):
        """The job as it is now, set only when its status or progress changed:
        a status output then redraws on its own progress, not on every tick of
        every job in the workspace (#167)."""
        view = reactive.value(None)

        @reactive.effect
        def _follow():
            _set_changed(view, _job_snapshot(job_calc()))
        return view

    search_view = _job_view(search_job)

    # The search job's status alone: outputs that only ask whether a search exists
    # or runs do not redraw on each of its progress ticks (#167).
    search_status = reactive.value(None)

    @reactive.effect
    def _follow_search_status():
        job = search_job()
        _set_changed(search_status, job.status if job is not None else None)

    # Search job this tab saw running, so only a search finishing while the tab
    # watched it moves the tab to the knowledge base.
    watched_search = {"id": None}

    @reactive.effect
    def _sync_search_buttons():
        job = search_job()
        running = job is not None and job.status in ACTIVE
        ui.update_action_button("cancel", disabled=not running or job.stop.is_set())
        if running:
            watched_search["id"] = job.id
        elif job is not None and job.id == watched_search["id"]:
            watched_search["id"] = None
            if job.status == "done":
                ui.update_navset("view", selected="knowledge_base")

    @reactive.calc
    def workspace_state():
        workspace_version()
        ws = workspace_id()
        req(ws)
        return STATE.get(ws)

    # (universal_id, species name, failed synonym sources). Set only when it
    # changes, so job progress bumps do not reload or redraw the knowledge base;
    # only a new selection does.
    selection = reactive.value((None, None, ()))

    # Changes when a merge rewrites the knowledge base ("base" before any merge).
    kb_revision = reactive.value("base")

    @reactive.effect
    def _follow_selection():
        state = workspace_state()
        # A state written before ids were checked may hold a path: no selection then.
        uid = state.get("universal_id") if searches.is_plain_id(state.get("universal_id")) else None
        _set_changed(selection, (uid, state.get("selected_species"), tuple(state.get("synonym_sources_failed") or ())))
        _set_changed(kb_revision, state.get("kb_revision") or "base")

    @reactive.calc
    async def kb_data():
        universal_id, species_name, _ = selection()
        req(universal_id)
        kb_revision()  # reload after a merge
        ws = workspace_id()
        # Disk and network reads run in a thread so other sessions on this
        # event loop are not blocked; run_in_workspace scopes the cache paths.
        data, image_url = await asyncio.gather(
            asyncio.to_thread(run_in_workspace, ws, _kb_memory_data, species_name, universal_id),
            asyncio.to_thread(run_in_workspace, ws, get_species_image_url, species_name, universal_id),
        )
        return {**data, "image_url": image_url}

    @reactive.effect
    @reactive.event(input.use_gbif, ignore_init=True)
    async def _switch_gbif():
        """The workspace's GBIF switch (#238): store it, then a new knowledge-base
        revision reloads every view and redraws the maps without GBIF (or with it)."""
        on = input.use_gbif()
        ws = workspace_id()
        base = await asyncio.to_thread(run_in_workspace, ws, get_session_cache_base)
        if ("GBIF" not in databases_off(base)) == on:
            return  # the redrawn switch reporting the value it was drawn with
        await asyncio.to_thread(set_database_off, base, "GBIF", not on)
        STATE.update(ws, kb_revision=uuid.uuid4().hex[:8])

    @reactive.calc
    async def fact_counts():
        """{topic: (facts, sources)} from the fact memory (#144); reloads after a merge."""
        return (await kb_data())["counts"]

    @reactive.effect
    @reactive.event(input.inspect_topic)
    async def _inspect_topic():
        key = input.inspect_topic()
        data = await kb_data()
        try:  # the topic's own charts and tables first (#261); its records stay usable without them
            lead = insights.topic_views_ui(key, await insights_data())
        except Exception:
            logger.exception("Topic views could not be built")
            lead = None
        ui.modal_show(knowledge_base.topic_modal(key, data["fields"].get(key, {}), data["tagged"].get(key, {}), lead))

    # (status, error, figure paths) of the selected species' map. Deduped like
    # `selection`, so search progress does not re-send the figures.
    map_view = reactive.value((None, "", ()))
    shown_map = {}  # the map state the Knowledge base view last drew in place (prefilled)

    @reactive.effect
    def _follow_map():
        workspace_version()
        universal_id = selection()[0]
        req(universal_id)
        ws = workspace_id()
        rev = kb_revision()
        kind = f"distribution_map:{universal_id}:{rev}"
        job = RUNNER.latest(ws, kind)
        files = run_in_workspace(ws, _map_files, universal_id, rev)
        # Render on first view, and again if an earlier render was stopped
        # because nobody was watching. A failed render is not retried in a loop.
        if not files and (job is None or job.status == "cancelled"):
            try:
                RUNNER.start(ws, kind, partial(_render_map, universal_id, rev))
            except RuntimeError:
                pass  # another tab started it, or the workspace is at its cap; retried on the next change
        _set_changed(map_view, (job.status if job else None, job.error if job else "", files))

    water_card_now = water_map.water_map_server("water", selection=selection, workspace_id=workspace_id,
                                                workspace_version=workspace_version, kb_revision=kb_revision,
                                                runner=RUNNER)

    @render.ui
    async def distribution_map():
        view = map_view()
        # The view already drew this map in place: sending it again would replace a
        # drawn map, flash it and lose a click made meanwhile (#230).
        req(view != shown_map.get("view"), cancel_output=True)
        # The Waters lens (#242) is the water module's output, drawn in place again with the card.
        return knowledge_base.map_ui(view, (await kb_extras())["distribution"],
                                     water_map.water_map_ui("water", await water_card_now()))

    async def _clicked_country():
        """(summary, ISO-2) of the country clicked on this species' map, or (summary, None)."""
        summary = (await kb_extras())["distribution"]
        choice = input.map_country() if input.map_country.is_set() else None
        iso2 = choice.get("iso2") if isinstance(choice, dict) and summary and choice.get("uid") == summary["uid"] else None
        return summary, iso2 if iso2 in ISO2_TO_ISO3 else None  # not a country code (from the browser): none

    @render.ui
    async def map_country_gbif():
        """GBIF's part for the clicked country (#237, #252): its count, from the fact memory,
        with no request and no map, so a click answers at once; the close-up is in the
        inspector below it."""
        summary, iso2 = await _clicked_country()
        if not iso2:
            return knowledge_base.country_gbif_start(summary)
        return knowledge_base.country_gbif_quick(summary, iso2)

    @render.ui
    async def map_country_inspector():
        """The clicked country's close-up (#252), only once its inspector is opened: opening it
        sends {uid, iso2} to `map_inspect` (shell.py). A click on another country, opened or
        not, draws no map and asks GBIF nothing; its inspector waits to be opened."""
        summary, iso2 = await _clicked_country()
        req(iso2)
        opened = input.map_inspect() if input.map_inspect.is_set() else None
        if not (isinstance(opened, dict) and opened.get("iso2") == iso2 and opened.get("uid") == summary["uid"]):
            return ui.p("Drawing the close-up…", class_="gias-muted small mb-0")
        return await asyncio.to_thread(run_in_workspace, workspace_id(), knowledge_base.country_inspector,
                                       summary["uid"], iso2)

    @render.ui
    async def map_country_panel():
        """The clicked country's statements (#106); redrawn on a click, the map is not."""
        choice = input.map_country() if input.map_country.is_set() else None
        return knowledge_base.country_panel((await kb_extras())["distribution"], choice)

    @reactive.effect
    @reactive.event(input.search)
    def _start_search():
        name = input.species().strip()
        req(name)
        if len(name) > MAX_QUERY_CHARS:
            ui.notification_show(f"Enter a species name of at most {MAX_QUERY_CHARS} characters.", type="warning")
            return
        try:
            RUNNER.start(workspace_id(), SEARCH, partial(_search_and_select, name), species=name)
        except RuntimeError as exc:
            ui.notification_show(str(exc), type="warning")

    @reactive.effect
    @reactive.event(input.cancel)
    def _cancel_search():
        job = search_job()
        if job is not None and job.status in ACTIVE:
            RUNNER.cancel(job.id)
            _bump()

    # ── Shell: spine navigation, Home, species context bar ──────────────────

    @render.ui
    def spine():
        view = input.view() or "home"
        has_species = bool(selection()[0])
        research_state = research_view()
        has_merged = (any(s.get("merged") for s in research_state.get("all_sources", {}).values())
                      or (research_state.get("report_merge_deltas") or {}).get("total", 0) > 0)
        states = shell.step_states(has_species, has_merged=has_merged, has_report=last_report() is not None)
        return shell.spine_ui(states, view)

    def _go(view: str) -> None:
        if view in shell.OPEN_STEPS or selection()[0]:
            ui.update_navset("view", selected=view)

    @reactive.effect
    @reactive.event(input.nav_to)
    def _nav_to():
        _go(input.nav_to())

    @reactive.effect
    @reactive.event(input.home_start)
    def _home_start():
        _go("search")

    @reactive.effect
    @reactive.event(input.step_info)
    def _step_info():
        # Event values come from the browser: an unknown one is ignored, not raised
        # (an error in an effect closes the session).
        if input.step_info() in shell.STEP_CONTENT:
            ui.modal_show(shell.step_modal(input.step_info()))

    @reactive.effect
    @reactive.event(input.page_help)
    def _page_help():
        if input.page_help() not in PAGE_HELP:
            return
        title, body = PAGE_HELP[input.page_help()]
        ui.modal_show(ui.modal(ui.markdown(body), title=title, size="l", easy_close=True))

    # ── Your searches (Home list + sidebar account) ─────────────────────────

    # Reading every search takes a moment, so it runs off the reactive cycle and
    # lands in a plain value; a newer request cancels a stale one. (An extended
    # task broke the client: re-invoked mid-run, its output got a value while in
    # the "persistent" state and every later update stopped, spine included.)
    searches_view = reactive.value(([], {}))
    searches_load: dict = {"task": None}

    async def _load_searches(folder: Path, current_uid, research_state: dict, reports: dict):
        rows = await asyncio.to_thread(searches.list_searches, folder, current_uid, research_state, reports)
        species = sorted({r["species"] for r in rows})
        found = await asyncio.gather(*[asyncio.to_thread(fetch_silhouette, name) for name in species])
        silhouettes = {name: "data:image/png;base64," + base64.b64encode(Path(f["path"]).read_bytes()).decode()
                       for name, f in zip(species, found) if f}
        session.run_once_when_idle(lambda: _set_changed(searches_view, (rows, silhouettes)))

    @reactive.effect
    def _refresh_searches():
        ws = workspace_id()
        req(ws)
        # Deduped inputs only: a new search, a merge or a report refreshes the
        # list; job progress ticks do not.
        args = (run_in_workspace(ws, get_session_cache_base), selection()[0], research_view(), reports_view())
        if searches_load["task"]:
            searches_load["task"].cancel()
        searches_load["task"] = asyncio.create_task(_load_searches(*args))

    @render.ui
    def your_searches():
        return searches.searches_ui(*searches_view())

    @render.ui
    def account():
        return searches.account_ui(*searches_view())

    @reactive.effect
    @reactive.event(input.open_search)
    def _open_search():
        target = input.open_search()
        ws = workspace_id()
        busy = [j for j in RUNNER.recent(ws) if j.status in ACTIVE and not j.kind.startswith("distribution_map")]
        if busy:
            ui.notification_show("Wait for the running job to finish before opening another search.", type="warning")
            return
        folder = run_in_workspace(ws, get_session_cache_base)
        if not searches.is_search(folder, target):
            return
        current = selection()[0]
        RESEARCH.mutate(ws, lambda s: research_service.switch_research(s, target, current, folder))
        STATE.update(ws, **searches.selection_for(folder, target))
        active_source.set(None)
        ui.update_navset("view", selected="knowledge_base")

    @reactive.effect
    @reactive.event(input.delete_search)
    def _delete_search():
        target = input.delete_search()
        ws = workspace_id()
        folder = run_in_workspace(ws, get_session_cache_base)
        if target == selection()[0] or not searches.is_search(folder, target):
            return  # the open search, or not one of this workspace's
        report = (STATE.get(ws).get("reports") or {}).get(target) or {}
        searches.delete_search(folder, target, [report.get("filename"), report.get("package"), report.get("package_own")])
        if report:
            STATE.mutate(ws, lambda s: s["reports"].pop(target, None))
        rows, silhouettes = searches_view()
        _set_changed(searches_view, ([r for r in rows if r["universal_id"] != target], silhouettes))
        ui.notification_show("Search deleted.", type="message")

    @reactive.calc
    async def species_extras():
        """Silhouette and EU flag for the context bar (network/disk: in a thread)."""
        universal_id, species_name, _ = selection()
        req(universal_id)
        silhouette, data = await asyncio.gather(asyncio.to_thread(fetch_silhouette, species_name), kb_data())
        src = None
        if silhouette:
            src = "data:image/png;base64," + base64.b64encode(Path(silhouette["path"]).read_bytes()).decode()
        return {"silhouette": src, "eu_concern": data["eu_concern"]}

    # ── Deep research (slice 1: read-only) ──────────────────────────────────

    # The workspace's research_state, deduped so job progress elsewhere does
    # not redraw the sources list.
    research_view = reactive.value({})
    active_source = reactive.value(None)

    @reactive.effect
    def _follow_research():
        workspace_version()
        ws = workspace_id()
        req(ws)
        _set_changed(research_view, RESEARCH.get(ws))

    @reactive.effect
    @reactive.event(input.open_source)
    def _open_source():
        key = input.open_source()
        active_source.set(key)
        # Opening a source fetches its PDF, unless it has one
        # or an earlier fetch for it is known.
        source = research.research_sources(research_view()).get(key)
        if source and research_service.can_fetch_pdf(source) and _source_job("fetch_pdf", source) is None:
            _start_source_job("fetch_pdf", key, partial(research_service.fetch_pdf_job, RESEARCH, key))

    @render.ui
    def research_header():
        species_name = selection()[1]
        if not species_name:
            return ui.p("No species loaded yet. Start by searching for a species.")
        return shell.page_header(
            "Deep research",
            "Find scientific studies beyond the six databases, extract their facts and merge the ones you approve.",
            actions=(shell.help_button("research"),),
        )

    @render.ui
    async def research_topics_ui():
        req(selection()[0])
        counts = await fact_counts()
        # Before the first draw the input does not exist, and reading it would
        # stop this render silently.
        with reactive.isolate():
            ticked = (input.research_topics() or ()) if "research_topics" in input else ()
        # A search without research yet still lists the standard topics. Its
        # state is not empty (a new search leaves {"all_sources": {}}), so check
        # the topics themselves.
        state = research_view()
        if not state.get("anchor_topics"):
            state = {**state, "anchor_topics": [k for k in StandardTopicRegistry.get_all_topic_keys() if k != "taxonomic_identity"]}
        return research.topics_ui(state, counts, list(ticked), (await kb_data())["notes"])

    @render.ui
    def research_sources_ui():
        state = research_view()
        sources = research_service.filter_sources(research.research_sources(state), *_filter_choices())
        return research.sources_list_ui(sources, active_source(), input.research_show_low(), state.get("last_round_id"))

    def _filter_choices() -> tuple[list, list, list]:
        """The Filter popover's ticks (empty until it has been opened)."""
        return tuple(list(input[i]() or ()) if i in input else [] for i in ("filter_topics", "filter_types", "filter_status"))

    @render.ui
    def research_filter_ui():
        with reactive.isolate():
            topics, types, status = _filter_choices()
        return research.filter_ui(research.research_sources(research_view()), {"topics": topics, "types": types, "status": status})

    # ── Deep research slice 5: add papers, find more, custom topics ─────────

    @reactive.effect
    @reactive.event(input.manual_pdfs)
    async def _add_manual_pdfs():
        files = input.manual_pdfs()
        req(files, selection()[0])
        ws = workspace_id()
        universal_id, species_name, _ = selection()
        papers, rejected = [], []
        for f in files:
            if problem := await asyncio.to_thread(research_service.pdf_file_problem, Path(f["datapath"])):
                rejected.append(f"{f['name']} {problem}")
            else:
                papers.append((f["name"], await asyncio.to_thread(Path(f["datapath"]).read_bytes)))
        if rejected:
            ui.notification_show("Not added: " + "; ".join(rejected) + ".", type="warning", duration=10)
        if not papers:
            return
        synonyms = STATE.get(ws).get("synonyms_searched", [])

        def add(s: dict) -> list[str]:
            research_service.ensure_research_state(s, species_name, universal_id, synonyms)
            return research_service.add_manual_papers(s, papers)

        keys = await asyncio.to_thread(RESEARCH.mutate, ws, add)
        active_source.set(keys[0])
        ui.notification_show(f"Added {len(keys)} paper(s). Analyze each to detect its topics.", type="message")

    @reactive.calc
    def find_more_job():
        workspace_version()
        ws = workspace_id()
        req(ws)
        return RUNNER.latest(ws, FIND_MORE)

    find_more_view = _job_view(find_more_job)

    @reactive.effect
    def _sync_find_more():
        running = any(j is not None and j.status in ACTIVE for j in (find_more_job(), round_job()))
        ui.update_action_button("find_more", disabled=running)

    @reactive.effect
    @reactive.event(input.find_more)
    def _find_more():
        universal_id, species_name, _ = selection()
        req(universal_id)
        years = input.research_years()
        filters = {"year_min": years[0], "year_max": years[1],
                   "min_citations": int(input.research_min_citations() or 0),
                   "open_access_only": bool(input.research_open_access())}
        try:
            RUNNER.start(workspace_id(), FIND_MORE, partial(research_service.find_more_job, RESEARCH, species_name, filters))
        except RuntimeError as exc:
            ui.notification_show(str(exc), type="warning")

    @render.ui
    def find_more_status():
        return research.round_status_ui(find_more_view())

    # Custom-topic clarification draft: per tab, saved only when confirmed.
    custom_chat = reactive.value(None)
    custom_busy = reactive.value(False)

    @render.ui
    def custom_topic_ui():
        return research.custom_topic_ui(research_view(), custom_chat(), custom_busy())

    async def _chat_turn(chat: dict, reply: str | None) -> None:
        history = chat["history"] + ([{"role": "user", "text": reply}] if reply else [])
        custom_busy.set(True)
        try:
            turn = await asyncio.to_thread(research_service.interpret_turn, chat["topic"], selection()[1] or "",
                                           history, chat["questions_asked"])
        except Exception as exc:
            ui.notification_show(f"Could not interpret the topic: {exc}", type="error")
            return
        finally:
            custom_busy.set(False)
        custom_chat.set({
            **chat,
            "history": history + [{"role": "ai", "text": turn["ai_text"]}],
            "questions_asked": chat["questions_asked"] + turn["asked_question"],
            "exchange_count": chat["exchange_count"] + 1,
            "options": turn["options"], "ai_text": turn["ai_text"], "interpretation": turn["interpretation"],
        })

    @reactive.effect
    @reactive.event(input.custom_topic_add)
    async def _custom_topic_add():
        topic = (input.custom_topic_text() or "").strip()
        state = research_view()
        if not topic or topic in state.get("custom_topics", []) or topic in state.get("anchor_topics", []):
            ui.notification_show("Enter a new topic name.", type="warning")
            return
        await _chat_turn({"topic": topic, "history": [], "questions_asked": 0, "exchange_count": 0}, None)

    @reactive.effect
    @reactive.event(input.custom_topic_send)
    async def _custom_topic_send():
        reply = (input.custom_topic_reply() or "").strip()
        if reply and custom_chat() is not None:
            await _chat_turn(custom_chat(), reply)

    @reactive.effect
    @reactive.event(input.custom_topic_action)
    async def _custom_topic_action():
        action = input.custom_topic_action()
        if not isinstance(action, dict):
            return
        ws = workspace_id()
        chat = custom_chat()
        if action.get("action") == "reply" and chat is not None:
            await _chat_turn(chat, action["text"])
        elif action.get("action") == "cancel":
            custom_chat.set(None)
        elif action.get("action") == "confirm" and chat is not None:
            universal_id, species_name, _ = selection()
            synonyms = STATE.get(ws).get("synonyms_searched", [])

            def add(s: dict) -> bool:
                research_service.ensure_research_state(s, species_name, universal_id, synonyms)
                return research_service.add_custom_topic(s, chat["topic"], chat["interpretation"])

            if await asyncio.to_thread(RESEARCH.mutate, ws, add):
                custom_chat.set(None)
            else:
                ui.notification_show(f"Topic '{chat['topic']}' already exists.", type="warning")
        elif action.get("action") == "delete":
            RESEARCH.mutate(ws, lambda s: research_service.remove_custom_topic(s, action.get("topic")))

    # ── Deep research slice 2: the research round ───────────────────────────

    @reactive.calc
    def round_job():
        workspace_version()
        ws = workspace_id()
        req(ws)
        return RUNNER.latest(ws, RESEARCH_ROUND)

    round_view = _job_view(round_job)

    @reactive.effect
    def _sync_round_buttons():
        job = round_job()
        running = job is not None and job.status in ACTIVE
        ui.update_action_button("research_run", disabled=running)
        ui.update_action_button("research_reset", disabled=running)
        ui.update_action_button("research_stop", disabled=not running or job.stop.is_set())

    def _start_round(topics: list[str], enable_caching: bool) -> None:
        universal_id, species_name, _ = selection()
        req(universal_id)
        ws = workspace_id()
        years = input.research_years()
        filters = {
            "year_min": years[0], "year_max": years[1],
            "min_citations": int(input.research_min_citations() or 0),
            "open_access_only": bool(input.research_open_access()),
        }
        job = partial(research_service.run_research_round, RESEARCH, species_name, universal_id,
                      STATE.get(ws).get("synonyms_searched", []), topics, filters, enable_caching)
        try:
            RUNNER.start(ws, RESEARCH_ROUND, job)
        except RuntimeError as exc:
            ui.notification_show(str(exc), type="warning")

    @reactive.effect
    @reactive.event(input.research_run)
    def _run_research():
        topics = list(input.research_topics() or ())
        if not topics:
            ui.notification_show("Select at least one topic to research.", type="warning")
            return
        _start_round(topics, enable_caching=True)

    @reactive.effect
    @reactive.event(input.research_reset)
    def _reset_research():
        ws = workspace_id()
        topics = list(research_view().get("researched_topics", []))
        if not topics:
            ui.notification_show("No topics have been researched yet.", type="message")
            return
        RESEARCH.mutate(ws, lambda s: [s.get("pagination", {}).pop(t, None) for t in topics])
        _start_round(topics, enable_caching=False)

    @reactive.effect
    @reactive.event(input.research_stop)
    def _stop_research():
        job = round_job()
        if job is not None and job.status in ACTIVE:
            RUNNER.cancel(job.id)
            _bump()

    @render.ui
    def research_round_status():
        return research.round_status_ui(round_view())

    # The opened source's panel model. Deduped: only changes to this source or
    # its own jobs redraw the panel (and its PDF iframe), not other jobs.
    study_view = reactive.value(None)

    @reactive.effect
    def _follow_study():
        workspace_version()
        key = active_source()
        source = research.research_sources(research_view()).get(key) if key else None
        if source is None:
            _set_changed(study_view, None)
            return
        ws = workspace_id()
        has_file = research_service.source_pdf_path(run_in_workspace(ws, get_session_cache_base), source) is not None
        route = pdf_routes().get("research")
        input_id, tabs_id = research.extract_topics_id(source), research.results_tabs_id(source)
        with reactive.isolate():
            ticked = list(input[input_id]() or ()) if input_id in input else None
            tab = input[tabs_id]() if tabs_id in input else None
        merge = RUNNER.latest(ws, MERGE)
        source = dict(source)  # a copy: research_view's value must stay untouched
        rejected = source.pop("rejected_facts", None)
        source.pop("restored_facts", None)  # "Keep anyway" (#194): the browser shows it, nothing redraws
        source.pop("topic_choices", None)  # Add tag / Dismiss (#196): likewise
        figures_approved = source.pop("figure_values_approved", None)
        _set_changed(study_view, research.StudyView(
            key=key, source=source,
            pdf_src=f"{route}&file={quote(source['_uploaded_pdf_file'])}" if has_file and route else None,
            fetch_job=_job_snapshot(_source_job("fetch_pdf", source)),
            analyze_job=_job_snapshot(_source_job("analyze", source)),
            extract_job=_job_snapshot(_source_job("extract", source)),
            figures_job=_job_snapshot(_source_job("read_figures", source)),
            merge_job=_job_snapshot(merge if merge is not None and merge.progress.get("key") == key else None),
            file_route=route,
            ticked=ticked, rejected=rejected if isinstance(rejected, dict) else {}, tab=tab,
            figures_approved=figures_approved if isinstance(figures_approved, list) else [],
        ))

    @render.ui
    def study_panel():
        return research.study_panel_ui(study_view())

    # What the paper text shows: redrawn when the open paper, its prepared text, its
    # extracted topics or its merge change, never on job ticks or fact ticks (#102, #167).
    paper_text_key = reactive.value(None)

    @reactive.effect
    def _follow_paper_text():
        view = study_view()
        if view is None or not view.source.get("document"):
            _set_changed(paper_text_key, None)
            return
        results = view.source.get("extraction_results") or {}
        _set_changed(paper_text_key, (view.source.get("id", view.key), view.source.get("translated_from"),
                                      tuple(sorted((t, (r or {}).get("extraction_status")) for t, r in results.items())),
                                      bool(view.source.get("merged")), view.key))

    @render.ui
    async def paper_text():
        key = paper_text_key()
        universal_id = selection()[0]
        if not key or not universal_id:
            return None
        ws = workspace_id()
        try:
            data = await asyncio.to_thread(run_in_workspace, ws, lambda: research_service.paper_text(
                get_session_cache_base(create=False), universal_id, key[0]))
        except Exception:  # e.g. built while an extraction is still writing; the panel stays usable
            logger.exception("Paper text could not be built")
            return ui.p("The paper text could not be shown right now; it appears again once the paper changes.",
                        class_="gias-muted small mt-3")
        return research.paper_text_ui(data, key[1], key=key[4], merged=key[3])

    @render.ui
    def study_extract_button():
        view = study_view()
        req(view)
        input_id = research.extract_topics_id(view.source)
        ticked = list(input[input_id]() or ()) if input_id in input else None
        return research.extract_button_ui(view, ticked)

    def _source_job(kind: str, source: dict):
        """Latest job of this kind for this source (kinds are per source id)."""
        return RUNNER.latest(workspace_id(), f"{kind}:{source.get('id')}")

    def _start_source_job(kind: str, key: str, fn) -> None:
        source = research.research_sources(research_view()).get(key)
        if source is None:
            return
        try:
            RUNNER.start(workspace_id(), f"{kind}:{source.get('id')}", fn)
        except RuntimeError as exc:
            ui.notification_show(str(exc), type="warning")

    @reactive.effect
    @reactive.event(input.study_action)
    def _study_action():
        event = input.study_action()
        if not isinstance(event, dict):
            return
        action, key = event.get("action"), event.get("key")
        ws = workspace_id()
        folder = run_in_workspace(ws, get_session_cache_base)
        universal_id, species_name, _ = selection()
        if action == "fetch_pdf":
            _start_source_job("fetch_pdf", key, partial(research_service.fetch_pdf_job, RESEARCH, key))
        elif action == "clear_pdf":
            RESEARCH.mutate(ws, lambda s: research_service.clear_pdf(s, key, folder))
        elif action in ("analyze", "reanalyze"):
            if action == "reanalyze":
                RESEARCH.mutate(ws, lambda s: research_service.reset_analysis(s, key))
            _start_source_job("analyze", key, partial(research_service.analyze_source_job, RESEARCH, key,
                                                       species_name, universal_id, folder))
        elif action == "extract":
            source = research.research_sources(research_view()).get(key) or {}
            input_id = research.extract_topics_id(source)
            extra = list(input[input_id]() or ()) if input_id in input else research.default_ticks(source)
            _start_source_job("extract", key, partial(research_service.extract_source_job, RESEARCH, key, extra,
                                                       species_name, universal_id,
                                                       STATE.get(ws).get("synonyms_searched", []), folder))
        elif action == "read_figures":
            _start_source_job("read_figures", key, partial(research_service.read_figures_job, RESEARCH, key,
                                                            species_name, universal_id, folder))
        elif action == "delete":
            RESEARCH.mutate(ws, lambda s: research_service.delete_source(s, key, folder))
            if universal_id:
                run_in_workspace(ws, delete_source_cache, source_id=key, universal_id=universal_id)
            active_source.set(None)
        elif action == "merge":
            try:
                RUNNER.start(ws, MERGE, partial(_merge_with_key, key, universal_id))
            except RuntimeError as exc:
                ui.notification_show(str(exc) + " Wait for the current merge to finish.", type="warning")

    @reactive.effect
    @reactive.event(input.fact_toggle)
    def _fact_toggle():
        t = input.fact_toggle()
        if not isinstance(t, dict):
            return
        RESEARCH.mutate(workspace_id(), lambda s: research_service.set_fact_included(s, t.get("key"), t.get("topic"), t.get("field"), bool(t.get("included"))))

    @reactive.effect
    @reactive.event(input.fact_restore)
    def _fact_restore():
        t = input.fact_restore()
        if not isinstance(t, dict):
            return
        RESEARCH.mutate(workspace_id(), lambda s: research_service.set_fact_restored(
            s, t.get("key"), t.get("topic"), t.get("field"), bool(t.get("restored"))))

    @reactive.effect
    @reactive.event(input.topic_choice)
    def _topic_choice():
        t = input.topic_choice()
        if not isinstance(t, dict):
            return
        RESEARCH.mutate(workspace_id(), lambda s: research_service.set_topic_choice(
            s, t.get("key"), t.get("topic"), t.get("field"), t.get("suggested"), t.get("choice")))

    @reactive.effect
    @reactive.event(input.figure_toggle)
    def _figure_toggle():
        t = input.figure_toggle()
        if not isinstance(t, dict):
            return
        RESEARCH.mutate(workspace_id(), lambda s: research_service.set_figure_value_approved(
            s, t.get("key"), t.get("value_id"), bool(t.get("approved"))))

    @reactive.effect
    @reactive.event(input.study_pdf_upload)
    async def _study_pdf_upload():
        key = active_source()
        files = input.study_pdf_upload()
        req(key, files)
        ws = workspace_id()
        if problem := await asyncio.to_thread(research_service.pdf_file_problem, Path(files[0]["datapath"])):
            ui.notification_show(f"Not attached: {files[0]['name']} {problem}.", type="warning", duration=10)
            return
        pdf_bytes = await asyncio.to_thread(Path(files[0]["datapath"]).read_bytes)
        RESEARCH.mutate(ws, lambda s: research_service.attach_pdf(s, key, pdf_bytes, files[0]["name"]))

    @render.ui
    async def species_bar():
        universal_id, species_name, _ = selection()
        # Home and Search come before a species: no context bar there.
        if not universal_id or input.view() in shell.OPEN_STEPS:
            return None
        data, extras = await kb_data(), await species_extras()
        state = STATE.get(workspace_id())
        synonyms = state.get("synonyms_searched", [])
        return shell.species_bar_ui(
            species_name, state.get("original_query", ""), len(synonyms), extras["silhouette"],
            extras["eu_concern"], data["holdings"]["total"],  # facts held: the matrix's total (#264)
            f"{data['holdings']['databases']} databases" + (f" · {data['holdings']['papers']} paper"
                                                            f"{'s' if data['holdings']['papers'] != 1 else ''}"
                                                            if data["holdings"]["papers"] else ""),
            data["name_match"],
        )

    # Per-session URLs that serve this workspace's PDFs (reports, research papers).
    pdf_routes = reactive.value({})

    @reactive.effect
    def _register_pdf_routes():
        ws = workspace_id()
        req(ws)
        pdf_routes.set({
            name: session.dynamic_route(f"{name}_pdf", _file_handler(run_in_workspace(ws, folder)))
            for name, folder in (("reports", _reports_dir), ("research", _research_pdf_dir))
        })

    @render.ui
    def search_progress():
        return _search_progress_ui(search_view())

    @render.ui
    def search_tip():
        if selection()[0] or search_status() is not None:
            return None
        return ui.p("Tip: Latin names give the most reliable results. Common names and misspellings are accepted "
                    "but always verify that the resolved binomial matches the species you intended.",
                    class_="gias-muted text-center mt-4")

    @reactive.effect
    def _enable_fetch():
        running = search_status() in ACTIVE
        ui.update_action_button("search", disabled=running or not (input.species() or "").strip())

    @render.ui
    async def report_switch_note():
        """What a report built now leaves out (#238); the report says it again inside."""
        kb_revision()  # the switch bumps it
        ws = workspace_id()
        off = await asyncio.to_thread(run_in_workspace, ws, lambda: databases_off(get_session_cache_base(create=False)))
        return shell.switched_off_note(off, "of a report built now and its package; the report says so inside")

    @render.ui
    def report_merge_banner():
        deltas = research_view().get("report_merge_deltas") or {}
        if not deltas.get("total"):
            return None
        total = deltas["total"]
        per_topic = " · ".join(f"{research_service.topic_label(t)} +{n}" for t, n in deltas.get("by_topic", {}).items() if n)
        return ui.div(
            ui.strong(f"Knowledge base updated — {total} fact{'s' if total != 1 else ''}"),
            f" merged from {' · '.join(deltas.get('sources', [])) or 'research'}.",
            ui.div(per_topic, class_="small") if per_topic else None,
            class_="alert alert-success gias-merge-banner",
        )

    @reactive.effect
    def _heartbeat():
        """Keeps the workspace from the inactivity clean-up while a tab is open."""
        ws = workspace_id()
        req(ws)
        reactive.invalidate_later(300)
        run_in_workspace(ws, lambda: (get_session_cache_base() / ".last_active").touch())

    # ── Report ──────────────────────────────────────────────────────────────

    @reactive.calc
    def report_job():
        workspace_version()
        ws = workspace_id()
        req(ws)
        return RUNNER.latest(ws, REPORT)

    report_view = _job_view(report_job)

    # The workspace's last built report for the selected species. Deduped like
    # `selection`, so job progress does not reload the PDF iframe.
    last_report = reactive.value(None)

    # Every search's last report, deduped like `selection`.
    reports_view = reactive.value({})

    @reactive.effect
    def _follow_report():
        state, uid = workspace_state(), selection()[0]
        reports = dict(state.get("reports") or {})
        legacy = state.get("report") or {}  # before reports were kept per search
        if legacy.get("universal_id"):
            reports.setdefault(legacy["universal_id"], legacy)
        _set_changed(reports_view, reports)
        _set_changed(last_report, reports.get(uid))

    report_offered = {"keys": set()}  # topics the report form last offered

    @render.ui
    async def report_topics():
        universal_id = selection()[0]
        if not universal_id:
            return ui.p("No species loaded yet. Start by searching for a species.")
        data = await kb_data()
        fields = data["fields"]
        choices = {}
        deltas = (research_view().get("report_merge_deltas") or {}).get("by_topic", {})
        for key in knowledge_base.topic_keys(fields, research_view().get("custom_topics", [])):
            points, sources = data["counts"].get(key, (0, 0))
            research_n = sum(1 for vals in fields.get(key, {}).values() for e in vals if e["is_research_data"])
            note = data["notes"].get(key)
            counts = (f"{points} facts · {sources} src" + (f" · {research_n} deep research" if research_n else "") if points
                      else views.topic_note_text(note) if note else "no data yet")  # #259
            choices[key] = ui.TagList(
                ui.strong(research_service.topic_label(key)),
                ui.span(f" ▴ +{deltas[key]}", class_="tag-new ms-1") if deltas.get(key) else None,
                ui.div(counts, class_="gias-muted small"),
            )
        # Controls stay usable during a build: the job got its inputs when it
        # started, so changing them cannot restart or break it (#102). A redraw
        # (a merge adds facts) keeps the user's ticks; a topic new to the list
        # starts ticked (#167).
        with reactive.isolate():
            ticked = set(input.report_categories() or ()) if "report_categories" in input else set(choices)
        offered, report_offered["keys"] = report_offered["keys"], set(choices)
        selected = [k for k in choices if k in ticked or k not in offered]
        return ui.input_checkbox_group("report_categories", None, choices=choices, selected=selected)

    @reactive.effect
    def _sync_report_buttons():
        job = report_job()
        running = job is not None and job.status in ACTIVE
        ui.update_action_button("report_build", disabled=running)
        ui.update_action_button("report_cancel", disabled=not running or job.stop.is_set())

    @reactive.effect
    @reactive.event(input.report_build)
    def _start_report():
        universal_id, species_name, _ = selection()
        req(universal_id)
        build = partial(_build_report, species_name, universal_id, list(input.report_categories() or ()), input.report_style())
        try:
            RUNNER.start(workspace_id(), REPORT, build)
        except RuntimeError as exc:
            ui.notification_show(str(exc), type="warning")

    @reactive.effect
    @reactive.event(input.report_cancel)
    def _cancel_report():
        job = report_job()
        if job is not None and job.status in ACTIVE:
            RUNNER.cancel(job.id)
            _bump()

    @render.ui
    def report_status():
        job = report_view()
        if job is not None and job.status in ACTIVE:
            fraction = job.progress.get("fraction", 0.0)
            label = "Cancelling… (stops before the PDF render)" if job.stop.is_set() else job.progress.get("message", "Starting…")
            return ui.div(ui.p(label), ui.tags.progress(value=f"{fraction:.2f}", max="1", style="width:100%;"), class_="mb-3")
        if job is not None and job.status == "failed":
            return ui.p(f"Report generation failed: {job.error}", class_="text-danger")
        if job is not None and job.status == "cancelled":
            return ui.p("Report build cancelled.")
        return None

    @render.ui
    def report_stale():
        report = last_report()
        chosen = (list(input.report_categories() or ()), input.report_style())
        if report and chosen != (report["categories"], report["reference_style"]):
            return ui.p("Selections changed since this report was built — rebuild to apply.", class_="text-warning")
        return None

    @render.ui
    def report_ready():
        report, route = last_report(), pdf_routes().get("reports")
        if not (report and route):
            return ui.div(shell.icon("report", 32), ui.p("Your report appears here once it is built.", class_="mb-0"),
                          class_="gias-empty")
        def download(label: str, name: str, cls: str):
            # download + new tab, as Shiny's own download buttons: a same-tab click starts a
            # navigation that closes the session and its route before the file is served (#95).
            return ui.tags.a(label, href=f"{route}&file={quote(name)}&download=1", download=name,
                             target="_blank", class_=f"btn btn-sm {cls}")

        package, own = report.get("package"), report.get("package_own")
        return ui.div(
            ui.div(
                ui.span(ui.strong("Report ready"), f" · {len(report['categories_included'])} topic(s) · {REFERENCE_STYLES[report['reference_style']]}"),
                # The package is the report (#208); to share, or for the user's own use when
                # that holds more (#213); the PDF alone, a small link to the same file.
                ui.div(
                    download("⬇ Download to share (.zip)" if own else "⬇ Download the report (.zip)", package,
                             "btn-primary") if package else None,
                    download("⬇ For my own use (.zip)", own, "btn-outline-primary") if own else None,
                    download("PDF only", report["filename"], "btn-link" if package else "btn-primary"),
                    class_="d-flex flex-wrap align-items-center gap-2",
                ),
                class_="d-flex flex-wrap align-items-center justify-content-between gap-2 mb-2",
            ),
            ui.p("Extract the zip, then open index.html in the folder: the report, with every fact one click "
                 "from its paper or database record.", class_="gias-muted small") if package else None,
            # Visible, not behind a help icon (#186): what each download holds, and why.
            ui.p("To share: a paper GIAS found online comes as its citation and the passages GIAS read, because "
                 "its licence is unknown; papers you uploaded come in full. For your own use: every paper in full, "
                 "with its PDF. Check the licences before you pass that one on.",
                 class_="gias-muted small") if package and own else None,
            ui.p("The package has no index.html: it failed (" + report["html_error"] + "). Rebuild to try again.",
                 class_="text-warning small") if package and report.get("html_error") else None,
            None if package else ui.p("No report package with this report: rebuild to make one.",
                                      class_="text-warning small"),
            _pdf_iframe(route, report["filename"]),
        )

    @reactive.calc
    async def kb_extras():
        universal_id, species_name, _ = selection()
        data = await kb_data()
        ws = workspace_id()
        synonyms = STATE.get(ws).get("synonyms_searched", [])
        return await asyncio.to_thread(run_in_workspace, ws, knowledge_base.extras, species_name, universal_id,
                                       data["fields"], data["sources"], synonyms, tuple(data["switched_off"]))

    @reactive.calc
    async def kb_cabi():
        species_name = selection()[1]
        req(species_name)
        return await asyncio.to_thread(knowledge_base.cabi_links, species_name)

    @render.ui
    async def kb_cabi_card():
        return knowledge_base.cabi_ui(*(await kb_cabi()))

    @render.ui
    async def knowledge_base_view():
        universal_id, species_name, failed = selection()
        if not universal_id:
            return ui.p("No species loaded yet. Start by searching for a species.")
        data = await kb_data()
        fields = data["fields"]
        if not fields:
            return ui.p("Could not load the facts for this species.")
        ext = await kb_extras()
        custom = research_view().get("custom_topics", [])
        with reactive.isolate():  # the map has its own output: its job never redraws this view
            shown_map["view"] = map_view()
        first_map = knowledge_base.map_ui(shown_map["view"], ext["distribution"],
                                          water_map.water_map_ui("water", await water_card_now()))
        return ui.div(
            shell.page_header(
                "Knowledge base",
                "Everything collected about this species, by topic. Every fact keeps its source.",
                actions=(shell.help_button("knowledge_base"),),
            ),
            shell.source_switch_ui(data["switched_off"]),
            knowledge_base.identity_ui(species_name, data["tax_data"], data["image_url"], fields, ext),
            ui.div(
                f"⚠ Synonym lookup was incomplete — {', '.join(s.split(':')[0] for s in failed)} could not be reached. "
                "Results may be missing name variants. Re-run the search to retry.",
                class_="alert alert-warning py-2 mt-3",
            ) if failed else None,
            # Where it is, since when (#262): the map card holds the map, the timeline, the arrival
            # chart and one tabbed table. Shown at once, so the page does not jump (#106).
            shell.section_title("Where it is, since when"),
            knowledge_base.prefilled(ui.output_ui("distribution_map"), first_map),
            shell.section_title(
                "What GIAS holds",
                shell.help_icon("Facts per topic and source. A fact is one database record or one paper passage; "
                                "totals count what GIAS holds, not independent findings, since two sources can "
                                "report the same thing. Click a topic for its charts and tables, a number for the "
                                "facts behind it. Introductions and pathways keep one mark per source in their "
                                "own charts."),
                ui.span(f"including {len(custom)} custom research topic(s)", class_="gias-muted small") if custom else None,
            ),
            # One matrix in place of the topic tiles (#264, #258 P3); a topic opens its window (#261).
            ui.card(insights.holdings_ui(figures.holdings_table(
                        data["holdings"], ["taxonomic_identity"] + knowledge_base.topic_keys(fields, custom),
                        data["notes"])), class_="mt-2"),
            ui.output_ui("kb_insights", class_="mt-4"),
            # Evidence (#265, #258 P5): where every fact comes from, one closed group at the foot.
            ui.tags.details(
                ui.tags.summary("Evidence: where every fact comes from",
                                ui.span(" · database links, name variants, how the report connects",
                                        class_="gias-muted small")),
                ui.div(knowledge_base.sources_ui(ext, ui.output_ui("kb_cabi_card")), class_="mt-3"),
                ui.output_ui("kb_evidence"),
                class_="gias-evidence mt-4"),
        )

    # Insights (#56, #59) from the fact memory.
    @reactive.calc
    async def insights_data():
        universal_id = selection()[0]
        req(universal_id)
        kb_revision()  # a merge adds paper facts
        ws = workspace_id()
        report = last_report()  # the graph greys out topics the last report left out
        return await asyncio.to_thread(run_in_workspace, ws, insights.load, universal_id,
                                       report["categories_included"] if report else None)

    @render.ui
    async def kb_insights():
        req(selection()[0])
        try:
            data = await insights_data()
        except Exception:  # the knowledge base above stays usable; details go to the log
            logger.exception("Insights could not be built")
            return ui.p("Insights could not be built for this species.", class_="text-warning small")
        return insights.insights_ui(data)

    @render.ui
    async def kb_evidence():
        """Name variants x databases and the report graph, inside the closed Evidence group (#265)."""
        req(selection()[0])
        try:
            data = await insights_data()
        except Exception:  # Insights says so above; nothing to add here
            return None
        return insights.evidence_ui(data)

    @reactive.effect
    @reactive.event(input[knowledge_base.FACT_INPUT])
    async def _open_fact():
        # A fact chip in the map's country panel (#237), opened in the graph's window.
        # The id comes from the browser: one that names no fact of this species is ignored.
        universal_id = selection()[0]
        if not universal_id:
            return
        found = await asyncio.to_thread(run_in_workspace, workspace_id(), knowledge_base.opened_fact, universal_id,
                                        input[knowledge_base.FACT_INPUT]())
        if found:
            ui.modal_show(insights.node_modal(*found))

    @reactive.effect
    @reactive.event(input[insights.GRAPH_INPUT])
    async def _graph_node():
        # A dot clicked in the Insights graph (#197). The value comes from the
        # browser: one that names no topic or source of this species is ignored.
        universal_id = selection()[0]
        if not universal_id:
            return
        report = last_report()
        found = await asyncio.to_thread(run_in_workspace, workspace_id(), insights.node_facts, universal_id,
                                        input[insights.GRAPH_INPUT](),
                                        report["categories_included"] if report else None)
        if found:
            ui.modal_show(insights.node_modal(*found))

_ROOT = Path(__file__).resolve().parent.parent
app = App(
    app_ui,
    server,
    static_assets={
        "/www": _ROOT / "shiny_app" / "www",
        "/images": _ROOT / "shiny_app" / "www" / "images",
    },
)
app.on_shutdown(RUNNER.shutdown)

# Inactive workspaces are deleted after this many minutes (300, as the sidebar
# disclaimer says); 0 turns the clean-up off, e.g. for a dev server that
# shares a cache folder with other work. Accounts (#76) will need per-account
# retention instead.
_TTL_MINUTES = int(os.environ.get("GIAS_WORKSPACE_TTL_MINUTES", "300"))
if _TTL_MINUTES > 0:
    start_session_gc(ttl_minutes=_TTL_MINUTES, interval_minutes=10)

# Process memory and CPU once a minute, also while idle (#67): the admin view's
# "how big a server" numbers.
compute.start_sampler()

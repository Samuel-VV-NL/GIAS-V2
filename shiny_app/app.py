# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
GIAS — Shiny for Python spike (#105, epic #77).

Workspace model: every piece of state belongs to a workspace id, never to
Shiny's per-connection session.id, so accounts (#76) can later map one user to
many workspaces. The id is the same URL token (`gias_cid`) the Streamlit app
uses, so a Streamlit workspace link opens the same cache folder here.

Long work runs on the workspace JobRunner (jobs.py). A session only watches:
the runner notifies it from the worker thread, and the session bumps a
reactive counter on its own event loop (the reactive graph is not thread-safe).

Run from the repo root:  PYTHONPATH=. shiny run shiny_app/app.py
"""

import asyncio
import base64
import itertools
import json
import re
import shutil
import socket
import uuid
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, quote

from shiny import App, reactive, render, req, ui
from starlette.responses import FileResponse, PlainTextResponse

from core.cache_layer.categorized_data_helpers import (
    MAP_HELPER_FIELDS,
    count_topic_stats,
    get_all_values_with_sources,
    load_categorized_data_by_id,
)
from core.dashboard.image_fetchers import get_species_image_url
from core.dashboard.species_data import get_taxonomic_data
from core.registries.topic_registry import StandardTopicRegistry
from core.utils.session_context import (
    CLIENT_TOKEN_RE,
    get_session_cache_subdirectory,
    get_session_id,
    run_in_workspace,
)
from frontend.ui_components.field_structure import humanize_field_name
from functionalities.report_generation.map_renderer import render_distribution_map_png
from shiny_app.jobs import ACTIVE, JobRunner
from shiny_app.species_search import species_search_job
from shiny_app.workspace_state import WorkspaceState

VIEWS = ["Deep research"]
SEARCH = "species_search"
REPORT = "report"
REFERENCE_STYLES = {
    "numbered": "Numbered [1][2] — inline brackets",
    "apa": "APA 7th (Author, Year)",
    "harvard": "Harvard (Author Year)",
    "vancouver_superscript": "Vancouver superscript¹",
}
# Categories the Streamlit knowledge base leaves out of the topic grid.
_NOT_TOPICS = ("taxonomic_identity", "data_metadata", "needs_review")

MAP_EXTENTS = ("world", "europe")

# Two jobs per workspace, one per kind, so the map can render during a search.
RUNNER = JobRunner(max_workers=4, per_workspace=2, grace_seconds=600)
# One subscription per session covers jobs and state: the store announces
# changes through the runner.
STATE = WorkspaceState(on_change=RUNNER.notify)


def _search_and_select(species_name: str, update) -> dict:
    """Search job that makes the found species the workspace's selection.

    Done inside the job, not in a session, because the job may finish while no
    tab is open."""
    result = species_search_job(species_name, update)
    STATE.update(
        get_session_id(),  # the job's workspace, set by run_in_workspace
        selected_species=result.get("corrected_name"),
        universal_id=result.get("universal_id"),
        gbif_key=result.get("gbif_key"),
        original_query=result.get("original_query"),
        synonyms_searched=result.get("all_synonyms_searched", []),
        synonym_sources_failed=result.get("synonym_sources_failed", []),
    )
    return result


def _reports_dir() -> Path:
    """The current workspace's report folder."""
    return get_session_cache_subdirectory("shiny_reports")


def _build_report(species_name: str, universal_id: str, categories: list[str], reference_style: str, update) -> dict:
    """Report job: the report pipeline, PDF saved in the workspace.

    The PDF and its build inputs go into workspace state, so a refresh, a second
    tab or a restart still finds the last report (the Streamlit #94 refresh loss).
    The pipeline reports progress only at 2 % and 85 %, so a cancel lands just
    before the PDF render, after the AI narrative calls."""
    from functionalities.report_generation.pipeline import run_report_generation_pipeline

    update(fraction=0.0, message="Starting…")
    result = run_report_generation_pipeline(
        species_name=species_name,
        universal_id=universal_id,
        # The AI needs taxonomic context even though it is no topic choice
        # (same rule as Streamlit's generate_report_content).
        selected_categories=["taxonomic_identity", *categories],
        reference_style=reference_style,
        progress_callback=lambda fraction, message: update(fraction=fraction, message=message),
    )
    if not result.get("success"):
        raise RuntimeError(result.get("error", "Report generation failed"))
    filename = _UNSAFE_NAME_CHARS.sub("_", result["report_filename"]).strip("._") or "report.pdf"
    (_reports_dir() / filename).write_bytes(result["pdf_bytes"])
    report = {
        "filename": filename,
        "universal_id": universal_id,
        "categories": list(categories),
        "reference_style": reference_style,
        "categories_included": result.get("categories_included", []),
    }
    STATE.update(get_session_id(), report=report)
    return report


app_ui = ui.page_navbar(
    ui.nav_panel(
        "Home",
        ui.p(ui.output_text("workspace_label", inline=True)),
        # Which app copy serves this session: shows nginx's routing by workspace.
        ui.p(f"Served by {socket.gethostname()}", class_="text-muted"),
        ui.h5("Upload a PDF", class_="mt-4"),
        ui.input_file("pdf_upload", "PDF file", accept=[".pdf"]),
        ui.input_select("pdf_view", "Uploaded PDFs", choices=[]),
        ui.output_ui("pdf_viewer"),
    ),
    ui.nav_panel(
        "Search",
        ui.input_text("species", "Species name", placeholder="e.g. Myriophyllum aquaticum"),
        ui.div(
            ui.input_action_button("search", "Search", class_="btn-primary"),
            ui.input_action_button("cancel", "Cancel", disabled=True),
            class_="d-flex flex-wrap gap-2 mb-3",
        ),
        ui.output_ui("search_progress"),
    ),
    ui.nav_panel("Knowledge base", ui.output_ui("knowledge_base")),
    *[ui.nav_panel(view, ui.p("Not ported yet.")) for view in VIEWS],
    ui.nav_panel(
        "Report",
        ui.layout_columns(
            ui.div(
                ui.output_ui("report_topics"),
                ui.input_radio_buttons("report_style", "Reference style", choices=REFERENCE_STYLES),
                ui.div(
                    ui.input_action_button("report_build", "Build report", class_="btn-primary"),
                    ui.input_action_button("report_cancel", "Cancel", disabled=True),
                    class_="d-flex flex-wrap gap-2",
                ),
            ),
            ui.div(ui.output_ui("report_status"), ui.output_ui("report_stale"), ui.output_ui("report_ready")),
            col_widths=(4, 8),
        ),
    ),
    id="view",
    title="GIAS",
)


def _map_dir(universal_id: str):
    """The current workspace's folder for this species' map PNGs."""
    return get_session_cache_subdirectory(f"shiny_assets/{universal_id}")


def _map_files(universal_id: str) -> tuple[str, ...]:
    folder = _map_dir(universal_id)
    return tuple(str(p) for p in (folder / f"distribution_map_{e}.png" for e in MAP_EXTENTS) if p.exists())


def _render_map(universal_id: str, update) -> dict:
    """Map job: the report's PNG renderer (10–40 s, kaleido), run once per species.

    Same images as the PDF report, so the dashboard and report share one map
    code path. The renderer still imports the Streamlit map component (#101)."""
    update(stage="render")
    written, _conflicts, _unmapped = render_distribution_map_png(universal_id, _map_dir(universal_id))
    return {extent: str(path) for extent, path in written.items()}


def _map_ui(view):
    """view = (status, error, png paths) of the selected species' map."""
    status, error, files = view
    if files:
        panels = []
        for path in files:
            extent = path.rsplit("_", 1)[-1].removesuffix(".png")
            data = base64.b64encode(Path(path).read_bytes()).decode()
            panels.append(ui.nav_panel(extent.title(), ui.img(src=f"data:image/png;base64,{data}", alt=f"{extent} distribution map", style="width:100%;height:auto;")))
        return ui.navset_card_tab(*panels, title="Distribution & status")
    if status in ACTIVE:
        return ui.p("Rendering the distribution map… (10–40 s, once per species)")
    if status == "failed":
        return ui.p(f"Distribution map failed: {error}", class_="text-danger")
    if status == "done":
        return ui.p("No distribution data to map.")
    return None  # not started yet; the next pass starts it


_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def _uploads_dir() -> Path:
    """The current workspace's upload folder."""
    return get_session_cache_subdirectory("uploads")


def _uploaded_pdfs() -> list[str]:
    return sorted(p.name for p in _uploads_dir().glob("*.pdf"))


def _store_upload(temp_path: str, filename: str) -> str:
    """Copy an upload from Shiny's temp file into the workspace (kept on disk, not in memory)."""
    safe = _UNSAFE_NAME_CHARS.sub("_", Path(filename).name).strip("._") or "upload"
    if not safe.lower().endswith(".pdf"):
        safe += ".pdf"
    shutil.copyfile(temp_path, _uploads_dir() / safe)
    return safe


def _pdf_handler(folder: Path):
    """Dynamic-route handler serving ?file=<name>.pdf from one workspace folder.

    Only a plain file name inside that folder; ?download=1 asks the browser to save it."""

    def serve(request):
        name = request.query_params.get("file", "")
        path = folder / name
        if Path(name).name != name or not name.endswith(".pdf") or not path.is_file():
            return PlainTextResponse("Not found", status_code=404)
        disposition = "attachment" if request.query_params.get("download") else "inline"
        return FileResponse(path, media_type="application/pdf", filename=name, content_disposition_type=disposition)

    return serve


def _pdf_iframe(route: str, name: str):
    return ui.tags.iframe(src=f"{route}&file={quote(name)}", title=name, style="width:100%;height:80vh;border:0;")


def _value_text(value) -> str:
    """One categorized value as plain text (values are str, number, list or dict)."""
    if isinstance(value, dict):
        return "; ".join(f"{humanize_field_name(str(k))}: {_value_text(v)}" for k, v in value.items() if v not in (None, "", []))
    if isinstance(value, list):
        return ", ".join(_value_text(v) for v in value)
    return str(value)


def _topic_keys(categorized_fields: dict) -> list[str]:
    """Registry topics in registry order, then any extra data categories (Streamlit KB order)."""
    registry = [k for k in StandardTopicRegistry.get_all_topic_keys() if k not in _NOT_TOPICS]
    extra = sorted(k for k in categorized_fields if k not in registry and k not in _NOT_TOPICS)
    return registry + extra


def _identity_ui(species_name: str, tax_data: dict, image_url: str | None):
    ranks = ["kingdom", "phylum", "class", "order", "family", "genus"]
    names = tax_data.get("vernacular_names", {})
    return ui.card(
        ui.card_header("Taxonomic identity"),
        ui.layout_columns(
            ui.img(src=image_url, alt=species_name, style="width:100%;height:auto;") if image_url else ui.p("No image available."),
            ui.div(
                ui.h4(ui.em(species_name), f" {tax_data.get('authority', '')}"),
                ui.tags.dl(*[item for rank in ranks for item in (ui.tags.dt(rank.title()), ui.tags.dd(tax_data.get(rank, "Unknown")))]),
                ui.p(f"{tax_data.get('synonyms_count', 0)} synonym(s)"),
            ),
            ui.div(
                ui.strong(f"Common names · {tax_data.get('vernacular_names_count', 0)}"),
                *[ui.p(ui.strong(f"{language}: "), ", ".join(values)) for language, values in names.items()],
                style="max-height:400px;overflow-y:auto;",
            ),
            col_widths=(3, 5, 4),
        ),
    )


def _topic_card(key: str, topic_data: dict):
    points, sources = count_topic_stats(topic_data)
    summary = f"{points} data point(s) · {sources} source(s)" if points else "no data yet — run deep research to fill this topic"
    # Our own registry key, JSON-encoded; htmltools escapes the attribute.
    inspect = f"Shiny.setInputValue('inspect_topic', {json.dumps(key)}, {{priority: 'event'}})"
    return ui.card(
        ui.strong(humanize_field_name(key)),
        ui.p(summary, class_="text-muted mb-2"),
        ui.tags.button("↗ inspect", type="button", class_="btn btn-outline-primary btn-sm", onclick=inspect),
    )


def _topic_modal(key: str, topic_data: dict):
    fields = [(name, values) for name, values in topic_data.items() if values and name not in MAP_HELPER_FIELDS]
    body = [ui.p("Raw collected records — quick overview only. The Report page structures, deduplicates and cites this data.")]
    if not fields:
        body.append(ui.p("No data collected for this topic yet. Run deep research to fill it."))
    for name, values in fields:
        body.append(ui.h5(humanize_field_name(name)))
        body.append(ui.tags.ul(*[ui.tags.li(_value_text(e["value"]), ui.span(f" — {e['source']}", class_="text-muted")) for e in get_all_values_with_sources(values)]))
    return ui.modal(*body, title=humanize_field_name(key), size="xl", easy_close=True)


def _search_progress_ui(job):
    """Render a species-search job snapshot. Tags escape every value."""
    if job is None:
        return ui.p("No search in this workspace yet.")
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

    lines = [ui.p(ui.strong(status), f" — search for “{progress.get('query', '')}”")]
    if progress.get("corrected_name"):
        lines.append(ui.p("Resolved to ", ui.em(progress["corrected_name"])))
    if progress.get("synonyms"):
        lines.append(ui.p(f"{len(progress['synonyms'])} variant(s): " + " · ".join(progress["synonyms"])))
    synonym = progress.get("synonym")
    if synonym and job.status in ACTIVE:
        lines.append(ui.p(f"Querying variant {synonym['current']} of {synonym['total']}: ", ui.em(synonym["name"])))
    databases = progress.get("databases", {})
    if databases:
        lines.append(
            ui.tags.table(
                ui.tags.thead(ui.tags.tr(ui.tags.th("Database"), ui.tags.th("Queried"), ui.tags.th("Found"), ui.tags.th("Last"))),
                ui.tags.tbody(
                    *[
                        ui.tags.tr(ui.tags.td(name), ui.tags.td(row["queried"]), ui.tags.td(row["found"]), ui.tags.td(row["last"]))
                        for name, row in databases.items()
                    ]
                ),
                class_="table table-sm",
            )
        )
    return ui.div(*lines)


def server(input, output, session):
    # A network blip rejoins this live session instead of "Disconnected".
    session.allow_reconnect(True)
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
        # The token becomes a cache folder name; anything else (e.g. "../")
        # gets a fresh workspace instead of a path traversal.
        if not CLIENT_TOKEN_RE.fullmatch(token):
            token = uuid.uuid4().hex
            await session.bookmark.update_query_string(f"?gias_cid={token}")
        workspace_id.set(token)

    @reactive.effect
    def _watch_workspace():
        ws = workspace_id()
        req(ws)
        unsubscribe = RUNNER.subscribe(ws, _notify)
        session.on_ended(unsubscribe)
        _bump()  # show jobs that were already running when this tab opened

    @reactive.calc
    def search_job():
        workspace_version()
        ws = workspace_id()
        req(ws)
        return RUNNER.latest(ws, SEARCH)

    # Search job this tab saw running, so only a search finishing while the tab
    # watched it moves the tab to the knowledge base (as Streamlit's switch_page did).
    watched_search = {"id": None}

    @reactive.effect
    def _sync_search_buttons():
        job = search_job()
        running = job is not None and job.status in ACTIVE
        ui.update_action_button("search", disabled=running)
        ui.update_action_button("cancel", disabled=not running or job.stop.is_set())
        if running:
            watched_search["id"] = job.id
        elif job is not None and job.id == watched_search["id"]:
            watched_search["id"] = None
            if job.status == "done":
                ui.update_navset("view", selected="Knowledge base")

    @reactive.calc
    def workspace_state():
        workspace_version()
        ws = workspace_id()
        req(ws)
        return STATE.get(ws)

    # (universal_id, species name, failed synonym sources). A reactive.value
    # ignores an equal set, so job progress bumps do not reload or redraw the
    # knowledge base; only a new selection does.
    selection = reactive.value((None, None, ()))

    @reactive.effect
    def _follow_selection():
        state = workspace_state()
        selection.set((state.get("universal_id"), state.get("selected_species"), tuple(state.get("synonym_sources_failed") or ())))

    @reactive.calc
    async def kb_data():
        universal_id, species_name, _ = selection()
        req(universal_id)
        ws = workspace_id()
        # Disk and network reads run in a thread so other sessions on this
        # event loop are not blocked; run_in_workspace scopes the cache paths.
        data, tax_data, image_url = await asyncio.gather(
            asyncio.to_thread(run_in_workspace, ws, load_categorized_data_by_id, universal_id),
            asyncio.to_thread(run_in_workspace, ws, get_taxonomic_data, species_name, universal_id),
            asyncio.to_thread(run_in_workspace, ws, get_species_image_url, species_name, universal_id),
        )
        return {"fields": (data or {}).get("categorized_fields", {}), "tax_data": tax_data, "image_url": image_url}

    @reactive.effect
    @reactive.event(input.inspect_topic)
    async def _inspect_topic():
        key = input.inspect_topic()
        data = await kb_data()
        ui.modal_show(_topic_modal(key, data["fields"].get(key, {})))

    # (status, error, png paths) of the selected species' map. Deduped like
    # `selection`, so search progress does not re-send the images.
    map_view = reactive.value((None, "", ()))

    @reactive.effect
    def _follow_map():
        workspace_version()
        universal_id = selection()[0]
        req(universal_id)
        ws = workspace_id()
        kind = f"distribution_map:{universal_id}"
        job = RUNNER.latest(ws, kind)
        files = run_in_workspace(ws, _map_files, universal_id)
        # Render on first view, and again if an earlier render was stopped
        # because nobody was watching. A failed render is not retried in a loop.
        if not files and (job is None or job.status == "cancelled"):
            try:
                RUNNER.start(ws, kind, partial(_render_map, universal_id))
            except RuntimeError:
                pass  # another tab started it, or the workspace is at its cap; retried on the next change
        map_view.set((job.status if job else None, job.error if job else "", files))

    @render.ui
    def distribution_map():
        return _map_ui(map_view())

    @reactive.effect
    @reactive.event(input.search)
    def _start_search():
        name = input.species().strip()
        req(name)
        try:
            RUNNER.start(workspace_id(), SEARCH, partial(_search_and_select, name))
        except RuntimeError as exc:
            ui.notification_show(str(exc), type="warning")

    @reactive.effect
    @reactive.event(input.cancel)
    def _cancel_search():
        job = search_job()
        if job is not None and job.status in ACTIVE:
            RUNNER.cancel(job.id)
            _bump()

    @render.text
    def workspace_label():
        req(workspace_id())
        return f"Workspace {workspace_id()}"

    @reactive.effect
    def _list_uploads():
        ws = workspace_id()
        req(ws)
        ui.update_select("pdf_view", choices=run_in_workspace(ws, _uploaded_pdfs))

    @reactive.effect
    @reactive.event(input.pdf_upload)
    async def _save_upload():
        ws = workspace_id()
        names = [
            await asyncio.to_thread(run_in_workspace, ws, _store_upload, f["datapath"], f["name"])
            for f in input.pdf_upload()
        ]
        ui.update_select("pdf_view", choices=run_in_workspace(ws, _uploaded_pdfs), selected=names[-1])

    # Per-session URLs that serve this workspace's PDFs (uploads, reports).
    pdf_routes = reactive.value({})

    @reactive.effect
    def _register_pdf_routes():
        ws = workspace_id()
        req(ws)
        pdf_routes.set({
            name: session.dynamic_route(f"{name}_pdf", _pdf_handler(run_in_workspace(ws, folder)))
            for name, folder in (("uploads", _uploads_dir), ("reports", _reports_dir))
        })

    @render.ui
    def pdf_viewer():
        name, route = input.pdf_view(), pdf_routes().get("uploads")
        req(name, route)
        return _pdf_iframe(route, name)

    @render.ui
    def search_progress():
        return _search_progress_ui(search_job())

    # ── Report ──────────────────────────────────────────────────────────────

    @reactive.calc
    def report_job():
        workspace_version()
        ws = workspace_id()
        req(ws)
        return RUNNER.latest(ws, REPORT)

    # The workspace's last built report for the selected species. Deduped like
    # `selection`, so job progress does not reload the PDF iframe.
    last_report = reactive.value(None)

    @reactive.effect
    def _follow_report():
        report = workspace_state().get("report")
        last_report.set(report if report and report.get("universal_id") == selection()[0] else None)

    @render.ui
    async def report_topics():
        universal_id = selection()[0]
        if not universal_id:
            return ui.p("No species loaded yet. Start by searching for a species.")
        fields = (await kb_data())["fields"]
        choices = {}
        for key in _topic_keys(fields):
            points, sources = count_topic_stats(fields.get(key, {}))
            choices[key] = f"{humanize_field_name(key)} — {points} facts · {sources} src" if points else f"{humanize_field_name(key)} — no data yet"
        # Controls stay usable during a build: the job got its inputs when it
        # started, so changing them cannot restart or break it (Streamlit #102).
        return ui.input_checkbox_group("report_categories", "Topics in report", choices=choices, selected=list(choices))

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
        job = report_job()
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
        if report and (list(input.report_categories() or ()), input.report_style()) != (report["categories"], report["reference_style"]):
            return ui.p("Selections changed since this report was built — rebuild to apply.", class_="text-warning")
        return None

    @render.ui
    def report_ready():
        report, route = last_report(), pdf_routes().get("reports")
        if not (report and route):
            return ui.p("Tick the topics, choose a reference style and build the report.")
        return ui.div(
            ui.p(ui.strong("Report ready"), f" · {len(report['categories_included'])} topic(s) · {REFERENCE_STYLES[report['reference_style']]}"),
            ui.tags.a("Download PDF", href=f"{route}&file={quote(report['filename'])}&download=1", class_="btn btn-outline-primary mb-2"),
            _pdf_iframe(route, report["filename"]),
        )

    @render.ui
    async def knowledge_base():
        universal_id, species_name, failed = selection()
        if not universal_id:
            return ui.p("No species loaded yet. Start by searching for a species.")
        data = await kb_data()
        fields = data["fields"]
        if not fields:
            return ui.p("Could not load categorized data for this species.")
        return ui.div(
            _identity_ui(species_name, data["tax_data"], data["image_url"]),
            ui.p(
                f"Synonym lookup was incomplete — {', '.join(s.split(':')[0] for s in failed)} could not be reached. "
                "Results may be missing name variants. Re-run the search to retry.",
                class_="text-warning",
            ) if failed else None,
            ui.output_ui("distribution_map", class_="mt-3"),
            ui.h4("Topic details", class_="mt-4"),
            ui.layout_column_wrap(*[_topic_card(key, fields.get(key, {})) for key in _topic_keys(fields)], width=1 / 2),
        )


app = App(app_ui, server)
app.on_shutdown(RUNNER.shutdown)

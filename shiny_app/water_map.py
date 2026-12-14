# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Water systems card on the Knowledge base (#221): the seas, estuaries, rivers and
lakes the facts name, on their own map beside the country map, plus the full
list. Each row keeps its sources and fact ids; names without a shape are listed
with the reason (core/services/water_places.py).

The card first draws what the workspace cache already holds (no network). The
Marine Regions lookups for anything missing run as a background job, like the
country map's render; the card redraws when the job ends. Plotly's script comes
with the page head (shell.HEAD).
"""

import asyncio
import json
from functools import partial

import plotly.graph_objects as go
from shiny import module, reactive, render, req, ui

from core.services.water_places import ATTRIBUTION, NATURAL_EARTH_CREDIT, water_places
from core.utils.session_context import get_session_cache_base, run_in_workspace
from functionalities.report_generation.distribution_map import EXTENTS
from shiny_app import shell
from shiny_app.jobs import ACTIVE

# The country map's two views, Europe first (#236): GIAS is Europe-centric, and on a
# view fitted to every shape an ocean record shrinks the rivers and lakes to nothing.
VIEWS = {name: {"geo.lonaxis.range": list(EXTENTS[name.lower()][0]),
                "geo.lataxis.range": list(EXTENTS[name.lower()][1])} for name in ("Europe", "World")}
# A tab moves the one drawn map to its view (no second copy of the shapes in the page).
VIEW_SCRIPT = """
document.addEventListener('shown.bs.tab', function (ev) {
  var box = ev.target.closest('[data-water-views]');
  var plot = box && box.querySelector('.js-plotly-plot');
  if (plot && window.Plotly) Plotly.relayout(plot, JSON.parse(box.dataset.waterViews)[ev.target.dataset.value]);
});
"""

NAMED, UNIT = "#1F6FA8", "#9CC3DD"  # a water body named in a fact / a country's part of a sea
# The map's three marks, one wording for the legend, the list and the help text (#236).
NAMED_LABEL, UNIT_LABEL, FRESH_LABEL = ("Sea, bay or estuary a source names", "Country's part of a sea (database filing)",
                                        "River or lake (Natural Earth)")
# Scope areas big enough to cover the seas inside them: a faint fill, drawn first.
BROAD = {"Ocean", "General Sea Area", "High Seas", "Large Marine Ecosystem", "Marine Ecoregion of the World (MEOW)",
         "Marine Province", "Marine Subregion"}
GROUP_TITLES = (("sea", "Seas & oceans"), ("coast", "Estuaries, bays, gulfs, straits"), ("fresh", "Rivers & lakes"))
# Where each shape comes from and how the name found it (#236: "name match" alone said neither).
HOW = {"mrgid": "Marine Regions, by the database's ID", "name": "Marine Regions, by name",
       "alias": "Marine Regions, by name (spelling table)", "natural_earth": "Natural Earth, by name"}

# ── Data (run in a worker thread, inside the workspace) ─────────────────────

def load(universal_id: str, fetch: bool) -> dict:
    from core.fact_memory import load_memory
    base = get_session_cache_base(create=False)
    return water_places(load_memory(base, universal_id), base, fetch=fetch)


def lookup_job(universal_id: str, update) -> int:
    """Job: fetch what the cache lacks from Marine Regions; returns the names still pending."""
    update(stage="Marine Regions")
    return load(universal_id, fetch=True)["pending"]


# ── View ────────────────────────────────────────────────────────────────────

def _rgba(hex_colour: str, alpha: float) -> str:
    r, g, b = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return f"rgba({r},{g},{b},{alpha})"


def _extent(geometry: dict) -> float:
    """Bounding-box area in square degrees: enough to draw big areas under small ones."""
    points = [p for polygon in geometry["coordinates"] for ring in polygon[:1] for p in ring]
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return (max(xs) - min(xs)) * (max(ys) - min(ys)) if points else 0.0


def _hover(e: dict) -> str:
    """Name and kind, who names it, and where the drawn shape comes from."""
    m = e["match"]
    shape = "Natural Earth" if m.get("how") == "natural_earth" else "Marine Regions"
    return (f"<b>{e['name']}</b> · {m['place_type']}<br>{', '.join(e['sources'])} · {len(e['fact_ids'])} fact(s)"
            f"<br>shape: {shape}" + (f"<br>{m['note']}" if m.get("note") else ""))


def _figure(data: dict) -> go.Figure | None:
    traces = []
    # Ocean-wide areas first, in traces of their own: Plotly answers a hover with the first
    # shape in a trace that holds the pointer, so the North Sea read as the Atlantic (#236).
    for broad, registry, colour, label, opacity in ((True, False, NAMED, NAMED_LABEL, 0.12),
                                                    (True, True, UNIT, UNIT_LABEL, 0.12),
                                                    (False, False, NAMED, NAMED_LABEL, 0.8),
                                                    (False, True, UNIT, UNIT_LABEL, 0.75)):
        rows = {}
        for e in data["entries"]:
            key = e["match"].get("shape_key")
            if (key and e["registry_unit"] == registry and not key.startswith("ne:")
                    and (e["match"]["place_type"] in BROAD) == broad):
                rows.setdefault(key, []).append(e)
        if not rows:
            continue
        keys = sorted(rows, key=lambda k: _extent(data["shapes"][k]), reverse=True)  # small seas on top
        features = [{"type": "Feature", "id": key, "geometry": data["shapes"][key], "properties": {}} for key in keys]
        hover = ["<br>".join(_hover(e) for e in rows[key]) for key in keys]
        traces.append(go.Choropleth(
            geojson={"type": "FeatureCollection", "features": features}, locations=keys, featureidkey="id",
            z=[0] * len(keys), colorscale=[[0, _rgba(colour, opacity)], [1, _rgba(colour, opacity)]], showscale=False,
            marker_line_color="#0B3954", marker_line_width=0.6, name=label, legendgroup=label,
            text=hover, hovertemplate="%{text}<extra></extra>"))
    for label in (NAMED_LABEL, UNIT_LABEL):  # one legend entry each, from the full-colour trace when there is one
        own = [t for t in traces if t.name == label]
        for t in own:
            t.showlegend = t is own[-1]
    first = True
    for e in data["entries"]:  # rivers (lines) and lakes (filled) from Natural Earth, one legend entry
        key = e["match"].get("shape_key")
        if key and key.startswith("ne:"):
            geometry = data["shapes"][key]
            lake = geometry["type"].endswith("Polygon")
            lines = geometry["coordinates"] if geometry["type"].startswith("Multi") else [geometry["coordinates"]]
            for line in lines:
                ring = line[0] if lake else line
                traces.append(go.Scattergeo(lon=[p[0] for p in ring], lat=[p[1] for p in ring], mode="lines",
                                            line=dict(color=NAMED, width=2), fill="toself" if lake else "none",
                                            fillcolor=_rgba(NAMED, 0.6), name=FRESH_LABEL, legendgroup="fresh",
                                            showlegend=first, hovertemplate=_hover(e) + "<extra></extra>"))
                first = False
    if not traces:
        return None
    fig = go.Figure(traces)
    fig.update_geos(showframe=False, showland=True, landcolor="#E9EEF0", showocean=True, oceancolor="#F7FBFC",
                    showcountries=True, countrycolor="#FFFFFF", showcoastlines=True, coastlinecolor="#9FB3BF",
                    projection_type="natural earth", lonaxis_range=VIEWS["Europe"]["geo.lonaxis.range"],
                    lataxis_range=VIEWS["Europe"]["geo.lataxis.range"])
    fig.update_layout(height=340, margin=dict(l=0, r=0, t=0, b=0), paper_bgcolor="rgba(0,0,0,0)",
                      legend=dict(orientation="h", y=-0.02, x=0, font=dict(size=11)), hoverlabel=dict(bgcolor="white"))
    return fig


def _row(e: dict):
    m = e["match"]
    detail = m.get("place_type") and f"{m['place_type']} · {HOW.get(m.get('how'), '')}"
    why = m.get("note") or (m.get("reason") if m["status"] != "placed" else None)
    if m["status"] == "placed" and not m.get("shape_key"):
        why = "no area shape to draw" if m.get("shape") != "pending" else "shape not fetched yet"
    return ui.tags.li(
        ui.div(ui.strong(e["name"]), ui.span(detail, class_="gias-muted small ms-2") if detail else None),
        ui.div(f"{', '.join(e['sources'])} · ", *[ui.tags.code(f, class_="gias-water-fid") for f in e["fact_ids"][:3]],
               f" +{len(e['fact_ids']) - 3}" if len(e["fact_ids"]) > 3 else None, class_="gias-muted small"),
        ui.div(why, class_="small") if why else None,
        title=", ".join(e["fact_ids"]),
    )


def _section(title: str, rows: list, hint: str | None = None):
    if not rows:
        return None
    return ui.div(ui.div(f"{title} · {len(rows)}", class_="gias-eyebrow-sm mt-2"),
                  ui.p(hint, class_="gias-muted small mb-1") if hint else None,
                  ui.tags.ul(*[_row(e) for e in rows], class_="gias-water-list"))


def water_card(data: dict | None, busy: bool):
    if data is None:
        return ui.card(ui.card_header("Water systems"), ui.p("Reading the water names in the facts…", class_="gias-muted"))
    entries = data["entries"]
    if not entries:
        return ui.card(ui.card_header("Water systems"),
                       ui.p("No sea, river or lake is named in this species' facts yet.", class_="gias-muted mb-0"))
    placed = [e for e in entries if e["match"]["status"] == "placed"]
    sections = [_section(title, [e for e in placed if not e["registry_unit"] and e["match"]["group"] == group])
                for group, title in GROUP_TITLES]
    sections.append(_section(UNIT_LABEL, [e for e in placed if e["registry_unit"]],
                             "WRiMS / GBIF / AquaNIS units such as \"Dutch part of the North Sea\". For a marine species "
                             "this is a sea record; for a freshwater species it mostly stands for the country."))
    sections.append(_section("Waiting for Marine Regions", [e for e in entries if e["match"]["status"] == "pending"]))
    sections.append(_section("Not placed", [e for e in entries if e["match"]["status"] == "not_placed"],
                             "Listed rather than dropped: the reason is under each name."))
    fig = _figure(data)
    status = None
    if not data["lookups_on"]:
        status = "Marine Regions lookups are off on this server (GIAS_MARINE_REGIONS=off): names are listed, shapes only from the cache."
    elif busy:
        status = f"Looking up {data['pending']} name(s) in Marine Regions…"
    elif data["pending"]:
        status = (f"Marine Regions did not answer for {data['pending']} name(s); they stay under "
                  "\"Waiting for Marine Regions\" and are tried again after a knowledge-base update.")
    map_part = (ui.div(ui.navset_underline(*[ui.nav_panel(view) for view in VIEWS]),
                       ui.HTML(fig.to_html(full_html=False, include_plotlyjs=False,
                                           config={"displayModeBar": False, "responsive": True, "scrollZoom": False})),
                       ui.p("Coloured: the waters this species' records name, not a surveyed range. Faint: ocean-wide "
                            "areas such as 'European waters'. Hover a shape for its sources.", class_="gias-muted small mb-0"),
                       data_water_views=json.dumps(VIEWS))
                if fig else ui.p("Nothing to draw yet: no name has a shape.", class_="gias-muted"))
    return ui.card(
        ui.card_header(ui.span("Water systems"), ui.span(f" · {sum(1 for e in placed if e['match'].get('shape_key'))} of {len(entries)} on the map",
                               class_="gias-muted small"),
                       shell.help_icon("Seas, estuaries, rivers and lakes named in this species' facts (databases and "
                                       "approved papers). Dark blue: a sea, bay or estuary a source names. Light blue: a "
                                       "database record filed under a country's part of a sea; for a freshwater species "
                                       "that mostly stands for the country. Faint: ocean-wide areas, so the seas inside "
                                       "stay visible. Lines and filled blue: rivers and lakes. Sea shapes from Marine "
                                       "Regions, rivers and lakes from Natural Earth, simplified. Names without a shape "
                                       "are listed beside the map with the reason.")),
        ui.div(ui.div(map_part, class_="gias-water-map"), ui.div(*sections, class_="gias-water-side"), class_="gias-water"),
        ui.card_footer(ui.div(status, class_="small mb-1") if status else None,
                       ui.div(ATTRIBUTION, class_="gias-muted small"),
                       ui.div(NATURAL_EARTH_CREDIT, class_="gias-muted small")
                       if any((e["match"].get("shape_key") or "").startswith("ne:") for e in entries) else None),
        full_screen=True,
    )


# ── Shiny module ────────────────────────────────────────────────────────────

@module.ui
def water_map_ui():
    return ui.TagList(ui.output_ui("card", class_="mt-4"), ui.tags.script(VIEW_SCRIPT))


@module.server
def water_map_server(input, output, session, selection, workspace_id, workspace_version, kb_revision, runner):
    def _kind() -> str:
        return f"water_places:{selection()[0]}:{kb_revision()}"

    # (job id, status) of this species' lookup job: changes only when that job
    # does, so search progress elsewhere in the workspace does not re-read the cache.
    job_state = reactive.value(None)

    @reactive.effect
    def _follow_job():
        workspace_version()
        req(selection()[0])
        job = runner.latest(workspace_id(), _kind())
        state = (job.id, job.status) if job else None
        if state != job_state.get():
            job_state.set(state)

    @reactive.calc
    async def local():
        """What the cache holds (no network); read again when the lookup job changes state."""
        job_state()
        universal_id = selection()[0]
        req(universal_id)
        kb_revision()
        return await asyncio.to_thread(run_in_workspace, workspace_id(), load, universal_id, False)

    @reactive.effect
    async def _lookups():
        data = await local()
        ws = workspace_id()
        job = runner.latest(ws, _kind())
        # Once per species and knowledge-base revision; a failed lookup is not retried in a loop.
        if data["pending"] and data["lookups_on"] and (job is None or job.status == "cancelled"):
            try:
                runner.start(ws, _kind(), partial(lookup_job, selection()[0]))
            except RuntimeError:
                pass  # already running in another tab, or the workspace is at its job cap

    @render.ui
    async def card():
        data = await local()
        state = job_state()
        return water_card(data, busy=bool(state and state[1] in ACTIVE))

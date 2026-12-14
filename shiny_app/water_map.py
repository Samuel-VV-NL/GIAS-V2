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
import logging
from functools import partial

import plotly.graph_objects as go
from shiny import module, reactive, render, req, ui

from core.services.water_places import ATTRIBUTION, NATURAL_EARTH_CREDIT, water_places
from core.utils.session_context import get_session_cache_base, run_in_workspace
from functionalities.report_generation.distribution_map import EXTENTS
from shiny_app import shell
from shiny_app.jobs import ACTIVE

logger = logging.getLogger(__name__)

# The country map's two views, Europe first (#236): GIAS is Europe-centric, and on a
# view fitted to every shape an ocean record shrinks the rivers and lakes to nothing.
VIEWS = {name: {"geo.lonaxis.range": list(EXTENTS[name.lower()][0]),
                "geo.lataxis.range": list(EXTENTS[name.lower()][1])} for name in ("Europe", "World")}
PLOT_ID = "gias-water-plot"  # one water card per page
HOVER_IDLE = "Point at a water body to see what the sources say about the species there."
# A tab moves the one drawn map to its view (no second copy of the shapes in the page).
# A hovered water body fills the box above the list (#236, Sam: the side panel, not a label
# over the map, as the country map, #237): its customdata is [name, kind, line, ...]; text
# only, never HTML. The listener is added once per page (the view draws this script on
# every render); the hover binding once per drawn plot.
VIEW_SCRIPT = """
if (!window.giasWaterViews) {
  window.giasWaterViews = true;
  document.addEventListener('shown.bs.tab', function (ev) {
    var box = ev.target.closest('[data-water-views]');
    var plot = box && box.querySelector('.js-plotly-plot');
    if (plot && window.Plotly) Plotly.relayout(plot, JSON.parse(box.dataset.waterViews)[ev.target.dataset.value]);
  });
}
window.giasWaterHover = function (id, tries) {
  var gd = document.getElementById(id);
  if (!gd || !gd.on) {  // Plotly still loading: try again
    if ((tries || 0) < 40) setTimeout(function () { window.giasWaterHover(id, (tries || 0) + 1); }, 250);
    return;
  }
  var card = gd.closest('.gias-water'), box = card && card.querySelector('.gias-water-hover');
  if (!box || gd.dataset.hoverBound) return;
  gd.dataset.hoverBound = '1';
  gd.on('plotly_hover', function (ev) {
    var p = ev.points.filter(function (pt) { return pt.customdata; })[0];
    if (!p) return;
    var row = p.customdata, name = document.createElement('strong'), kind = document.createElement('span');
    name.textContent = row[0];
    kind.className = 'gias-muted';
    kind.textContent = ' · ' + row[1];
    var parts = [name, kind];
    row.slice(2).forEach(function (line) { parts.push(document.createElement('br'), document.createTextNode(line)); });
    box.replaceChildren.apply(box, parts);
  });
  gd.on('plotly_unhover', function () { box.textContent = box.dataset.idle; });
};
"""

NAMED, UNIT = "#1F6FA8", "#9CC3DD"  # a record names the water body itself / a country's part of it
# Areas too big to say where (a whole ocean, 'European waters'): pale, under the rest, and no
# pop-up, so they do not answer every hover with the same text (#236).
BROAD = {"Ocean", "General Sea Area", "High Seas", "Large Marine Ecosystem", "Marine Ecoregion of the World (MEOW)",
         "Marine Province", "Marine Subregion"}
# Marine Regions' place types in plain words (#236: the card is for managers); others lower-cased.
KIND = {"IHO Sea Area": "sea", "Sea": "sea", "Marine Region": "a country's part of a sea", "MSFD Marine regions": "EU marine region",
        "MSFD Marine subregions": "EU marine region", "EEZ": "national waters", "Territorial Sea": "national waters",
        "Internal waters": "national waters", "Archipelagic waters": "national waters", "Land basin": "river basin",
        "Freshwater Ecoregion of the World (FEOW)": "freshwater region", "River Outlet": "river mouth",
        "General Sea Area": "ocean-wide area", "Large Marine Ecosystem": "large marine region",
        "Marine Ecoregion of the World (MEOW)": "marine ecoregion"}
GROUP_TITLES = (("sea", "Seas"), ("coast", "Bays, estuaries, straits"), ("fresh", "Rivers, lakes, river basins"),
                ("broad", "Whole oceans and wide areas"))
# What a source says about the species there, in the order a manager reads it.
SAY_ORDER = ("origin", "establishment", "invasiveness")
# The status words are the sources' own; the blind test read "invasiveness uncertain" as a warning (#236).
SAY_WORDS = ("The words are each source's own: introduced = not native there; established = a lasting population; "
             "present = recorded there; invasive or invasiveness uncertain = that source's view on harm.")
EXPLAIN = ("A water body is drawn when a database record or a paper you approved names it for this species. "
           "Outlines: seas from Marine Regions (the marine gazetteer of the Flanders Marine Institute); rivers and "
           "lakes, when a record names one, from Natural Earth. It shows where records are, not the full range or where the species is absent.")

# ── Data (run in a worker thread, inside the workspace) ─────────────────────

def load(universal_id: str, fetch: bool) -> dict:
    from core.fact_memory import load_memory
    base = get_session_cache_base(create=False)
    memory = load_memory(base, universal_id)
    data = water_places(memory, base, fetch=fetch)
    for e in data["entries"]:  # why a name is not drawn: for the log, not the card (#236)
        m = e["match"]
        if not m.get("shape_key"):
            logger.info("water map %s: '%s' not drawn: %s", universal_id, e["name"],
                        m.get("reason") or ("shape not fetched yet" if m.get("shape") == "pending" else "no area shape"))
    data["switched_off"] = memory.get("switched_off", [])  # #238
    return data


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


def _filed_under(name: str) -> str:
    """'Belgium | North Sea', 'Italy / Adriatic Sea', 'United Kingdom part of the North Sea' -> the
    country part; other names as written."""
    for sep in (" | ", " / ", " part of the "):
        if sep in name:
            return name.split(sep)[0]
    return name


def bodies(data: dict) -> list:
    """One row per drawn water body: the names that share an outline merged, with what their
    sources say about the species there. For people (#236): no matching detail."""
    from core.services.gazetteer import country_name
    out = {}
    for e in data["entries"]:
        m = e["match"]
        key = m.get("shape_key")
        if not key:
            continue
        b = out.setdefault(key, {"key": key, "name": m.get("matched_name") or e["name"],
                                 "kind": KIND.get(m["place_type"], (m["place_type"] or "").lower()),
                                 "group": "broad" if m["place_type"] in BROAD else m["group"], "own": False,
                                 "sources": set(), "says": {}, "years": set(), "places": set(), "fact_ids": set()})
        b["own"] |= not e["registry_unit"]
        if e["registry_unit"] and e["name"] != b["name"]:
            b["places"].add(_filed_under(e["name"]))
        b["places"].update(country_name(c) for c in e["countries"])
        b["sources"].update(e["sources"])
        b["years"].update(e["years"])
        b["fact_ids"].update(e["fact_ids"])
        for source, slot, word in e["says"]:
            label = "invasiveness uncertain" if (slot, word) == ("invasiveness", "uncertain") else word
            b["says"].setdefault((SAY_ORDER.index(slot), label), set()).add(source)
    return sorted(out.values(), key=lambda b: b["name"].lower())


def _says(b: dict) -> str:
    """'introduced (GBIF, WRiMS) · established (WRiMS)'; empty when no source gives a status."""
    return " · ".join(f"{label} ({', '.join(sorted(sources))})" for (_, label), sources in sorted(b["says"].items()))


def _facts(b: dict) -> list:
    """The lines a manager reads about one water body: status, earliest year, where from, sources."""
    lines = [_says(b) or "no status given by the sources"]
    if b["years"]:
        first = min(y for _, y in b["years"])
        lines.append(f"earliest record: {first} ({', '.join(sorted({s for s, y in b['years'] if y == first}))})")
    if b["places"]:
        lines.append("records from: " + ", ".join(sorted(b["places"])))
    lines.append("sources: " + ", ".join(sorted(b["sources"])))
    return lines


def _hover(b: dict) -> list:
    """What the box beside the map shows for a hovered water body: [name, kind, line, ...]."""
    return [b["name"], b["kind"], *_facts(b)]


def _colour(b: dict) -> tuple:
    if b["group"] == "broad":
        return NAMED, 0.12
    return (NAMED, 0.8) if b["own"] else (UNIT, 0.75)


def _figure(data: dict, rows: list) -> go.Figure | None:
    """One trace per water body, largest first: the smallest shape under the pointer is on top
    and answers the hover (#236: one trace for all answered with the largest)."""
    traces = []
    areas = [b for b in rows if not b["key"].startswith("ne:")]
    for b in sorted(areas, key=lambda b: _extent(data["shapes"][b["key"]]), reverse=True):
        colour, alpha = _colour(b)
        broad = b["group"] == "broad"
        traces.append(go.Choropleth(
            geojson={"type": "FeatureCollection",
                     "features": [{"type": "Feature", "id": b["key"], "geometry": data["shapes"][b["key"]], "properties": {}}]},
            locations=[b["key"]], featureidkey="id", z=[0], colorscale=[[0, _rgba(colour, alpha)], [1, _rgba(colour, alpha)]],
            showscale=False, marker_line_color="#0B3954", marker_line_width=0.4 if broad else 0.6, showlegend=False,
            # "none": the hover event fires for the box beside the map, but no label covers the map
            hoverinfo="skip" if broad else "none", customdata=None if broad else [_hover(b)]))
    for b in rows:  # rivers (lines) and lakes (filled) from Natural Earth
        if not b["key"].startswith("ne:"):
            continue
        geometry = data["shapes"][b["key"]]
        lake = geometry["type"].endswith("Polygon")
        for line in geometry["coordinates"] if geometry["type"].startswith("Multi") else [geometry["coordinates"]]:
            ring = line[0] if lake else line
            traces.append(go.Scattergeo(lon=[p[0] for p in ring], lat=[p[1] for p in ring], mode="lines",
                                        line=dict(color=NAMED, width=2.5), fill="toself" if lake else "none",
                                        fillcolor=_rgba(NAMED, 0.6), showlegend=False, hoverinfo="none",
                                        customdata=[_hover(b)] * len(ring)))
    if not traces:
        return None
    fig = go.Figure(traces)
    fig.update_geos(showframe=False, showland=True, landcolor="#E9EEF0", showocean=True, oceancolor="#F7FBFC",
                    showcountries=True, countrycolor="#FFFFFF", showcoastlines=True, coastlinecolor="#9FB3BF",
                    projection_type="natural earth", lonaxis_range=VIEWS["Europe"]["geo.lonaxis.range"],
                    lataxis_range=VIEWS["Europe"]["geo.lataxis.range"])
    fig.update_layout(height=340, margin=dict(l=0, r=0, t=0, b=0), paper_bgcolor="rgba(0,0,0,0)")
    return fig


def _legend(rows: list):
    """The marks on this map, each with what it means (#236: the legend has to explain)."""
    present = {("broad" if b["group"] == "broad" else "river" if b["key"].startswith("ne:") else
                "own" if b["own"] else "unit") for b in rows}
    items = (("own", "is-fill", NAMED, "A record names this water body"),
             ("unit", "is-fill", UNIT, "A record names a country's part of a sea (database checklists file records "
                                       "by country and sea; for a freshwater species this mostly means the country)"),
             ("river", "is-outline", NAMED, "River or lake"),
             ("broad", "is-fill gias-water-pale", NAMED, "A whole ocean or wide area: too large to say where, so pointing at it shows nothing"))
    return ui.div(*[ui.span(ui.span(class_=f"gias-swatch {cls}", style=f"--swatch:{colour};"), text, class_="gias-legend-item")
                    for kind, cls, colour, text in items if kind in present], class_="gias-map-legend gias-water-legend")


def _row(b: dict):
    colour, alpha = _colour(b)
    return ui.tags.li(
        ui.div(ui.span(class_="gias-swatch is-fill", style=f"--swatch:{colour}; opacity:{max(alpha, .3)};"),
               ui.strong(b["name"]), ui.span(b["kind"], class_="gias-muted small"), class_="gias-water-name"),
        *[ui.div(line, class_="small") for line in _facts(b)],
        data_facts=" ".join(sorted(b["fact_ids"])),  # users never see fact ids (#240, #237): data only
    )


def _section(title: str, rows: list):
    if not rows:
        return None
    return ui.div(ui.div(f"{title} · {len(rows)}", class_="gias-eyebrow-sm mt-2"),
                  ui.tags.ul(*[_row(b) for b in rows], class_="gias-water-list"))


def water_card(data: dict | None, busy: bool):
    if data is None:
        return ui.card(ui.card_header("Water systems"), ui.p("Reading the water names in the facts…", class_="gias-muted"))
    entries = data["entries"]
    off = shell.switched_off_note(data.get("switched_off"), "of these waters")
    if not entries:
        return ui.card(ui.card_header("Water systems"), off,
                       ui.p("No sea, river or lake is named in this species' facts yet.", class_="gias-muted mb-0"))
    rows = bodies(data)
    sections = [_section(title, [b for b in rows if b["group"] == group]) for group, title in GROUP_TITLES]
    # Listed, never dropped: one plain line for the names with no outline to draw.
    unplaced = sorted({e["name"].strip(" |/") for e in entries if not e["match"].get("shape_key")}, key=str.lower)
    if unplaced:
        sections.append(ui.p(ui.strong(f"Not on the map ({len(unplaced)}, no outline available): "), ", ".join(unplaced),
                             class_="small mt-2 mb-0"))
    fig = _figure(data, rows)
    map_part = (ui.div(ui.navset_underline(*[ui.nav_panel(view) for view in VIEWS]),
                       ui.HTML(fig.to_html(full_html=False, include_plotlyjs=False, div_id=PLOT_ID,
                                           config={"displayModeBar": False, "responsive": True, "scrollZoom": False})),
                       ui.tags.script(f"window.giasWaterHover && giasWaterHover('{PLOT_ID}');"),
                       data_water_views=json.dumps(VIEWS))
                if fig else ui.p("Nothing to draw yet: no named water body has an outline.", class_="gias-muted"))
    notes = ui.div(_legend(rows), ui.p(SAY_WORDS, class_="gias-muted small mb-1"), ui.p(EXPLAIN, class_="gias-muted small mb-0"),
                   class_="gias-water-notes") if fig else None
    return ui.card(
        ui.card_header(ui.span("Water systems"), ui.span(f" · {len(rows)} water bodies on the map", class_="gias-muted small"),
                       shell.help_icon(EXPLAIN)),
        ui.div(ui.div(map_part, class_="gias-water-map"),
               ui.div(ui.div(HOVER_IDLE, class_="gias-water-hover", data_idle=HOVER_IDLE, aria_hidden="true") if fig else None,
                      ui.div(*sections, class_="gias-water-list-wrap"), class_="gias-water-side"),
               notes, class_="gias-water"),
        ui.card_footer(off, ui.div("Finding outlines for more names…", class_="small mb-1") if busy else None,
                       ui.div(ATTRIBUTION, class_="gias-muted small"),
                       ui.div(NATURAL_EARTH_CREDIT, class_="gias-muted small")
                       if any(b["key"].startswith("ne:") for b in rows) else None),
        full_screen=True, class_="gias-water-card",
    )


# ── Shiny module ────────────────────────────────────────────────────────────

@module.ui
def water_map_ui(first=None):
    """`first`: the card as the server is about to send it (`first_card`), shown at once."""
    from shiny_app.knowledge_base import prefilled
    out = ui.output_ui("card", class_="mt-4")
    # The script first: the card drawn in place calls giasWaterHover as it is inserted.
    return ui.TagList(ui.tags.script(VIEW_SCRIPT), prefilled(out, first) if first is not None else out)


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

    shown = {}  # (data, job state) of the card the Knowledge base view last drew in place

    async def first_card():
        """The card as `card` is about to send it, for the Knowledge base view to draw in
        place: the page jumped ~470 px when the output filled a second later (#236)."""
        with reactive.isolate():  # the card has its own output: water data never redraws the view
            data, state = await local(), job_state()
        shown["drawn"] = (data, state)
        return water_card(data, busy=bool(state and state[1] in ACTIVE))

    @render.ui
    async def card():
        data = await local()
        state = job_state()
        drawn = shown.get("drawn")
        # Already drawn in place by the view: sending it again would redraw the map for nothing.
        req(not (drawn and drawn[0] is data and drawn[1] == state), cancel_output=True)
        return water_card(data, busy=bool(state and state[1] in ACTIVE))

    return first_card

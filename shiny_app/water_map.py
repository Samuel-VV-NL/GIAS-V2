# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
The Waters lens of the Knowledge base's map card (#221, #236, #242): the seas,
estuaries, rivers, lakes and basins the facts name, each coloured by what the
sources say about the species there, with the countries faint underneath; the
list beside the map. Records filed under a country's part of a sea that the
country map already shows are left to the Countries lens; the rest stay here.
Names without an outline are listed in one line (core/services/water_places.py).

The lens first draws what the workspace cache already holds (no network). The
Marine Regions lookups for anything missing run as a background job, like the
country map's render; the lens redraws when the job ends. Plotly's script comes
with the page head (shell.HEAD); the card itself is knowledge_base.map_ui.
"""

import asyncio
import json
import logging
import re
from functools import lru_cache, partial
from pathlib import Path

import plotly.graph_objects as go
from shiny import module, reactive, render, req, ui

from core.services.water_places import ATTRIBUTION, NATURAL_EARTH_CREDIT, gbif_water_records, water_places
from core.utils.session_context import get_session_cache_base, run_in_workspace
from functionalities.report_generation.distribution_map import COLOR_MAP, EXTENTS, LEGEND_LABELS, POINT_COLOR, iso2_to_iso3
from shiny_app import shell
from shiny_app.jobs import ACTIVE

logger = logging.getLogger(__name__)

# The map's two areas, Europe first (#236): GIAS is Europe-centric, and on a view
# fitted to every shape an ocean record shrinks the rivers and lakes to nothing.
VIEWS = {name: {"geo.lonaxis.range": list(EXTENTS[name.lower()][0]),
                "geo.lataxis.range": list(EXTENTS[name.lower()][1])} for name in ("Europe", "World")}
PLOT_ID = "gias-water-plot"  # one map card per page
HOVER_IDLE = "Point at a water body to see what the sources say about the species there."
# Once per page (the view draws this script on every render):
# - an Area tab moves the one drawn water map to its view (no second copy of the shapes),
#   and the card's other lens follows to the same Area (#242: one Area switch for both);
# - a lens shown resizes the water map, drawn while its lens was hidden;
# - a hovered water body fills the box beside the map (#236, as the country map #237): its
#   customdata is [name, kind, line, ...]; text only, never HTML. Bound once per drawn plot.
VIEW_SCRIPT = """
if (!window.giasWaterViews) {
  window.giasWaterViews = true;
  document.addEventListener('shown.bs.tab', function (ev) {
    var area = ev.target.dataset.value, card = ev.target.closest('.gias-map-card');
    var box = ev.target.closest('[data-water-views]'), plot = document.getElementById('""" + PLOT_ID + """');
    if (box && plot && window.Plotly) Plotly.relayout(plot, JSON.parse(box.dataset.waterViews)[area]);
    if (card && (area === 'Europe' || area === 'World') && window.bootstrap) {
      card.querySelectorAll('.nav-link[data-value="' + area + '"]:not(.active)').forEach(function (link) {
        bootstrap.Tab.getOrCreateInstance(link).show();
      });
    }
    if (plot && plot.offsetWidth && plot.data && window.Plotly) Plotly.Plots.resize(plot);
  });
  // "Show country status underneath" (#242): off by default, so colour in this lens is water records only.
  document.addEventListener('change', function (ev) {
    if (!ev.target.classList || !ev.target.classList.contains('gias-water-countries')) return;
    var plot = document.getElementById('""" + PLOT_ID + """');
    if (!plot || !plot.data || !window.Plotly) return;
    var idx = plot.data.map(function (t, i) { return t.locationmode === 'ISO-3' ? i : -1; }).filter(function (i) { return i >= 0; });
    if (idx.length) Plotly.restyle(plot, {visible: ev.target.checked}, idx);
  });
}
// The base layer (#242, Sam: "all of the water systems are drawn in"): every sea, major river and
// lake from Natural Earth, grey, under the coloured records; fetched once per browser (static
// file, cached), drawn here so it is not sent with every map. Every water has a visible outline
// and answers "No records for <name>" (Sam: grey means no records, colour always means records).
var WATER_LINE = 'rgba(96,125,139,0.85)', WATER_NONE_FILL = '#C9D7E0';
function giasWaterKind(kind) { return kind === 'generic' ? 'sea area' : kind; }
function giasWaterNone(name) { return 'No records for ' + name + '.'; }
function giasWaterBaseTraces(base) {
  function areas(items, fill) {
    return {type: 'choropleth', featureidkey: 'id', showscale: false, showlegend: false, hoverinfo: 'none',
            geojson: {type: 'FeatureCollection', features: items.map(function (s, i) {
              return {type: 'Feature', id: String(i), geometry: s.geometry, properties: {}}; })},
            locations: items.map(function (s, i) { return String(i); }), z: items.map(function () { return 0; }),
            colorscale: [[0, fill], [1, fill]], marker: {line: {color: WATER_LINE, width: 0.8}},
            customdata: items.map(function (s) {
              var name = s.name || 'Unnamed ' + giasWaterKind(s.kind);
              return [name, giasWaterKind(s.kind), giasWaterNone(name)]; })};
  }
  var lon = [], lat = [], cd = [];
  base.rivers.forEach(function (r) {
    r.geometry.coordinates.forEach(function (line) {
      line.forEach(function (q) { lon.push(q[0]); lat.push(q[1]); cd.push([r.name, 'river', giasWaterNone(r.name)]); });
      lon.push(null); lat.push(null); cd.push(null);
    });
  });
  return [areas(base.seas, WATER_NONE_FILL), areas(base.lakes, WATER_NONE_FILL),
          {type: 'scattergeo', mode: 'lines', lon: lon, lat: lat, customdata: cd, hoverinfo: 'none', showlegend: false,
           line: {color: WATER_LINE, width: 1}}];
}
window.giasWaterBase = function (gd) {
  if (gd.dataset.baseAdded) return;
  gd.dataset.baseAdded = '1';
  window.giasWaterBaseData = window.giasWaterBaseData ||
    fetch('www/vendor/natural-earth/waters_base.json').then(function (r) { return r.json(); });
  window.giasWaterBaseData.then(function (base) {
    var at = gd.data.findIndex(function (t) { return t.locationmode !== 'ISO-3'; });  // above the faint countries
    if (at < 0) at = gd.data.length;
    Plotly.addTraces(gd, giasWaterBaseTraces(base), [at, at + 1, at + 2]);
  }).catch(function (e) { console.error('water base layer', e); });
};
window.giasWaterHover = function (id, tries) {
  var gd = document.getElementById(id);
  if (!gd || !gd.on) {  // Plotly still loading: try again
    if ((tries || 0) < 40) setTimeout(function () { window.giasWaterHover(id, (tries || 0) + 1); }, 250);
    return;
  }
  var lens = gd.closest('.gias-waters'), box = lens && lens.querySelector('.gias-water-hover');
  if (!box || gd.dataset.hoverBound) return;
  gd.dataset.hoverBound = '1';
  gd.on('plotly_afterplot', function () { if (window.giasPaintMap) window.giasPaintMap(gd); });  // the year slider (#141)
  window.giasWaterBase(gd);
  var named = JSON.parse(lens.dataset.gbifWaters || '[]');  // GBIF's named waters, once: a dot carries its index
  gd.on('plotly_hover', function (ev) {
    var p = ev.points.filter(function (pt) { return pt.customdata !== undefined && pt.customdata !== null; })[0];
    if (!p) return;
    var row = typeof p.customdata === 'number' ? named[p.customdata] : p.customdata;
    if (!row) return;
    var name = document.createElement('strong'), kind = document.createElement('span');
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

RIVER = "#1F6FA8"  # a river line when no source gives a status
NO_RECORDS, LAND = "#C9D7E0", "#F1F3F4"  # water nobody names here (the base layer's fill), and land: plain, cool vs neutral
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


def help_paragraphs() -> list:
    """The Waters lens's part of the map card's one "?" (#241, #242): explainers live there."""
    return [
        ui.p(ui.strong("Waters. "), "Every sea, gulf, bay, strait, major river and lake is drawn with its outline. "
             "Those a database record or a paper you approved names for this species carry the colours of the "
             "Countries lens: what the sources say about the species there. Grey: no records for that water. "
             "It shows where records are, not the full range or where the species is absent."),
        ui.p("Countries are plain grey in this lens. Tick 'Show country status underneath' to see the Countries "
             "lens faintly beneath the waters. River basins are not drawn yet: they come later."),
        ui.p("Blue dots: GBIF records that name the water they were found in (often canals, streams and ponds no "
             "world map outlines), at the record's place; they are left out when GBIF is switched off."),
        ui.p("Pale: a whole ocean or a wide area such as 'European waters', too large to say where, so pointing at it "
             "shows nothing. Records a database files under a country's part of a sea ('Dutch part of the North Sea') "
             "are country records: they are on the Countries lens."),
        ui.p("The words beside the map are each source's own: introduced = not native there; established = a lasting "
             "population; present = recorded there; invasive or invasiveness uncertain = that source's view on harm."),
        ui.p("Outlines: Natural Earth (public domain); a named water Natural Earth has no outline for comes from "
             "Marine Regions (the marine gazetteer of the Flanders Marine Institute)."),
    ]

# ── Data (run in a worker thread, inside the workspace) ─────────────────────

def load(universal_id: str, fetch: bool) -> dict:
    from core.fact_memory import load_memory
    from core.fact_memory.views import country_statuses
    base = get_session_cache_base(create=False)
    memory = load_memory(base, universal_id)
    data = water_places(memory, base, fetch=fetch)
    for e in data["entries"]:  # why a name is not drawn: for the log, not the card (#236)
        m = e["match"]
        if not m.get("shape_key"):
            logger.info("water map %s: '%s' not drawn: %s", universal_id, e["name"],
                        m.get("reason") or ("shape not fetched yet" if m.get("shape") == "pending" else "no area shape"))
    data["switched_off"] = memory.get("switched_off", [])  # #238
    # The Countries lens (#242): the facts the country map already shows, and each
    # country's status for the faint layer under the waters.
    cs = country_statuses(memory)
    data["country_facts"] = {f for rows in cs["statements"].values() for s in rows for f in s["fact_ids"]}
    data["country_status"] = cs["statuses"]
    # GBIF records that name their own water body (#242): none while GBIF is switched off (#238).
    taxon = (cs.get("gbif_records") or {}).get("taxon_key")
    gbif_on = taxon and "GBIF" not in data["switched_off"]
    data["gbif_water"] = gbif_water_records(taxon, base / "gbif_water", fetch) if gbif_on else None
    data["gbif_water_pending"] = bool(gbif_on and data["gbif_water"] is None)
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


def on_countries(e: dict, data: dict) -> bool:
    """A record filed under a country's part of a sea whose country the country map already
    colours from it: a country record, so it belongs to the Countries lens, not painted as a sea
    (#242). Any of its facts counts: its impact rows, or a WRiMS row without a country code,
    are never on the country map themselves. Filings the country map cannot place at all stay
    in the Waters lens: listed, never dropped."""
    return bool(e["registry_unit"] and set(e["fact_ids"]) & data.get("country_facts", set()))


# The base layer's seas and lakes (Natural Earth, #242), the same file the browser draws.
BASE_FILE = Path(__file__).parent / "www" / "vendor" / "natural-earth" / "waters_base.json"
BASE_GROUP = {"sea": "sea", "ocean": "sea", "generic": "sea", "lake": "fresh"}  # the rest: bays, gulfs, straits ...


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"^the\s+", "", (name or "").strip().lower()))


@lru_cache(maxsize=1)
def base_shapes() -> dict:
    """{normalised name: {name, kind, geometry}} of the base layer's seas and lakes."""
    with open(BASE_FILE, encoding="utf-8") as f:
        base = json.load(f)
    out = {}
    for item in base["seas"] + base["lakes"]:  # same name, several parts (the Vistula Lagoon): one shape
        if not item["name"]:
            continue  # an unnamed lake: nothing names it
        have = out.get(_norm(item["name"]))
        if have:
            have["geometry"] = {"type": "MultiPolygon",
                                "coordinates": have["geometry"]["coordinates"] + item["geometry"]["coordinates"]}
        else:
            out[_norm(item["name"])] = {**item, "geometry": dict(item["geometry"])}
    return out


def _key(e: dict) -> str | None:
    """The outline a water name is drawn on: its own matched shape, or else the base layer's
    Natural Earth shape of the same name (a sea Marine Regions has not answered for yet)."""
    if e["match"].get("shape_key"):
        return e["match"]["shape_key"]
    return f"base:{_norm(e['water'])}" if _norm(e["water"]) in base_shapes() else None


def _shape(b: dict, data: dict) -> dict:
    """The outline a water body is coloured on: the base layer's own shape when the names match,
    so the record lines up with the grey base (#242); else its own cached shape."""
    hit = base_shapes().get(_norm(b["name"])) if not b["key"].startswith("ne:") else None
    return hit["geometry"] if hit else data["shapes"][b["key"]]


def bodies(data: dict) -> list:
    """One row per drawn water body: the names that share an outline merged, with what their
    sources say about the species there. For people (#236): no matching detail."""
    from core.services.gazetteer import country_name
    out = {}
    for e in data["entries"]:
        m = e["match"]
        key = _key(e)
        if not key or on_countries(e, data):
            continue
        if key.startswith("base:"):
            item = base_shapes()[key[5:]]
            first = {"name": item["name"], "kind": "sea area" if item["kind"] == "generic" else item["kind"],
                     "group": BASE_GROUP.get(item["kind"], "coast")}
        else:
            first = {"name": m.get("matched_name") or e["name"],
                     "kind": KIND.get(m["place_type"], (m["place_type"] or "").lower()),
                     "group": "broad" if m["place_type"] in BROAD else m["group"]}
        b = out.setdefault(key, {"key": key, **first, "own": False,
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


def status(b: dict) -> str:
    """The country map's status words for a water body (#242: one colour scheme): native and
    introduced from different sources is a conflict; no origin word is 'status unknown'."""
    origins = {label for (order, label) in b["says"] if order == 0}
    if {"native", "introduced"} <= origins:
        return "CONFLICT"
    return "NATIVE" if "native" in origins else "INTRODUCED" if "introduced" in origins else "UNCERTAIN"


def _says(b: dict) -> str:
    """'introduced (GBIF, WRiMS) · established (WRiMS)'; empty when no source gives a status."""
    return " · ".join(f"{label} ({', '.join(sorted(sources))})" for (_, label), sources in sorted(b["says"].items()))


def _facts(b: dict) -> list:
    """The lines a manager reads about one water body: status, earliest year, where from, sources."""
    lines = [_says(b) or "no status given by the sources"]
    if b["years"]:  # each source's own first year, never combined (#141, #142)
        firsts = {}
        for source, year in b["years"]:
            firsts[source] = min(year, firsts.get(source, year))
        lines.append("first recorded: " + " · ".join(f"{s} {y}" for s, y in sorted(firsts.items(), key=lambda x: (x[1], x[0]))))
    if b["places"]:
        lines.append("records from: " + ", ".join(sorted(b["places"])))
    lines.append("sources: " + ", ".join(sorted(b["sources"])))
    return lines


def _hover(b: dict) -> list:
    """What the box beside the map shows for a hovered water body: [name, kind, line, ...]."""
    return [b["name"], b["kind"], *_facts(b)]


def first_year(b: dict) -> int | None:
    """The earliest year any source gives for this water body (#141): when it first shows on
    the year slider. Which source gives which year is in its text."""
    return min((y for _, y in b["years"]), default=None)


def _colour(b: dict) -> tuple:
    return COLOR_MAP[status(b)], 0.15 if b["group"] == "broad" else 0.75


def gbif_waters(data: dict) -> list:
    """GBIF records that name their own water body (#242), one entry per water: its name as GBIF
    wrote it, how many records, their years and datasets, and the places (rounded)."""
    groups = {}
    for r in (data.get("gbif_water") or {}).get("records", []):
        if r.get("decimalLatitude") is None or r.get("decimalLongitude") is None or not r.get("waterBody"):
            continue
        g = groups.setdefault(r["waterBody"].strip().lower(), {"name": r["waterBody"].strip(), "records": 0,
                                                               "years": set(), "datasets": set(), "points": set()})
        g["records"] += 1
        g["years"].update([r["year"]] if r.get("year") else [])
        g["datasets"].update([r["datasetName"]] if r.get("datasetName") else [])
        g["points"].add((round(r["decimalLongitude"], 3), round(r["decimalLatitude"], 3)))
    return sorted(groups.values(), key=lambda g: (-g["records"], g["name"].lower()))


def _gbif_lines(g: dict) -> list:
    years = sorted(g["years"])
    when = f", {years[0]}–{years[-1]}" if len(years) > 1 else f", {years[0]}" if years else ""
    datasets = sorted(g["datasets"])
    return [f"{g['records']} GBIF record{'s' if g['records'] != 1 else ''}{when}",
            "datasets: " + "; ".join(datasets[:3]) + (f" (+{len(datasets) - 3})" if len(datasets) > 3 else "")
            if datasets else None, "sources: GBIF"]


def _gbif_hover(g: dict) -> list:
    return [g["name"], "named in GBIF records", *[line for line in _gbif_lines(g) if line]]


def _year_meta(b: dict) -> dict:
    """What the year slider reads off a water's trace (#141): its first year, and whether a source
    says native there (the native range shows in every year, never as an arrival, Sam)."""
    return {"record": True, "first": first_year(b), "native": status(b) in ("NATIVE", "CONFLICT")}  # a source says native


def _figure(data: dict, rows: list) -> go.Figure:
    """Countries faint by status, then one trace per water body, largest first: the smallest
    shape under the pointer is on top and answers the hover (#236)."""
    traces = []
    faint = {}
    for iso2, state in (data.get("country_status") or {}).items():
        if iso2_to_iso3(iso2):
            faint.setdefault(state, []).append(iso2_to_iso3(iso2))
    for state, iso3 in faint.items():  # the Countries lens underneath: hidden until asked for (Sam, #242)
        colour = _rgba(COLOR_MAP.get(state, RIVER), 0.16)
        traces.append(go.Choropleth(locations=iso3, locationmode="ISO-3", z=[0] * len(iso3), showscale=False,
                                    colorscale=[[0, colour], [1, colour]], marker_line_width=0, hoverinfo="skip",
                                    visible=False))
    areas = [b for b in rows if not b["key"].startswith("ne:")]
    for b in sorted(areas, key=lambda b: _extent(_shape(b, data)), reverse=True):
        colour, alpha = _colour(b)
        broad = b["group"] == "broad"
        traces.append(go.Choropleth(
            geojson={"type": "FeatureCollection",
                     "features": [{"type": "Feature", "id": b["key"], "geometry": _shape(b, data), "properties": {}}]},
            locations=[b["key"]], featureidkey="id", z=[0], colorscale=[[0, _rgba(colour, alpha)], [1, _rgba(colour, alpha)]],
            showscale=False, marker_line_color="#0B3954", marker_line_width=0.4 if broad else 0.6, showlegend=False,
            # "none": the hover event fires for the box beside the map, but no label covers the map
            hoverinfo="skip" if broad else "none", customdata=None if broad else [_hover(b)],
            meta=_year_meta(b)))
    for b in rows:  # rivers (lines) and lakes (filled) from Natural Earth
        if not b["key"].startswith("ne:"):
            continue
        geometry, colour = data["shapes"][b["key"]], COLOR_MAP[status(b)]  # colour always means records
        lake = geometry["type"].endswith("Polygon")
        for line in geometry["coordinates"] if geometry["type"].startswith("Multi") else [geometry["coordinates"]]:
            ring = line[0] if lake else line
            traces.append(go.Scattergeo(lon=[p[0] for p in ring], lat=[p[1] for p in ring], mode="lines",
                                        line=dict(color=colour, width=2.5), fill="toself" if lake else "none",
                                        fillcolor=_rgba(colour, 0.6), showlegend=False, hoverinfo="none",
                                        customdata=[_hover(b)] * len(ring), meta=_year_meta(b)))
    waters = gbif_waters(data)
    if waters:  # GBIF records naming their water: one dot per place, the water's name in the box (#242)
        points = [(lon, lat, g) for g in waters for lon, lat in sorted(g["points"])]
        index = {id(g): i for i, g in enumerate(waters)}  # the box's text per water goes once (data-gbif-waters)
        traces.append(go.Scattergeo(lon=[p[0] for p in points], lat=[p[1] for p in points], mode="markers",
                                    marker=dict(size=7, color=POINT_COLOR, opacity=0.85, line=dict(color="white", width=1)),
                                    hoverinfo="none", showlegend=False, customdata=[index[id(g)] for _, _, g in points],
                                    meta={"gbif": True}))  # hidden on the timeline: no year to filter on (Sam, #141)
    # The geo frame even with nothing coloured: the grey base layer is added in the browser.
    fig = go.Figure(traces or [go.Scattergeo(lon=[], lat=[], showlegend=False, hoverinfo="skip")])
    fig.update_geos(showframe=False, showland=True, landcolor=LAND, showocean=True, oceancolor=NO_RECORDS,
                    showcountries=True, countrycolor="#FFFFFF", showcoastlines=True, coastlinecolor="#9FB3BF",
                    projection_type="natural earth", lonaxis_range=VIEWS["Europe"]["geo.lonaxis.range"],
                    lataxis_range=VIEWS["Europe"]["geo.lataxis.range"])
    fig.update_layout(height=340, margin=dict(l=0, r=0, t=0, b=0), paper_bgcolor="rgba(0,0,0,0)")
    return fig


def _legend(rows: list, gbif: bool = False, countries: bool = False):
    """Only what this lens colours (Sam, #242): the status colours and words of the Countries
    lens for waters with records, grey for none, GBIF's dots; the country layer is a separate
    switch, off by default. What each mark means in full is behind the card's "?"."""
    present = {status(b) for b in rows}
    items = [("is-fill", COLOR_MAP[s], LEGEND_LABELS[s]) for s in COLOR_MAP if s in present]
    items.append(("is-fill", NO_RECORDS, "No records"))
    if any(b["group"] == "broad" for b in rows):
        items.append(("is-fill gias-water-pale", COLOR_MAP["INTRODUCED"], "Pale: a whole ocean or wide area"))
    if gbif:
        items.append(("is-dot", POINT_COLOR, "A GBIF record names this water"))
    toggle = ui.tags.label(ui.tags.input(type="checkbox", class_="gias-water-countries"),
                           " Show country status underneath (faint, as on the Countries lens)",
                           class_="gias-legend-item gias-muted") if countries else None
    return ui.div(*[ui.span(ui.span(class_=f"gias-swatch {cls}", style=f"--swatch:{colour};"), text, class_="gias-legend-item")
                    for cls, colour, text in items], shell.timeline_gbif_item() if gbif else None, toggle,
                  class_="gias-map-legend")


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


def _gbif_section(data: dict, waters: list):
    """GBIF's named waters beside the map, folded: often a hundred canals, streams and ponds."""
    got = data.get("gbif_water") or {}
    if not waters:
        return None
    shown = sum(g["records"] for g in waters)
    rest = got.get("total", shown) - shown
    return ui.tags.details(  # one line, not a row each: the box beside the map has the rest of each water
        ui.tags.summary(f"Named in GBIF records · {len(waters)} waters, {shown} records", class_="gias-eyebrow-sm mt-2"),
        ui.p(", ".join(f"{g['name']} ({g['records']})" for g in waters), class_="small mb-1"),
        ui.p(f"{rest} more GBIF record{'s' if rest != 1 else ''} name a water but give no coordinates.",
             class_="gias-muted small mb-0") if rest > 0 else None)


def waters_ui(data: dict | None, busy: bool):
    """The Waters lens's content inside the map card: Area tabs and map (every sea, major river and
    lake drawn grey, the ones with records coloured), the box and list beside it, the legend under
    the map (#242; the card, its "?" and the Countries lens are map_ui's)."""
    if data is None:
        return ui.p("Reading the water names in the facts…", class_="gias-muted mt-2")
    entries = data["entries"]
    off = shell.switched_off_note(data.get("switched_off"), "of these waters")
    rows, waters = bodies(data), gbif_waters(data)
    sections = [_section(title, [b for b in rows if b["group"] == group]) for group, title in GROUP_TITLES]
    # Listed, never dropped: one plain line each for the country records and the names with no outline.
    country = sorted({e["name"].strip(" |/") for e in entries if on_countries(e, data)}, key=str.lower)
    unplaced = sorted({e["name"].strip(" |/") for e in entries if not _key(e) and not on_countries(e, data)},
                      key=str.lower)
    if not entries:
        sections.append(ui.p("No sea, river or lake is named in this species' facts yet.", class_="gias-muted small mt-2"))
    if country:
        sections.append(ui.p(ui.strong(f"On the Countries lens ({len(country)}, filed under a country's part of a sea): "),
                             ", ".join(country), class_="small mt-2 mb-0"))
    if unplaced:
        sections.append(ui.p(ui.strong(f"Not on the map ({len(unplaced)}, no outline available): "), ", ".join(unplaced),
                             class_="small mt-2 mb-0"))
    sections.append(_gbif_section(data, waters))
    fig = _figure(data, rows)
    main = ui.div(ui.navset_underline(*[ui.nav_panel(view) for view in VIEWS]),
                  ui.HTML(fig.to_html(full_html=False, include_plotlyjs=False, div_id=PLOT_ID,
                                      config={"displayModeBar": False, "responsive": True, "scrollZoom": False})),
                  # after a redraw of this output: its hover, and the arrival chart back under its map (#141)
                  ui.tags.script(f"window.giasWaterHover && giasWaterHover('{PLOT_ID}'); window.giasPlaceArrival && giasPlaceArrival();"),
                  _legend(rows, gbif=bool(waters), countries=bool(data.get("country_status"))),
                  data_water_views=json.dumps(VIEWS), class_="gias-map-main")
    finding = data.get("gbif_water_pending") or data["pending"]
    return ui.div(
        ui.div(main,
               ui.div(ui.div(HOVER_IDLE, class_="gias-water-hover", data_idle=HOVER_IDLE, aria_hidden="true"),
                      ui.div(f"{len(rows)} water bodies with records", class_="gias-eyebrow-sm"),
                      ui.div(*sections, class_="gias-water-list-wrap"), class_="gias-map-side"),
               class_="gias-map-grid"),
        ui.div(off, ui.div("Looking up more water names…", class_="small mb-1") if busy and finding else None,
               ui.div(NATURAL_EARTH_CREDIT, class_="gias-muted small"),
               ui.div(ATTRIBUTION, class_="gias-muted small") if any(not b["key"].startswith(("ne:", "base:")) for b in rows) else None,
               ui.div("Blue dots: GBIF.org occurrence records, each under its dataset's licence.", class_="gias-muted small")
               if waters else None,
               class_="gias-waters-credit"),
        class_="gias-waters", data_gbif_waters=json.dumps([_gbif_hover(g) for g in waters]))


# ── Shiny module ────────────────────────────────────────────────────────────

@module.ui
def water_map_ui(first=None):
    """`first`: the card as the server is about to send it (`first_card`), shown at once."""
    from shiny_app.knowledge_base import prefilled
    out = ui.output_ui("card")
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
        if ((data["pending"] or data.get("gbif_water_pending")) and data["lookups_on"]
                and (job is None or job.status == "cancelled")):
            try:
                runner.start(ws, _kind(), partial(lookup_job, selection()[0]))
            except RuntimeError:
                pass  # already running in another tab, or the workspace is at its job cap

    async def first_card():
        """The lens as `card` is about to send it, for the map card to draw in place: the
        page jumped ~470 px when the output filled a second later (#236)."""
        with reactive.isolate():  # the lens has its own output: water data never redraws the map card
            data, state = await local(), job_state()
        return waters_ui(data, busy=bool(state and state[1] in ACTIVE))

    # Runs while its lens is a hidden tab (#242): Shiny suspends hidden outputs, which left the
    # lens marked as recalculating and its content stale until opened. The same content as
    # drawn in place moves nothing; the map resizes when its lens is shown (VIEW_SCRIPT).
    @output(suspend_when_hidden=False)
    @render.ui
    async def card():
        data = await local()
        state = job_state()
        return waters_ui(data, busy=bool(state and state[1] in ACTIVE))

    return first_card

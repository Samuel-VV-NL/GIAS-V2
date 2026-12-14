# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Figures from the fact-memory views (#142), drawn with Altair.

Each builder takes the rows a `core.fact_memory.views` function returns and
gives a `Figure`: the chart, one takeaway sentence written by code from the
same rows, or, when there is too little data, no chart and a one-line gap
note (the caller shows its table instead). No value is written by an LLM.

The same chart is shown live in the dashboard (`spec()`, Vega-Lite JSON for
vega-embed) and printed in the report (`svg()`, static, no browser needed).

Data rules (figure catalogue v0.2, #142):
- never add counts from two databases: one mark per database;
- red only for harm;
- ordinal levels (low/medium/high) drawn as filled blocks, not bar length.
"""

import math
from dataclasses import dataclass
from typing import List, Optional

import altair as alt

from core.fact_memory.views import PATHWAY_KINDS, pathway_kind
from core.figures import theme as T
from core.registries.topic_registry import StandardTopicRegistry
from core.services.gazetteer import country_name

# Fewest rows a figure needs before a chart says more than its table (catalogue: F6 3 events, 2 pathway rows).
MIN_ROWS = {"arrival": 3, "pathways": 2, "spread": 2, "impacts": 2, "synonyms": 1}


@dataclass
class Figure:
    id: str
    title: str
    chart: Optional[alt.TopLevelMixin] = None
    takeaway: Optional[str] = None
    gap: Optional[str] = None  # why no chart: too little data

    def spec(self) -> dict:
        """Vega-Lite JSON for the browser."""
        return self.chart.to_dict()

    def svg(self, width: int = 520) -> str:
        """Static SVG for the PDF report (vl-convert, no browser). A page has no
        container to fill, so the width is fixed here."""
        import vl_convert as vlc
        return vlc.vegalite_to_svg(self.chart.properties(width=width).to_json(), vl_version="5.20")


def _finish(chart) -> alt.TopLevelMixin:
    return chart.configure(**T.CONFIG)


def _too_little(fig_id: str, title: str, n: int, one: str, many: str) -> Optional[Figure]:
    if n < MIN_ROWS[fig_id]:
        count = f"No {many}" if n == 0 else f"Only {n} {one if n == 1 else many}"
        return Figure(fig_id, title, gap=f"{count}: shown as a table.")
    return None


def country(iso2: Optional[str]) -> str:
    return country_name(iso2) if iso2 else "unknown"


def topic(key: str) -> str:
    t = StandardTopicRegistry.get_topic(key)
    return t.display_name if t else key.replace("_", " ").title()


def _db(label: str) -> str:
    """'AquaNIS (Procambarus clarkii)' -> 'AquaNIS': the name searched is not part of the source here."""
    return label.split(" (")[0]


def _scale(names: List[str]) -> alt.Scale:
    return alt.Scale(domain=names, range=[T.source_colour(n) for n in names])


# --- Arrival -----------------------------------------------------------------

def arrival(rows: List[dict], eu_named: Optional[set] = None, timeline: bool = False) -> Figure:
    """Dated introductions per country (views.introductions), one mark per record and database.
    `eu_named`: the EU Member States a source names (views.member_states); the takeaway
    then says how many of them have a dated introduction (#251, catalogue: coverage on the figure).
    `timeline`: the map card's variant (#141): a line at the year slider (the page sets the
    `year` param, 0: none) and compact rows under the map (Sam: "much more compact"); the
    report's chart has neither."""
    title = "Dated introductions by country"
    if fig := _too_little("arrival", title, len(rows), "dated introduction", "dated introductions"):
        return fig
    data = []
    for r in rows:
        start = r["year"]
        end = r["year_to"] or start
        if end - start <= 2:  # catalogue: ranges of two years or less are drawn as the start year
            end = start
        data.append({"country": country(r["country"]), "start": start, "end": end, "mid": (start + end) / 2,
                     "source": _db(r["source"]), "place": r["place"] or country(r["country"]),
                     "years": f"{start}" if end == start else f"{start}–{end}"})
    order = sorted({d["country"] for d in data}, key=lambda c: min(d["start"] for d in data if d["country"] == c))
    sources = sorted({d["source"] for d in data})
    # One lane per source inside a country row, centred (#257): a dot never hides another
    # source's dot in the same year (Spain 1973: EASIN and AquaNIS), and a row with one
    # source stays on its label. n sources take every other slot of 2L-1, L the most in a row.
    in_row = {c: [s for s in sources if any(d["country"] == c and d["source"] == s for d in data)] for c in order}
    lanes = max(len(v) for v in in_row.values())
    for d in data:
        row = in_row[d["country"]]
        d["slot"] = lanes - len(row) + 2 * row.index(d["source"])
    colour = alt.Color("source:N", scale=_scale(sources), title=None)
    base = alt.Chart(alt.Data(values=data)).encode(
        y=alt.Y("country:N", sort=order, title=None, axis=alt.Axis(grid=False, labelLimit=110 if timeline else 260)),
        yOffset=alt.YOffset("slot:O", scale=alt.Scale(domain=list(range(2 * lanes - 1)))))
    ranges = base.transform_filter("datum.end > datum.start").mark_rule(strokeWidth=2).encode(
        x="start:Q", x2="end:Q", color=colour)
    dots = base.mark_point(size=50 if timeline else 110, filled=False, strokeWidth=2, opacity=1).encode(
        x=alt.X("mid:Q", title=None if timeline else "year of introduction",
                scale=alt.Scale(zero=False, nice=False, padding=16),
                axis=alt.Axis(format="d", tickMinStep=1, tickCount=8)),
        color=colour,
        # Filled dot: one year. Hollow dot on a line: the record gives a range; the dot is its middle.
        fill=alt.condition("datum.end == datum.start", colour, alt.value("white")),
        tooltip=[alt.Tooltip("place:N", title="Place"), alt.Tooltip("years:N", title="Year"),
                 alt.Tooltip("source:N", title="Source")])
    chart = ranges + dots
    if timeline:
        year = alt.param(name="year", value=0)
        chart += alt.Chart(alt.Data(values=[{}])).transform_calculate(mid="year").transform_filter(
            "datum.mid > 0").mark_rule(color=T.INK, strokeWidth=1.5, strokeDash=[4, 3]).encode(x="mid:Q").add_params(year)
    row = max(18, 9 * lanes) if timeline else max(30, 14 * lanes)
    chart = chart.properties(width="container", height=max(80, len(order) * row),
                             **({"padding": {"left": 0, "top": 0, "bottom": 0, "right": 14}} if timeline else {}))  # last year label
    first = min(data, key=lambda d: d["start"])
    takeaway = (f"First dated introduction: {first['country']}, {first['years']} ({first['source']}). "
                f"{len(order)} countries have a dated introduction, from {len(sources)} source"
                f"{'s' if len(sources) > 1 else ''}.")
    if eu_named:
        dated = {r["country"] for r in rows} & set(eu_named)
        takeaway += (f" {len(dated)} of the {len(eu_named)} EU Member States a source names "
                     f"{'has' if len(dated) == 1 else 'have'} one; the others have no date in any source.")
    return Figure("arrival", title, _finish(chart), takeaway)


# --- Pathways ----------------------------------------------------------------

def pathways(rows: List[dict], by: str = "category") -> Figure:
    """Records per pathway category and database (views.pathways), or per kind
    (`by="kind"`: intentional release, accidental and human-assisted, unaided; the
    Article 24 spread pattern, #251). Counts are never added across databases."""
    kind = by == "kind"
    fig_id, title = ("spread", "How it arrives and spreads") if kind else ("pathways", "Introduction pathways")
    per = {}
    for r in rows:
        key = (pathway_kind(r["category"]) if kind else r["category"] or "Unknown", r["source"])
        per[key] = per.get(key, 0) + r["records"]  # categories or subcategories of one database add up; databases do not
    data = [{"category": k[0], "source": k[1], "records": n,
             "kind": k[0] if kind else pathway_kind(k[0])} for k, n in per.items()]
    if fig := _too_little(fig_id, title, len(data), "pathway record", "pathway records"):
        return fig
    # Grouped by kind (#251), then the most records first.
    order = sorted({d["category"] for d in data},
                   key=lambda c: (PATHWAY_KINDS.index(pathway_kind(c) if not kind else c),
                                  -max(d["records"] for d in data if d["category"] == c)))
    sources = sorted({d["source"] for d in data})
    base = alt.Chart(alt.Data(values=data)).encode(
        y=alt.Y("category:N", sort=order, title=None, axis=alt.Axis(grid=False)))
    link = base.mark_rule(color=T.LINE, strokeWidth=3).encode(x="min(records):Q", x2="max(records):Q")
    dots = base.mark_circle(size=150, opacity=1).encode(
        # Two lines: one line was cut off in a half-width card (#255).
        x=alt.X("records:Q", title=["records in each database", "(not added together)"],
                scale=alt.Scale(domainMin=0), axis=alt.Axis(tickMinStep=1, format="d")),
        color=alt.Color("source:N", scale=_scale(sources), title=None),
        tooltip=[alt.Tooltip("category:N", title="Kind" if kind else "Pathway"),
                 *([] if kind else [alt.Tooltip("kind:N", title="Kind")]),
                 alt.Tooltip("source:N", title="Database"), alt.Tooltip("records:Q", title="Records")])
    chart = (link + dots).properties(width="container", height=max(80, 34 * len(order)))
    if kind:  # each kind with its records per source, never added (Article 24 spread pattern)
        takeaway = " ".join(
            f"{c[0].upper() + c[1:]}: " + ", ".join(f"{d['source']} {d['records']}" for d in
                                                    sorted((d for d in data if d["category"] == c),
                                                           key=lambda d: -d["records"])) + "."
            for c in order)
        return Figure(fig_id, title, _finish(chart), takeaway)
    top = max(data, key=lambda d: d["records"])
    shared = [c for c in order if len({d["source"] for d in data if d["category"] == c}) > 1]
    takeaway = f"Most records: {top['category']} ({top['records']} in {top['source']})."
    if shared:
        takeaway += f" {len(shared)} of {len(order)} pathways are named by more than one database."
    return Figure(fig_id, title, _finish(chart), takeaway)


# --- Impact by sector --------------------------------------------------------

_FILL = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}
_COLUMNS = ["harm high", "harm medium", "harm low", "benefit low", "benefit medium", "benefit high"]


def impacts(rows: List[dict]) -> Figure:
    """EASIN impact per sector (views.impacts): blocks fill outwards from the middle,
    harm to the left, benefit to the right; one block is low, three is high."""
    title = "Impact by sector (EASIN)"
    if fig := _too_little("impacts", title, len(rows), "sector assessed", "sectors assessed"):
        return fig
    rows = sorted(rows, key=lambda r: (-_FILL.get(r["negative"] or "", 0), -_FILL.get(r["positive"] or "", 0),
                                       r["sector"]))
    data = []
    for r in rows:
        level = {"harm": r["negative"], "benefit": r["positive"]}
        for col in _COLUMNS:
            side, step = col.split()
            distance = {"low": 1, "medium": 2, "high": 3}[step]  # blocks from the middle line
            filled = distance <= _FILL.get(level[side] or "", 0)
            data.append({"sector": r["sector"], "col": col, "state": side if filled else "none",
                         "side": side, "level": (level[side] or "not assessed").lower()})
    chart = alt.Chart(alt.Data(values=data)).mark_rect(cornerRadius=3, stroke="white", strokeWidth=3).encode(
        x=alt.X("col:N", sort=_COLUMNS, title=None,
                # Short labels fit a half-width card; the side shows by label colour and the legend.
                axis=alt.Axis(orient="top", labelAngle=0,
                              # Narrow (phone): one letter per column (H M L | L M H).
                              labelExpr="width < 220 ? upper(slice(split(datum.value, ' ')[1], 0, 1))"
                                        " : replace(split(datum.value, ' ')[1], 'medium', 'med')",
                              labelColor=alt.condition("indexof(datum.value, 'harm') == 0",
                                                       alt.value(T.HARM), alt.value(T.BENEFIT)))),
        y=alt.Y("sector:N", sort=[r["sector"] for r in rows], title=None, axis=alt.Axis(labelLimit=150)),
        color=alt.Color("state:N", scale=alt.Scale(domain=["harm", "benefit", "none"],
                                                   range=[T.HARM, T.BENEFIT, T.EMPTY]),
                        legend=alt.Legend(values=["harm", "benefit"])),
        tooltip=[alt.Tooltip("sector:N", title="Sector"), alt.Tooltip("side:N", title="Effect"),
                 alt.Tooltip("level:N", title="Level")],
    ).properties(width="container", height=26 * len(rows))
    high = [r for r in rows if r["negative"] == "HIGH"]
    benefit = [r for r in rows if r["positive"]]
    takeaway = f"High harm in {len(high)} of {len(rows)} sectors"
    takeaway += f"; some benefit reported in {len(benefit)}." if benefit else "; no benefit reported."
    return Figure("impacts", title, _finish(chart), takeaway)


# --- Name variants × databases -------------------------------------------------

_STATUS = {"data": "found data", "no_data": "no data", "error": "error", "not logged": "not logged"}
_STATUS_COLOURS = {"found data": T.KELP_SOFT, "no data": T.EMPTY, "error": T.CORAL_SOFT, "not logged": "#FFFFFF"}


def synonyms(grid: dict) -> Figure:
    """Which name found data in which database (views.synonym_grid); the number is facts found."""
    title = "Name variants × databases"
    names = [r["name"] for r in grid["rows"]]
    n_names = len(names) if grid["databases"] else 0
    if fig := _too_little("synonyms", title, n_names, "name searched", "names searched"):
        return fig
    data = []
    for i, r in enumerate(grid["rows"]):
        for c in r["cells"]:
            status = _STATUS.get(c["status"], c["status"])
            new = c["only_this_name"] if i else 0  # the accepted name is the baseline
            data.append({"name": r["name"], "db": c["db"], "status": status, "facts": c["facts"], "new": new,
                         "label": str(c["facts"]) if c["status"] == "data" else "–"})
    statuses = [s for s in _STATUS_COLOURS if any(d["status"] == s for d in data)]
    base = alt.Chart(alt.Data(values=data)).encode(
        x=alt.X("db:N", sort=grid["databases"], title=None, axis=alt.Axis(orient="top", labelAngle=0)),
        y=alt.Y("name:N", sort=names, title=None, axis=alt.Axis(labelFontStyle="italic")))
    cells = base.mark_rect(stroke="white", strokeWidth=3, cornerRadius=4).encode(
        color=alt.Color("status:N", scale=alt.Scale(domain=statuses, range=[_STATUS_COLOURS[s] for s in statuses]),
                        legend=alt.Legend(orient="bottom", symbolType="square", symbolStrokeColor=T.LINE,
                                          symbolStrokeWidth=1)),
        tooltip=[alt.Tooltip("name:N", title="Name"), alt.Tooltip("db:N", title="Database"),
                 alt.Tooltip("status:N", title="Result"), alt.Tooltip("facts:Q", title="Facts"),
                 alt.Tooltip("new:Q", title="Facts no other name found")])
    text = base.mark_text(fontSize=12, color=T.INK).encode(text="label:N")
    chart = (cells + text).properties(width="container", height=44 * len(names))
    added = sum(d["new"] for d in data)
    if len(names) == 1:
        takeaway = "Only the accepted name was searched."
    elif added:
        takeaway = f"Name variants added {added} fact{'s' if added != 1 else ''} the accepted name did not find."
    else:
        takeaway = "Name variants found nothing the accepted name had not already found."
    return Figure("synonyms", title, _finish(chart), takeaway)


# --- Water types ----------------------------------------------------------------

# The two habitat axes (#53, vocab/habitat.json), in the table's order: inland, coast, sea, built.
WATER_BODY_LABELS = {
    "river": "River", "standing_water": "Lake or pond", "wetland": "Wetland", "estuary_lagoon": "Estuary or lagoon",
    "coastal": "Coast", "open_sea": "Open sea", "canal_ditch": "Canal or ditch", "reservoir": "Reservoir",
    "harbour": "Harbour", "aquaculture_site": "Aquaculture site", "subterranean": "Underground",
}
SALINITY = ("freshwater", "brackish", "marine")
NOT_GIVEN = "not given"


def water_type_label(water_body: Optional[str]) -> str:
    return WATER_BODY_LABELS.get(water_body, water_body) if water_body else NOT_GIVEN


def water_matrix(rows: List[dict]) -> dict:
    """Water types as a matrix (views.water_types, #251; Sam chose it over a dot chart):
    one row per water body type a source names (table order, "not given" last), one
    column per salinity (always all four), each cell the sources that say so with their
    records and colour; never added across sources. Insights and the report draw it.

    {"title", "takeaway", "gap", "columns": [salinity], "rows": [{"water", "cells": [[{source, records, colour}]]}]}
    """
    title = "Water types"
    if not rows:
        return {"title": title, "takeaway": None, "gap": "No source names a water type.", "columns": [], "rows": []}
    columns = [*SALINITY, NOT_GIVEN]
    cells: dict = {}
    for r in rows:
        key = (water_type_label(r["water_body"]), r["salinity"] or NOT_GIVEN)
        cells.setdefault(key, []).append({"source": _db(r["source"]), "records": r["records"],
                                          "colour": T.source_colour(_db(r["source"]))})
    waters = [v for v in list(WATER_BODY_LABELS.values()) + [NOT_GIVEN] if any(k[0] == v for k in cells)]
    waters += sorted({k[0] for k in cells} - set(waters))  # a term the labels lack, as written
    matrix = [{"water": w[0].upper() + w[1:], "cells": [sorted(cells.get((w, c), []), key=lambda x: -x["records"])
                                                         for c in columns]} for w in waters]
    named = [w for w in waters if w != NOT_GIVEN]
    salt = [c for c in SALINITY if any(k[1] == c for k in cells)]
    sources = sorted({x["source"] for found in cells.values() for x in found})
    top = max((x | {"water": k[0], "salinity": k[1]} for k, found in cells.items() for x in found),
              key=lambda x: x["records"])
    takeaway = (f"{len(named)} water type{'s' if len(named) != 1 else ''} named" if named
                else "Only how salt the water is named, no water body")
    takeaway += f" ({', '.join(salt[:-1]) + ' and ' + salt[-1] if len(salt) > 1 else salt[0]} water)" if salt else ""
    takeaway += (f", by {len(sources)} source{'s' if len(sources) != 1 else ''}. "
                 f"Most records: {top['water'].lower() if top['water'] != NOT_GIVEN else top['salinity'] + ' water'} "
                 f"({top['records']} in {top['source']}).")
    return {"title": title, "takeaway": takeaway, "gap": None, "columns": columns, "rows": matrix}


# --- What GIAS holds ------------------------------------------------------------

def holdings_table(h: dict, order: Optional[List[str]] = None, notes: Optional[dict] = None) -> dict:
    """The "What GIAS holds" matrix ready to draw (views.holdings, #264): rows in
    `order` (default: registry order, then any other topic), each cell with its
    count, fact ids and a shade of one blue ramp (log scale: a 1 still shows next to
    a 100). A topic in `order` with no facts gets a note: its `notes` entry
    (Species Interactions, #259) or "no facts yet". Never adds sources together in a
    cell; the totals count facts held (records and passages), not findings (#142)."""
    peak = max((len(ids) for per in h["cells"].values() for ids in per.values()), default=0)
    keys = list(order) if order else [t for t in StandardTopicRegistry.get_all_topic_keys()]
    keys += sorted((t for t in h["cells"] if t not in keys), key=lambda t: -sum(map(len, h["cells"][t].values())))

    def cell(ids):
        if not ids:
            return {"n": 0, "ids": [], "shade": None, "dark": False}
        k = round((len(T.SEQUENTIAL) - 1) * math.log(len(ids) + 1) / math.log(peak + 1)) if peak else 0
        return {"n": len(ids), "ids": ids, "shade": T.SEQUENTIAL[k], "dark": k >= T.SEQUENTIAL_DARK}

    rows = []
    for t in keys:
        per = h["cells"].get(t, {})
        note = None if per else (holdings_note((notes or {}).get(t)) if (notes or {}).get(t) else "no facts yet: run Deep research")
        if per or t in (order or []):
            rows.append({"topic": t, "label": topic(t), "cells": [cell(per.get(c, [])) for c in h["columns"]],
                         "total": sum(map(len, per.values())), "note": note})
    return {"columns": h["columns"], "rows": rows, "total": h["total"],
            "per_source": [h["per_source"].get(c, 0) for c in h["columns"]],
            "not_counted": [h["not_counted"].get(c, 0) for c in h["columns"]],
            "papers": h["papers"], "paper_labels": h["paper_labels"], "takeaway": holdings_takeaway(h),
            "single_source": [topic(t) for t in h["single_source"]], "thin": h["thin"],
            "left_out": h.get("left_out", [])}


def holdings_note(note: dict) -> str:
    """A topic with no facts of its own but rows elsewhere (Species Interactions, #259)."""
    return f"{note['n']} {note['unit']}, in passages filed under the topics above (Papers)"


def holdings_takeaway(h: dict) -> str:
    """One code-written sentence: what GIAS holds, and which sources the biggest topic rests on."""
    if not h["total"]:
        return "No facts held yet."
    db = sum(n for c, n in h["per_source"].items() if c != "Papers")
    lit = h["per_source"].get("Papers", 0)
    text = (f"{h['total']} facts held: {db} from {h['databases']} database{'s' if h['databases'] != 1 else ''}"
            + (f", {lit} from {h['papers']} paper{'s' if h['papers'] != 1 else ''}." if h["papers"] else "."))
    big = max(h["cells"], key=lambda t: sum(map(len, h["cells"][t].values())))
    top = sorted(h["cells"][big].items(), key=lambda kv: -len(kv[1]))[:2]
    return text + f" {topic(big)} rests most on " + " and ".join(f"{c} ({len(ids)})" for c, ids in top) + "."

# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Insights section of the knowledge base (#56, #59, #57): overviews read from the
fact memory (#53) instead of the raw topic cards.

- where the facts come from (databases vs papers, per topic);
- which name variant found what in which database;
- countries by who reports them;
- introduction events, impacts by sector, pathways;
- the section x source table (provenance).

Also the evidence package controls (#57), shown on the Report page next to the
PDF download (#75).

`load()` runs in a worker thread inside the workspace; the rest are UI
builders. Every value goes in as data (tags escape it), never as raw HTML (#19).
"""

import json
from pathlib import Path

from shiny import ui

from core import figures
from core.fact_memory import load_memory
from core.fact_memory import views
from core.fact_memory.evidence_package import node_facts as _node_facts, provenance_graph_html
from core.utils.session_context import get_session_cache_base
from shiny_app.knowledge_base import FACT_INPUT, country_button
from shiny_app import shell
from shiny_app.research_service import topic_label

GRAPH_INPUT = "graph_node"  # a click on a topic or source dot in the graph sends {kind, id} here (#197)

_STATUS_CLASS = {"data": "is-found", "no_data": "is-nodata", "error": "is-failed", "not logged": "is-unknown"}
_STATUS_TEXT = {"data": "data", "no_data": "no data", "error": "error", "not logged": "not logged"}
_LEVEL_CLASS = {"HIGH": "is-high", "MEDIUM": "is-medium", "LOW": "is-low"}


def load(universal_id: str, report_topics: list[str] | None = None) -> dict:
    """All overviews for one species (worker thread, inside the workspace).
    `report_topics`: the sections of the last report built for it, if any."""
    memory = load_memory(get_session_cache_base(create=False), universal_id)
    data = {
        "numbers": views.key_numbers(memory),
        "overview": views.source_overview(memory),
        "synonyms": views.synonym_grid(memory),
        "interactions": views.interactions(memory),
        "introductions": views.introductions(memory),  # the Introduction & Spread topic window (#261)
        "impacts": views.impacts(memory),
        "pathways": views.pathways(memory),
        "water_types": figures.water_matrix(views.water_types(memory)),  # #251: a matrix, Sam's pick over a chart
        "measurements": views.measurements(memory),  # #204
        "provenance": views.provenance(memory),
        # The same graph as the report package's overview (index.html, #211); a click opens a dot's facts (#197).
        "graph": provenance_graph_html(memory, report_topics=report_topics, click_input=GRAPH_INPUT),
        "switched_off": memory.get("switched_off", []),  # #238
    }
    # Charts from the same rows (#142); each keeps its table as fallback and for reading.
    data["figures"] = {
        "overview": figures.source_overview(data["overview"]),
        "synonyms": figures.synonyms(data["synonyms"]),
        "spread": figures.pathways(data["pathways"], by="kind"),  # Article 24 spread pattern (#251)
        "pathways": figures.pathways(data["pathways"]),
        "impacts": figures.impacts(data["impacts"]),
    }
    return data


def node_facts(universal_id: str, click, report_topics: list[str] | None = None) -> tuple[str, str] | None:
    """(title, body HTML) for a dot clicked in the graph (#197): a topic's facts by
    field or a source's by topic, then the ones not counted, with the reason.
    None when the click (from the browser) names no topic or source of this
    species (worker thread, inside the workspace)."""
    if not isinstance(click, dict):
        return None
    memory = load_memory(get_session_cache_base(create=False), universal_id)
    return _node_facts(memory, click.get("kind"), click.get("id"), report_topics)


def node_modal(title: str, body: str):
    # The evidence package's own topic body (#197): built and escaped by code, as the graph is.
    return ui.modal(ui.div(ui.HTML(body), class_="gias-node-facts"), title=title, size="xl", easy_close=True)


def figure_ui(fig, table):
    """A chart with its code-written takeaway, the table one click away; with too
    little data for a chart, the gap note and the table itself (#142)."""
    if fig.chart is None:  # a figure without a table of its own shows nothing then
        return ui.div(ui.p(fig.gap, class_="gias-muted small mb-1"), table) if table is not None else None
    return ui.div(
        ui.p(fig.takeaway, class_="gias-takeaway"),
        # The spec goes in as an attribute value (escaped), never as raw HTML (#19).
        ui.div(class_="gias-chart", data_spec=json.dumps(fig.spec()), role="img", aria_label=fig.takeaway),
        ui.tags.details(ui.tags.summary("Show as table"), table, class_="gias-chart-table") if table is not None else None,
    )


def _country_name(iso2: str) -> str:
    from core.services.gazetteer import country_name
    return country_name(iso2)


def _stat(label: str, value, tip: str):
    return ui.tooltip(ui.div(ui.div(label, class_="gias-tile-label"), ui.div(str(value), class_="gias-tile-value"),
                             class_="gias-topic-tile gias-insight-stat"), tip, placement="top")


def numbers_ui(n: dict):
    return ui.div(
        _stat("Facts", n["facts"], "Kept records that say something about the species, counted once under their topic."),
        _stat("From databases", n["database_facts"], f"From {n['databases']} databases, all name variants merged."),
        _stat("From papers", n["paper_facts"], f"Verified passages from {n['papers']} paper(s)."),
        _stat("Not counted", n["not_facts"] + n["passages_removed"],
              f"{n['not_facts']} database records that are ids, metadata or empty, and "
              f"{n['passages_removed']} paper passages the verifier removed. Kept in the evidence package, marked."),
        class_="gias-topic-wrap",
    )


def overview_ui(rows: list):
    """Facts per topic as one stacked bar each: databases vs papers."""
    if not rows:
        return ui.p("No facts yet.", class_="gias-muted")
    peak = max(r["database"] + r["literature"] for r in rows)
    items = []
    for r in rows:
        total = r["database"] + r["literature"]
        items.append(ui.div(
            ui.div(topic_label(r["topic"]), class_="gias-bar-label"),
            ui.div(
                ui.div(class_="gias-bar-db", style=f"width:{100 * r['database'] / peak:.1f}%"),
                ui.div(class_="gias-bar-lit", style=f"width:{100 * r['literature'] / peak:.1f}%"),
                class_="gias-bar", role="img",
                aria_label=f"{r['database']} from databases, {r['literature']} from papers",
            ),
            ui.div(f"{total}", ui.span(f" · {r['database']} ◆ {r['literature']} ¶", class_="gias-muted"),
                   class_="gias-bar-value"),
            class_="gias-bar-row",
        ))
    legend = ui.div(ui.span(ui.span(class_="gias-dot gias-bar-db"), " ◆ databases"),
                    ui.span(ui.span(class_="gias-dot gias-bar-lit"), " ¶ papers"), class_="gias-legend")
    return ui.div(legend, *items, class_="gias-bar-wrap")


def synonyms_ui(grid: dict):
    head = ui.tags.tr(ui.tags.th("Name searched"), *[ui.tags.th(db) for db in grid["databases"]])
    body = []
    for i, row in enumerate(grid["rows"]):
        cells = []
        for c in row["cells"]:
            text = _STATUS_TEXT.get(c["status"], c["status"])
            if c["facts"]:
                # "new" only for name variants: the accepted name is the baseline.
                text = f"{c['facts']} facts" + (f" · {c['only_this_name']} new" if i else "")
            cells.append(ui.tags.td(text, class_=f"gias-cov {_STATUS_CLASS.get(c['status'], '')}"))
        body.append(ui.tags.tr(ui.tags.th(ui.em(row["name"]), scope="row"), *cells))
    note = None if grid["logged"] else ui.p(
        "This search ran before GIAS logged every database reply, so “no data” and “error” cannot be told "
        "apart here (“not logged”). A new search fills them in.", class_="gias-muted small")
    return ui.div(
        ui.div(ui.tags.table(ui.tags.thead(head), ui.tags.tbody(*body), class_="table table-sm gias-cov-table"),
               class_="table-responsive"),
        ui.p("“new” counts facts no other name found: what that name variant added to the accepted name.",
             class_="gias-muted small mb-1"),
        note,
    )


def _sources_said(r: dict) -> str:
    """What each database says, in the map's words, then how many papers name it."""
    papers = f"{r['papers']} paper{'s' if r['papers'] != 1 else ''}" if r["papers"] else ""
    return " · ".join(p for p in (r["says"], papers) if p) or "—"


def member_states_ui(ms: dict, uid: str | None = None):
    """EU-27 Member States a source names, then other European countries (#250). With the
    species' `uid` (the map card's table, #262) a country name shows it in the map's panel."""
    if not ms["eu"] and not ms["other"]:
        return ui.p("No source names a European country for this species.", class_="gias-muted")
    head = ("Country", "What the sources say", "First dated introduction", "Establishment")
    def rows(items, concern):
        return [(ui.tags.td(country_button(uid, r["iso2"], r["country"])) if uid else r["country"],
                 _sources_said(r), r["first"] or "—", r["establishment"] or "—")
                + (("yes (EASIN)" if r["ms_concern"] else "—",) if concern else ()) for r in items]
    parts = [_table(head + ("Member State concern",), rows(ms["eu"], True)) if ms["eu"]
             else ui.p("No source names an EU Member State.", class_="gias-muted")]
    if ms["not_named"]:
        parts.append(ui.p(f"No source names {len(ms['not_named'])} Member State"
                          f"{'s' if len(ms['not_named']) != 1 else ''}: {', '.join(ms['not_named'])}.",
                          class_="gias-muted small"))
    if ms["other"]:
        parts += [ui.div(f"Other European countries · {len(ms['other'])}", class_="gias-eyebrow-sm mt-3 mb-1"),
                  _table(head, rows(ms["other"], False))]
    return ui.div(*parts)


def _table(headers, rows, class_=""):
    return ui.div(ui.tags.table(
        ui.tags.thead(ui.tags.tr(*[ui.tags.th(h) for h in headers])),
        ui.tags.tbody(*[ui.tags.tr(*[c if not isinstance(c, (str, int, type(None))) else ui.tags.td("" if c is None else str(c))
                                     for c in row]) for row in rows]),
        class_=f"table table-sm {class_}"), class_="table-responsive")


# The source region of an introduction is where that introduction came from (#239).
_CAME_FROM_TIP = "Source of this introduction, as AquaNIS lists it. Not the native range."


def _place_cell(r: dict):
    """The place, linked to the record's own AquaNIS page when it has one (#239)."""
    if not r.get("link"):
        return r["place"]
    return ui.tags.td(ui.tags.a(r["place"] or "record", href=r["link"], target="_blank", rel="noopener"))


def _references_cell(refs: list):
    """References AquaNIS lists for the record, shown as listed (#239): not matched to papers."""
    if not refs:
        return ""
    return ui.tags.td(ui.tags.details(
        ui.tags.summary(f"{len(refs)} reference{'s' if len(refs) > 1 else ''}, as listed by AquaNIS"),
        ui.tags.ul(*[ui.tags.li(ref) for ref in refs], class_="small mb-0")))


def introductions_ui(rows: list):
    if not rows:
        return ui.p("No dated introduction records in the databases.", class_="gias-muted")
    came_from = ui.tags.span("Source of this introduction", title=_CAME_FROM_TIP)
    return _table(("Year", "Country", "Place", came_from, "Reported by", "References"),
                  [(f"{r['year']}–{r['year_to']}" if r["year_to"] and r["year_to"] != r["year"] else r["year"],
                    _country_name(r["country"]) if r["country"] else "", _place_cell(r),
                    "; ".join(r.get("came_from") or []), r["source"], _references_cell(r.get("references")))
                   for r in rows])


def interactions_ui(rows: list, first: int | None = None):
    """Other organisms the papers name with the species, and how (#195). With
    `first`, that many rows show and the rest sit behind "Show all N" (#259)."""
    if not rows:
        return ui.p("No interactions with other organisms in the merged papers yet. They come from passages that "
                    "name another organism and its role (prey, predator, competitor, parasite, pathogen, host, …).",
                    class_="gias-muted")
    def table(part):
        return _table(("Organism", "How", "Paper", "Filed under"),
                      [(ui.tags.td(r["organism"], title="\n\n".join(r["quotes"])), _ROLE_TEXT.get(r["role"], r["role"]),
                        r["source"] + (f", p. {', '.join(map(str, r['pages']))}" if r["pages"] else ""),
                        ", ".join(topic_label(t) for t in r["topics"]))
                       for r in part])
    if not first or len(rows) <= first:
        return table(rows)
    return ui.div(table(rows[:first]),
                  ui.tags.details(ui.tags.summary(f"Show all {len(rows)}"), table(rows[first:]), class_="gias-chart-table"))


# What the other organism is to the species, in a table cell (roles: passage_tagger.ORGANISM_ROLES).
_ROLE_TEXT = {"prey": "eaten by the species", "predator": "eats the species", "competitor": "competes with it",
              "parasite": "parasite of the species", "pathogen": "pathogen: infects it, or the species carries it",
              "host": "host: the species or what it carries lives on it", "hybridises": "hybridises with it",
              "mutualist": "both benefit", "other": "other interaction"}


def impacts_ui(rows: list):
    if not rows:
        return ui.p("No impact-by-sector records (EASIN).", class_="gias-muted")
    def level(v):
        return ui.tags.td(v or "—", class_=f"gias-level {_LEVEL_CLASS.get(v, '')}")
    return _table(("Sector", "Negative", "Positive"), [(r["sector"], level(r["negative"]), level(r["positive"])) for r in rows])


def pathways_ui(rows: list):
    if not rows:
        return ui.p("No pathway records in the databases.", class_="gias-muted")
    return _table(("Kind", "Pathway", "Detail", "AquaNIS pathway / vector", "Database", "Records"),
                  [(r["kind"], r["category"], r["subcategory"], "; ".join(r.get("aquanis_pathways") or []), r["source"],
                    r["records"]) for r in sorted(rows, key=lambda r: views.PATHWAY_KINDS.index(r["kind"]))])


def _measure_rows(rows: list, with_kind: bool = False):
    """Rows that open their passage on a click (the map's fact window, #237): the
    fact ids ride only in the click, never as text (#240); the passage shows on hover."""
    out = []
    for r in rows:
        paper = r["source"] + (f", p. {r['page']}" if r["page"] else "")
        hover = r["quote"] + (f"\n\nAlso named: {', '.join(n for n in r['names'] if n != r['quantity'])}"
                              if len(r["names"]) > 1 else "")
        cells = [ui.tags.td(r["value"]), ui.tags.td(r["quantity"] or "—"),
                 *([ui.tags.td(r["kind"])] if with_kind else []), ui.tags.td(paper)]
        out.append(ui.tags.tr(*cells, title=hover, style="cursor: pointer",
                              onclick=shell.set_input_js(FACT_INPUT, r["fact_ids"])))
    return out


def measurements_ui(m: dict):
    """Numbers measured in the merged papers (#204): results by topic, then the
    other values (study set-up, measured conditions) folded, kept, not dropped."""
    if not m["results"] and not m["other"]:
        return ui.p("No measured values in the merged papers yet.", class_="gias-muted")
    def table(rows, with_kind=False):
        head = ("Value", "What was measured", *(("Kind",) if with_kind else ()), "Paper")
        return ui.div(ui.tags.table(ui.tags.thead(ui.tags.tr(*[ui.tags.th(h) for h in head])),
                                    ui.tags.tbody(*_measure_rows(rows, with_kind)), class_="table table-sm"),
                      class_="table-responsive")
    parts = []
    for topic in dict.fromkeys(r["topic"] for r in m["results"]):
        parts += [ui.div(topic_label(topic) if topic else "Other", class_="gias-eyebrow-sm mt-2 mb-1"),
                  table([r for r in m["results"] if r["topic"] == topic])]
    if not m["results"]:
        parts.append(ui.p("No measured results in the merged papers yet.", class_="gias-muted"))
    if m["other"]:
        parts.append(ui.tags.details(
            ui.tags.summary(f"Other values in the papers ({len(m['other'])}): study set-up and measured conditions"),
            table(m["other"], with_kind=True), class_="gias-chart-table mt-2"))
    return ui.div(*parts)


def topic_views_ui(key: str, data: dict):
    """A topic's own charts and tables, the same builders as Insights (#261, #258 P4):
    a topic tile opens these first and its records after. None when the topic has none."""
    fig = data["figures"]

    def section(title, *parts):
        parts = [p for p in parts if p is not None]
        return ui.div(ui.h5(title, class_="mt-3"), *parts) if parts else None

    def measured(topic):
        m = {k: [r for r in data["measurements"][k] if r["topic"] == topic] for k in ("results", "other")}
        return section("Measured values from papers", measurements_ui(m)) if m["results"] or m["other"] else None

    blocks = {
        "introduction_pathways": [section("How it arrives and spreads", figure_ui(fig["spread"], None)),
                                  section("Pathways", figure_ui(fig["pathways"], pathways_ui(data["pathways"]))),
                                  section("Introductions", introductions_ui(data["introductions"]))],
        "impacts": [section("Impact by sector (EASIN)", figure_ui(fig["impacts"], impacts_ui(data["impacts"]))),
                    measured("impacts")],
        "habitat_ecology": [section("Water types", water_matrix_ui(data["water_types"])), measured("habitat_ecology")],
        "species_interactions": [section("Interactions with other organisms", interactions_ui(data["interactions"]))]
                                if data["interactions"] else [],
        "distribution_and_status": [ui.p("The map above shows this topic by country, with its timeline, arrival chart "
                                         "and country tables.", class_="gias-muted")],
        "management_biosecurity": [measured("management_biosecurity")],
        "biological_traits": [measured("biological_traits")],
        "detection_monitoring": [measured("detection_monitoring")],
    }.get(key, [])
    blocks = [b for b in blocks if b is not None]
    return ui.div(*blocks) if blocks else None


def water_matrix_ui(m: dict):
    """Water type x salinity, each cell the sources that say so, in their colours (#251);
    the records of each source on hover. Empty cells stay blank."""
    if m["gap"]:
        return ui.p(m["gap"], class_="gias-muted")
    def cell(found):
        return ui.tags.td(*[ui.span(ui.span("\u25cf", style=f"color: {x['colour']}"), f" {x['source']}",
                                    class_="me-2 text-nowrap",
                                    title=f"{x['source']}: {x['records']} record{'s' if x['records'] != 1 else ''}")
                            for x in found])
    return ui.div(
        ui.p(m["takeaway"], class_="gias-takeaway"),
        ui.div(ui.tags.table(
            ui.tags.thead(ui.tags.tr(ui.tags.th("Water"), *[ui.tags.th(c.capitalize()) for c in m["columns"]])),
            ui.tags.tbody(*[ui.tags.tr(ui.tags.td(r["water"]), *[cell(found) for found in r["cells"]])
                            for r in m["rows"]]),
            class_="table table-sm"), class_="table-responsive"))


def provenance_ui(p: dict):
    """Section x source table (#59): which sources each section rests on."""
    sources = [s for s in p["sources"] if s["facts"]]
    head = ui.tags.tr(ui.tags.th("Section"), *[ui.tags.th(s["label"], title=s["label"])
                                              for s in sources], ui.tags.th("Total"))
    body = [ui.tags.tr(ui.tags.th(topic_label(r["topic"]), scope="row"),
                       *[ui.tags.td(str(r["counts"].get(s["source_id"], "")), class_="text-end") for s in sources],
                       ui.tags.td(ui.strong(str(r["total"])), class_="text-end"),
                       class_="gias-single" if r["n_sources"] == 1 else None)
            for r in p["rows"]]
    warnings = []
    if p["single_source_sections"]:
        warnings.append(ui.tags.li("Sections resting on one source: ",
                                   ", ".join(topic_label(t) for t in p["single_source_sections"])))
    if p["thin_sources"]:
        warnings.append(ui.tags.li("Sources adding one fact or none: ", "; ".join(p["thin_sources"])))
    removed = [s for s in p["sources"] if s["not_reaching"]]
    if removed:
        warnings.append(ui.tags.li("Records that never reach the report (removed or dropped): ",
                                   "; ".join(f"{s['label']} {s['not_reaching']}" for s in removed)))
    return ui.div(
        ui.div(ui.tags.table(ui.tags.thead(head), ui.tags.tbody(*body), class_="table table-sm gias-prov-table"),
               class_="table-responsive"),
        ui.tags.ul(*warnings, class_="small gias-muted") if warnings else None,
    )


def package_ui():
    """Report package (#57, #208) note on the Report sidebar: the package is built
    with every report, to share and, when it would hold more, for the user's own
    use (#213); the choice is made at download."""
    return ui.div(
        ui.p(shell.with_help("Built with the report: one zip holding a folder with the report and every fact "
                             "behind it. Extract it, then open index.html.",
                             "index.html is the report: click any citation to see the passage in its paper, "
                             "highlighted, or the database record. Each paper has its own folder (papers/) with "
                             "its page and, where allowed, its PDF; databases/ holds the replies as received; "
                             "data/ holds the facts as CSV and SQLite, every column explained."),
             class_="small"),
        # Visible, not behind a help icon (#186): the two downloads, and why there are two.
        ui.p("You choose at download: to share (papers GIAS found online as their passages only, since GIAS "
             "doesn't know their licence) or for your own use (every paper in full, with its PDF).",
             class_="gias-muted small mb-0"),
    )


def insights_ui(data: dict):
    sec = shell.section_title
    fig = data["figures"]
    return ui.div(
        sec("Insights", shell.help_icon(
            "Built by code from the fact memory: every number traces to a database record or a paper passage.")),
        shell.switched_off_note(data.get("switched_off"), "of every number, chart and the graph below"),
        numbers_ui(data["numbers"]),
        # Countries by who reports them and the EU Member States table moved under the map (#262).
        ui.card(ui.card_header("Where the facts come from"), figure_ui(fig["overview"], overview_ui(data["overview"])),
                class_="mt-3"),
        ui.card(ui.card_header("Name variants × databases"), figure_ui(fig["synonyms"], synonyms_ui(data["synonyms"])),
                class_="mt-3"),
        ui.card(ui.card_header(shell.with_help(
                    "Interactions with other organisms",
                    "Every other organism a merged paper names with this species, and its role: marked in the passage "
                    "by AI, checked by code (the name is in the passage, the role is from a fixed list, and it is not "
                    "this species). Point at an organism to read its passage.")),
                interactions_ui(data["interactions"], first=10), class_="mt-3"),
        ui.layout_columns(
            ui.card(ui.card_header("Pathways"), figure_ui(fig["spread"], None),
                    figure_ui(fig["pathways"], pathways_ui(data["pathways"]))),
            ui.card(ui.card_header("Impact by sector (EASIN)"), figure_ui(fig["impacts"], impacts_ui(data["impacts"]))),
            col_widths={"sm": 12, "lg": 6}, class_="mt-3",
        ),
        ui.card(ui.card_header(shell.with_help(
                    "Water types",
                    "The kinds of water the sources name for this species (river, lake, estuary, ...) and how "
                    "salt it is. Each cell lists the sources that say so, never added together; point at a source "
                    "for its records. AquaNIS counts one record per introduction that names the water type.")),
                water_matrix_ui(data["water_types"]), class_="mt-3"),
        ui.card(ui.card_header(shell.with_help(
                    "Measured values from papers",
                    "Numbers the merged papers measured, as the paper writes them: control results, spread, "
                    "densities. Point at a row to read its passage; click it to open the passage. Study set-up "
                    "values and measured conditions (temperature, depth, ...) are listed apart.")),
                measurements_ui(data["measurements"]), class_="mt-3"),
        ui.card(ui.card_header(shell.with_help(
                    "How the report connects",
                    "The report sits in the middle. Each topic it covers points into it, and every paper and "
                    "database points into the topics it feeds, beside the topic it feeds most. Point at a dot to "
                    "light up its path; click a topic or source to list its facts; drag to move around; Ctrl+scroll "
                    "or pinch to zoom. The evidence package holds the same graph, with links to "
                    "every highlighted passage.")),
                ui.HTML(data["graph"]), full_screen=True, class_="mt-3 gias-graph-card"),
        ui.card(ui.card_header("Which sources each section rests on"), provenance_ui(data["provenance"]),
                full_screen=True, class_="mt-3"),
    )

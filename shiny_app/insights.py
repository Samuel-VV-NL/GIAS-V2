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
from core.figures.theme import source_colour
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
        "synonyms": views.synonym_grid(memory),
        "interactions": views.interactions_view(memory),  # partner rows + statements naming none (#268)
        "introductions": views.introductions(memory),  # the Introduction & Spread topic window (#261)
        "impacts": views.impacts(memory),
        "pathways": views.pathways(memory),
        "water_types": figures.water_matrix(views.water_types(memory)),  # #251: a matrix, Sam's pick over a chart
        "measurements": views.measurements(memory),  # #204
        # The same graph as the report package's overview (index.html, #211); a click opens a dot's facts (#197).
        "graph": provenance_graph_html(memory, report_topics=report_topics, click_input=GRAPH_INPUT),
        "switched_off": memory.get("switched_off", []),  # #238
    }
    # Charts from the same rows (#142); each keeps its table as fallback and for reading.
    data["figures"] = {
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


def holdings_ui(t: dict):
    """What GIAS holds, by topic and source (#264, #258 P3): one matrix in place of the
    topic tiles, the number tiles and two counting views. A topic opens its window
    (#261); a number opens the facts behind it (the map's fact window, ids in the
    click only). Per-source numbers are never added together in a cell (#142)."""
    head = ui.tags.tr(ui.tags.th("Topic"),
                      *[ui.tags.th(ui.span("\u25cf", style=f"color: {source_colour(c)}"),
                                   f" {c}" + (f" ({t['papers']})" if c == "Papers" else ""),
                                   title="; ".join(t["paper_labels"]) if c == "Papers" else None, class_="text-end")
                        for c in t["columns"]],
                      ui.tags.th("Facts held", class_="text-end"))

    def cell(c, col, row):
        if not c["n"]:
            return ui.tags.td()
        return ui.tags.td(c["n"], class_="text-end gias-hold", title=f"{col}: {c['n']} fact{'s' if c['n'] != 1 else ''} in {row}",
                          style=f"background: {c['shade']}; color: {'#fff' if c['dark'] else 'inherit'}; cursor: pointer",
                          onclick=shell.set_input_js(FACT_INPUT, c["ids"]))

    body = []
    for r in t["rows"]:
        name = ui.tags.th(ui.tags.a(r["label"], href="#", onclick=shell.set_input_js("inspect_topic", r["topic"]) + "; return false;"),
                          scope="row")
        if r["note"]:
            body.append(ui.tags.tr(name, ui.tags.td(r["note"], colspan=len(t["columns"]) + 1, class_="gias-muted")))
        else:
            body.append(ui.tags.tr(name, *[cell(c, col, r["label"]) for c, col in zip(r["cells"], t["columns"])],
                                   ui.tags.td(ui.strong(r["total"]), class_="text-end")))
    foot = [ui.tags.tr(ui.tags.th("Facts per source"), *[ui.tags.td(ui.strong(n), class_="text-end") for n in t["per_source"]],
                       ui.tags.td(ui.strong(t["total"]), class_="text-end")),
            ui.tags.tr(ui.tags.th("Not counted", title="Database records that are ids, metadata or empty, and paper "
                                                       "passages the verifier removed: in the evidence package, marked."),
                       *[ui.tags.td(n or "", class_="text-end gias-muted") for n in t["not_counted"]], ui.tags.td())]
    notes = [ui.tags.li("Sections resting on one source: ", ", ".join(t["single_source"])) if t["single_source"] else None,
             ui.tags.li("Sources adding one fact or none: ", "; ".join(t["thin"])) if t["thin"] else None]
    return ui.div(
        ui.p(t["takeaway"], class_="gias-takeaway"),
        ui.div(ui.tags.table(ui.tags.thead(head), ui.tags.tbody(*body), ui.tags.tfoot(*foot),
                             class_="table table-sm gias-holdings"), class_="table-responsive"),
        ui.tags.ul(*[n for n in notes if n], class_="small gias-muted") if any(notes) else None,
    )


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


def _partner(name: str, kind):
    """A species or genus name in italics; a group or a disease as written."""
    return ui.tags.i(name) if kind in ("species", "genus") else name


def _opens(fact_ids, *cells, hover: str = ""):
    """A row that opens its passages on a click (the map's fact window): ids ride only in the click (#240)."""
    return ui.tags.tr(*[c if isinstance(c, ui.Tag) and c.name == "td" else ui.tags.td(c) for c in cells],
                      title=hover, style="cursor: pointer", onclick=shell.set_input_js(FACT_INPUT, fact_ids))


def interaction_lines_ui(lines: list):
    """Sam's view D (#268): one line per kind of interaction, its partners and how many
    passages name them; a click opens those passages. An empty key kind is said."""
    items = []
    for line in lines:
        label = ui.strong(line["label"], class_="gias-interaction-label")
        if not line["partners"]:
            items.append(ui.tags.li(label, ui.span("none named in the merged papers", class_="gias-muted")))
            continue
        names = []
        for i, p in enumerate(line["partners"]):
            names += [", " if i else "", _partner(p["name"], p["kind"]), f" ({p['how']})" if p.get("how") else ""]
        count = (f"{line['passages']} passage{'s' if line['passages'] != 1 else ''}, "
                 f"{line['papers']} paper{'s' if line['papers'] != 1 else ''}")
        items.append(ui.tags.li(label, ui.span(*names, " ", ui.span(f"· {count}", class_="gias-muted small")),
                                title="Click to read the passages", style="cursor: pointer",
                                onclick=shell.set_input_js(FACT_INPUT, line["fact_ids"])))
    return ui.tags.ul(*items, class_="gias-interaction-lines")


def _partner_table(rows: list):
    """View A (#268): every partner, grouped by kind as the lines are; a row opens its passages."""
    groups = list(views.INTERACTION_LINES) + [("Said not to happen", None)]
    body = []
    for label, roles in groups:
        chosen = [r for r in rows if (r["negated"] if roles is None else r["role"] in roles and not r["negated"])]
        if not chosen:
            continue
        body.append(ui.tags.tr(ui.tags.td(label, colspan="4", class_="gias-group-row")))
        for r in chosen:
            written = [n for n in r["names"] if n != r["organism"]]
            hover = "\n\n".join(r["quotes"]) + (f"\n\nWritten as: {', '.join(r['names'])}" if written else "")
            paper = r["source"] + (f", p. {', '.join(map(str, r['pages']))}" if r["pages"] else "")
            body.append(_opens(r["fact_ids"], ui.tags.td(_partner(r["organism"], r["kind"])), r["kind"] or "",
                               views.ROLE_TEXT.get(r["role"], r["role"]), paper, hover=hover))
    head = ui.tags.thead(ui.tags.tr(*[ui.tags.th(h) for h in ("Partner", "What it is", "How", "Paper, page")]))
    return ui.div(ui.tags.table(head, ui.tags.tbody(*body), class_="table table-sm"), class_="table-responsive")


def interactions_ui(view: dict, first: int | None = None):
    """Other organisms the papers name with the species, and how (#195, #268): the
    management lines on top, every partner grouped by kind under them, then the
    passages filed under Species Interactions that name no partner, folded. With
    `first`, that many partner rows show and the rest sit behind "Show all N" (#259)."""
    rows, statements = view["partners"], view["statements"]
    if not rows and not statements:
        return ui.p("No interactions with other organisms in the merged papers yet. They come from passages that "
                    "name another organism and its role (prey, predator, competitor, parasite, pathogen, host, …).",
                    class_="gias-muted")
    order = {role: i for i, (_, roles) in enumerate(views.INTERACTION_LINES) for role in roles}
    rows = sorted(rows, key=lambda r: (r["negated"], order.get(r["role"], 99), r["organism"].lower()))
    parts = [interaction_lines_ui(views.interaction_lines(rows))] if rows else []
    if rows and first and len(rows) > first:
        parts += [_partner_table(rows[:first]),
                  ui.tags.details(ui.tags.summary(f"Show all {len(rows)}"), _partner_table(rows[first:]),
                                  class_="gias-chart-table")]
    elif rows:
        parts.append(_partner_table(rows))
    if statements:
        listed = [_opens(st["fact_ids"], str(st["value"]), st["source"] + (f", p. {st['page']}" if st["page"] else ""),
                         hover=st["quote"] or "") for st in statements]
        parts.append(ui.tags.details(
            ui.tags.summary(f"Passages on interactions that name no partner ({len(statements)})"),
            ui.div(ui.tags.table(ui.tags.tbody(*listed), class_="table table-sm"), class_="table-responsive"),
            class_="gias-chart-table mt-2"))
    return ui.div(*parts)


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
                                if data["interactions"]["partners"] or data["interactions"]["statements"] else [],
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


def evidence_ui(data: dict):
    """The Evidence group's views (#265, #258 P5): which name found what, and how the
    report connects its sources and topics. Closed by default at the foot of the page."""
    fig = data["figures"]
    return ui.div(
        ui.card(ui.card_header("Name variants × databases"), figure_ui(fig["synonyms"], synonyms_ui(data["synonyms"])),
                class_="mt-3"),
        ui.card(ui.card_header(shell.with_help(
                    "How the report connects",
                    "The report sits in the middle. Each topic it covers points into it, and every paper and "
                    "database points into the topics it feeds, beside the topic it feeds most. Point at a dot to "
                    "light up its path; click a topic or source to list its facts; drag to move around; Ctrl+scroll "
                    "or pinch to zoom. The evidence package holds the same graph, with links to "
                    "every highlighted passage.")),
                ui.HTML(data["graph"]), full_screen=True, class_="mt-3 gias-graph-card"),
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
        shell.switched_off_note(data.get("switched_off"), "of every number and chart, and the graph in Evidence"),
        # Countries by who reports them and the EU Member States table moved under the map (#262);
        # facts per topic and source are the "What GIAS holds" matrix above the Insights (#264).
        ui.card(ui.card_header(shell.with_help(
                    "Interactions with other organisms",
                    "What the species does to other organisms, and they to it, as the merged papers say: one line "
                    "per kind, then every partner. Marked in the passage by AI, checked by code (the name is in the "
                    "passage, the role is from a fixed list, it is not this species); names that are one organism "
                    "are merged. Point at a partner to read its passage; click a line or a row to open the passages.")),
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
    )

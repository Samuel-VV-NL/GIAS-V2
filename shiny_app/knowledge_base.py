# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Knowledge base view (#105): everything collected about the species, read-only.

Taxonomic identity with name variants and conflict highlighting, common names
by language, the live distribution map (click a country for what each source
says, #106) with one tabbed table of countries, conflicts and seas under it (#262), topic cards
with a record modal, the sources panel and the CABI Compendium link.
`extras()` gathers the slower data in one worker-thread call; the rest are UI
builders.
"""

import json
from pathlib import Path

from shiny import ui

from core.dashboard.species_data import get_all_database_links_with_species
from core.dashboard.overview_metrics import compute_overview_metrics
from core.registries.topic_registry import StandardTopicRegistry
from core.figures.theme import source_colour
from core.fact_memory.views import removal_reason_text
from core.utils.field_structure import humanize_field_name
from core.utils.conflict_detection import (
    collect_name_variants,
    collect_rank_values_from_sources,
    merge_related_fields,
)
from core.utils.species_name_utils import merge_name_variants
from core.utils.vernacular_utils import group_common_names
from shiny_app.jobs import ACTIVE
from shiny_app.research_service import topic_label
from shiny_app import shell
from shiny_app.shell import set_input_js

# Categories left out of the topic grid.
NOT_TOPICS = ("taxonomic_identity", "data_metadata", "needs_review")
FACT_INPUT = "kb_fact"  # a source chip in the map's country panel sends its fact ids here (#237)
# The box above the country panel that a hovered country fills (#237): no label over the map.
# One instruction for both actions (#242: the blind test read two at once as two different rules).
HOVER_IDLE = "Point at a country to see its status here; click it to see what each source says."
RANKS = ["genus", "family", "order", "class", "phylum", "kingdom"]

ABOUT = """This is your **knowledge base** — everything GIAS has collected about this species, organised by topic.

**Where the data comes from:**
- Six biodiversity databases searched automatically during the search.
- Additional sources found and extracted during **Deep Research**.
- Facts you approved and merged from scientific papers.

**How the Report page uses this:** it reads these topics directly and structures, deduplicates and cites
the data into a clean dossier — the richer this knowledge base, the more comprehensive the report.

This page is read-only. Use **Deep Research** to add more facts, or inspect any card to see the raw sources."""


# ── Data (run in a worker thread, inside the workspace) ─────────────────────

def distribution_summary(universal_id: str) -> dict | None:
    """Country statuses, caption, the section's tables (#262), and
    for the clicked-country panel each source's statements and the conflict
    records (#25).

    From the fact memory (`views.country_statuses`), the same answer as the map
    and Insights (#111). Colours and caption text come from the map drawing
    module the report's map renderer uses too."""
    from core.fact_memory import load_memory
    from core.fact_memory.evidence_package import fact_cites
    from core import figures
    from core.fact_memory.views import (country_statuses, evidence_map, first_years, introductions, member_states,
                                        report_labels, status_details)
    from core.utils.session_context import get_session_cache_base
    from functionalities.report_generation.distribution_map import SHORT_LABELS, _build_map_caption
    from core.services.gazetteer import country_name
    memory = load_memory(get_session_cache_base(create=False), universal_id)
    cs = country_statuses(memory)
    statuses = cs["statuses"]
    if not statuses and not cs["unmapped"]:
        return None
    details = status_details(cs["per_country"], SHORT_LABELS)
    intro, ms = introductions(memory), member_states(memory, SHORT_LABELS)
    return {
        "uid": universal_id,
        "caption": _build_map_caption(statuses, cs["is_part_native"], len(cs["unmapped"])),
        "conflicts": [(iso2, country_name(iso2), details.get(iso2, "")) for iso2 in sorted(
            (i for i, s in statuses.items() if s == "CONFLICT"), key=country_name)],
        "unmapped": [(u["locality"], SHORT_LABELS.get(u["status"], u["status"]), u["source"]) for u in cs["unmapped"]],
        "statuses": statuses,
        "statements": cs["statements"],
        "records": {r["place"]: r for r in cs["conflicts"]},
        "labels": report_labels(memory),  # a paper's title for its statements
        "gbif_records": cs["gbif_records"],  # GBIF's counts, for the panel's GBIF part (#237)
        # The year slider (#141): each source's first introduction year per country (AquaNIS,
        # EASIN, approved papers; not GBIF), and the years any introduction gives (waters too).
        "first_years": first_years(intro),
        "years": sorted({r["year"] for r in intro if isinstance(r["year"], int)}),
        # Where any source says native: the native range, in every year, never an arrival (Sam).
        "native": sorted(iso2 for iso2, rows in cs["statements"].items() if any(s["status"] == "NATIVE" for s in rows)),
        # The arrival chart under the map, linked to the slider; the data's one place in the app (Sam, #251).
        "arrival": figures.arrival(intro, eu_named={r["iso2"] for r in ms["eu"]}, timeline=True),
        "introductions": intro,
        # The section's tables under the map (#262): EU Member States (#250), every country with
        # who reports it (#56) and what each source says, conflicts, seas and regions.
        "member_states": ms,
        "countries": evidence_map(memory),
        "details": details,
        # Each fact chip's readable source (#237).
        "facts": fact_cites(memory, {f for rows in cs["statements"].values() for s in rows for f in s["fact_ids"]}
                            | {f for r in cs["conflicts"] for side in r["sides"] for f in side["fact_ids"]}),
        "switched_off": memory.get("switched_off", []),  # #238
    }


def opened_fact(universal_id: str, fact_id) -> tuple[str, str] | None:
    """(title, body HTML) of the fact a chip in the country panel names (#237);
    None when the id (from the browser) names no fact of this species (worker
    thread, inside the workspace)."""
    from core.fact_memory import load_memory
    from core.fact_memory.evidence_package import fact_html
    from core.utils.session_context import get_session_cache_base
    return fact_html(load_memory(get_session_cache_base(create=False), universal_id), fact_id)


def _gbif_block(line: str, box, more: str = "", link=None):
    """GBIF's part of the country panel (#237), always one shape: a short line, a
    3:2 box, three lines kept for the notes and a link line, so nothing moves
    while it loads or between countries."""
    return ui.div(ui.div("GBIF records", class_="gias-eyebrow-sm"), ui.p(line, class_="gias-gbif-line mb-1"), box,
                  ui.p(more, class_="gias-muted small mb-1 gias-gbif-more", title=more or None),
                  ui.div(link, class_="gias-gbif-link small"), class_="gias-country-gbif")


def _gbif_box(message: str):
    return ui.div(message, class_="gias-map-drawing gias-country-close-up")


def country_gbif_start(summary: dict | None):
    """GBIF's part before a country is clicked: the species' total, no request."""
    if "GBIF" in (summary or {}).get("switched_off", []):  # #238: said, never asked
        return _gbif_block("GBIF switched off",
                           _gbif_box("GBIF switched off for this workspace: its records are left out. Switch it back "
                                     "on at the top of the Knowledge base."))
    gbif = (summary or {}).get("gbif_records")
    if not gbif:
        return _gbif_block("Not collected for this search",
                           _gbif_box("GBIF's counts were not collected for this search; a new search collects them."))
    return _gbif_block(f"{gbif['records']:,} records worldwide",
                       _gbif_box("Click a country to see where GBIF recorded the species there."),
                       link=ui.a("See them on GBIF", href=gbif["url"], target="_blank", rel="noopener"))


def country_gbif_quick(summary: dict | None, iso2: str):
    """GBIF's part for a clicked country (#252): its count from the fact memory, with no
    request and no map, so the panel answers at once; the close-up waits in a closed
    inspector (`map_country_inspector`), drawn only when the user opens it."""
    from core.services.gazetteer import country_name
    gbif = (summary or {}).get("gbif_records")
    if "GBIF" in (summary or {}).get("switched_off", []) or not gbif:
        return country_gbif_start(summary)
    name, n = country_name(iso2), gbif["by_country"].get(iso2, 0)
    if not n:
        return _gbif_block(f"No records in {name}", _gbif_box(f"GBIF has no records of this species in {name}."))
    # Opening it sends {uid, iso2} (shell.py); the body is display:none while closed (gias.css),
    # so Shiny also suspends the output then.
    drawing = ui.p("Drawing the close-up…", class_="gias-muted small mb-0")
    inspector = ui.tags.details(ui.tags.summary(f"Inspect where GBIF recorded it in {name}"),
                                ui.div(prefilled(ui.output_ui("map_country_inspector"), drawing), class_="gias-inspector-body"),
                                class_="gias-inspector", data_iso2=iso2, data_uid=summary["uid"])
    return _gbif_block(f"{n:,} {'record' if n == 1 else 'records'} in {name}", inspector, "",
                       ui.a("See them on GBIF", href=f"{gbif['url']}&country={iso2}", target="_blank", rel="noopener"))


def country_inspector(universal_id: str, iso2: str):
    """The inspector's close-up of a country (#237, #252): the country's own outline on top
    (Natural Earth 1:10m, `fine_close_up`), GBIF's hexagon cells of every record (readable at any density;
    also those just across the border) and the datasets holding most. Makes GBIF
    requests (worker thread, inside the workspace), none while GBIF is switched off."""
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    from core.fact_memory import load_memory
    from core.fact_memory.views import country_statuses
    from core.services.gazetteer import country_name
    from core.utils.session_context import get_session_cache_base
    from functionalities.data_aggregation.api.gbif import get_occurrence_summary
    from functionalities.report_generation.distribution_map import country_extent, fine_close_up
    from functionalities.report_generation.map_renderer import map_figures
    memory = load_memory(get_session_cache_base(create=False), universal_id)
    if "GBIF" in memory.get("switched_off", []):
        return _gbif_box("GBIF switched off for this workspace: nothing to inspect.")
    cs = country_statuses(memory)
    gbif, name = cs["gbif_records"], country_name(iso2)
    extent = country_extent(iso2)
    if not gbif or not extent:
        return _gbif_box(f"{name} has no outline on the map." if gbif else "GBIF's counts were not collected.")
    with ThreadPoolExecutor(max_workers=1) as pool:  # GBIF's datasets while its image is fetched
        asked = pool.submit(copy_context().run, get_occurrence_summary, gbif["taxon_key"], 3, iso2)
        fig = map_figures(cs, interactive=True, extents={iso2: extent}, cells=True).get(iso2)
        here = asked.result()
    if not fig:
        return _gbif_box(f"{name} has no outline on the map.")
    fine_close_up(fig, extent, iso2)  # Natural Earth 1:10m, the country's own outline on top (#252)
    datasets = ", ".join(f"{d['title'] or 'a dataset'} ({d['records']:,})" for d in here.get("top_datasets", []))
    return ui.div(  # data-iso2: the inspector of another country must not show this one (shell.py)
        ui.div(class_="gias-map-plot gias-country-close-up", data_fig=fig.to_json(), data_uid=universal_id,
               role="img", aria_label=f"{name} close-up: GBIF records as blue cells"),
        ui.p(f"Most come from: {datasets}." if datasets else "", class_="gias-muted small mb-0 mt-1"), data_iso2=iso2)


def write_map_figures(universal_id: str, folder: Path) -> dict:
    """Map job (#106): the live map's figures, one JSON file per extent, with
    GBIF's image of every occurrence record (a few tile requests, no kaleido)."""
    from core.fact_memory import load_memory
    from core.fact_memory.views import country_statuses
    from core.utils.json_io import write_text_atomic
    from core.utils.session_context import get_session_cache_base
    from functionalities.report_generation.map_renderer import map_figures
    cs = country_statuses(load_memory(get_session_cache_base(create=False), universal_id))
    written = {}
    for extent, fig in map_figures(cs, interactive=True).items():
        written[extent] = str(folder / f"distribution_map_{extent}.json")
        write_text_atomic(written[extent], fig.to_json())
    return written


def extras(species_name: str, universal_id: str, fields: dict, sources: list, synonyms: list,
           switched_off: tuple = ()) -> dict:
    """Everything beyond the topic facts, from local files: identity
    variants and conflicts, distribution summary, source metrics and links."""
    identity = fields.get("taxonomic_identity") or {}
    accepted, names = collect_name_variants(identity, accepted_name=species_name)
    merged = merge_name_variants({v["value"]: v["sources"] for v in names.get("conflict_list", [])
                                  if isinstance(v.get("value"), str)}, accepted or species_name)
    variants = [{"value": name, "sources": sources} for name, sources in merged.items()]
    return {
        "variants": variants,
        "ranks": {rank: collect_rank_values_from_sources(identity, rank) for rank in RANKS},
        "authority": merge_related_fields(identity, ["authority", "authorship"]),
        "distribution": distribution_summary(universal_id),
        "metrics": compute_overview_metrics(fields, synonyms, sources),
        "links": get_all_database_links_with_species(universal_id),
        "switched_off": list(switched_off),  # #238: listed as switched off, not as "no data"
    }


def cabi_links(species_name: str) -> tuple[list[str], str | None]:
    """CABI Compendium datasheet URLs (a network call, so its own output)."""
    from functionalities.data_aggregation.api.cabi_sparql import fetch_cabi_compendium_datasheet_urls
    try:
        return list(fetch_cabi_compendium_datasheet_urls(species_name.strip()) or []), None
    except Exception as exc:
        return [], str(exc)


# ── Taxonomic identity ──────────────────────────────────────────────────────

def _chips(sources: list[str]):
    return [ui.span(s, class_="gias-chip") for s in sources]


def _conflict_badge(result: dict):
    """⚠ badge; the tooltip lists every value with its sources."""
    lines = [f"{e['value']} — {', '.join(e['sources'])}" for e in result.get("conflict_list", [])]
    return ui.tooltip(ui.span("⚠ sources disagree", class_="gias-conflict-badge", tabindex="0"),
                      ui.div(*[ui.div(line) for line in lines]))


def _rank_value(result: dict):
    if result.get("has_conflict"):
        values = [e["value"] for e in result.get("conflict_list", [])]
        return ui.span(ui.em(" / ".join(values)), " ", _conflict_badge(result))
    return ui.em(result.get("primary_value") or "Unknown")


def _classification(ext: dict):
    rows = [ui.div(ui.span(rank.capitalize(), class_="gias-rank-label"), _rank_value(ext["ranks"][rank]), class_="gias-rank-row")
            for rank in reversed(RANKS)]
    authority = ext["authority"]
    if authority.get("primary_value"):
        value = (ui.span(" / ".join(e["value"] for e in authority.get("conflict_list", [])), " ", _conflict_badge(authority))
                 if authority.get("has_conflict") else authority["primary_value"])
        rows.append(ui.div(ui.span("Authority", class_="gias-rank-label"), value, class_="gias-rank-row"))
    return ui.div(ui.div("Classification", class_="gias-eyebrow-sm"), *rows, class_="gias-rank-grid")


def identity_ui(species_name: str, tax_data: dict, image_url: str | None, fields: dict, ext: dict):
    """Header card: the photo large beside the classification; name variants and
    common names below, collapsed."""
    names = group_common_names(tax_data, fields.get("taxonomic_identity") or {})
    n_names = sum(len(n) for _, _, n in names)
    header = ui.card(
        ui.layout_columns(
            ui.img(src=image_url, alt=species_name, class_="gias-species-photo") if image_url
            else ui.div("No image available", class_="gias-no-image"),
            _classification(ext),
            col_widths={"sm": (12, 12), "lg": (5, 7)},
            class_="align-items-start",
        ),
        class_="gias-identity",
    )
    details = ui.accordion(
        ui.accordion_panel(
            f"Name variants · {len(ext['variants'])}",
            *[ui.div(ui.em(v["value"]), *_chips(v["sources"]), class_="gias-variant") for v in ext["variants"]]
            or [ui.p("No other names found.", class_="gias-muted")],
        ),
        ui.accordion_panel(
            f"Common names · {n_names} in {len(names)} language{'s' if len(names) != 1 else ''}",
            *[ui.div(f"{flag} ", ui.strong(language), " ", ui.span(" · ".join(n), class_="gias-muted"), class_="mb-1")
              for language, flag, n in names] or [ui.p("No common names found.", class_="gias-muted")],
        ),
        open=False, multiple=True, class_="mt-2",
    )
    return ui.div(header, details)


# ── Distribution ────────────────────────────────────────────────────────────

def _flag(iso2: str) -> str:
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in iso2)


def prefilled(output, first):
    """An output that shows `first` until its first value comes: the same UI the
    server is about to send, so the page does not jump when it arrives."""
    output.append(first)
    return output


def map_ui(view, summary: dict | None, waters=None):
    """The live map (#106) in one card (enlargeable) with two lenses (#242): Countries
    (Europe / World tabs, the legend under them, the hover box and the clicked
    country's panel beside them, under them when narrow) and Waters (`waters`: the
    water module's output, water_map.waters_ui), one "?" for both, and under them
    one tabbed table (#262). While the map job runs, the same card with empty map boxes of the
    same shape, so the drawn map takes their place without moving the page (#230).
    view = (status, error, figure JSON paths)."""
    from functionalities.report_generation.distribution_map import EXTENTS
    status, error, files = view
    if files:
        figs = {Path(path).stem.rsplit("_", 1)[-1]: Path(path).read_text() for path in files}
    elif status in ACTIVE:
        figs = dict.fromkeys(EXTENTS)
    elif status == "failed":
        return ui.p(f"Distribution map failed: {error}", class_="text-danger")
    elif status == "done":
        return ui.p("No distribution data to map.")
    else:
        return None  # not started yet; the next pass starts it
    panels, meta = [], {}
    for extent, fig in sorted(figs.items(), key=lambda item: item[0] != "europe"):  # Europe first (#236, #242)
        lon, lat, _zoom = EXTENTS[extent]
        # The page keeps the extent's aspect ratio, so GBIF's image stays on the countries.
        shape = f"aspect-ratio: {lon[1] - lon[0]} / {lat[1] - lat[0]};"
        if fig is None:
            panels.append(ui.nav_panel(extent.title(), ui.div(
                "Drawing the distribution map…", class_="gias-map-plot gias-map-drawing", style=shape)))
            continue
        meta = meta or json.loads(fig)["layout"].get("meta") or {}
        panels.append(ui.nav_panel(extent.title(), ui.div(
            class_="gias-map-plot", data_fig=fig, data_uid=summary["uid"] if summary else "",
            role="img", aria_label=f"{extent.title()} distribution map; click a country for what each source says",
            style=shape)))
    legend = ui.div(*[ui.span(ui.span(class_=f"gias-swatch is-{e['kind']}", style=f"--swatch:{e['color']};"), e["label"],
                              class_="gias-legend-item") for e in meta.get("legend", [])],
                    shell.timeline_gbif_item() if any(e["kind"] == "dot" for e in meta.get("legend", [])) else None,
                    class_="gias-map-legend" if meta else "gias-map-legend is-drawing")
    years = (summary or {}).get("years") or []
    # The arrival chart (#251) under the map, linked to the year slider; the data's one place in the
    # app (Sam). Drawn in the Countries lens's map column, under its legend (no empty band beside
    # the side panel); shell.py moves it to the Waters lens's map column when that lens is shown.
    arrival = summary.get("arrival") if years else None
    if arrival is not None:  # opened by the timeline (shell.py), or by hand
        from shiny_app.insights import figure_ui, introductions_ui  # insights imports this module
        arrival = ui.tags.details(ui.tags.summary("Arrival year per country"),
                                  figure_ui(arrival, introductions_ui(summary["introductions"])), class_="gias-arrival",
                                  open=True)  # open by default (#262)
    countries = ui.div(
        ui.div(ui.navset_underline(*panels), legend,
               shell.switched_off_note((summary or {}).get("switched_off"),
                                       "of this map (no GBIF records, no GBIF checklist statements)"),
               arrival, class_="gias-map-main", data_arrival_home="1"),
        ui.div(ui.div(HOVER_IDLE, class_="gias-map-hover", data_idle=HOVER_IDLE, aria_hidden="true"),
               prefilled(ui.output_ui("map_country_panel"), country_panel(summary, None)),
               prefilled(ui.output_ui("map_country_gbif"), country_gbif_start(summary)), class_="gias-map-side"),
        class_="gias-map-grid",
    )
    # The year slider (#141): one for both lenses, in the card's header line (Sam: compact); at
    # "All years" the map is as without it. It only recolours what is drawn (shell.py), each
    # country by the earliest year any source gives; the native range in every year; GBIF's
    # records hidden on the timeline (no year to filter on). Its explainer is behind the "?".
    slider = ui.div(
        ui.tags.button("▶", type="button", class_="gias-year-play btn btn-sm gias-btn-quiet", aria_label="Play the years"),
        ui.tags.input(type="range", class_="form-range gias-year-range", min=years[0], max=years[-1] + 1, step=1,
                      value=years[-1] + 1, aria_label="First recorded year"),
        ui.span("All years", class_="gias-year-label"),
        class_="gias-year", data_first_years=json.dumps({iso2: min(by.values()) for iso2, by in summary["first_years"].items()}),
        data_native=json.dumps(summary.get("native", [])),
    ) if years else None
    lenses = (ui.navset_pill(ui.nav_panel("Countries", countries), ui.nav_panel("Waters", waters),
                             selected="Countries") if waters is not None else countries)
    return ui.card(
        ui.card_header(ui.span("Distribution & status ",
                               shell.help_icon(_map_help(meta, summary, waters is not None), popover=True,
                                               title="Reading the map", placement="bottom"),
                               class_="gias-map-title"),
                       slider, class_="gias-map-header"),
        lenses,
        where_tables_ui(summary),
        full_screen=True, class_="gias-map-card",
    )


def _map_help(meta: dict, summary: dict | None, waters: bool = False):
    """What the map card used to explain in its body, behind its "?" (Sam,
    2026-12-14): the card holds the map, the hover box and the country panel;
    with the Waters lens (#242), its part too, from water_map."""
    from shiny_app.water_map import help_paragraphs
    note = meta.get("note")
    return ui.TagList(
        ui.p("Two lenses: Countries and Waters; Europe or World in both.") if waters else None,
        ui.p(ui.strong("Countries. ") if waters else None,
             "Each country's colour is its status from every source GIAS collected. Brown: sources disagree, "
             "native in one and introduced in another; GIAS shows both sides and does not pick one."),
        ui.p("Purple outline: named in an approved paper. Blue dots: every GBIF occurrence record GBIF could place."
             + (f" {note}." if note else "")),
        ui.p("Grey: no source GIAS collected names the country. That does not mean the species is absent there; "
             "it may have spread further."),
        ui.p("Point at a country to see its status beside the map. Click it for what each source says: each chip "
             "names where a statement comes from (a paper and its page, or a database) and opens the passage or "
             "record. Below that, GBIF's records in the country; its close-up also shows records just across the border."),
        *(help_paragraphs() if waters else ()),
        ui.p(ui.strong("Years. "), "Move the slider to a year: countries and waters first recorded by then keep their "
             "colour, those first recorded later fade, and those no source gives a year for turn pale. Where any source "
             "says native (the native range) is never an arrival: it shows in every year. The years are introduction "
             "years from AquaNIS, EASIN and papers you approved, each source's own (the panel beside the map says which "
             "source gives which year). GBIF's records are hidden while a year is chosen: their dates are not used yet. "
             "▶ plays the years. The arrival chart under the map follows the slider; click a dot to go to its year.")
        if (summary or {}).get("years") else None,
        ui.p(ui.strong("Tables under the map. "), "EU Member States: each source as it is, never added together; status "
             "words as on the map (\"Uncertain\": the source lists the species without saying native or introduced); "
             "first dated introduction: the oldest year a source gives, and which; establishment only where a source "
             "says more than \"present\"; Member State concern: the Member State lists it (EASIN). All countries: "
             "who reports each one (a country only papers name may be ahead of the databases). Conflicts: native in "
             "one source, introduced in another. Seas & regions: records with no single country, listed rather than "
             "dropped. Click a country to see it in the panel beside the map.") if summary else None,
        ui.p(summary["caption"], class_="gias-muted small mb-0") if summary else None,
    )


def country_panel(summary: dict | None, choice: dict | None):
    """What each source says about the clicked country (#106): its status, the
    sides where sources disagree (the conflict record, #25), then every source's
    statements with their places and fact ids. choice = {uid, iso2} from the map
    or the conflict table; a click from another species' map is ignored."""
    from core.services.gazetteer import country_name
    from functionalities.report_generation.distribution_map import COLOR_MAP, LEGEND_LABELS
    if not summary:
        return None
    iso2 = choice.get("iso2") if choice and choice.get("uid") == summary["uid"] else None
    statements = summary["statements"].get(iso2) if iso2 else None
    if iso2 and not statements:  # grey land: no source GIAS collected names it
        body = [ui.div(_flag(iso2), " ", ui.strong(country_name(iso2)), class_="gias-country-name"),
                ui.p("No source GIAS collected names this country.", class_="gias-muted small mb-0")]
    elif not statements:
        n = len(summary["conflicts"])
        body = [ui.p("No country chosen yet.", class_="gias-muted mb-1"),
                ui.p(f"Sources disagree in {n} {'country' if n == 1 else 'countries'}, drawn in brown.",
                     class_="gias-muted small mb-0") if n else None]
    else:
        name, status, record = country_name(iso2), summary["statuses"][iso2], summary["records"].get(iso2)
        body = [ui.div(_flag(iso2), " ", ui.strong(name), class_="gias-country-name"),
                ui.span(LEGEND_LABELS[status], class_="gias-status-chip", style=f"--status:{COLOR_MAP[status]};"),
                _conflict_box(record, summary["facts"]) if record and record["verdict"] == "conflict" else None,
                # #234: native and introduced in different regions is no conflict; say why
                ui.p(record["reason"], class_="small mt-2 mb-0") if record and record["verdict"] == "explained_difference" else None,
                _first_recorded(summary.get("first_years", {}).get(iso2)),
                ui.div("What each source says", class_="gias-eyebrow-sm mt-3"),
                *_source_statements(statements, summary["labels"], iso2, summary["facts"])]
    # The output wrapper has no box of its own (display: contents), so the panel is this div.
    return ui.div(ui.div("Country details", class_="gias-eyebrow-sm"), *body,
                  class_="gias-country-panel", aria_live="polite")


def _first_recorded(by_source: dict | None):
    """'First recorded: AquaNIS 1973 · EASIN 1974': each source's own year (#141, #142)."""
    if not by_source:
        return None
    years = " · ".join(f"{source} {year}" for source, year in sorted(by_source.items(), key=lambda x: (x[1], x[0])))
    return ui.div(ui.span("First recorded: ", class_="gias-muted"), years, class_="small mt-2")


def _status_chip(status: str):
    from functionalities.report_generation.distribution_map import COLOR_MAP, SHORT_LABELS
    return ui.span(SHORT_LABELS.get(status, status), class_="gias-status-chip", style=f"--status:{COLOR_MAP[status]};")


def _source_chips(ids: list, facts: dict, status: str, shown: int = 3):
    """Where a statement comes from (#237), one chip per source: a paper with its
    page ("Loureiro et al. 2015, p. 8"), a database with its statement ("WRiMS:
    Introduced"). No fact ids on screen (Sam, 2026-12-14): they ride only in the
    click, which opens every passage or record behind the chip. The first few,
    the rest behind "+N more"."""
    from functionalities.report_generation.distribution_map import SHORT_LABELS
    groups: dict = {}
    for f in ids:
        fact = facts.get(f) or {"cite": "Source", "paper": True}
        cite = fact["cite"] if fact["paper"] else f"{fact['cite']}: {SHORT_LABELS.get(status, status)}"
        groups.setdefault((cite, fact["paper"]), []).append(f)

    def chip(cite: str, paper: bool, group: list):
        many = f"{len(group)} {'passages' if paper else 'records'}" if len(group) > 1 else ""
        return ui.tags.button(cite, ui.span(f"· {many}", class_="gias-muted") if many else None, type="button",
                              class_="gias-fact-chip", title=f"Read the {many or ('passage' if paper else 'record')}",
                              onclick=set_input_js(FACT_INPUT, group))
    chips = [chip(cite, paper, group) for (cite, paper), group in groups.items()]
    more = ui.tags.details(ui.tags.summary(f"+{len(chips) - shown} more"), *chips[shown:]) if len(chips) > shown else None
    return ui.span(*chips[:shown], more, class_="gias-fact-ids")


def _conflict_box(record: dict, facts: dict):
    """The native and introduced sides of a conflict record, each source with its facts."""
    from core.fact_memory.views import shown_as
    sides = [s for s in record["sides"] if s["value"] in ("NATIVE", "INTRODUCED")]
    return ui.div(
        ui.strong("Sources disagree: native or introduced"),
        *[ui.div(_status_chip(value), *[ui.span(shown_as(s["source"]), " ", _source_chips(s["fact_ids"], facts, value), class_="gias-side")
                                       for s in sides if s["value"] == value], class_="gias-statement")
          for value in ("NATIVE", "INTRODUCED")],
        class_="gias-conflict-box",
    )


def _source_statements(statements: list, labels: dict, iso2: str, facts: dict) -> list:
    """One block per source (each paper by its title), its statuses highest first,
    each with the places it names (not the country itself) and its fact ids."""
    from core.fact_memory.views import STATUS_PRIORITY, shown_as
    from core.services.gazetteer import country_iso2
    groups: dict = {}
    for s in statements:
        who = f"Paper · {labels.get(s['source_id'], s['source_id'])}" if s["source"] == "Papers" else shown_as(s["source"])
        g = groups.setdefault(who, {}).setdefault(s["status"], {"places": [], "fact_ids": []})
        if s["place"] and country_iso2(s["place"]) != iso2 and s["place"] not in g["places"]:
            g["places"].append(s["place"])
        g["fact_ids"] += [f for f in s["fact_ids"] if f not in g["fact_ids"]]
    blocks = []
    for who, by_status in sorted(groups.items()):
        rows = []
        for status, g in sorted(by_status.items(), key=lambda kv: -STATUS_PRIORITY[kv[0]]):
            places = " · ".join(g["places"][:3]) + (f" · +{len(g['places']) - 3} more" if len(g["places"]) > 3 else "")
            rows.append(ui.div(_status_chip(status), ui.span(places, class_="gias-muted small") if places else None,
                               _source_chips(g["fact_ids"], facts, status), class_="gias-statement"))
        blocks.append(ui.div(ui.div(who, class_="gias-source-name", title=who), *rows, class_="gias-source-block"))
    return blocks


def country_button(uid: str, iso2: str, name: str):
    """A country name that shows the country in the map's panel, as a click on the map does."""
    return ui.tags.button(name, type="button", class_="btn btn-link btn-sm p-0 text-start",
                          onclick=f"giasShowCountry({json.dumps(uid)}, {json.dumps(iso2)})",
                          aria_label=f"Show what each source says about {name}")


def where_tables_ui(summary: dict | None):
    """Under the map (#262, Sam's pick from #258): one tabbed table instead of the EU chips,
    "Countries by who reports them", the EU table and the closed conflict / seas lists.
    Nothing dropped, only combined; a country row shows it in the map's panel."""
    if not summary:
        return None
    from core.services.gazetteer import country_name
    from shiny_app.insights import member_states_ui  # insights imports this module
    uid, ms = summary["uid"], summary["member_states"]
    who = {"both": "databases and papers", "databases only": "databases", "literature only": "papers"}

    def reported(r):
        n = [f"{r['n_database_sources']} database{'s' if r['n_database_sources'] != 1 else ''}"] if r["n_database_sources"] else []
        n += [f"{r['n_papers']} paper{'s' if r['n_papers'] != 1 else ''}"] if r["n_papers"] else []
        return " and ".join(n) or who[r["reported_by"]]

    status = summary["statuses"]
    countries = sorted(summary["countries"], key=lambda r: country_name(r["iso2"]))
    rows = [(country_button(uid, r["iso2"], country_name(r["iso2"])),
             _status_chip(status[r["iso2"]]) if r["iso2"] in status else "Reported in literature",
             summary["details"].get(r["iso2"], "—"),
             " · ".join(f"{src} {y}" for src, y in sorted(summary["first_years"].get(r["iso2"], {}).items(),
                                                       key=lambda x: (x[1], x[0]))) or "—",
             reported(r)) for r in countries]
    conflicts = [(country_button(uid, iso2, name), detail) for iso2, name, detail in summary["conflicts"]]
    tabs = [
        ui.nav_panel(f"EU Member States ({len(ms['eu'])})", member_states_ui(ms, uid)),
        ui.nav_panel(f"All countries ({len(rows)})",
                     _table(("Country", "Status", "What each source says", "First dated", "Reported by"), rows)
                     if rows else ui.p("No source names a country.", class_="gias-muted small")),
        ui.nav_panel(f"Conflicts ({len(conflicts)})",
                     ui.div(ui.p("Native in one source, introduced in another; drawn brown on the map.",
                                 class_="gias-muted small mb-1"), _table(("Country", "What each source says"), conflicts))
                     if conflicts else ui.p("No source contradicts another.", class_="gias-muted small")),
        ui.nav_panel(f"Seas & regions ({len(summary['unmapped'])})",
                     ui.div(ui.p("Records naming a sea, river or region with no single country: listed, not dropped.",
                                 class_="gias-muted small mb-1"), _table(("Place", "Status", "Source"), summary["unmapped"]))
                     if summary["unmapped"] else ui.p("Every record names a country.", class_="gias-muted small")),
    ]
    return ui.div(ui.navset_underline(*tabs), class_="gias-where-tables")


def _table(headers: tuple, rows: list[tuple]):
    return ui.div(ui.tags.table(
        ui.tags.thead(ui.tags.tr(*[ui.tags.th(h) for h in headers])),
        ui.tags.tbody(*[ui.tags.tr(*[ui.tags.td(c) for c in row]) for row in rows]),
        class_="table table-sm",
    ), class_="table-responsive")


# ── Topics ──────────────────────────────────────────────────────────────────

def value_text(value, cut: int = 80) -> str:
    """One fact value as one readable line (values are str, number, list or dict).
    In a record (dict) each value is cut at `cut` characters and a long list is
    counted, so one record stays one line (#261); the whole record opens from the
    fact window and sits in the evidence package."""
    if isinstance(value, dict):
        parts = []
        for k, v in value.items():
            if v in (None, "", []):
                continue
            text = (f"{len(v)} items" if isinstance(v, list) and len(v) > 3
                    else "…" if isinstance(v, dict) else value_text(v, cut))
            parts.append(f"{humanize_field_name(str(k))}: {text if len(text) <= cut else text[:cut - 1].rstrip() + '…'}")
        return "; ".join(parts)
    if isinstance(value, list):
        return ", ".join(value_text(v, cut) for v in value)
    return str(value)


def topic_keys(fields: dict, custom_topics: list[str]) -> list[str]:
    """Registry topics in registry order, then other data categories, then custom
    research topics."""
    registry = [k for k in StandardTopicRegistry.get_all_topic_keys() if k not in NOT_TOPICS]
    extra = sorted(k for k in fields if k not in registry and k not in NOT_TOPICS)
    return registry + extra + [t for t in custom_topics if t not in registry and t not in extra]


def topic_card(key: str, counts: tuple, n_tagged: int = 0, note: dict | None = None):
    """A stat tile: the whole tile opens the topic's records; facts in large
    type (each fact counted once, under its own topic), sources below, plus
    how many facts from other topics this chapter also shows (#58). A topic with
    no facts of its own but a `note` (Species Interactions, #259) shows that count."""
    points, sources = counts
    description = StandardTopicRegistry.get_short_descriptions().get(key)
    shown, unit = (points, " facts") if points else (note["n"], f" {note['unit']}") if note else (0, "")
    meta = (f"{sources} source{'s' if sources != 1 else ''}" if points
            else f"from {note['papers']} paper{'s' if note['papers'] != 1 else ''}, in other topics' passages" if note
            else "No data yet. Run Deep research.")
    tile = ui.tags.button(
        ui.div(topic_label(key), class_="gias-tile-label"),
        ui.div(str(shown) if shown else "—", ui.span(unit, class_="gias-tile-unit"), class_="gias-tile-value"),
        ui.div(meta, class_="gias-tile-meta"),
        ui.div(f"+{n_tagged} from other topics", class_="gias-tile-meta") if n_tagged else None,
        type="button", class_="gias-topic-tile" + ("" if shown else " is-empty"),
        onclick=set_input_js("inspect_topic", key), aria_label=f"Open {topic_label(key)} records",
    )
    return ui.tooltip(tile, description, placement="top") if description else tile


def topic_modal(key: str, topic_data: dict, tagged: dict | None = None, lead=None):
    """`lead` first: the topic's own charts and tables (#261, #258 P4). Then every
    record, by field, one readable line each, and the facts filed under other topics
    that this chapter also shows (#58): closed under the views, open without them."""
    n = sum(map(len, topic_data.values())) + sum(map(len, (tagged or {}).values()))
    records = _field_lists(topic_data)
    if tagged:
        records += [ui.h5("Also relevant here", class_="mt-3"),
                    ui.p("Facts filed under another topic that also say something about this one.",
                         class_="gias-muted small"),
                    *_field_lists(tagged, show_topic=True)]
    body = [lead] if lead is not None else []
    if n:
        body.append(ui.tags.details(ui.tags.summary(f"Every record ({n})"),
                                    ui.p("Each record as its source gave it; the report cites them.",
                                         class_="gias-muted small mt-2"), *records,
                                    open=lead is None, class_="mt-3"))
    elif lead is None:
        body.append(ui.p("No data collected for this topic yet. Run deep research to fill it."))
    return ui.modal(*body, title=topic_label(key), size="xl", easy_close=True)


def _field_lists(topic_data: dict, show_topic: bool = False) -> list:
    out = []
    for name, values in topic_data.items():
        out.append(ui.h5(humanize_field_name(name)))
        out.append(ui.tags.ul(*[ui.tags.li(value_text(e["value"]), ui.span(
            f" — {e['source']}" + (f" · {topic_label(e['topic'])}" if show_topic else "")
            # The verifier removed it, the user kept it anyway (#194).
            + (f" · kept by you (verifier: {removal_reason_text(e['restored_reason'])})" if e.get("restored_reason") else "")
            + (" · tag added by you" if e.get("user_tag") else ""),  # #196
            class_="text-muted"))
            for e in values]))
    return out


# ── Sources and CABI ────────────────────────────────────────────────────────

def sources_ui(ext: dict, cabi):
    """The databases searched, with links per name variant; CABI in the footer."""
    metrics, links = ext["metrics"], ext["links"]
    n = metrics.get("synonyms_searched", 0)
    by_db: dict[str, list] = {}
    for link in links:
        by_db.setdefault(link["database"], []).append(link)
    rows = []
    for db in metrics.get("sources_with_data", []):
        colour = source_colour(db)  # the charts' and chips' colour (#255); text stays ink for contrast
        buttons = []
        for link in by_db.get(db, []):
            buttons.append(ui.tags.a(ui.em(link["species_name"]), href=link["url"], target="_blank", rel="noopener",
                                     class_="gias-db-link", style=f"border-color:{colour};"))
            if link.get("introduced_url"):
                buttons.append(ui.tags.a("introduced ", shell.icon("external", 12), href=link["introduced_url"], target="_blank", rel="noopener",
                                         class_="gias-db-link", style=f"border-color:{colour};",
                                         title="WRiMS introduced-register page"))
        rows.append(ui.div(ui.strong(ui.span("\u25cf", style=f"color:{colour};"), f" {db}:", class_="gias-db-name"),
                           *(buttons or [ui.span("data found · no direct link", class_="gias-muted fst-italic")]),
                           class_="d-flex flex-wrap align-items-center gap-1 mb-1"))
    for db in metrics.get("sources_no_data", []):
        state = "switched off (left out here; nothing deleted)" if db in ext.get("switched_off", []) else "no data"
        rows.append(ui.div(ui.strong(f"{db}:", class_="gias-db-name gias-muted"), ui.span(state, class_="gias-muted fst-italic"), class_="mb-1"))
    return ui.card(
        ui.card_header(ui.span("Sources · searched ", ui.strong(str(n)), f" name {'variant' if n == 1 else 'variants'} ",
                               shell.help_icon(", ".join(metrics.get("synonym_list", [])) or "No variants"))),
        *rows,
        ui.card_footer(cabi),
    )


def cabi_ui(urls: list[str], error: str | None):
    if error:
        action = ui.span("Could not load the CABI Compendium link.", class_="text-warning small")
    elif urls:
        action = ui.div(*[ui.tags.a("Open datasheet ", shell.icon("external", 14), href=url, target="_blank", rel="noopener noreferrer", class_="btn btn-primary btn-sm")
                          for url in urls], class_="d-flex flex-wrap gap-2")
    else:
        action = ui.span("No CABI Compendium datasheet found for this scientific name.", class_="gias-muted small")
    return ui.div(ui.div(ui.strong("CABI Invasive Species Compendium"), ui.span(" · peer-reviewed datasheet", class_="gias-muted")),
                  action, class_="d-flex flex-wrap align-items-center justify-content-between gap-2")

# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Knowledge base view (#105): everything collected about the species, read-only.

Layout and content follow the Streamlit knowledge base (wiki: Shiny Flow Map):
taxonomic identity with name variants and conflict highlighting, common names
by language, distribution maps with EU presence and the conflict / unmapped
lists, topic cards with a record modal, the sources panel and the CABI
Compendium link. `extras()` gathers the slower data in one worker-thread call;
the rest are UI builders.
"""

import base64
from pathlib import Path

from shiny import ui

from core.dashboard.dashboard_tools import get_all_database_links_with_species
from core.dashboard.overview_metrics import compute_overview_metrics
from core.registries.topic_registry import StandardTopicRegistry
from frontend.ui_components.field_structure import humanize_field_name
from frontend.utils.conflict_detection import (
    collect_name_variants,
    collect_rank_values_from_sources,
    merge_related_fields,
)
from frontend.utils.vernacular_utils import group_common_names
from shiny_app.jobs import ACTIVE
from shiny_app.research_service import topic_label
from shiny_app import shell
from shiny_app.shell import set_input_js

# Categories the Streamlit knowledge base leaves out of the topic grid.
NOT_TOPICS = ("taxonomic_identity", "data_metadata", "needs_review")
RANKS = ["genus", "family", "order", "class", "phylum", "kingdom"]
_DB_COLORS = {"GBIF": "#4A90A4", "WRiMS": "#006BA6", "IUCN": "#22c55e", "EASIN": "#9333ea",
              "AquaNIS": "#0891b2", "CABI": "#5c8a00"}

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
    """Country statuses, EU presence, caption and the conflict / unmapped lists.

    From the fact memory (`views.country_statuses`), the same answer as the map
    and Insights (#111). Colours and caption text still come from the Streamlit
    map module, which the report's map renderer uses too."""
    from core.fact_memory import load_memory
    from core.fact_memory.views import country_statuses, status_details
    from core.utils.session_context import get_session_cache_base
    from frontend.ui_components.distribution_map import (
        COLOR_MAP,
        EU_COUNTRIES_ISO2,
        SHORT_LABELS,
        _build_map_caption,
        _iso2_to_name,
    )
    cs = country_statuses(load_memory(get_session_cache_base(create=False), universal_id))
    statuses = cs["statuses"]
    if not statuses and not cs["unmapped"]:
        return None
    details = status_details(cs["per_country"], SHORT_LABELS)
    order = {"INTRODUCED": 0, "CONFLICT": 1, "UNCERTAIN": 2, "NATIVE": 3}
    eu = sorted(((iso2, s) for iso2, s in statuses.items() if iso2 in EU_COUNTRIES_ISO2), key=lambda x: (order.get(x[1], 9), x[0]))
    return {
        "eu": [(iso2, COLOR_MAP.get(status, "#999")) for iso2, status in eu],
        "caption": _build_map_caption(statuses, cs["is_part_native"], len(cs["unmapped"])),
        "conflicts": [(_iso2_to_name(iso2), details.get(iso2, "")) for iso2 in sorted(
            (i for i, s in statuses.items() if s == "CONFLICT"), key=_iso2_to_name)],
        "unmapped": [(u["locality"], SHORT_LABELS.get(u["status"], u["status"]), u["source"]) for u in cs["unmapped"]],
    }


def extras(species_name: str, universal_id: str, fields: dict, sources: list, synonyms: list) -> dict:
    """Everything beyond the categorized data, from local files: identity
    variants and conflicts, distribution summary, source metrics and links."""
    identity = fields.get("taxonomic_identity") or {}
    accepted, names = collect_name_variants(identity, accepted_name=species_name)
    variants = [v for v in names.get("conflict_list", [])
                if isinstance(v.get("value"), str) and v["value"].strip().lower() != (accepted or "").strip().lower()]
    return {
        "variants": variants,
        "ranks": {rank: collect_rank_values_from_sources(identity, rank) for rank in RANKS},
        "authority": merge_related_fields(identity, ["authority", "authorship"]),
        "distribution": distribution_summary(universal_id),
        "metrics": compute_overview_metrics(fields, synonyms, sources),
        "links": get_all_database_links_with_species(universal_id),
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

def map_ui(view, summary: dict | None):
    """World / Europe maps in one card (enlargeable); EU presence and the
    summary line in its footer. view = (status, error, png paths)."""
    status, error, files = view
    if not files:
        if status in ACTIVE:
            return ui.card(ui.card_header("Distribution & status"), ui.p("Rendering the distribution map… (10–40 s, once per species)"))
        if status == "failed":
            return ui.p(f"Distribution map failed: {error}", class_="text-danger")
        if status == "done":
            return ui.p("No distribution data to map.")
        return None  # not started yet; the next pass starts it
    panels = []
    for path in files:
        extent = path.rsplit("_", 1)[-1].removesuffix(".png")
        data = base64.b64encode(Path(path).read_bytes()).decode()
        panels.append(ui.nav_panel(extent.title(), ui.img(src=f"data:image/png;base64,{data}", alt=f"{extent} distribution map",
                                                          class_="gias-map")))
    footer = None
    if summary:
        footer = ui.div(
            ui.div(
                ui.span(f"EU presence · {len(summary['eu'])}", class_="gias-eyebrow-sm me-2"),
                *[ui.span(ui.span(class_="gias-dot", style=f"background:{colour};"),
                          "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in iso2), f" {iso2}", class_="gias-eu-chip")
                  for iso2, colour in summary["eu"]],
                class_="d-flex flex-wrap align-items-center gap-1 mb-1",
            ) if summary["eu"] else None,
            ui.div(summary["caption"], " ", shell.help_icon(
                "Map shows occurrences GIAS found across sources — absence from a country does not confirm absence; "
                "this species may have spread further."), class_="gias-muted small"),
        )
    return ui.navset_card_underline(*panels, title="Distribution & status", full_screen=True, footer=footer)


def distribution_details_ui(summary: dict | None):
    """The conflicting-countries and marine-localities lists, collapsed."""
    if not summary:
        return None
    panels = []
    if summary["conflicts"]:
        panels.append(ui.accordion_panel(
            f"⚠ Conflicting distribution data ({len(summary['conflicts'])})",
            ui.p("Sources disagree on whether the species is native or introduced in these countries. "
                 "The map shows them in a distinct colour rather than picking a winner.", class_="small"),
            _table(("Country", "Sources"), summary["conflicts"]),
        ))
    if summary["unmapped"]:
        panels.append(ui.accordion_panel(
            f"Seas, rivers and regions ({len(summary['unmapped'])})",
            ui.p("These records name a sea, river, continent or region with no single country, so they can't fill a "
                 "country polygon — listed here rather than dropped.", class_="small"),
            _table(("Locality", "Status", "Source"), summary["unmapped"]),
        ))
    return ui.accordion(*panels, open=False, multiple=True, class_="mt-2") if panels else None


def _table(headers: tuple, rows: list[tuple]):
    return ui.tags.table(
        ui.tags.thead(ui.tags.tr(*[ui.tags.th(h) for h in headers])),
        ui.tags.tbody(*[ui.tags.tr(*[ui.tags.td(c) for c in row]) for row in rows]),
        class_="table table-sm",
    )


# ── Topics ──────────────────────────────────────────────────────────────────

def value_text(value) -> str:
    """One categorized value as plain text (values are str, number, list or dict)."""
    if isinstance(value, dict):
        return "; ".join(f"{humanize_field_name(str(k))}: {value_text(v)}" for k, v in value.items() if v not in (None, "", []))
    if isinstance(value, list):
        return ", ".join(value_text(v) for v in value)
    return str(value)


def topic_keys(categorized_fields: dict, custom_topics: list[str]) -> list[str]:
    """Registry topics in registry order, then other data categories, then custom
    research topics (Streamlit KB order)."""
    registry = [k for k in StandardTopicRegistry.get_all_topic_keys() if k not in NOT_TOPICS]
    extra = sorted(k for k in categorized_fields if k not in registry and k not in NOT_TOPICS)
    return registry + extra + [t for t in custom_topics if t not in registry and t not in extra]


def topic_card(key: str, counts: tuple, n_tagged: int = 0):
    """A stat tile: the whole tile opens the topic's records; facts in large
    type (each fact counted once, under its own topic), sources below, plus
    how many facts from other topics this chapter also shows (#58)."""
    points, sources = counts
    description = StandardTopicRegistry.get_short_descriptions().get(key)
    tile = ui.tags.button(
        ui.div(topic_label(key), class_="gias-tile-label"),
        ui.div(str(points) if points else "—", ui.span(" facts" if points else "", class_="gias-tile-unit"), class_="gias-tile-value"),
        ui.div(f"{sources} source{'s' if sources != 1 else ''}" if points else "No data yet. Run Deep research.", class_="gias-tile-meta"),
        ui.div(f"+{n_tagged} from other topics", class_="gias-tile-meta") if n_tagged else None,
        type="button", class_="gias-topic-tile" + ("" if points else " is-empty"),
        onclick=set_input_js("inspect_topic", key), aria_label=f"Open {topic_label(key)} records",
    )
    return ui.tooltip(tile, description, placement="top") if description else tile


def topic_modal(key: str, topic_data: dict, tagged: dict | None = None):
    """The topic's facts by field, then the facts filed under other topics that
    this chapter also shows (a country named in a pathways passage, #58)."""
    body = [ui.p("Collected facts — quick overview only. The Report page structures and cites this data.")]
    if not topic_data and not tagged:
        body.append(ui.p("No data collected for this topic yet. Run deep research to fill it."))
    body += _field_lists(topic_data)
    if tagged:
        body.append(ui.h4("Also relevant here", class_="mt-4"))
        body.append(ui.p("Facts filed under another topic that also say something about this one.", class_="gias-muted small"))
        body += _field_lists(tagged, show_topic=True)
    return ui.modal(*body, title=topic_label(key), size="xl", easy_close=True)


def _field_lists(topic_data: dict, show_topic: bool = False) -> list:
    out = []
    for name, values in topic_data.items():
        out.append(ui.h5(humanize_field_name(name)))
        out.append(ui.tags.ul(*[ui.tags.li(value_text(e["value"]), ui.span(
            f" — {e['source']}" + (f" · {topic_label(e['topic'])}" if show_topic else ""), class_="text-muted"))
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
        colour = _DB_COLORS.get(db, "#6b7280")
        buttons = []
        for link in by_db.get(db, []):
            buttons.append(ui.tags.a(ui.em(link["species_name"]), href=link["url"], target="_blank", rel="noopener",
                                     class_="gias-db-link", style=f"border-color:{colour};color:{colour};"))
            if link.get("introduced_url"):
                buttons.append(ui.tags.a("introduced ", shell.icon("external", 12), href=link["introduced_url"], target="_blank", rel="noopener",
                                         class_="gias-db-link", style=f"background:{colour};border-color:{colour};color:#fff;",
                                         title="WRiMS introduced-register page"))
        rows.append(ui.div(ui.strong(f"{db}:", class_="gias-db-name", style=f"color:{colour};"),
                           *(buttons or [ui.span("data found · no direct link", class_="gias-muted fst-italic")]),
                           class_="d-flex flex-wrap align-items-center gap-1 mb-1"))
    for db in metrics.get("sources_no_data", []):
        rows.append(ui.div(ui.strong(f"{db}:", class_="gias-db-name gias-muted"), ui.span("no data", class_="gias-muted fst-italic"), class_="mb-1"))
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

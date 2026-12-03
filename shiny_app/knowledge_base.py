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

from core.cache_layer.categorized_data_helpers import (
    MAP_HELPER_FIELDS,
    count_topic_stats,
    get_all_values_with_sources,
)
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

def distribution_summary(categorized_fields: dict) -> dict | None:
    """Country statuses, EU presence, caption and the conflict / unmapped lists.

    The status logic still lives in the Streamlit map component, which the
    report's map renderer imports too (#101 moves it to the backend)."""
    from frontend.ui_components.distribution_map import (
        COLOR_MAP,
        EU_COUNTRIES_ISO2,
        SHORT_LABELS,
        _build_map_caption,
        _extract_bool_field,
        _iso2_to_name,
        _labeled_status_dicts,
        collect_country_statuses,
        extract_unmapped_localities,
        resolve_country_statuses,
    )
    data = categorized_fields.get("distribution_and_status") or {}
    if not data:
        return None
    statuses, details = resolve_country_statuses(collect_country_statuses(_labeled_status_dicts(data)))
    unmapped = extract_unmapped_localities(data)
    order = {"INTRODUCED": 0, "CONFLICT": 1, "UNCERTAIN": 2, "NATIVE": 3}
    eu = sorted(((iso2, s) for iso2, s in statuses.items() if iso2 in EU_COUNTRIES_ISO2), key=lambda x: (order.get(x[1], 9), x[0]))
    return {
        "eu": [(iso2, COLOR_MAP.get(status, "#999")) for iso2, status in eu],
        "caption": _build_map_caption(statuses, _extract_bool_field(data, "is_part_native"), len(unmapped)),
        "conflicts": [(_iso2_to_name(iso2), details.get(iso2, "")) for iso2 in sorted(
            (i for i, s in statuses.items() if s == "CONFLICT"), key=_iso2_to_name)],
        "unmapped": [(u["locality"], SHORT_LABELS.get(u["status"], u["status"]), u["source"])
                     for u in sorted(unmapped, key=lambda u: u["locality"])],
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
        "distribution": distribution_summary(fields),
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


def _conflict_rows(result: dict, italic: bool = True):
    return [ui.div(ui.span(e["value"], class_="fst-italic" if italic else None),
                   ui.span(f" • {', '.join(e['sources'])}", class_="gias-muted"), class_="gias-conflict-row")
            for e in result.get("conflict_list", [])]


def _classification(ext: dict):
    parts = []
    if ext["variants"]:
        parts.append(ui.div(f"Name variants · {len(ext['variants'])}", class_="gias-eyebrow-sm"))
        parts += [ui.div(ui.em(v["value"]), *_chips(v["sources"]), class_="gias-variant") for v in ext["variants"]]
        parts.append(ui.hr(class_="my-2"))
    parts.append(ui.div("Classification", class_="gias-eyebrow-sm"))
    for rank in RANKS:
        result = ext["ranks"][rank]
        if result.get("has_conflict"):
            parts.append(ui.div(ui.strong(f"{rank.capitalize()}: "), ui.span("⚠ Conflicting values", class_="gias-warn")))
            parts += _conflict_rows(result)
        else:
            parts.append(ui.div(ui.strong(f"{rank.capitalize()}: "), ui.em(result.get("primary_value") or "Unknown")))
    authority = ext["authority"]
    if authority.get("primary_value"):
        if authority.get("has_conflict"):
            parts.append(ui.div(ui.strong("Authority: "), ui.span("⚠ Conflicting values", class_="gias-warn"), class_="mt-2"))
            parts += _conflict_rows(authority, italic=False)
        else:
            parts.append(ui.div(ui.strong("Authority: "), authority["primary_value"], class_="mt-2"))
    return ui.div(ui.div("↕ scroll to explore", class_="gias-scroll-hint"), *parts, class_="gias-scroll")


def _common_names(tax_data: dict, identity: dict):
    rows = group_common_names(tax_data, identity)
    body = [ui.div(f"{flag} ", ui.strong(language), " ", ui.span(" · ".join(names), class_="gias-muted"), class_="mb-1")
            for language, flag, names in rows] or [ui.span("No common names found", class_="gias-muted")]
    return ui.div(ui.div("Common names", class_="gias-eyebrow-sm gias-sticky"), ui.div("↕ scroll to explore", class_="gias-scroll-hint"),
                  *body, class_="gias-scroll")


def identity_ui(species_name: str, tax_data: dict, image_url: str | None, fields: dict, ext: dict):
    return ui.card(
        ui.card_header("Taxonomic identity"),
        ui.layout_columns(
            ui.img(src=image_url, alt=species_name, class_="gias-species-photo") if image_url
            else ui.div("No image available", class_="gias-no-image"),
            _classification(ext),
            _common_names(tax_data, fields.get("taxonomic_identity") or {}),
            col_widths={"sm": (12, 12, 12), "lg": (3, 5, 4)},
        ),
    )


# ── Distribution ────────────────────────────────────────────────────────────

def map_ui(view):
    """view = (status, error, png paths) of the selected species' map."""
    status, error, files = view
    if files:
        panels = []
        for path in files:
            extent = path.rsplit("_", 1)[-1].removesuffix(".png")
            data = base64.b64encode(Path(path).read_bytes()).decode()
            panels.append(ui.nav_panel(extent.title(), ui.img(src=f"data:image/png;base64,{data}", alt=f"{extent} distribution map",
                                                              style="width:100%;height:auto;")))
        return ui.navset_card_tab(*panels, title="Distribution & status")
    if status in ACTIVE:
        return ui.p("Rendering the distribution map… (10–40 s, once per species)")
    if status == "failed":
        return ui.p(f"Distribution map failed: {error}", class_="text-danger")
    if status == "done":
        return ui.p("No distribution data to map.")
    return None  # not started yet; the next pass starts it


def distribution_details_ui(summary: dict | None):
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
            f"🌊 Marine / unmapped localities ({len(summary['unmapped'])})",
            ui.p("These records name a sea or open ocean with no single sovereign country, so they can't fill a "
                 "country polygon — listed here rather than dropped.", class_="small"),
            _table(("Locality", "Status", "Source"), summary["unmapped"]),
        ))
    return ui.div(
        ui.div(
            ui.div(f"EU presence · {len(summary['eu'])} countries", class_="gias-eyebrow-sm"),
            ui.div(*[ui.span(ui.span(class_="gias-dot", style=f"background:{colour};"),
                             "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in iso2), f" {iso2}", class_="gias-eu-chip")
                     for iso2, colour in summary["eu"]], class_="d-flex flex-wrap gap-1"),
            class_="mb-2",
        ) if summary["eu"] else None,
        ui.p(summary["caption"], class_="gias-muted small mb-1"),
        ui.p("⚠ Map shows occurrences GIAS found across sources — absence from a country does not confirm absence; "
             "this species may have spread further.", class_="gias-muted small"),
        ui.accordion(*panels, open=False) if panels else None,
        class_="mt-2",
    )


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


def topic_card(key: str, topic_data: dict):
    points, sources = count_topic_stats(topic_data)
    summary = f"{points} data points · {sources} sources" if points else "no data yet — run deep research to fill this topic"
    return ui.card(
        ui.strong(topic_label(key)),
        ui.p(summary, class_="gias-muted mb-2"),
        ui.tags.button("↗ inspect", type="button", class_="btn btn-outline-primary btn-sm",
                       onclick=set_input_js("inspect_topic", key)),
        class_="gias-topic-card",
    )


def topic_modal(key: str, topic_data: dict):
    fields = [(name, values) for name, values in topic_data.items() if values and name not in MAP_HELPER_FIELDS]
    body = [ui.p("Raw collected records — quick overview only. The Report page structures, deduplicates and cites this data.")]
    if not fields:
        body.append(ui.p("No data collected for this topic yet. Run deep research to fill it."))
    for name, values in fields:
        body.append(ui.h5(humanize_field_name(name)))
        body.append(ui.tags.ul(*[ui.tags.li(value_text(e["value"]), ui.span(f" — {e['source']}", class_="text-muted"))
                                 for e in get_all_values_with_sources(values)]))
    return ui.modal(*body, title=topic_label(key), size="xl", easy_close=True)


# ── Sources and CABI ────────────────────────────────────────────────────────

def sources_ui(ext: dict):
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
                buttons.append(ui.tags.a("introduced ↗", href=link["introduced_url"], target="_blank", rel="noopener",
                                         class_="gias-db-link", style=f"background:{colour};border-color:{colour};color:#fff;",
                                         title="WRiMS introduced-register page"))
        rows.append(ui.div(ui.strong(f"{db}:", class_="gias-db-name", style=f"color:{colour};"),
                           *(buttons or [ui.span("data found · no direct link", class_="gias-muted fst-italic")]),
                           class_="d-flex flex-wrap align-items-center gap-1 mb-1"))
    for db in metrics.get("sources_no_data", []):
        rows.append(ui.div(ui.strong(f"{db}:", class_="gias-db-name gias-muted"), ui.span("no data", class_="gias-muted fst-italic"), class_="mb-1"))
    return ui.card(
        ui.card_header("Sources"),
        ui.p("Searched ", ui.strong(str(n)), f" name {'variant' if n == 1 else 'variants'}",
             title=", ".join(metrics.get("synonym_list", []))),
        *rows,
    )


def cabi_ui(urls: list[str], error: str | None):
    if error:
        action = ui.p("Could not load the CABI Compendium link.", class_="text-warning small mb-0")
    elif urls:
        action = ui.div(*[ui.tags.a("Open Datasheet ↗", href=url, target="_blank", rel="noopener noreferrer", class_="btn btn-primary btn-sm")
                          for url in urls], class_="d-flex flex-wrap gap-2")
    else:
        action = ui.p("No CABI Compendium datasheet found for this scientific name.", class_="gias-muted small mb-0")
    return ui.div(
        ui.div(ui.strong("CABI Invasive Species Compendium"), ui.span(" Peer-reviewed datasheet", class_="gias-muted")),
        action,
        class_="gias-cabi",
    )

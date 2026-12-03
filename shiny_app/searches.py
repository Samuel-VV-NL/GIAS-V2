# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
"Your searches" (#105, accounts model A): the species searched in this workspace,
newest first, each reopenable with its knowledge base, research and report.

Read from what every search already leaves on disk, so it also lists searches
made before this list existed and in the Streamlit app:
  categorized_data/<universal_id>/manifest.json            species, time
  species_context/<universal_id>_species_resolution.json   input, name variants
  research_archive/<universal_id>.json                     that search's research
Once accounts exist (#76) the same list shows everything a user searched.
"""

import json
from pathlib import Path

from shiny import ui

from core.cache_layer.categorized_data_helpers import count_topic_stats, load_categorized_data_by_id
from shiny_app.shell import set_input_js


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _resolution(folder: Path, universal_id: str) -> dict:
    return _read(folder / "species_context" / f"{universal_id}_species_resolution.json")


def selection_for(folder: Path, universal_id: str) -> dict:
    """The workspace-state fields that make a past search the current one."""
    manifest = _read(folder / "categorized_data" / universal_id / "manifest.json")
    resolution = _resolution(folder, universal_id)
    return {
        "universal_id": universal_id,
        "selected_species": resolution.get("corrected_name") or manifest.get("species_name"),
        "original_query": resolution.get("original_input", ""),
        "gbif_key": resolution.get("gbif_key"),
        "synonyms_searched": resolution.get("synonym_list", []),
        "synonym_sources_failed": resolution.get("synonym_sources_failed", []),
    }


def list_searches(folder: Path, current_uid: str | None, research_state: dict, reports: dict) -> list[dict]:
    """One row per search, newest first. Runs inside the workspace (file reads)."""
    rows = []
    for manifest_path in (folder / "categorized_data").glob("*/manifest.json"):
        manifest = _read(manifest_path)
        uid = manifest.get("universal_id") or manifest_path.parent.name
        data = load_categorized_data_by_id(uid, folder / "categorized_data") or {}
        facts = sum(count_topic_stats(topic)[0] for topic in (data.get("categorized_fields") or {}).values()
                    if isinstance(topic, dict))
        research = research_state if uid == current_uid else _read(folder / "research_archive" / f"{uid}.json")
        merged = sum(1 for s in (research.get("all_sources") or {}).values() if s.get("merged"))
        rows.append({
            "universal_id": uid,
            "species": _resolution(folder, uid).get("corrected_name") or manifest.get("species_name") or uid,
            "query": _resolution(folder, uid).get("original_input", ""),
            "searched_at": manifest.get("timestamp", ""),
            "facts": facts,
            "merged": merged,
            "report": uid in reports,
            "current": uid == current_uid,
        })
    return sorted(rows, key=lambda r: r["searched_at"], reverse=True)


def searches_ui(rows: list[dict], silhouettes: dict[str, str | None]):
    if not rows:
        return None
    cards = []
    for row in rows:
        when = row["searched_at"][:16].replace("T", " ") if row["searched_at"] else ""
        query = row["query"] if row["query"] and row["query"].lower() != row["species"].lower() else ""
        badges = [
            ui.span(f"{row['facts']} facts", class_="badge rounded-pill text-bg-light border fw-normal"),
            ui.span(f"{row['merged']} paper{'s' if row['merged'] != 1 else ''} merged", class_="badge rounded-pill text-bg-light border fw-normal")
            if row["merged"] else None,
            ui.span("report ✓", class_="badge rounded-pill text-bg-success fw-normal") if row["report"] else None,
        ]
        action = (ui.span("open now", class_="badge text-bg-primary fw-normal") if row["current"] else
                  ui.tags.button("Open", type="button", class_="btn btn-sm btn-outline-primary",
                                 onclick=set_input_js("open_search", row["universal_id"])))
        silhouette = silhouettes.get(row["species"])
        cards.append(ui.div(
            ui.img(src=silhouette, alt="", class_="gias-search-icon") if silhouette else ui.div(class_="gias-search-icon"),
            ui.div(
                ui.div(ui.em(row["species"], class_="gias-search-name")),
                ui.div(when + (f" · you typed “{query}”" if query else ""), class_="gias-muted small"),
                ui.div(*badges, class_="d-flex flex-wrap gap-1 mt-1"),
                class_="flex-grow-1", style="min-width:0;",
            ),
            action,
            class_="gias-search-row" + (" is-current" if row["current"] else ""),
        ))
    return ui.div(
        ui.div("Your searches", class_="gias-eyebrow"),
        ui.div(*cards, class_="gias-search-list"),
        class_="gias-your-searches",
    )

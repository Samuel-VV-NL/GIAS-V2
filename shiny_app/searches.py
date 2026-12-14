# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
"Your searches" (#105, accounts model A): the species searched in this workspace,
newest first, each reopenable with its knowledge base, research and report.

Read from what every search already leaves on disk, so it also lists searches
made before this list existed:
  species_context/<universal_id>_species_resolution.json   species, input, name variants
  raw_api_data/<universal_id>/_search_done.json            the search finished
  <universal_id> itself                                    time (it starts with YYYYMMDD_HHMMSS)
  research_archive/<universal_id>.json                     that search's research
Once accounts exist (#76) the same list shows everything a user searched.
"""

import glob
import json
import re
import shutil
from datetime import datetime
from pathlib import Path

from shiny import ui

from core.cache_layer.raw_data_store import SEARCH_DONE_FILE
from core.fact_memory import load_memory, views
from shiny_app.shell import section_title, set_input_js


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_RESOLUTION_SUFFIX = "_species_resolution.json"
_ID_TIME = re.compile(r"^(\d{8}_\d{6})_")


def _resolution_path(folder: Path, universal_id: str) -> Path:
    return folder / "species_context" / f"{universal_id}{_RESOLUTION_SUFFIX}"


def _resolution(folder: Path, universal_id: str) -> dict:
    return _read(_resolution_path(folder, universal_id))


def _searched_at(universal_id: str) -> str:
    """ISO time the search started, from the id's timestamp prefix ("" when it has none)."""
    m = _ID_TIME.match(universal_id)
    return datetime.strptime(m.group(1), "%Y%m%d_%H%M%S").isoformat() if m else ""


def is_plain_id(universal_id) -> bool:
    """True for an id that is a plain folder name, never a path such as "../../etc".

    Ids become folder names under the workspace, so one that is not plain would
    read and write outside it."""
    return (isinstance(universal_id, str) and universal_id not in ("", ".", "..")
            and Path(universal_id).name == universal_id)


def is_search(folder: Path, universal_id) -> bool:
    """True if universal_id (sent by the browser) names one of this workspace's searches."""
    if not (is_plain_id(universal_id) and _resolution_path(folder, universal_id).is_file()):
        return False
    return ((folder / "raw_api_data" / universal_id / SEARCH_DONE_FILE).is_file()
            # Searches finished before #148 left the categoriser's manifest instead.
            or (folder / "categorized_data" / universal_id / "manifest.json").is_file())


def selection_for(folder: Path, universal_id: str) -> dict:
    """The workspace-state fields that make a past search the current one."""
    resolution = _resolution(folder, universal_id)
    return {
        "universal_id": universal_id,
        "selected_species": resolution.get("corrected_name"),
        "original_query": resolution.get("original_input", ""),
        "gbif_key": resolution.get("gbif_key"),
        "synonyms_searched": resolution.get("synonym_list", []),
        "synonym_sources_failed": resolution.get("synonym_sources_failed", []),
    }


def delete_search(folder: Path, universal_id: str, report_files: list[str | None]) -> None:
    """Deletes a past search: everything in the workspace named by its id (raw data,
    topics, extractions, fact memory, research, species context) and its report files.

    Papers' PDFs and texts stay: they are filed by source, not by search."""
    if not is_plain_id(universal_id):
        return
    for sub in (p for p in folder.iterdir() if p.is_dir()):
        for path in [sub / universal_id, *sub.glob(glob.escape(universal_id) + "[._]*")]:
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
    for name in filter(None, report_files):
        (folder / "shiny_reports" / Path(name).name).unlink(missing_ok=True)


def list_searches(folder: Path, current_uid: str | None, research_state: dict, reports: dict) -> list[dict]:
    """One row per search, newest first. Runs inside the workspace (file reads)."""
    rows = []
    for path in (folder / "species_context").glob(f"*{_RESOLUTION_SUFFIX}"):
        uid = path.name[:-len(_RESOLUTION_SUFFIX)]
        if not is_search(folder, uid):
            continue  # still running, or the database search failed
        resolution = _read(path)
        memory = load_memory(folder, uid)
        facts = views.key_numbers(memory)["facts"]
        research = research_state if uid == current_uid else _read(folder / "research_archive" / f"{uid}.json")
        merged = sum(1 for s in (research.get("all_sources") or {}).values() if s.get("merged"))
        rows.append({
            "universal_id": uid,
            "species": resolution.get("corrected_name") or uid,
            "query": resolution.get("original_input", ""),
            "searched_at": _searched_at(uid),
            "facts": facts,
            "switched_off": memory.get("switched_off", []),  # #238: the count leaves them out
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
            ui.span(f"{row['facts']} facts" + "".join(f" · {db} off" for db in row.get("switched_off", [])),
                    class_="badge rounded-pill text-bg-light border fw-normal"),
            ui.span(f"{row['merged']} paper{'s' if row['merged'] != 1 else ''} merged", class_="badge rounded-pill text-bg-light border fw-normal")
            if row["merged"] else None,
            ui.span("report ✓", class_="badge rounded-pill text-bg-success fw-normal") if row["report"] else None,
        ]
        # The open search has no Delete: the app would be left showing nothing.
        confirm = json.dumps(f"Delete the {row['species']} search from {when}? "
                             "Its facts, research and report are removed. This cannot be undone.")
        action = (ui.span("open now", class_="badge text-bg-primary fw-normal",
                          title="Open another search to delete this one") if row["current"] else
                  ui.div(ui.tags.button("Open", type="button", class_="btn btn-sm btn-outline-primary",
                                        onclick=set_input_js("open_search", row["universal_id"])),
                         ui.tags.button("Delete", type="button", class_="btn btn-sm btn-outline-danger",
                                        onclick=f"if(confirm({confirm})){{{set_input_js('delete_search', row['universal_id'])}}}"),
                         class_="d-flex flex-wrap gap-1 justify-content-end"))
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
        section_title("Your searches"),
        ui.div(*cards, class_="gias-search-list"),
        class_="gias-your-searches",
    )


# Copies the workspace link; outside a secure context (plain http) the browser
# has no clipboard API, so the link is shown to copy by hand.
COPY_LINK_JS = (
    "const b=this;if(navigator.clipboard){navigator.clipboard.writeText(location.href).then(()=>{"
    "b.classList.add('is-done');setTimeout(()=>b.classList.remove('is-done'),2000);});}"
    "else{window.prompt('Copy your workspace link',location.href);}"
)
ACCOUNT_HELP = ("You are not signed in. This workspace lives in the link in your address bar: "
                "bookmark or copy it to come back to your searches. Sign-in with an account is coming.")


def account_ui(rows: list[dict], silhouettes: dict[str, str | None], limit: int = 3):
    """Sidebar account section: who you are (a guest workspace until #76) and your recent searches."""
    recent = []
    for row in rows[:limit]:
        silhouette = silhouettes.get(row["species"])
        # Date under the name: repeat searches of one species stay distinguishable.
        when = row["searched_at"][:16].replace("T", " ") if row["searched_at"] else ""
        content = (ui.img(src=silhouette, alt="", class_="gias-recent-icon") if silhouette
                   else ui.span(class_="gias-recent-icon"),
                   ui.span(ui.em(row["species"], class_="gias-recent-name"),
                           ui.span("open now" if row["current"] else when, class_="gias-recent-when"),
                           class_="gias-recent-text"))
        if row["current"]:
            recent.append(ui.div(*content, class_="gias-recent is-current", title="The search open now"))
        else:
            recent.append(ui.tags.button(*content, type="button", class_="gias-recent",
                                         title=f"Open {row['species']}",
                                         onclick=set_input_js("open_search", row["universal_id"])))
    all_searches = ui.tags.a(
        "See all searches", href="#", class_="gias-account-more",
        onclick=set_input_js("nav_to", "home")
        + "; setTimeout(()=>document.getElementById('your_searches')?.scrollIntoView({behavior:'smooth'}),300); return false;",
    )
    return ui.div(
        ui.div(
            ui.span("G", class_="gias-avatar", aria_hidden="true"),
            ui.div(ui.div("Guest", class_="gias-account-name"),
                   ui.div("Not signed in", class_="gias-account-sub"), style="min-width:0;"),
            ui.tooltip(ui.span("ⓘ", class_="gias-help", tabindex="0", aria_label="About your workspace"),
                       ACCOUNT_HELP, placement="right"),
            class_="gias-account-head",
        ),
        ui.tags.button(ui.span("Copy workspace link", class_="gias-copy-idle"),
                       ui.span("Link copied ✓", class_="gias-copy-done"),
                       type="button", class_="gias-copy-link", onclick=COPY_LINK_JS),
        ui.div("Recent searches", class_="gias-account-label"),
        ui.div(*recent, class_="gias-recent-list") if recent else ui.div("No searches yet.", class_="gias-account-sub"),
        all_searches if len(rows) > limit else None,
        class_="gias-account",
    )

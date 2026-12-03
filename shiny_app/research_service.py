# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Deep research service (#105): the research round as a workspace job.
Framework-neutral: no Shiny imports.

Ported from frontend/pages/research/extraction_process.py (run_research_round),
without its two problems: worker code mutating session state from threads, and
the whole round blocking the page. Every change goes through the research
store's mutate(), under its lock, so sources arriving from parallel API
searches never overwrite each other.

`store` is the research_state section store (shiny_app.workspace_state.WorkspaceState).
"""

import uuid

from core.registries.topic_registry import StandardTopicRegistry
from core.research_state import initialize_research_state_with_dcp_sources
from core.utils.session_context import get_session_id
from core.utils.species_name_utils import standardize_species_name
from functionalities.source_finding.paginated_fetch import all_sources_key, find_existing_source
from functionalities.source_finding.pipeline import run_source_finding_pipeline
from shiny_app.jobs import JobCancelled

_API_LABELS = {
    "semantic_scholar": "Semantic Scholar", "openalex": "OpenAlex", "europe_pmc": "Europe PMC",
    "doaj": "DOAJ", "google_scholar": "Google Scholar", "tavily": "Tavily",
}


def api_label(api: str) -> str:
    return _API_LABELS.get(api, api)


def ensure_research_state(state: dict, species_name: str, universal_id: str, synonyms: list[str]) -> None:
    """First research in a workspace: anchor topics and the six databases as sources."""
    if not state.get("anchor_topics"):
        state.update(initialize_research_state_with_dcp_sources(species_name, universal_id, synonyms))


def _topic_entry(state: dict, topic: str) -> dict:
    return state.setdefault("topic_sources", {}).setdefault(topic, {
        "dcp_sources": [], "research_source_urls": [], "dcp_count": 0,
        "research_count": 0, "total_count": 0, "dashboard_card": None,
    })


def merge_found_sources(state: dict, topic: str, found: list[dict], round_id: str) -> int:
    """Add a search's results to the research state, deduplicated by URL or DOI.

    A paper found again (other API, other topic) gains the topic, search term
    and API; a new paper is added in arrival order, marked with the round that
    found it. Returns the number of new sources."""
    sources = state.setdefault("all_sources", {})
    added = 0
    for source in found:
        existing = find_existing_source(source.get("url", ""), source.get("doi"), sources)
        if existing is not None:
            if topic not in existing.setdefault("topics", []):
                existing["topics"].append(topic)
            if source.get("search_term_used"):
                existing.setdefault("search_terms_used", []).append(source["search_term_used"])
            apis = existing.get("source_api") or []
            apis = [apis] if isinstance(apis, str) else list(apis)
            new = source.get("source_api") or []
            for api in [new] if isinstance(new, str) else new:
                if api and api not in apis:
                    apis.append(api)
            existing["source_api"] = apis
            continue
        new_source = {
            **source,
            "id": str(uuid.uuid4()),
            "title": source.get("title", "No title"),
            "domain": source.get("domain", ""),
            "topics": [topic],
            "search_terms_used": [source.get("search_term_used", "")],
            "approved": False,
            "uploaded_pdf": None,
            "pdf_filename": None,
            "found_in_round": round_id,
        }
        key = all_sources_key(new_source)
        sources[key] = new_source
        entry = _topic_entry(state, topic)
        entry["research_source_urls"].append(key)
        entry["research_count"] += 1
        entry["total_count"] = entry.get("dcp_count", 0) + entry["research_count"]
        added += 1
    return added


def search_terms_for(state: dict, topic: str, species_name: str) -> list[str]:
    if topic in state.get("custom_topics", []):
        from functionalities.extraction.pipelines.custom_pipeline import generate_custom_search_terms
        return generate_custom_search_terms(topic, species_name)
    return StandardTopicRegistry.get_search_terms(StandardTopicRegistry.normalize_topic_name(topic))


def run_research_round(store, species_name: str, universal_id: str, synonyms: list[str],
                       topics: list[str], filters: dict, enable_caching: bool, update) -> dict:
    """Job: search literature for each topic; sources appear as each API reports.

    Topics run one after another (as in Streamlit); within a topic the APIs run
    in parallel inside the source finder."""
    ws = get_session_id()  # the job's workspace (run_in_workspace)
    round_id = uuid.uuid4().hex[:8]
    store.mutate(ws, lambda s: (ensure_research_state(s, species_name, universal_id, synonyms),
                                s.__setitem__("last_round_id", round_id)))
    name = standardize_species_name(species_name)
    totals = {"new": 0, "errors": []}

    for i, topic in enumerate(topics):
        update(topic=topic, topic_index=i + 1, topic_count=len(topics), apis_done=[], new_sources=totals["new"])
        try:
            # Outside the lock: custom topics ask the LLM for their terms.
            terms = search_terms_for(store.get(ws), topic, name)
            if not terms:
                totals["errors"].append(f"No search terms for {topic}")
                continue
            # Marked before searching: a failed run is retried with Reset.
            store.mutate(ws, lambda s: topic in s.setdefault("researched_topics", []) or s["researched_topics"].append(topic))
            apis_done: list[str] = []

            def add(found: list[dict], topic=topic):
                # Counted inside the store lock: API callbacks run in parallel threads.
                return lambda s: totals.__setitem__("new", totals["new"] + merge_found_sources(s, topic, found, round_id))

            def on_api(api: str, results: list[dict], apis_done=apis_done) -> None:
                store.mutate(ws, add(results))
                apis_done.append(api_label(api))
                update(apis_done=list(apis_done), new_sources=totals["new"])

            result = run_source_finding_pipeline(
                research_topic=topic, species_name=name, search_terms=terms,
                enable_caching=enable_caching, search_filters=filters, on_api_results=on_api,
            )
            # Idempotent catch-all: merges anything not already reported per API.
            final = (result.get("search_executor") or {}).get("search_results") or []
            store.mutate(ws, add(final))
        except JobCancelled:
            raise
        except Exception as exc:  # one topic failing must not stop the others
            totals["errors"].append(f"{topic}: {exc}")
    update(topic=None, new_sources=totals["new"])
    return totals

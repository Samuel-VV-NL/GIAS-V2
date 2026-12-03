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
from pathlib import Path

from core.registries.topic_registry import StandardTopicRegistry
from core.cache_layer.workspace_snapshot import PDF_SUBDIR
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


# ── Per-source work: PDF, analysis (slice 3) ────────────────────────────────

def pdf_dir(workspace_folder: Path) -> Path:
    return workspace_folder / PDF_SUBDIR


def source_pdf_path(workspace_folder: Path, source: dict) -> Path | None:
    """Where the source's PDF is on disk, if it has one."""
    name = source.get("_uploaded_pdf_file")
    path = pdf_dir(workspace_folder) / name if name else None
    return path if path and path.is_file() else None


def can_fetch_pdf(source: dict) -> bool:
    return not (source.get("_uploaded_pdf_file") or source.get("uploaded_pdf") or source.get("is_dcp_source")
                or source.get("is_manual_upload") or not (source.get("pdf_url") or source.get("url")))


def auto_pdf_filename(source: dict) -> str:
    """Readable file name for a fetched PDF: title, else DOI, else id (as Streamlit)."""
    from core.utils.universal_identifier import sanitize_for_id
    title, doi = source.get("title") or "", source.get("doi") or ""
    base = sanitize_for_id(title)[:60] if title else sanitize_for_id(doi) if doi else f"source_{str(source.get('id', '')).replace('-', '')[:8]}"
    return f"{base}.pdf"


def attach_pdf(state: dict, key: str, pdf_bytes: bytes, filename: str) -> None:
    """Give a source its PDF; the store's serializer writes it to research_pdfs/."""
    source = state["all_sources"][key]
    source["uploaded_pdf"] = pdf_bytes
    source["pdf_filename"] = filename


def clear_pdf(state: dict, key: str, workspace_folder: Path) -> None:
    """Remove a source's PDF and everything derived from it (as Streamlit's Clear PDF).

    The file is deleted too: the serializer writes a source's PDF only once."""
    source = state["all_sources"][key]
    if (path := source_pdf_path(workspace_folder, source)):
        path.unlink()
    for k in ("uploaded_pdf", "pdf_filename", "_uploaded_pdf_file", "document", "suggested_topics_analysis",
              "pre_analysis_topics", "context_results", "translated_from", "translation_failed", "translation_note"):
        source.pop(k, None)
    source["uploaded_pdf"] = None


def fetch_pdf_job(store, key: str, update) -> str:
    """Job: download the source's PDF (pdf_url, then url)."""
    from functionalities.source_finding.pdf_fetcher import fetch_pdf_for_source
    ws = get_session_id()
    source = store.get(ws)["all_sources"][key]
    update(stage="Fetching PDF…")
    pdf_bytes, status, error = fetch_pdf_for_source(pdf_url=source.get("pdf_url"), url=source.get("url"))
    if status != "done":
        raise RuntimeError(error or f"PDF not available ({status})")
    update(stage="Saving PDF…")
    store.mutate(ws, lambda s: attach_pdf(s, key, pdf_bytes, auto_pdf_filename(source)))
    return status


def source_metadata(source: dict) -> dict:
    return {k: source.get(k) for k in ("id", "url", "title", "domain", "doi", "publication_year", "journal_name")} | {
        "authors": source.get("authors", [])}


def analyze_source_job(store, key: str, species_name: str, universal_id: str, workspace_folder: Path, update) -> dict:
    """Job: prepare the document once (OCR/translation), then run the study-context
    extraction and the topic suggestion in parallel (as Streamlit's analysis worker)."""
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    from core.utils.cache_manager import get_extracted_data_dir
    from functionalities.extraction.pipelines.standard_pipeline import prepare_document, run_context_extraction_for_source
    from functionalities.extraction.topic_suggestion import analyze_single_source

    ws = get_session_id()
    state = store.get(ws)
    source = state["all_sources"][key]
    path = source_pdf_path(workspace_folder, source)
    if path is None:
        raise RuntimeError("This source has no PDF yet.")
    meta = source_metadata(source)
    document = source.get("document")
    if not document or document.get("status") != "success":
        update(stage="Reading the PDF (OCR)…")
        document = prepare_document(path.read_bytes(), meta)
        if document.get("status") != "success":
            raise RuntimeError(document.get("error_message") or "The PDF could not be read")
    update(stage="Analyzing study…")
    species = standardize_species_name(species_name)
    # Both calls run in threads of their own; copy_context keeps the workspace id.
    with ThreadPoolExecutor(max_workers=2) as pool:
        context_future = pool.submit(copy_context().run, run_context_extraction_for_source, document=document,
                                     species_name=species, universal_id=universal_id, save_output=True,
                                     extracted_data_dir=get_extracted_data_dir(), session_id=ws)
        suggestion_future = pool.submit(copy_context().run, analyze_single_source, document, state)
        try:
            context = context_future.result()
        except Exception as exc:  # the topic suggestion is still useful without it
            context = {"context_status": "failed", "error_message": str(exc), "context_results": {},
                       "context_keys_extracted": [], "total_context_fields": 0}
        suggestions = suggestion_future.result()

    def apply(s: dict) -> None:
        src = s["all_sources"][key]
        src["document"] = document
        src["context_results"] = context
        if context.get("translated_from") and "translated_from" not in src:
            src["translated_from"] = context["translated_from"]
            src["translation_failed"] = context.get("translation_failed", False)
            src["translation_note"] = context.get("translation_note", "")
        src["suggested_topics_analysis"] = suggestions
        src["pre_analysis_topics"] = list(src.get("topics", []))

    store.mutate(ws, apply)
    return {"status": suggestions.get("status")}


def reset_analysis(state: dict, key: str) -> None:
    """Re-analyze: drop the analysis so it runs again (the prepared document is kept)."""
    source = state["all_sources"][key]
    for k in ("suggested_topics_analysis", "pre_analysis_topics", "context_results"):
        source.pop(k, None)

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

import base64
import json
import uuid
# Module level, so the test harness can make research pools serial while recording.
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from core.registries.topic_registry import StandardTopicRegistry
from core.cache_layer.workspace_snapshot import DOC_SUBDIR, PDF_SUBDIR, load_document, remove_document_files
from core.research_state import initialize_research_state_with_dcp_sources
from core.services.species_resolver import research_synonyms
from core.utils.json_io import write_json_atomic
from core.utils.session_context import get_session_id
from core.utils.species_name_utils import standardize_species_name
from functionalities.source_finding.paginated_fetch import all_sources_key, find_existing_source
from functionalities.source_finding.pipeline import run_source_finding_pipeline
from shiny_app.jobs import JobCancelled

_API_LABELS = {
    "semantic_scholar": "Semantic Scholar", "openalex": "OpenAlex", "europe_pmc": "Europe PMC",
    "doaj": "DOAJ", "google_scholar": "Google Scholar", "tavily": "Web search",
}


def api_label(api: str) -> str:
    return _API_LABELS.get(api, api)


def topic_label(key: str) -> str:
    """The registry's display name ("Distribution & Status"), used by every view."""
    topic = StandardTopicRegistry.get_topic(key)
    return topic.display_name if topic else key.replace("_", " ").title()


def ensure_research_state(state: dict, species_name: str, universal_id: str, synonyms: list[str]) -> None:
    """First research for a search: anchor topics and the six databases as sources.
    The state records which search (universal_id) it belongs to."""
    if not state.get("anchor_topics"):
        state.update(initialize_research_state_with_dcp_sources(species_name, universal_id, synonyms))
    state.setdefault("universal_id", universal_id)


def archive_research_for_new_search(state: dict, new_universal_id: str, previous_universal_id: str | None,
                                    workspace_folder: Path) -> str | None:
    """A new search starts fresh research; the previous search's research is
    kept in research_archive/<universal_id>.json, never deleted, so a later
    "previous searches" view can restore it. Returns the archive path, if any.

    Research states from before this tag belong to the
    search that was selected when they were made: previous_universal_id."""
    owner = state.get("universal_id") or previous_universal_id
    if not state.get("anchor_topics") or not owner or owner == new_universal_id:
        return None
    archive = workspace_folder / "research_archive" / f"{owner}.json"
    archive.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(archive, {**state, "universal_id": owner})
    state.clear()
    return str(archive)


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



def switch_research(state: dict, target_universal_id: str, current_universal_id: str | None,
                    workspace_folder: Path) -> None:
    """Reopen a past search: archive the current research, restore the target's
    research from its archive (empty if it never had any)."""
    import json
    archive_research_for_new_search(state, target_universal_id, current_universal_id, workspace_folder)
    if state.get("universal_id") == target_universal_id:
        return  # it was the current search already
    saved = workspace_folder / "research_archive" / f"{target_universal_id}.json"
    state.clear()
    if saved.exists():
        state.update(json.loads(saved.read_text(encoding="utf-8")))

def search_terms_for(state: dict, topic: str, species_name: str) -> list[str]:
    if topic in state.get("custom_topics", []):
        from functionalities.extraction.pipelines.custom_pipeline import generate_custom_search_terms
        return generate_custom_search_terms(topic, species_name)
    return StandardTopicRegistry.get_search_terms(StandardTopicRegistry.normalize_topic_name(topic))


def run_research_round(store, species_name: str, universal_id: str, synonyms: list[str],
                       topics: list[str], filters: dict, enable_caching: bool, update) -> dict:
    """Job: search literature for each topic; sources appear as each API reports.

    Topics run one after another; within a topic the APIs run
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
                research_topic=topic, species_name=name, search_terms=terms, synonyms=research_synonyms(universal_id),
                enable_caching=enable_caching, search_filters=filters, on_api_results=on_api,
            )
            # Idempotent catch-all: merges anything not already reported per API.
            final = result.get("search_results") or []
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


def doc_dir(workspace_folder: Path) -> Path:
    """Where each source's prepared text is stored (#125)."""
    return workspace_folder / DOC_SUBDIR


def source_pdf_path(workspace_folder: Path, source: dict) -> Path | None:
    """Where the source's PDF is on disk, if it has one."""
    name = source.get("_uploaded_pdf_file")
    path = pdf_dir(workspace_folder) / name if name else None
    return path if path and path.is_file() else None


def has_pdf(source: dict) -> bool:
    return bool(source.get("uploaded_pdf") or source.get("_uploaded_pdf_file"))


def existing_source(state: dict, key) -> dict | None:
    """The source under key, or None. Actions arrive from a tab that may show a
    source another tab has deleted: they become no-ops instead of a KeyError."""
    return (state.get("all_sources") or {}).get(key)


def can_fetch_pdf(source: dict) -> bool:
    return not (has_pdf(source) or source.get("is_dcp_source")
                or source.get("is_manual_upload") or not (source.get("pdf_url") or source.get("url")))


def auto_pdf_filename(source: dict) -> str:
    """Readable file name for a fetched PDF: title, else DOI, else id."""
    from core.utils.universal_identifier import sanitize_for_id
    title, doi = source.get("title") or "", source.get("doi") or ""
    base = sanitize_for_id(title)[:60] if title else sanitize_for_id(doi) if doi else f"source_{str(source.get('id', '')).replace('-', '')[:8]}"
    return f"{base}.pdf"


def attach_pdf(state: dict, key: str, pdf_bytes: bytes, filename: str) -> None:
    """Give a source its PDF; the store's serializer writes it to research_pdfs/."""
    source = existing_source(state, key)
    if source is None:
        return
    source["uploaded_pdf"] = pdf_bytes
    source["pdf_filename"] = filename


def clear_pdf(state: dict, key: str, workspace_folder: Path) -> None:
    """Remove a source's PDF and everything derived from it.

    The PDF and the document text files are deleted too: the serializer writes a
    source's PDF only once."""
    source = existing_source(state, key)
    if source is None:
        return
    if (path := source_pdf_path(workspace_folder, source)):
        path.unlink()
    remove_document_files(source.get("document"), doc_dir(workspace_folder))
    for k in ("uploaded_pdf", "pdf_filename", "_uploaded_pdf_file", "document", "suggested_topics_analysis",
              "pre_analysis_topics", "context_results", "translated_from", "translation_failed", "translation_note",
              "figure_readings", "figure_reading_file", "figure_read_at", "figure_values_approved"):
        source.pop(k, None)
    source["uploaded_pdf"] = None


def fetch_pdf_job(store, key: str, update) -> str:
    """Job: download the source's PDF (pdf_url, then OpenAlex links for its DOI, then url)."""
    from functionalities.source_finding.pdf_fetcher import fetch_pdf_for_source
    ws = get_session_id()
    source = store.get(ws)["all_sources"][key]
    update(stage="Fetching PDF…")
    pdf_bytes, status, error = fetch_pdf_for_source(pdf_url=source.get("pdf_url"), url=source.get("url"),
                                                    doi=source.get("doi"))
    if status != "done":
        raise RuntimeError(error or f"PDF not available ({status})")
    update(stage="Saving PDF…")
    store.mutate(ws, lambda s: attach_pdf(s, key, pdf_bytes, auto_pdf_filename(source)))
    return status


def paper_text(workspace: Path, universal_id: str, paper_id: str) -> dict | None:
    """The paper's prepared text with every extracted passage highlighted (#102).

    The text is what the extraction read; the passages and their exact positions
    come from the fact memory, and the highlighting from the evidence package's
    `highlight_html`, so the app and the export always show the same marks.
    `paper_id` is the source's own id (source["id"]), which the text store and
    the fact memory key papers by. `keys` joins the fact list to the marks:
    {"topic|field": [fact ids]}.
    None when the paper has no prepared text yet (before Analyze or Extract)."""
    from core.fact_memory import load_memory
    from core.fact_memory.evidence_package import highlight_html, page_dividers, topic_tints
    from core.fact_memory.store import paper_markdown
    from core.fact_memory.views import removal_reason_text

    markdown = paper_markdown(workspace, universal_id).get(paper_id)
    if not markdown:
        return None
    memory = load_memory(workspace, universal_id)
    source = next((s for s in memory["sources"] if s.get("local_id") == paper_id), None)
    passages = [e for e in memory["evidence"] if source and e["source_id"] == source["source_id"]]
    placed = [e for e in passages if e.get("char_start") is not None]
    tints = topic_tints(e["topic"] for e in passages)
    keys: dict = {}
    for e in passages:
        keys.setdefault(f"{e['topic']}|{e['field']}", []).append(e["fact_id"])
    return {
        # Kept or removed only: in the app the fact list's ticks decide what is grey,
        # in the browser, so ticking never redraws the text (shell.HEAD's script).
        "html": page_dividers(highlight_html(markdown, [
            {"start": e["char_start"], "end": e["char_end"], "fact_id": e["fact_id"], "topic": e["topic"],
             "status": "kept" if e["status"] == "kept" else "removed"} for e in placed], tints)),
        "tints": tints,
        # Every passage the verifier removed, kept anyway or not: the browser strikes the
        # ones whose "Keep anyway" box is unticked, so ticking never redraws the text (#194).
        "removed": [e["fact_id"] for e in passages if e["status"] == "removed" or e.get("restored_reason")],
        "removed_rows": [{"fact_id": e["fact_id"], "topic": e["topic"], "field": e["field"], "value": e.get("value"),
                          "page": e.get("page"), "placed": e.get("char_start") is not None,
                          "reason": removal_reason_text(e.get("restored_reason") or e.get("drop_reason")),
                          "kept": bool(e.get("restored_reason"))}
                         for e in sorted(passages, key=lambda e: (list(tints).index(e["topic"]), _page_number(e)))
                         if e["status"] == "removed" or e.get("restored_reason")],
        # A topic the tagger says fits the passage better (#196), unless the user dismissed it.
        "suggestions": [{"fact_id": e["fact_id"], "topic": e["topic"], "field": e["field"], "value": e.get("value"),
                         "page": e.get("page"), "suggested": e["suggested_topic"], "added": e.get("topic_choice") == "added"}
                        for e in sorted(passages, key=lambda e: (list(tints).index(e["topic"]), _page_number(e)))
                        if e.get("suggested_topic") and e.get("topic_choice") != "dismissed"],
        "keys": keys,
        "placed": len(placed),
        "unplaced": [{"field": e["field"], "topic": e["topic"], "text": e.get("quote") or e.get("value")}
                     for e in passages if e.get("char_start") is None and e["status"] == "kept"
                     and not e.get("restored_reason")],  # removed ones are listed in removed_rows
    }


def _page_number(e: dict) -> int:
    try:
        return int(e.get("page"))
    except (TypeError, ValueError):
        return 10_000


def source_metadata(source: dict) -> dict:
    return {k: source.get(k) for k in ("id", "url", "title", "domain", "doi", "publication_year", "journal_name")} | {
        "authors": source.get("authors", [])}


def upload_citation(source: dict, document: dict) -> dict:
    """An uploaded paper's real citation, from its just-prepared document (#105).

    prepare_document already read title, authors, year, journal and DOI off the
    first page into the document's metadata; nothing copied them to the source,
    so the file name showed everywhere. A DOI found there is looked up once in
    OpenAlex, which wins over the AI read. API-found sources get {}: their
    metadata comes from the search APIs and is never overwritten."""
    from functionalities.source_finding.api.openalex_search import openalex_citation
    from functionalities.source_finding.paginated_fetch import normalize_doi

    if not source.get("is_manual_upload"):
        return {}
    found = document.get("source_metadata") or {}
    citation = {k: found[k] for k in ("title", "authors", "publication_year", "journal_name", "doi") if found.get(k)}
    if citation.get("title") == source.get("pdf_filename"):  # no title found: still the file name
        del citation["title"]
    if (doi := normalize_doi(citation.get("doi"))):
        citation = {**citation, "doi": doi, **openalex_citation(doi)}
    return citation


def analyze_source_job(store, key: str, species_name: str, universal_id: str, workspace_folder: Path, update) -> dict:
    """Job: prepare the document once (OCR/translation), then run the study-context
    extraction and the topic suggestion in parallel."""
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
    document = load_document(source.get("document"), doc_dir(workspace_folder))
    citation = {}
    if not document or document.get("status") != "success":
        update(stage="Reading the PDF (OCR)…")
        document = prepare_document(path.read_bytes(), meta)
        if document.get("status") != "success":
            raise RuntimeError(document.get("error_message") or "The PDF could not be read")
        citation = upload_citation(source, document)
        document["source_metadata"].update(citation)  # extraction files carry the same title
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
        src.update(citation)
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
    source = existing_source(state, key)
    if source is None:
        return
    for k in ("suggested_topics_analysis", "pre_analysis_topics", "context_results"):
        source.pop(k, None)


# ── Extraction, fact review, merge (slice 4) ────────────────────────────────

def add_source_topics(state: dict, key: str, topics: list[str]) -> None:
    """Assign extra topics to a source (the ticked suggestions), with topic counts."""
    source = state["all_sources"][key]
    for topic in topics:
        if topic in source.setdefault("topics", []):
            continue
        source["topics"].append(topic)
        entry = _topic_entry(state, topic)
        if key not in entry["research_source_urls"]:
            entry["research_source_urls"].append(key)
            entry["research_count"] += 1
            entry["total_count"] += 1


def topics_to_extract(source: dict) -> list[str]:
    results = source.get("extraction_results") or {}
    return [t for t in source.get("topics", []) if t not in results]


def ensure_custom_prompt(state: dict, topic: str, species_name: str) -> bool:
    """Custom topics need a generated extraction prompt first."""
    from functionalities.extraction.pipelines.custom_pipeline import run_prompt_generation
    from functionalities.extraction.utils.prompt_loader import prompt_exists
    if topic not in state.get("custom_topics", []) or prompt_exists(topic):
        return True
    interpretation = state.get("custom_topic_interpretations", {}).get(topic)
    if not interpretation:
        return False
    result = run_prompt_generation(custom_topic=topic, interpretation_data=interpretation, species_name=species_name)
    return result.get("generation_status") in ("success", "loaded_from_cache")


def _extract_topic(topic: str, document: dict, species: str, source: dict, universal_id: str,
                   custom_topics: list[str], extracted_dir: Path, ws: str, synonyms: list[str]) -> dict:
    from functionalities.extraction.pipelines.custom_pipeline import run_custom_topic_extraction
    from functionalities.extraction.pipelines.standard_pipeline import run_source_extraction_pipeline
    common = dict(document=document, species_name=species, search_terms=source.get("search_terms_used", []),
                  universal_id=universal_id, save_output=True, extracted_data_dir=extracted_dir,
                  session_id=ws, synonym_list=synonyms)
    if topic in custom_topics:
        return run_custom_topic_extraction(custom_topic=topic, **common)
    return run_source_extraction_pipeline(research_topic=topic, **common)


def extract_source_job(store, key: str, extra_topics: list[str], species_name: str, universal_id: str,
                       synonyms: list[str], workspace_folder: Path, update) -> dict:
    """Job: extract the source's topics without results, up to 4 in parallel; each
    topic's result is saved as soon as it is done."""
    from contextvars import copy_context

    from core.utils.cache_manager import get_extracted_data_dir
    from functionalities.extraction.pipelines.standard_pipeline import prepare_document, run_context_extraction_for_source

    ws = get_session_id()
    store.mutate(ws, lambda s: add_source_topics(s, key, extra_topics))
    state = store.get(ws)
    source = state["all_sources"][key]
    species = standardize_species_name(species_name)
    topics = [t for t in topics_to_extract(source) if ensure_custom_prompt(state, t, species)]
    if not topics:
        raise RuntimeError("No topics to extract. Tick at least one topic.")
    update(done=0, total=len(topics), stage="Preparing document…")
    document = load_document(source.get("document"), doc_dir(workspace_folder))
    if not document or document.get("status") != "success":
        path = source_pdf_path(workspace_folder, source)
        if path is None:
            raise RuntimeError("This source has no PDF yet.")
        document = prepare_document(path.read_bytes(), source_metadata(source))
        if document.get("status") != "success":
            raise RuntimeError(document.get("error_message") or "The PDF could not be read")
        citation = upload_citation(source, document)
        document["source_metadata"].update(citation)  # extraction files carry the same title
        store.mutate(ws, lambda s: s["all_sources"][key].update(citation, document=document))
    extracted_dir = get_extracted_data_dir()
    if "context_results" not in source:
        try:
            context = run_context_extraction_for_source(document=document, species_name=species, universal_id=universal_id,
                                                        save_output=True, extracted_data_dir=extracted_dir, session_id=ws)
        except Exception as exc:
            context = {"context_status": "failed", "error_message": str(exc), "context_results": {},
                       "context_keys_extracted": [], "total_context_fields": 0}
        store.mutate(ws, lambda s: s["all_sources"][key].__setitem__("context_results", context))

    update(stage="Extracting topics…")
    custom = state.get("custom_topics", [])
    done = 0
    with ThreadPoolExecutor(max_workers=min(len(topics), 4)) as pool:
        futures = {pool.submit(copy_context().run, _extract_topic, t, document, species, source, universal_id,
                               custom, extracted_dir, ws, synonyms): t for t in topics}
        for future in as_completed(futures):
            topic = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                from functionalities.extraction.agents.data_extraction_agent import _classify_api_error
                error_type, message = _classify_api_error(exc)
                result = {"extraction_status": "failed", "error_message": message, "error_type": error_type,
                          "extracted_data": {}, "fields_extracted": 0}

            def save(s: dict, topic=topic, result=result) -> None:
                src = s["all_sources"][key]
                src.setdefault("extraction_results", {})[topic] = result
                if result.get("translated_from") and "translated_from" not in src:
                    src["translated_from"] = result["translated_from"]
                    src["translation_note"] = result.get("translation_note", "")
                    src["translation_failed"] = result.get("translation_failed", False)

            store.mutate(ws, save)
            done += 1
            update(done=done)  # also the cancel point between topics
    # #55: the AI marks places, years, measurements and pathways in the new kept
    # passages; the fact memory checks them by code. Names the gazetteer lacks go
    # to the place judge (#54). Both never raise: a failure leaves code-only rows.
    # Interaction partners named by the tagger get one GBIF match each (#266), saved
    # for the fact memory build. Never raises either.
    from core.services.partner_names import resolve_partner_names
    from core.services.passage_tagger import tag_new_passages
    from core.services.place_judge import judge_unsettled_places
    update(stage="Marking places, years and figures…")
    if tag_new_passages(extracted_dir / universal_id, species):
        judge_unsettled_places(extracted_dir.parent, universal_id)
    resolve_partner_names(extracted_dir.parent, universal_id)
    return {"topics": topics}


def _fact_set(source: dict, name: str, topic: str) -> set[str]:
    """One topic's fields in the source's `name` set. Older snapshots saved these
    sets as the string "set()" (json default=str); anything not a list counts as empty."""
    value = (source.get(name) or {}).get(topic)
    return set(value) if isinstance(value, list) else set()


def rejected_facts(source: dict, topic: str) -> set[str]:
    """Facts the user unticked."""
    return _fact_set(source, "rejected_facts", topic)


def restored_facts(source: dict, topic: str) -> set[str]:
    """Removed facts the user kept anyway (#194)."""
    return _fact_set(source, "restored_facts", topic)


def _set_fact_flag(source: dict, name: str, topic: str, field: str, on: bool) -> None:
    fields = _fact_set(source, name, topic)
    (fields.add if on else fields.discard)(field)
    if not isinstance(source.get(name), dict):
        source[name] = {}
    source[name][topic] = sorted(fields)


def set_fact_included(state: dict, key: str, topic: str, field: str, included: bool) -> None:
    source = existing_source(state, key)
    if source is not None:
        _set_fact_flag(source, "rejected_facts", topic, field, not included)


def set_fact_restored(state: dict, key: str, topic: str, field: str, restored: bool) -> None:
    """Keep (or drop again) a fact the verifier removed. After a merge the facts are
    history, as for ticks: nothing changes."""
    source = existing_source(state, key)
    if source is not None and not source.get("merged"):
        _set_fact_flag(source, "restored_facts", topic, field, restored)


def set_topic_choice(state: dict, key: str, topic: str, field: str, suggested: str, choice: str | None) -> None:
    """The user's answer to a "may also fit" topic (#196): "added" makes it a tag,
    "dismissed" hides it, None takes the answer back. A tag never changes counting."""
    source = existing_source(state, key)
    if source is None or choice not in ("added", "dismissed", None) or not all(
            isinstance(v, str) and v for v in (topic, field, suggested)):
        return
    if not isinstance(source.get("topic_choices"), dict):
        source["topic_choices"] = {}
    answers = source["topic_choices"].setdefault(f"{topic}|{field}", {})
    if choice:
        answers[suggested] = choice
    else:
        answers.pop(suggested, None)
    if not answers:
        source["topic_choices"].pop(f"{topic}|{field}")


def merge_source_job(store, workspace_state, key: str, universal_id: str, update) -> dict:
    """Job: merge the source's ticked facts into the knowledge base. One merge per workspace at a time.

    Merging is an approval, not a copy (#148): the fact memory reads `merged`
    and the unticked facts from the research state, and the approved figure
    values from the figures file, and rebuilds the knowledge base from them."""
    ws = get_session_id()
    state = store.get(ws)
    source = state["all_sources"][key]
    update(stage="Merging…")
    by_topic: dict[str, int] = {}
    for topic, result in (source.get("extraction_results") or {}).items():
        data = result.get("extracted_data") or {}
        if result.get("extraction_status") != "success" or not data:
            continue
        n = sum(1 for field in data if field not in rejected_facts(source, topic))
        if n:
            by_topic[topic] = by_topic.get(topic, 0) + n
    for topic in source.get("restored_facts") or {}:
        n = len(restored_facts(source, topic) - rejected_facts(source, topic))
        if n:
            by_topic[topic] = by_topic.get(topic, 0) + n
    for _, value, _ in approved_figure_values(source):
        by_topic[value["topic"]] = by_topic.get(value["topic"], 0) + 1
    added_total = sum(by_topic.values())
    record_figure_approvals(source, universal_id)

    def mark(s: dict) -> None:
        if by_topic:
            deltas = s.setdefault("report_merge_deltas", {"total": 0, "by_topic": {}, "sources": []})
            for t, n in by_topic.items():
                deltas["by_topic"][t] = deltas["by_topic"].get(t, 0) + n
            deltas["total"] = deltas.get("total", 0) + added_total
            title = source.get("title")
            if title and title not in deltas["sources"]:
                deltas["sources"].append(title)
        src = s["all_sources"][key]
        src.update(merged=True, merged_fact_count=added_total, approved=True)

    store.mutate(ws, mark)
    # The knowledge base changed: views reload it, the map renders again.
    workspace_state.update(ws, kb_revision=uuid.uuid4().hex[:8])
    return {"added": added_total}


# ── Figures (#150) ──────────────────────────────────────────────────────────
# Values printed in a figure are read by a vision model, so they are not copied
# from the paper text. They become facts only when the user ticks them next to
# the image (unticked by default): the one exception to No Value Unless Copied.

def extracted_topics(source: dict) -> dict[str, str]:
    """{topic: label} of the topics extracted from this source: what a figure value can be filed under."""
    return {t: topic_label(t) for t, r in (source.get("extraction_results") or {}).items()
            if r.get("extraction_status") in ("success", "no_data")}


def figure_value_id(reading: dict, index: int) -> str:
    return f"p{reading.get('page')}_{reading.get('id')}#{index}"


def figure_file_name(reading: dict) -> str:
    """The figure's image file in research_pdfs/<source id>_figures/ (as the snapshot writes it)."""
    return f"p{reading.get('page')}_{reading.get('id')}"


def _with_image(figure: dict, fig_dir: Path) -> dict:
    """The figure with its image as a data URI. After a reload a figure has only a
    file name; the reader still prefers a sharp crop from the PDF when it can make one."""
    path = fig_dir / str(figure.get("file") or "")
    if figure.get("image_base64") or not figure.get("file") or not path.is_file():
        return figure
    mime = "image/png" if path.suffix == ".png" else "image/jpeg"
    return {**figure, "image_base64": f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()}


def _paper_folder(universal_id: str, source: dict) -> Path:
    """The paper's folder in extracted_data, where its extraction files are. Extraction names
    it after the title in the PDF, which can differ from the source's title: find it by id."""
    from core.utils.cache_manager import get_extracted_data_dir
    from functionalities.extraction.utils.output_saver import get_source_folder
    meta = source_metadata(source)
    species_dir = get_extracted_data_dir() / universal_id
    found = [p for p in species_dir.glob(f"{meta['id']}_*") if any(p.glob("*_extraction.json"))]
    return found[0] if found else get_source_folder(universal_id, meta["id"], meta.get("title") or "",
                                                    get_extracted_data_dir())


def read_figures_job(store, key: str, species_name: str, universal_id: str, workspace_folder: Path, update) -> dict:
    """Job: read every figure of the source with the figure reader and keep the readings
    in the source and in extracted_data/<uid>/<source>/figures_<ts>_reading.json."""
    from datetime import datetime
    from functionalities.extraction.agents.figure_reader import read_figures

    ws = get_session_id()
    source = store.get(ws)["all_sources"][key]
    topics = extracted_topics(source)
    if not topics:
        raise RuntimeError("Extract topics first: each figure value is filed under one of them.")
    figures = (load_document(source.get("document"), doc_dir(workspace_folder)) or {}).get("figures") or []
    if not figures:
        raise RuntimeError("OCR found no figures in this PDF.")
    update(stage=f"Reading {len(figures)} figures…")
    fig_dir = pdf_dir(workspace_folder) / f"{source.get('id', key)}_figures"
    pdf_path = source_pdf_path(workspace_folder, source)
    species = standardize_species_name(species_name)
    readings = read_figures([_with_image(f, fig_dir) for f in figures], species, topics,
                            pdf_bytes=pdf_path.read_bytes() if pdf_path else None)
    read_at = datetime.now()
    name = f"figures_{read_at.strftime('%Y%m%d_%H%M%S')}_reading.json"
    write_json_atomic(_paper_folder(universal_id, source) / name,
                      {"metadata": {**source_metadata(source), "species": species}, "figures": readings, "approved": []})

    def save(s: dict) -> None:
        s["all_sources"][key].update(figure_readings=readings, figure_reading_file=name,
                                     figure_read_at=read_at.isoformat(), figure_values_approved=[])

    store.mutate(ws, save)
    return {"figures": len(readings), "values": sum(len(r.get("printed_values") or []) for r in readings)}


def set_figure_value_approved(state: dict, key: str, value_id: str, approved: bool) -> None:
    source = existing_source(state, key)
    if source is None:
        return
    ids = set(source.get("figure_values_approved") or [])
    (ids.add if approved else ids.discard)(value_id)
    source["figure_values_approved"] = sorted(ids)


def approved_figure_values(source: dict) -> list[tuple[dict, dict, str]]:
    """(reading, value, value id) of each ticked value that has a topic."""
    ids = set(source.get("figure_values_approved") or [])
    return [(r, v, figure_value_id(r, i)) for r in source.get("figure_readings") or []
            for i, v in enumerate(r.get("printed_values") or [])
            if figure_value_id(r, i) in ids and v.get("topic")]


def record_figure_approvals(source: dict, universal_id: str) -> None:
    """Write the merged values into the figures file: the fact memory reads them from there."""
    name = source.get("figure_reading_file")
    if not name:
        return
    path = _paper_folder(universal_id, source) / name
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        data["approved"] = [{"id": value_id, "page": r.get("page"), "figure_id": r.get("id"),
                             "caption": r.get("caption", ""), "read_by": r.get("read_by"),
                             "value": f"{v['value']} {v['unit']}".strip(), "refers_to": v["refers_to"],
                             "topic": v["topic"]} for r, v, value_id in approved_figure_values(source)]
        write_json_atomic(path, data)


# ── Find more, manual papers, delete, custom topics (slice 5) ───────────────

MAX_CHAT_EXCHANGES = 8  # custom-topic clarification turns

STATUS_FACETS = {
    "Has PDF": has_pdf,
    "Analyzed": lambda v: v.get("suggested_topics_analysis") is not None,
    "Ready to merge": lambda v: bool(v.get("extraction_results")) and not v.get("merged"),
    "Merged": lambda v: bool(v.get("merged")),
}


def source_type(source: dict) -> str:
    if source.get("is_manual_upload"):
        return "Manual"
    if source.get("content_category") == "web_search" or source.get("source_api") == "tavily":
        return "Web"
    return "Academic"


def filter_sources(sources: dict, topics: list[str], types: list[str], statuses: list[str]) -> dict:
    """The Filter menu's three facets; an empty facet does not filter."""
    return {k: v for k, v in sources.items()
            if (not topics or any(t in v.get("topics", []) for t in topics))
            and (not types or source_type(v) in types)
            and (not statuses or any(STATUS_FACETS[s](v) for s in statuses))}


def find_more_job(store, species_name: str, filters: dict, update) -> dict:
    """Job: the next page of each paginating API for the researched topics.

    The API calls run on a copy of the state (they read and advance the
    pagination cursors); new sources and cursors are written back under the lock."""
    from functionalities.source_finding.paginated_fetch import fetch_next_batch
    ws = get_session_id()
    state = store.get(ws)
    topics = state.get("researched_topics") or state.get("anchor_topics", [])
    name = standardize_species_name(species_name)
    round_id = uuid.uuid4().hex[:8]
    store.mutate(ws, lambda s: s.__setitem__("last_round_id", round_id))
    total = 0
    for i, topic in enumerate(topics):
        update(topic=topic, topic_index=i + 1, topic_count=len(topics), new_sources=total)
        try:
            result = fetch_next_batch(topic=topic, species_name=name, synonyms=research_synonyms(state.get("universal_id")),
                                      search_filters=filters,
                                      existing_sources=state["all_sources"], research_state=state,
                                      batch_size=8, per_api_limit=2)
        except Exception:
            continue

        def save(s: dict, topic=topic, found=result.get("new_sources", [])) -> int:
            s.setdefault("pagination", {})[topic] = state.get("pagination", {}).get(topic)
            return merge_found_sources(s, topic, found, round_id)

        total += store.mutate(ws, save)
        state = store.get(ws) | {"pagination": state.get("pagination", {})}
    update(topic=None, new_sources=total)
    return {"new": total, "errors": []}


MAX_PDF_MB = 50  # Mistral OCR's file size limit


def pdf_file_problem(path: Path) -> str | None:
    """Why an uploaded file cannot be a paper ("is not a PDF", too big), or None.

    Checked before the bytes are read or sent to the paid OCR, which answers a
    non-PDF with a bare 400."""
    if path.stat().st_size > MAX_PDF_MB * 1024 * 1024:
        return f"is larger than {MAX_PDF_MB} MB"
    with path.open("rb") as f:
        return None if f.read(4) == b"%PDF" else "is not a PDF"


def add_manual_papers(state: dict, files: list[tuple[str, bytes]]) -> list[str]:
    """Uploaded PDFs as research sources. Returns their keys."""
    keys = []
    for name, pdf_bytes in files:
        key = f"manual_{uuid.uuid4().hex[:8]}"
        state.setdefault("all_sources", {})[key] = {
            "id": key, "url": f"manual_upload://{name}", "title": name, "domain": "Manual Upload",
            "score": 1.0, "topics": [], "search_terms_used": ["Manual Upload"], "approved": True,
            "is_dcp_source": False, "uploaded_pdf": pdf_bytes, "pdf_filename": name, "is_manual_upload": True,
        }
        keys.append(key)
    return keys


def delete_source(state: dict, key: str, workspace_folder: Path) -> None:
    """Remove a (manual) source: its entry, topic counts and PDF file. The caller
    clears its extraction cache (delete_source_cache) outside the store lock."""
    source = state["all_sources"].pop(key, None)
    if source is None:
        return
    if (path := source_pdf_path(workspace_folder, source)):
        path.unlink()
    for topic in source.get("topics", []):
        entry = state.get("topic_sources", {}).get(topic)
        if not entry:
            continue
        if key in entry.get("research_source_urls", []):
            entry["research_source_urls"].remove(key)
        entry["research_count"] = max(0, entry.get("research_count", 0) - 1)
        entry["total_count"] = max(0, entry.get("total_count", 0) - 1)


def interpret_turn(topic: str, species_name: str, history: list[dict], questions_asked: int) -> dict:
    """One clarification turn of the custom-topic interpreter (an LLM call)."""
    from functionalities.extraction.agents.custom_topic_interpreter import TopicInterpreterAgent
    turn = TopicInterpreterAgent().run_turn(custom_topic=topic, species_name=standardize_species_name(species_name),
                                            history=history, questions_asked=questions_asked)
    text = turn["message"] + (f"\n\n{turn['question']}" if turn.get("question") else "")
    return {
        "ai_text": text,
        "asked_question": bool(turn.get("question")),
        "options": turn.get("options", []),
        "interpretation": {k: turn[k] for k in ("interpretation", "key_concepts", "scope_boundaries")},
    }


def add_custom_topic(state: dict, topic: str, interpretation: dict) -> bool:
    """Commit a negotiated custom topic. False if the name is already a topic."""
    if topic in state.get("custom_topics", []) or topic in state.get("anchor_topics", []):
        return False
    state.setdefault("custom_topic_interpretations", {})[topic] = interpretation
    state.setdefault("custom_topics", []).append(topic)
    _topic_entry(state, topic)
    return True


def remove_custom_topic(state: dict, topic: str) -> None:
    for key in ("custom_topics", "researched_topics"):
        if topic in state.get(key, []):
            state[key].remove(topic)
    state.get("custom_topic_interpretations", {}).pop(topic, None)
    state.get("topic_sources", {}).pop(topic, None)

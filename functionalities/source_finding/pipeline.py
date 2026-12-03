#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Aquatic Species Source Finding Pipeline
A Haystack Pipeline-based approach for sequential source discovery workflow.

APIs run per search term:
  - Semantic Scholar:  broad academic coverage with citation metrics
  - Europe PMC:        life sciences + USDA agricultural research
  - OpenAlex:          250M+ works, open-access focused, topic-filtered
  - DOAJ:              AIS-specialist journals (management-core topics only)
  - Google Scholar:    first 2 search terms of every run only (SerpAPI quota)
  - Tavily:            one grey-literature call per topic run (not per term)
"""

import logging
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import copy_context
from datetime import datetime
from typing import List, Dict, Any, Optional, Callable

# Haystack imports
from haystack import component, Pipeline

# Import all search functions
from functionalities.source_finding.api.tavily_search import (
    tavily_search_json,
    build_grey_lit_query,
    _GREY_LIT_DOMAINS,
    _DOMAIN_TO_INSTITUTION,
    _EXCLUDE_FROM_TAVILY,
)
from functionalities.source_finding.api.semantic_scholar_search import semantic_scholar_search_json
from functionalities.source_finding.api._common import extract_domain
from functionalities.source_finding.api.europe_pmc_search import europe_pmc_search_json
from functionalities.source_finding.api.openalex_search import openalex_search_json
from functionalities.source_finding.api.doaj_search import doaj_search_json
from functionalities.source_finding.api.google_scholar_search import google_scholar_search_json
from functionalities.source_finding.agents.relevance_filter import score_relevance
from functionalities.source_finding.paginated_fetch import normalize_doi, apply_filters
from core.registries.topic_registry import StandardTopicRegistry

# Import session-aware cache manager
from core.utils.cache_manager import get_search_results_dir
from core.utils.json_io import write_json_atomic

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------------
# Concurrent search calls (#95)
# ----------------------------------------------------------------------------
# One topic makes ~11 search terms x 4-5 APIs calls; run them concurrently.
# Per-API caps stay under each service's published limit (checked 2026-12-02):
# Semantic Scholar 1 req/s with a key, Europe PMC 10/s, OpenAlex 10/s without
# a key (in practice bursts of 3+ get 429), DOAJ 2/s.
# Each API gets its own thread pool of this size (#104): with one shared pool,
# queued calls to a slow API held threads the other APIs needed.
_API_CONCURRENCY = {
    "semantic_scholar": 3,  # starts still >= 1 s apart
    "europe_pmc": 3,
    "openalex": 2,  # 3 at once drew burst 429s (2026-12-02)
    "doaj": 2,
    "google_scholar": 1,
}
# The semaphores also cap concurrent pipeline runs (e.g. several topics or users).
_API_SLOTS = {api: threading.Semaphore(n) for api, n in _API_CONCURRENCY.items()}
# Seconds from the start of a search after which an API's unfinished calls are
# dropped and the calls that finished are used (#104). Europe PMC calls took
# 11-55 s on 2026-12-03 (server-side: a trivial query took 68 s) and held up
# every topic. Running calls cannot be stopped; they end on their own HTTP
# timeout and their results are discarded.
_API_DEADLINE_S = {"europe_pmc": 20.0}
# Relevance batches run one at a time, so overlapping APIs do not multiply the
# concurrent Mistral calls (relevance_filter._SCORE_WORKERS per batch).
_SCORING = threading.Lock()
# Minimum gap between call starts, per API (rate per second, not open calls).
# OpenAlex without an API key: ~1 req/s per IP in practice (0.3 s apart got half
# refused, 1.1 s apart none; probed 2026-12-02).
_MIN_INTERVAL_S = {"semantic_scholar": 1.0, "openalex": 1.1}
_last_start = {api: 0.0 for api in _MIN_INTERVAL_S}
_start_locks = {api: threading.Lock() for api in _MIN_INTERVAL_S}


def _wait_for_start_slot(api: str) -> None:
    """Space call starts for APIs with a per-second limit."""
    if api not in _MIN_INTERVAL_S:
        return
    with _start_locks[api]:
        wait = _MIN_INTERVAL_S[api] - (time.monotonic() - _last_start[api])
        if wait > 0:
            time.sleep(wait)
        _last_start[api] = time.monotonic()

# Google Scholar: capped at the first 2 search terms per run to protect the
# SerpAPI free quota (100 credits/month).
_GS_TERM_CAP = 2
_GS_RESULT_CAP = 5


def _search_one_api(api: str, search_term: str, species_name: str,
                    research_topic: str, filters: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One search call to one API; returns its results tagged with the query, [] on failure."""
    full_query = f'"{species_name}" {search_term}'
    year_min, year_max = filters.get("year_min"), filters.get("year_max")
    include_grey = filters.get("include_grey_literature", True)
    with _API_SLOTS[api]:
        _wait_for_start_slot(api)
        try:
            if api == "semantic_scholar":
                data = semantic_scholar_search_json(
                    query=full_query, research_topic=research_topic, year_min=year_min,
                    year_max=year_max, include_grey=include_grey, limit=10)
            elif api == "europe_pmc":
                data = europe_pmc_search_json(
                    query=full_query, page_size=10, year_min=year_min, year_max=year_max,
                    open_access_only=filters.get("open_access_only", False), include_grey=include_grey)
            elif api == "openalex":
                data = openalex_search_json(
                    query=full_query, research_topic=research_topic, year_min=year_min,
                    year_max=year_max, limit=10)
            elif api == "doaj":
                data = doaj_search_json(
                    query=full_query, research_topic=research_topic, year_min=year_min,
                    year_max=year_max, limit=10)
            else:
                data = google_scholar_search_json(
                    query=full_query, research_topic=research_topic, year_min=year_min,
                    year_max=year_max, limit=_GS_RESULT_CAP)
        except Exception as e:
            logger.warning("%s failed for '%s': %s", api, search_term, e)
            return []
    if "error" in data:
        return []
    results = data.get("results", [])
    for r in results:
        r["search_term_used"] = search_term
        r["full_query_used"] = full_query
        r["species_context"] = species_name
    return results


# ============================================================================
# COMPONENT: SEARCH EXECUTOR
# ============================================================================

@component
class SearchExecutorComponent:
    """
    Pipeline component that executes search terms across all configured APIs
    and caches results per API.

    APIs: Semantic Scholar, Europe PMC, OpenAlex, DOAJ (management-core only),
    Google Scholar (first 2 search terms only) and Tavily (one grey-literature call per
    run). All of them run on every topic; there is no opt-in.

    Results are deduplicated by DOI; papers found by multiple APIs have their
    source_api field merged into a list (e.g. ["semantic_scholar", "openalex"]).

    Each API is searched, filtered, relevance-scored and capped on its own, so
    one slow API does not hold back the others. Set ``on_api_results`` to
    ``callback(api, results)`` to get each API's final results as soon as they
    are ready (#104); it is called from a worker thread, once per API that ran,
    with results before cross-API deduplication.
    """

    def __init__(self, enable_caching: bool = True):
        """`enable_caching` toggles reuse of previously discovered sources across runs."""
        self.enable_caching = enable_caching
        # Optional callback(api, results), set before pipeline.run() (#104).
        self.on_api_results: Optional[Callable[[str, List[Dict[str, Any]]], None]] = None

    # ------------------------------------------------------------------
    # Output type signature
    # ------------------------------------------------------------------
    @component.output_types(
        search_results=List[Dict[str, Any]],
        total_results=int,
        api_breakdown=Dict[str, Any],
    )
    def run(
        self,
        search_terms: List[str],
        species_name: str,
        research_topic: str = "",
        search_filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Execute search terms across every API (see the class docstring), deduplicate, and cache.

        Args:
            search_terms:    List of search terms to execute
            species_name:    Species name for context and query construction
            research_topic:  Research topic for metadata/caching
            search_filters:  Optional filter dict with keys:
                               year_min, year_max, min_citations,
                               open_access_only, include_grey_literature

        Returns:
            Dict with search_results, total_results, cache_filepath, api_breakdown
        """
        filters = search_filters or {}

        # Resolve topic priority tier for DOAJ guard (management-core only)
        topic_def = StandardTopicRegistry.get_topic(research_topic)
        is_management_core = topic_def and getattr(topic_def, "priority_tier", "") == "management_core"

        # Google Scholar: capped at the first 2 search terms per run to protect
        # the SerpAPI free quota (100 credits/month).
        terms_by_api = {"semantic_scholar": search_terms, "europe_pmc": search_terms, "openalex": search_terms}
        if is_management_core:
            terms_by_api["doaj"] = search_terms
        if search_terms[:_GS_TERM_CAP]:
            terms_by_api["google_scholar"] = search_terms[:_GS_TERM_CAP]

        started = time.monotonic()
        # copy_context: workers keep the job's workspace and run id (#125).
        with ThreadPoolExecutor(max_workers=len(terms_by_api) + 1) as apis:
            futures = {
                api: apis.submit(copy_context().run, self._search_api, api, terms, species_name, research_topic,
                                 filters, started, is_management_core)
                for api, terms in terms_by_api.items()
            }
            futures["tavily"] = apis.submit(copy_context().run, self._search_tavily, species_name, research_topic)
            selected = {api: future.result() for api, future in futures.items()}

        ss_results = selected.get("semantic_scholar", [])
        pmc_results = selected.get("europe_pmc", [])
        oa_results = selected.get("openalex", [])
        doaj_results = selected.get("doaj", [])
        gs_results = selected.get("google_scholar", [])
        tv_results = selected["tavily"]

        # -- Deduplicate and merge all APIs --
        all_results = _deduplicate(ss_results + pmc_results + oa_results + doaj_results + gs_results + tv_results)

        # -- Caching (abstract already stripped by score_relevance) --
        api_cache_paths = self._cache_results(
            ss_results, pmc_results, tv_results, oa_results, doaj_results, gs_results,
            species_name, research_topic, search_terms,
        )

        api_breakdown = {
            "semantic_scholar": {
                "count": len(ss_results),
                "cache_filepath": api_cache_paths.get("semantic_scholar", ""),
            },
            "europe_pmc": {
                "count": len(pmc_results),
                "cache_filepath": api_cache_paths.get("europe_pmc", ""),
            },
            "openalex": {
                "count": len(oa_results),
                "cache_filepath": api_cache_paths.get("openalex", ""),
            },
            "doaj": {
                "count": len(doaj_results),
                "cache_filepath": api_cache_paths.get("doaj", ""),
            },
            "google_scholar": {
                "count": len(gs_results),
                "cache_filepath": api_cache_paths.get("google_scholar", ""),
            },
            "tavily": {
                "count": len(tv_results),
                "cache_filepath": api_cache_paths.get("tavily", ""),
            },
        }

        return {
            "search_results": all_results,
            "total_results": len(all_results),
            "api_breakdown": api_breakdown,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    # Initial-run selection per API (#97): dedup, apply user filters, take the
    # most-cited _SCORE_POOL candidates, score them for relevance, then keep the
    # top _FREE_API_CAP with relevant papers first. Ranking by citations alone,
    # then capping before scoring, let highly cited generic papers crowd out
    # species-specific ones. Credit-metered APIs (Google Scholar, Tavily) are
    # capped at 5; they run once per topic and are never re-queried by
    # "Show more sources".
    _FREE_API_CAP = 4
    _CREDIT_API_CAP = 5
    _SCORE_POOL = 8

    def _search_api(self, api: str, terms: List[str], species_name: str, research_topic: str,
                    filters: Dict[str, Any], started: float, is_management_core: bool) -> List[Dict[str, Any]]:
        """Run one API's search terms, then filter, score and cap its results and
        report them through on_api_results."""
        pool = ThreadPoolExecutor(max_workers=_API_CONCURRENCY[api])
        calls = [pool.submit(copy_context().run, _search_one_api, api, term, species_name, research_topic, filters)
                 for term in terms]
        deadline = _API_DEADLINE_S.get(api)
        timeout = None if deadline is None else max(0.0, started + deadline - time.monotonic())
        done, _ = wait(calls, timeout=timeout)
        pool.shutdown(wait=False, cancel_futures=True)  # never wait for abandoned calls
        if len(done) < len(calls):
            logger.warning("%s: %d of %d searches finished within %.0f s; using those",
                           api, len(done), len(calls), deadline)
        raw = [r for call in calls if call in done for r in call.result()]  # term order

        credit_metered = api == "google_scholar"
        candidates = apply_filters(_deduplicate(raw), filters)
        if api in ("semantic_scholar", "europe_pmc", "openalex"):
            candidates.sort(key=lambda r: r.get("citation_count") or 0, reverse=True)
        candidates = candidates[:self._CREDIT_API_CAP if credit_metered else self._SCORE_POOL]
        self._score(candidates, species_name, research_topic)
        # Stable sort: relevant first, citation order kept within each group.
        results = sorted(candidates, key=lambda r: bool(r.get("is_low_confidence")))
        results = results[:self._CREDIT_API_CAP if credit_metered else self._FREE_API_CAP]

        # E6.3: management-core topics put confident, management-applicable
        # papers first (False < True).
        if is_management_core:
            results.sort(key=lambda r: (r.get("is_low_confidence", False),
                                        not r.get("management_applicable", True)))
        if api == "google_scholar":
            logger.info("Google Scholar: %d results (credit %d/%d used this run)",
                        len(results), len(terms), _GS_TERM_CAP)
        self._report(api, results)
        return results

    def _search_tavily(self, species_name: str, research_topic: str) -> List[Dict[str, Any]]:
        """Tavily: one grey-literature call per topic run (1 credit), never per search term."""
        tv_results: List[Dict[str, Any]] = []
        try:
            grey_query = build_grey_lit_query(species_name, research_topic)
            domains = _GREY_LIT_DOMAINS.get(research_topic, [])
            data = tavily_search_json(
                query=grey_query,
                max_results=5,
                search_depth="basic",
                include_answer=False,
                include_domains=domains if domains else None,
                exclude_domains=_EXCLUDE_FROM_TAVILY,
            )
            if "error" not in data:
                for r in data.get("results", []):
                    tv_results.append(self._normalise_tavily_result(r, grey_query, grey_query, species_name))
            elif data.get("error") == "credits_exhausted":
                logger.warning("Tavily credits exhausted — grey literature skipped for this run")

            # exclude_domains in the API call is best-effort only — Tavily does
            # not guarantee it, so we filter here as a reliable safety net.
            tv_results = [r for r in tv_results if r.get("domain") not in _EXCLUDE_FROM_TAVILY]

            # Title-based dedup: the same paper can appear from multiple hosts
            # (e.g., publisher site + ResearchGate mirror). Tavily results have
            # doi=None so URL-based dedup misses these. Results arrive ordered
            # by score, so keeping the first occurrence keeps the best-scored one.
            seen_titles: set = set()
            deduped_tv: list = []
            for r in tv_results:
                norm_title = r.get("title", "").strip().lower().rstrip(".")
                if norm_title and norm_title in seen_titles:
                    continue
                seen_titles.add(norm_title)
                deduped_tv.append(r)
            tv_results = deduped_tv
        except Exception as e:
            logger.warning("Tavily failed: %s", e)
        self._score(tv_results, species_name, research_topic)
        self._report("tavily", tv_results)
        return tv_results

    @staticmethod
    def _score(results: List[Dict[str, Any]], species_name: str, research_topic: str) -> None:
        """Relevance-score in place, one batch at a time across APIs."""
        if results:
            with _SCORING:
                score_relevance(results, species_name, research_topic)

    def _report(self, api: str, results: List[Dict[str, Any]]) -> None:
        if self.on_api_results is not None:
            self.on_api_results(api, list(results))

    def _normalise_tavily_result(
        self,
        r: Dict[str, Any],
        search_term: str,
        full_query: str,
        species_name: str,
    ) -> Dict[str, Any]:
        """Convert a raw Tavily result into the standardised schema."""
        domain = extract_domain(r.get("url", ""))
        return {
            "title": r.get("title") or "",
            "url": r.get("url") or "",
            "domain": domain,
            "score": r.get("score") or 0.0,
            "source_api": "tavily",
            "doi": None,
            "has_pdf": False,
            "pdf_url": None,
            "publication_year": None,
            "journal_name": _DOMAIN_TO_INSTITUTION.get(domain),  # institution name
            "citation_count": None,
            "content_category": "web_search",
            "_abstract": r.get("content") or "",  # stripped after relevance scoring
            "search_term_used": search_term,
            "full_query_used": full_query,
            "species_context": species_name,
        }

    def _cache_results(
        self,
        ss_results: List[Dict[str, Any]],
        pmc_results: List[Dict[str, Any]],
        tv_results: List[Dict[str, Any]],
        oa_results: List[Dict[str, Any]],
        doaj_results: List[Dict[str, Any]],
        gs_results: List[Dict[str, Any]],
        species_name: str,
        research_topic: str,
        search_terms: List[str],
    ) -> Dict[str, str]:
        """Write per-API cache files into subdirectories and return {api: path}."""
        if not self.enable_caching:
            return {}

        api_cache_paths: Dict[str, str] = {}
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_species = species_name.replace(" ", "_").replace(".", "")

        try:
            base_dir = get_search_results_dir()

            api_data = {
                "semantic_scholar": ss_results,
                "europe_pmc": pmc_results,
                "openalex": oa_results,
                "doaj": doaj_results,
                "google_scholar": gs_results,
                "tavily": tv_results,
            }

            for api_name, results in api_data.items():
                if not results:
                    continue
                api_dir = base_dir / api_name
                api_dir.mkdir(parents=True, exist_ok=True)
                filename = f"{api_name}_search_results_{safe_species}_{timestamp}.json"
                filepath = str(api_dir / filename)
                _write_cache_file(
                    filepath,
                    species=species_name,
                    research_topic=research_topic,
                    search_terms=search_terms,
                    api=api_name,
                    results=results,
                )
                api_cache_paths[api_name] = filepath

        except Exception as e:
            logger.warning("Caching failed: %s", e)

        return api_cache_paths


# ============================================================================
# DEDUPLICATION
# ============================================================================

def _deduplicate(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Deduplicate results by DOI, then by URL for no-DOI entries.

    - Same DOI across multiple APIs/search terms: merge into one entry, accumulate source_api.
    - No DOI: deduplicate by URL instead (handles SS papers returned by multiple search terms).
    - No DOI and no URL: always kept (rare edge case).
    """
    seen_doi: Dict[str, Dict[str, Any]] = {}
    seen_url: Dict[str, Dict[str, Any]] = {}

    def _merge_api(existing: Dict[str, Any], incoming: Dict[str, Any]) -> None:
        """Accumulate source_api from incoming into existing."""
        api = incoming.get("source_api")
        new_apis = [api] if isinstance(api, str) else (api or [])
        for a in new_apis:
            if a not in existing["source_api"]:
                existing["source_api"].append(a)

    def _to_list_entry(result: Dict[str, Any]) -> Dict[str, Any]:
        entry = result.copy()
        api = entry.get("source_api")
        entry["source_api"] = [api] if isinstance(api, str) else (api or [])
        return entry

    for result in results:
        doi = normalize_doi(result.get("doi"))
        url = result.get("url") or ""

        if doi:
            if doi not in seen_doi:
                seen_doi[doi] = _to_list_entry(result)
            else:
                _merge_api(seen_doi[doi], result)
        elif url:
            if url not in seen_url:
                seen_url[url] = _to_list_entry(result)
            else:
                _merge_api(seen_url[url], result)
        else:
            # No DOI, no URL — keep as-is (shouldn't normally occur)
            seen_url[id(result)] = _to_list_entry(result)

    return list(seen_doi.values()) + list(seen_url.values())


# ============================================================================
# CACHE HELPERS
# ============================================================================

def _write_cache_file(
    filepath: str,
    *,
    species: str,
    research_topic: str,
    search_terms: List[str],
    api: str,
    results: List[Dict[str, Any]],
) -> None:
    cache_data = {
        "species": species,
        "research_topic": research_topic,
        "search_terms": search_terms,
        "api": api,
        "timestamp": datetime.now().isoformat(),
        "total_results": len(results),
        "results": results,
    }
    write_json_atomic(filepath, cache_data)


# ============================================================================
# PIPELINE CONSTRUCTION
# ============================================================================

def create_source_finding_pipeline(enable_caching: bool = True) -> Pipeline:
    """
    Create and configure the source finding pipeline.

    Pipeline flow: Search Terms → [Semantic Scholar + Europe PMC + OpenAlex + DOAJ +
    Google Scholar + Tavily] → Deduplicated Results
    Search terms are provided externally (from registry or AI agent).

    Returns:
        Configured Pipeline object ready for execution
    """
    pipeline = Pipeline()
    pipeline.add_component(
        "search_executor", SearchExecutorComponent(enable_caching=enable_caching)
    )
    return pipeline


# ============================================================================
# CONVENIENCE FUNCTIONS
# ============================================================================

def run_source_finding_pipeline(
    research_topic: str,
    species_name: str,
    search_terms: Optional[List[str]] = None,
    enable_caching: bool = True,
    search_filters: Optional[Dict[str, Any]] = None,
    on_api_results: Optional[Callable[[str, List[Dict[str, Any]]], None]] = None,
) -> Dict[str, Any]:
    """
    Convenience function to run the source finding pipeline with predefined search terms.

    For anchor topics: Search terms should come from StandardTopicRegistry
    For custom topics:  Search terms should come from SearchTermGeneratorAgent (CTS)

    Args:
        research_topic:  Research focus area (for context and caching)
        species_name:    Scientific name of the species (required)
        search_terms:    List of search terms to execute (required)
        enable_caching:  Whether to enable result caching
        search_filters:  Optional filter dict with keys:
                           year_min, year_max, min_citations,
                           open_access_only, include_grey_literature
        on_api_results:  Optional callback(api, results), called from a worker
                         thread as each API finishes (#104), with that API's
                         results before cross-API deduplication.

    Returns:
        Dictionary containing pipeline results with search_results, total_results,
        cache_filepath, and api_breakdown.
    """
    if not search_terms:
        raise ValueError(
            "search_terms must be provided. "
            "Use StandardTopicRegistry.get_search_terms() for anchor topics "
            "or SearchTermGeneratorAgent for custom topics."
        )

    pipeline = create_source_finding_pipeline(enable_caching=enable_caching)
    pipeline.get_component("search_executor").on_api_results = on_api_results

    result = pipeline.run({
        "search_executor": {
            "search_terms": search_terms,
            "species_name": species_name,
            "research_topic": research_topic,
            "search_filters": search_filters or {},
        }
    })

    return result

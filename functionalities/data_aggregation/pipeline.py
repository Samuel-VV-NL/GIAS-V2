#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Species database search: resolve the name, then query every name variant in
all six databases (the databases run in parallel per name) and save the raw
answers for the fact memory.
"""

import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from typing import Dict, Any, Optional

# Import API components and agents
from functionalities.data_aggregation.api.gbif import GBIFComponent
from functionalities.data_aggregation.api.wrims import WRiMSComponent
from functionalities.data_aggregation.api.IUCN import IUCNComponent
from functionalities.data_aggregation.api.easin import EASINComponent
from functionalities.data_aggregation.api.aquanis import AquaNISComponent
from functionalities.data_aggregation.api.cabi_sparql import CABIComponent
from core.services.species_resolver import resolve_species
from core.utils.universal_identifier import generate_cache_id
from core.cache_layer.raw_data_store import RawDataStore
from core.utils.subrequest_failures import collect


# Each database class owns the full path for its source: API request, flattening and
# saving the raw answer. GBIFComponent and WRiMSComponent are the reference
# implementations; IUCN, EASIN, AquaNIS and CABI follow the same contract.

# ============================================================================
# PARALLEL API EXECUTION COMPONENT
# ============================================================================

# Map each component's cache_status vocabulary to a frontend bar state.
# All 6 API components return exactly these three values.
# The six databases every name is queried in, in the order the search page shows them.
DATABASE_NAMES = ("GBIF", "WRiMS", "IUCN", "EASIN", "AquaNIS", "CABI")

_DB_STATUS_MAP = {
    "raw_saved": "found",
    "no_data": "no_data",
    "error": "fail",
}


class ParallelDatabaseQuery:
    """
    Queries all 6 databases concurrently for one name.

    Each database's run() executes in its own thread (ThreadPoolExecutor). The
    fan-in / as_completed loop runs on the calling thread, so db_progress_callback
    fires there too.

    Thread safety: each child writes to its own RawDataStore source subdirectory
    (one isolated file per species×source), so concurrent save_raw_data calls never
    collide. No lock required.
    """

    def __init__(self):
        """Instantiate one API component per source database, reusing their fetch/store logic."""
        # Reuse the existing component bodies — no fetch/store reimplementation.
        self._gbif = GBIFComponent()
        self._sources = list(zip(DATABASE_NAMES, (self._gbif, WRiMSComponent(), IUCNComponent(), EASINComponent(),
                                                  AquaNISComponent(), CABIComponent())))
        # Set by the caller before run()
        self.raw_store = None
        # Optional callback(db_name, status, done, total) — fired as each DB returns
        self.db_progress_callback = None

    def set_accepted_gbif_key(self, key: int) -> None:
        """GBIF returns data only for names it files under this species (#112)."""
        self._gbif.accepted_key = key

    def _run_one(self, name: str, comp, species_name: str) -> str:
        """Run a single DB component, log the outcome, return its mapped bar status."""
        started = time.monotonic()
        error = None
        with collect() as failed_subrequests:
            try:
                result = comp.run(species_name=species_name, raw_store=self.raw_store)
                cache_status = result.get("cache_status", "error")
            except Exception as e:
                print(f"Error in {name} parallel run: {str(e)}")
                cache_status = "error"
                error = str(e)
        status = _DB_STATUS_MAP.get(cache_status, "fail")
        self._log_run(name, species_name, status, started, error, failed_subrequests)
        return status

    def _log_run(self, db: str, species_name: str, status: str, started: float,
                 error: Optional[str], failed_subrequests: list) -> None:
        """Append one line to the run log so "no data" can be told apart from "endpoint failed"."""
        n_records = 0
        if status == "found":
            data = self.raw_store.load_raw_data(species_name, db) or {}
            n_records = sum(len(v) for v in data.values() if isinstance(v, list))
        self.raw_store.append_runlog({
            "name": species_name,
            "db": db,
            "status": {"found": "data", "no_data": "no_data", "fail": "error"}[status],
            "n_records": n_records,
            "elapsed_s": round(time.monotonic() - started, 2),
            "error": error,
            "failed_subrequests": failed_subrequests,
            "ts": datetime.now().isoformat(),
        })

    def run(self, species_name: str) -> Dict[str, str]:
        """Query all 6 databases concurrently for one name; returns {database: status}."""
        total = len(self._sources)
        done = 0
        statuses: Dict[str, str] = {}

        # copy_context: workers keep the job's workspace and run id (#125).
        with ThreadPoolExecutor(max_workers=total) as executor:
            future_to_name = {
                executor.submit(copy_context().run, self._run_one, name, comp, species_name): name
                for name, comp in self._sources
            }
            for future in as_completed(future_to_name):
                name = future_to_name[future]
                status = future.result()
                statuses[name] = status
                done += 1
                if self.db_progress_callback:
                    self.db_progress_callback(name, status, done, total)

        print(f"✓ Parallel API query complete for '{species_name}': {statuses}")
        return statuses


def run_species_database_pipeline_with_synonyms(user_input: str, progress_callback=None, db_progress_callback=None, resolution_callback=None,
                                                 resolution_step_callback=None) -> Dict[str, Any]:
    """
    Run the synonym-aware species data collection pipeline.

    This is the main entry point for synonym-aware processing. It:
    1. Resolves the species name and its synonyms from taxonomic databases
    2. Creates a universal ID for grouping all variant data
    3. Queries every name, once, in all six databases
    4. Files the fields the mapping table does not know with the AI fallback

    Args:
        user_input: User's species name query (can be common name, misspelled, etc.)

    Returns:
        Dict containing:
            - universal_id: Species identifier
            - gbif_key: GBIF usage key
            - original_query: User's input
            - corrected_name: Validated scientific name
            - validation_result: Full Mistral validation response
            - status: Overall pipeline status
    """

    print(f"\n{'='*70}")
    print(f"SYNONYM-AWARE SPECIES SEARCH")
    print(f"{'='*70}")
    print(f"User Input: '{user_input}'\n")

    try:
        # Step 1: Resolve species name and synonyms from taxonomic databases
        print("Step 1: Resolving species name and synonyms...")
        cache_id = generate_cache_id(user_input)
        resolution = resolve_species(user_input, universal_id=cache_id, on_step=resolution_step_callback)
        corrected_name = resolution["corrected_name"]
        gbif_key = resolution["gbif_key"]
        synonym_list = resolution["synonym_list"]
        synonym_sources_failed = resolution.get("synonym_sources_failed", [])

        print(f"✓ Corrected name: '{corrected_name}' (confidence: {resolution['confidence']})")
        print(f"✓ GBIF Key: {gbif_key}")
        print(f"✓ Cache ID: {cache_id}")
        print(f"✓ Synonyms to query ({len(synonym_list)}):")
        for i, name in enumerate(synonym_list, 1):
            print(f"    {i}. {name}")

        # Report resolution result to the frontend (corrected name + variants)
        # before the synonym loop begins (None = no-op, safe for CLI usage).
        if resolution_callback:
            resolution_callback(corrected_name=corrected_name, synonym_list=synonym_list)

        # Step 2: every name in every database, each name once, in list order.
        print("\nStep 2: Querying the databases for every name...")
        raw_store = RawDataStore(universal_id=cache_id)
        databases = ParallelDatabaseQuery()
        databases.raw_store = raw_store
        databases.set_accepted_gbif_key(gbif_key)
        databases.db_progress_callback = db_progress_callback  # per database
        seen = set()
        names = [n for n in synonym_list if not (n.lower().strip() in seen or seen.add(n.lower().strip()))]
        for i, name in enumerate(names, 1):
            print(f"\n{'='*70}\nQuerying {i}/{len(synonym_list)}: '{name}'\n{'='*70}")
            if progress_callback:  # per name
                progress_callback(current=i, total=len(synonym_list), current_name=name)
            databases.run(species_name=name)
        raw_store.mark_search_done()

        # Step 3: the AI fallback files the facts the mapping table does not know (#148).
        from core.services.topic_judge import judge_unplaced_facts
        from core.utils.session_context import get_session_cache_base
        print("\nStep 3: Filing fields the mapping table does not know (AI fallback)...")
        judge_unplaced_facts(get_session_cache_base(create=False), cache_id)

        print(f"\n{'='*70}")
        print(f"PIPELINE COMPLETE")
        print(f"{'='*70}")
        print(f"Cache ID: {cache_id}")
        print(f"{'='*70}\n")

        return {
            "universal_id": cache_id,
            "gbif_key": gbif_key,
            "original_query": user_input,
            "corrected_name": corrected_name,
            "all_synonyms_searched": synonym_list,
            "synonym_sources_failed": synonym_sources_failed,
            "status": "success"
        }

    except Exception as e:
        print(f"\n❌ Pipeline failed: {str(e)}")
        import traceback
        traceback.print_exc()
        return {
            "universal_id": "",
            "gbif_key": 0,
            "original_query": user_input,
            "corrected_name": "",
            "status": "error",
            "error_message": str(e)
        }

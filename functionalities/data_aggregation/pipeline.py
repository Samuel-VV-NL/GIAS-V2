#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Species Database Integration Pipeline
A Haystack Pipeline for extracting species information from multiple databases.
"""

import json
import logging
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from typing import Dict, Any, Optional

# Haystack imports
from haystack import component, Pipeline
from haystack.components.routers import ConditionalRouter
from haystack.dataclasses import ChatMessage

# Import API components and agents
from functionalities.data_aggregation.api.gbif import GBIFComponent, _get_gbif_species_match
from functionalities.data_aggregation.api.wrims import WRiMSComponent
from functionalities.data_aggregation.api.IUCN import IUCNComponent
from functionalities.data_aggregation.api.easin import EASINComponent
from functionalities.data_aggregation.api.aquanis import AquaNISComponent
from functionalities.data_aggregation.api.cabi_sparql import CABIComponent
from functionalities.data_aggregation.orchestration.synonym_coordinator import SynonymCoordinator
from core.services.categorize_to_json import CategorizationComponent
from core.services.species_resolver import resolve_species
from core.utils.universal_identifier import generate_cache_id
from core.cache_layer.raw_data_store import RawDataStore
from core.utils.config_loader import get_api_key
from core.utils.subrequest_failures import collect

# Import Streamlit for caching (if available)
try:
    import streamlit as st
except ImportError:
    st = None


# Each database is a self-contained Haystack component that owns the full path for its
# source: API extraction, flattening/standardization through the universal SQL layer, and
# caching in SQLite. GBIFComponent and WRiMSComponent are the reference implementations;
# the remaining API components (IUCN, EASIN, AquaNIS, CABI) follow the same contract.

# ============================================================================
# PARALLEL API EXECUTION COMPONENT
# ============================================================================

# Map each component's cache_status vocabulary to a frontend bar state.
# All 6 API components return exactly these three values.
_DB_STATUS_MAP = {
    "raw_saved": "found",
    "no_data": "no_data",
    "error": "fail",
}


@component
class ParallelAPIComponent:
    """
    Queries all 6 databases concurrently for one synonym.

    Fans out to the 6 database components for the synonym-aware pipeline. Each child component's run() is reused unchanged
    and executed in its own thread (ThreadPoolExecutor). The fan-in / as_completed
    loop runs on the calling (pipeline) thread, so db_progress_callback fires there
    too — safe to update Streamlit widgets from it.

    Thread safety: each child writes to its own RawDataStore source subdirectory
    (one isolated file per species×source), so concurrent save_raw_data calls never
    collide. No lock required.
    """

    def __init__(self):
        """Instantiate one API component per source database, reusing their fetch/store logic."""
        # Reuse the existing component bodies — no fetch/store reimplementation.
        self._gbif = GBIFComponent()
        self._sources = [
            ("GBIF", self._gbif),
            ("WRiMS", WRiMSComponent()),
            ("IUCN", IUCNComponent()),
            ("EASIN", EASINComponent()),
            ("AquaNIS", AquaNISComponent()),
            ("CABI", CABIComponent()),
        ]
        # Set externally before pipeline.run() (mirrors the legacy per-component pattern)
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

    @component.output_types(species_name=str, ready=bool)
    def run(self, species_name: str) -> Dict[str, Any]:
        """
        Query all 6 databases concurrently for one synonym.

        Returns species_name + ready, which the downstream ConditionalRouter waits on.
        """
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
        return {"species_name": species_name, "ready": True}


# ============================================================================
# SYNONYM-AWARE PIPELINE (WITH HAYSTACK LOOP ARCHITECTURE)
# ============================================================================

def create_synonym_aware_pipeline(max_runs: int) -> Pipeline:
    """
    Create synonym-aware species database pipeline with Haystack loop architecture.

    Pipeline supports:
    - Iterative querying of all synonym name variants
    - Genuinely parallel API execution: all 6 databases (GBIF, WRiMS, IUCN,
      EASIN, AquaNIS, CABI) queried concurrently per synonym via ParallelAPIComponent
    - Loop-based architecture using Haystack native features
    - Universal ID grouping for all variant data

    Returns:
        Configured Pipeline with loop connections
    """

    # The loop runs each component once per synonym, so the guard must scale with
    # the synonym count (max_runs = len(synonym_list) + buffer). A fixed cap would
    # crash any species with more variants than the cap.
    pipeline = Pipeline(max_runs_per_component=max_runs)

    # Add orchestration components
    pipeline.add_component("synonym_coordinator", SynonymCoordinator())

    # Add the parallel API component (queries all 6 databases concurrently)
    pipeline.add_component("parallel_api", ParallelAPIComponent())

    # Add categorization
    pipeline.add_component("categorization", CategorizationComponent())

    # ========================================================================
    # FORWARD CONNECTIONS: SynonymCoordinator → ParallelAPIComponent
    # ========================================================================

    # Pass next_synonym to the parallel API component.
    # NOTE: raw_store is set directly on the component (see run function below) —
    # Haystack connections can't pass complex Python objects like RawDataStore.
    pipeline.connect("synonym_coordinator.next_synonym", "parallel_api.species_name")

    # ========================================================================
    # CONDITIONAL ROUTING: ConditionalRouter (loop back OR categorize)
    # ========================================================================

    # Add ConditionalRouter to decide: continue loop OR run categorization
    conditional_router = ConditionalRouter(
        routes=[
            {
                # Continue looping when not complete (and APIs are ready)
                "condition": "{{is_complete == False and ready == True}}",
                "output": "{{is_complete}}",
                "output_name": "continue_loop",
                "output_type": bool
            },
            {
                # Proceed to categorization when complete (and APIs are ready)
                "condition": "{{is_complete == True and ready == True}}",
                "output": "{{universal_id}}",
                "output_name": "categorize",
                "output_type": str
            }
        ]
    )
    pipeline.add_component("conditional_router", conditional_router)

    # SynonymCoordinator → ConditionalRouter
    pipeline.connect("synonym_coordinator.is_complete", "conditional_router.is_complete")
    pipeline.connect("synonym_coordinator.universal_id", "conditional_router.universal_id")

    # ParallelAPIComponent triggers the router after all 6 DBs complete
    # Router waits for ready=True before evaluating conditions
    pipeline.connect("parallel_api.ready", "conditional_router.ready")

    # ConditionalRouter → Loop back to SynonymCoordinator (only when is_complete=False)
    pipeline.connect("conditional_router.continue_loop", "synonym_coordinator.loop_trigger")

    # ConditionalRouter → Categorization (only when is_complete=True)
    pipeline.connect("conditional_router.categorize", "categorization.universal_id")

    return pipeline


def run_species_database_pipeline_with_synonyms(user_input: str, progress_callback=None, db_progress_callback=None, resolution_callback=None,
                                                 resolution_step_callback=None) -> Dict[str, Any]:
    """
    Run the synonym-aware species data collection pipeline.

    This is the main entry point for synonym-aware processing. It:
    1. Validates the species name with Mistral AI
    2. Gets synonyms from the validation
    3. Creates a universal ID for grouping all variant data
    4. Runs the Haystack loop pipeline to query all synonyms
    5. Categorizes all collected data into a single JSON

    Args:
        user_input: User's species name query (can be common name, misspelled, etc.)

    Returns:
        Dict containing:
            - universal_id: Species identifier
            - gbif_key: GBIF usage key
            - original_query: User's input
            - corrected_name: Validated scientific name
            - validation_result: Full Mistral validation response
            - categorized_path: Path to categorized JSON
            - categorization_status: "success" or "partial" or "error"
            - status: Overall pipeline status
    """

    print(f"\n{'='*70}")
    print(f"SYNONYM-AWARE PIPELINE (Haystack Architecture)")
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

        # Step 2: Create and run synonym-aware pipeline
        print("\nStep 2: Running Haystack loop pipeline...")
        pipeline = create_synonym_aware_pipeline(max_runs=len(synonym_list) + 5)

        # Create RawDataStore for this species
        raw_store = RawDataStore(universal_id=cache_id)

        # Set raw_store directly on the parallel API component
        # (Can't pass complex objects through Haystack pipeline connections)
        parallel_api = pipeline.get_component("parallel_api")
        parallel_api.raw_store = raw_store
        parallel_api.set_accepted_gbif_key(gbif_key)

        # Wire progress callbacks (None = no-op, safe for CLI usage):
        #   progress_callback     → per-synonym (coordinator)
        #   db_progress_callback  → per-database (parallel API component)
        pipeline.get_component("synonym_coordinator").progress_callback = progress_callback
        parallel_api.db_progress_callback = db_progress_callback

        # Initialize pipeline with synonym list and cache_id
        result = pipeline.run({
            "synonym_coordinator": {
                "initial_synonyms": synonym_list,
                "universal_id": cache_id  # Still using 'universal_id' key for backward compatibility
            }
        })

        # Extract results
        categorized_path = result.get("categorization", {}).get("categorized_path")
        categorization_status = result.get("categorization", {}).get("categorization_status")

        print(f"\n{'='*70}")
        print(f"PIPELINE COMPLETE")
        print(f"{'='*70}")
        print(f"Cache ID: {cache_id}")
        print(f"Categorized Data: {categorized_path}")
        print(f"Status: {categorization_status}")
        print(f"{'='*70}\n")

        return {
            "universal_id": cache_id,
            "gbif_key": gbif_key,
            "original_query": user_input,
            "corrected_name": corrected_name,
            "categorized_path": categorized_path,
            "categorization_status": categorization_status,
            "all_synonyms_searched": synonym_list,
            "synonym_sources_failed": synonym_sources_failed,
            "status": "success" if categorization_status == "success" else "partial"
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
            "categorized_path": "",
            "categorization_status": "error",
            "status": "error",
            "error_message": str(e)
        }


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2:
        print("Usage: python -m functionalities.data_aggregation.pipeline <species name>")
        sys.exit(1)

    result = run_species_database_pipeline_with_synonyms(sys.argv[1])
    print(f"\nStatus: {result.get('categorization_status')}  |  universal_id: {result.get('universal_id')}")
    print(f"Categorized data: {result.get('categorized_path')}")
    sys.exit(0 if result.get("categorization_status") == "success" else 1)

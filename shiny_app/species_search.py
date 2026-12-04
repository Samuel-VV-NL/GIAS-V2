# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Species search as a workspace job (#105). Framework-neutral: no Shiny imports.

Maps the species pipeline's three callbacks onto one progress dict. Every
callback goes through update(), so each resolution step, each synonym start and
each database result is a cancel point. A call in progress is not interruptible:
after Cancel, the current resolution step or the current synonym's database calls
finish first.

Unlike the Streamlit ingest view, this does not clear the workspace cache when
the species changes; whether the Shiny Search view should is a parity decision
for the real port.
"""

import copy

from functionalities.data_aggregation.pipeline import run_species_database_pipeline_with_synonyms


def species_search_job(species_name: str, update) -> dict:
    # Rows are built as databases report, so the list of sources stays in the backend.
    databases: dict[str, dict] = {}
    update(stage="resolve", query=species_name)

    def on_resolution(corrected_name, synonym_list):
        update(stage="query", corrected_name=corrected_name, synonyms=list(synonym_list))

    def on_resolution_step(label: str) -> None:
        update(resolve_step=label)  # also a cancel point between resolution steps (#94)

    def on_synonym(current: int, total: int, current_name: str) -> None:
        update(synonym={"current": current, "total": total, "name": current_name})

    def on_database(db_name: str, status: str, done: int, total: int) -> None:
        row = databases.setdefault(db_name, {"queried": 0, "found": 0, "last": ""})
        row["queried"] += 1
        row["last"] = status
        if status == "found":
            row["found"] += 1
        update(databases=copy.deepcopy(databases))

    result = run_species_database_pipeline_with_synonyms(
        species_name,
        progress_callback=on_synonym,
        db_progress_callback=on_database,
        resolution_callback=on_resolution,
        resolution_step_callback=on_resolution_step,
    )
    if result.get("status") == "error":
        raise RuntimeError(result.get("error_message", "Unknown error"))
    update(stage="done")
    return result

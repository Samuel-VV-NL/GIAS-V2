# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Fact memory (#53): one typed, traceable memory of everything GIAS knows about a species.

Two layers, both rebuilt by code from the inputs already on disk (raw API files,
extraction files, the species resolution, stored paper markdown). Nothing in
here is edited by hand or written by an LLM, so the memory can never disagree
with its inputs: when an input changes, the memory is rebuilt.

- Layer 1, evidence (`evidence.jsonl`): one record per database record or per
  paper passage, with a stable id, its source, the name that found it, a
  locator, the method, the primary topic, and a status (kept / removed /
  dropped) so facts that never reach the report stay countable.
- Layer 2, observations (`observations.jsonl`): one row per typed observation
  (occurrence, introduction_event, pathway, impact, measure, listing,
  interaction), each pointing back to its evidence record(s).
- `sources.json`: one record per database taxon record or paper.

Storage is JSONL per species inside the workspace folder
(`<workspace>/fact_memory/<universal_id>/`), so it is keyed by workspace id like
every other cache file and readable by graph tools, notebooks and models.
"""

from core.fact_memory.store import build_memory, databases_off, load_memory, memory_dir, set_database_off

__all__ = ["build_memory", "databases_off", "load_memory", "memory_dir", "set_database_off"]

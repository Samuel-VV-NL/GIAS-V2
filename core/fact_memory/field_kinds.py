# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""What each database field is (#53): content, a listing, metadata, or not data at all.

The audit found about half of today's database "facts" are housekeeping, empty
values, duplicates or code defaults. This table decides per field; a field not
listed is `content`. Every record stays in the memory with its kind, so counts
can be made with or without metadata, and a later review can move a field
without touching the build.

Defaults chosen on 2026-12-03 without Sam's per-field review (issue #53, next
step 1). `python -m core.fact_memory.inventory cache` prints the evidence behind them.
"""

# Source metadata: who the record is, not what it says about the species.
HOUSEKEEPING = {
    "species_name", "authority", "authorship", "metadata", "source",
    "easin_id", "easin_url", "cabi_url", "datasheet_urls", "external_references",
    "references", "sources", "media", "citation",
}

# Facts about the database record itself (WRiMS `found_in_worms`, ...).
RECORD_METADATA = {
    "found_in_worms", "is_extinct", "is_terrestrial", "modified",
    "last_revision_date", "status", "has_impact", "historical_assessments",
}

# Listing and status flags: become `listing` observations.
LISTING = {
    "is_eu_concern", "is_ms_concern", "is_outermost_concern", "is_horizon_scanning",
    "concerned_outermost_regions", "concerned_member_states", "conservation_status",
}

# Verbatim copies of the API reply next to the normalised fields: duplicates.
# Legal / official listings (EU Regulation, member states, horizon scanning); the
# IUCN Red List status is a conservation assessment. Read by the report's status box.
REGULATORY_LISTING = LISTING - {"conservation_status"}

RAW_DUPLICATE = {"raw_easin_data", "raw_aquanis_data"}

# Defaults the client used to invent when the API sent nothing (#49).
CODE_DEFAULT = {"is_established", "invasion_status", "risk_level"}

# AquaNIS summaries built from its own `introduction_records` (each item is in a
# record; checked on 3 species, 2026-12-07): counting them again doubles
# pathways, habitats, source regions and ports (#239).
DERIVED = {"pathways_aquanis", "pathways_easin", "habitat_types", "source_regions",
           "introduction_ports", "introduction_ports_vicinity"}

# Map layers, kept, not counted as facts: GBIF's count of every occurrence
# record beside the density layer (`occurrence_summary`, #175). No longer
# fetched, `occurrence_sample` (50 points) stays listed: caches saved before
# #175 still hold it, and their rebuilt memory must not count it as 50 facts.
MAP_LAYER = {"occurrence_sample", "occurrence_summary"}


def field_kind(field: str) -> str:
    if field in HOUSEKEEPING:
        return "housekeeping"
    if field in RECORD_METADATA:
        return "record_metadata"
    if field in LISTING:
        return "listing"
    if field in RAW_DUPLICATE:
        return "raw_duplicate"
    if field in DERIVED:
        return "derived"
    if field in MAP_LAYER:
        return "map_layer"
    if field in CODE_DEFAULT:
        return "code_default"
    return "content"


def is_empty(value) -> bool:
    """None, blank, empty containers, or a dict whose values are all empty."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple)):
        return all(is_empty(v) for v in value)
    if isinstance(value, dict):
        return all(is_empty(v) for v in value.values())
    return False


# Kinds that count as facts about the species. Everything else is kept in the
# memory, marked, but not counted and not shown as a fact.
FACT_KINDS = ("content", "listing")

#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
JSON Loader Component
=====================

Haystack component that loads a species' facts for the report from the fact
memory (#147, #108), in the {topic: {field: [entry]}} shape the report
components read. Paper passages count once the user approved them. The
country table gets the map's country statuses (`views.country_statuses`, #111)
as `normalized_countries`, so the report, the map and the Knowledge base agree.
"""

from typing import Dict, List, Any
from haystack import component

from functionalities.report_generation.display_utils import COUNTRY_STATUS_LABEL


@component
class JSONLoaderComponent:
    """Loads a species' facts from the fact memory for the report."""

    def __init__(self):
        """Initialize the JSON loader component."""
        pass

    @component.output_types(
        categorized_data=Dict[str, Any],
        all_categories=List[str],
        sources=List[str],
        species_name=str,
        universal_id=str
    )
    def run(self, species_name: str, universal_id: str) -> Dict[str, Any]:
        """
        Load a species' facts from the fact memory, shaped like the old categorized data.

        Args:
            species_name: Scientific name of the species
            universal_id: Universal species identifier

        Returns:
            Dict with:
                - categorized_data: Full categorized_fields dict
                - all_categories: List of all category names
                - sources: List of data sources
                - species_name: Echo of input species name
                - universal_id: Echo of input universal ID
        """
        from core.fact_memory import load_memory, views
        from core.utils.session_context import get_session_cache_base

        try:
            memory = load_memory(get_session_cache_base(create=False), universal_id)
            topics = {e["topic"] for e in views.facts(memory)}
            categorized_fields = {t: views.topic_fields(memory, t) for t in topics}
            # The GBIF points are a map layer, not facts; the report counts them in a tile.
            points = views.topic_fields(memory, "", also_fields=("occurrence_sample",))
            if points:
                categorized_fields.setdefault("distribution_and_status", {}).update(points)
            # The date a regulatory list took the species in (GBIF "entry into force").
            by_id = {e["fact_id"]: e for e in memory["evidence"]}
            for o in memory["observations"]:
                rec = by_id.get(o["fact_ids"][0])
                if (o["kind"] == "listing" and o["slots"].get("list_type") == "regulatory" and o["slots"].get("year")
                        and rec and isinstance(rec["value"], dict) and rec["value"].get("description")):
                    categorized_fields.setdefault("management_biosecurity", {}).setdefault("entry_into_force", []).append(
                        {"value": rec["value"]["description"], "source": rec["db"]})
            statuses = views.country_statuses(memory)["statuses"]
            if statuses:
                categorized_fields.setdefault("distribution_and_status", {})["normalized_countries"] = [{
                    "value": [{"iso2": iso2, "status": status} for iso2, status in sorted(statuses.items())],
                    "source": COUNTRY_STATUS_LABEL}]
            sources = sorted({s["db"] for s in memory["sources"] if s["source_type"] == "database"})

            return {
                'categorized_data': categorized_fields,
                'all_categories': list(categorized_fields),
                'sources': sources,
                'species_name': species_name,
                'universal_id': universal_id
            }

        except Exception as e:
            print(f"ERROR JSONLoaderComponent: Failed to load data: {e}")
            import traceback
            traceback.print_exc()

            return {
                'categorized_data': {},
                'all_categories': [],
                'sources': [],
                'species_name': species_name,
                'universal_id': universal_id
            }


# ============================================================================
# TESTING
# ============================================================================

if __name__ == "__main__":
    print("Testing JSONLoaderComponent")
    print("=" * 40)

    loader = JSONLoaderComponent()

    # Test with a known species
    test_species = "Procambarus clarkii"
    test_id = "urn:lsid:marinespecies.org:taxname:606418"

    result = loader.run(species_name=test_species, universal_id=test_id)

    print(f"\nLoaded {len(result['all_categories'])} categories")
    print(f"Categories: {result['all_categories']}")
    print(f"Sources: {result['sources']}")
    print("\nJSONLoaderComponent test completed!")

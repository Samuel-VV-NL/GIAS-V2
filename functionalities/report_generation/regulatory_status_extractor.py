#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Regulatory Status Extractor Component
======================================

Haystack component that extracts regulatory/listing/status fields from cleaned
species data and renders them as a traceable "Regulatory Status" box.

Every line in the box cites its source database. No AI judgements — facts only.

Which fields are regulatory listings comes from the fact memory's field table
(`core/fact_memory/field_kinds.py`, #146): the listing fields minus the IUCN
conservation status, which is an assessment, not a legal listing. This used to
be a Mistral Small classification call per report.
"""

import copy
from typing import Any, Dict, List

from haystack import component

from core.fact_memory.field_kinds import REGULATORY_LISTING
from functionalities.report_generation.display_utils import (
    INTERNAL_SOURCE_LABELS, ISO2_COUNTRY, NUTS_OUTERMOST,
)

_KNOWN_LABELS = {
    "is_eu_concern": "EU Reg. 1143/2014",
    "is_ms_concern": "Member State concern",
    "is_outermost_concern": "Outermost region concern",
    "is_horizon_scanning": "Horizon scanning",
    "entry_into_force": "Entry into force",
    "concerned_member_states": "Concerned member states",
    "concerned_outermost_regions": "Concerned outermost regions",
}


@component
class RegulatoryStatusExtractor:
    """
    Extracts regulatory/status fields from cleaned data and renders a traceable box.

    Sits in the pipeline between DistributionTableExtractor and the content generator.
    Pops the listing fields from cleaned_data so the content generator does not
    render them again.
    """

    @component.output_types(
        remaining_data=Dict[str, Any],
        regulatory_status=List[Dict[str, Any]],
    )
    def run(self, cleaned_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Extract the regulatory listing fields as structured rows.

        Args:
            cleaned_data: Cleaned species data from DataCleanerComponent.
                          Structure: {category: {field: [{fact, sources, agreement}]}}

        Returns:
            remaining_data: cleaned_data with status fields removed (for content generator)
            regulatory_status: list of {label, value, source} rows, or [] if no status data
        """
        remaining_data = copy.deepcopy(cleaned_data)

        status_keys = [(category, field) for category, fields in cleaned_data.items()
                       for field in fields if field in REGULATORY_LISTING]
        if not status_keys:
            return {"remaining_data": remaining_data, "regulatory_status": []}

        # Pop status fields from remaining_data and collect entries for rendering
        status_entries = []
        for category, field_name in status_keys:
            category_data = remaining_data.get(category, {})
            field_entries = category_data.pop(field_name, None)
            if not field_entries:
                continue
            # Each field may have multiple fact entries (e.g. same field from multiple sources)
            # Flatten: collect all unique facts + all sources
            for entry in field_entries:
                status_entries.append({
                    "field_name": field_name,
                    "fact": entry.get("fact"),
                    "sources": entry.get("sources", []),
                })

        # Drop empty categories left after popping
        empty_cats = [cat for cat, fields in remaining_data.items() if not fields]
        for cat in empty_cats:
            remaining_data.pop(cat)

        if not status_entries:
            return {"remaining_data": remaining_data, "regulatory_status": []}

        rows = self._build_status_rows(status_entries)
        return {"remaining_data": remaining_data, "regulatory_status": rows}

    def _build_status_rows(self, status_entries: List[Dict]) -> List[Dict[str, Any]]:
        """Build structured status rows {label, value, source} for the report
        template. Rows whose only sources are internal processing labels are
        dropped (no citable origin); identical label+value rows are merged. The
        template renders one source chip per row, so `source` is the primary
        (first) visible source."""
        rows: List[Dict[str, Any]] = []
        seen_rows = set()
        for entry in status_entries:
            label = self._humanize_field_name(entry["field_name"])
            value = self._format_value(entry["fact"])
            visible_sources = [s for s in entry["sources"] if s not in INTERNAL_SOURCE_LABELS]
            if not visible_sources:
                continue

            row_key = (label, value)
            if row_key in seen_rows:
                continue
            seen_rows.add(row_key)

            rows.append({"label": label, "value": value, "source": visible_sources[0]})

        return rows

    def _humanize_field_name(self, field_name: str) -> str:
        """Convert a field_name to a human-readable label."""
        if field_name in _KNOWN_LABELS:
            return _KNOWN_LABELS[field_name]
        # Fallback: strip is_ prefix, replace underscores, title-case
        label = field_name
        if label.startswith("is_"):
            label = label[3:]
        return label.replace("_", " ").title()

    def _format_value(self, fact: Any) -> str:
        """Convert an arbitrary fact value to a readable string."""
        if fact is None:
            return "—"
        if isinstance(fact, bool):
            return "Yes" if fact else "No"
        if isinstance(fact, str):
            return fact if fact.strip() else "—"
        if isinstance(fact, dict):
            # Prefer 'description' key (GBIF pattern); fall back to first value
            if "description" in fact:
                return str(fact["description"]).strip() or "—"
            first_val = next(iter(fact.values()), None)
            return str(first_val).strip() if first_val is not None else "—"
        if isinstance(fact, list):
            if not fact:
                return "—"
            first = fact[0]
            if isinstance(first, dict):
                # EASIN member states: [{MS: "ES"}, {MS: "IE"}]
                if "MS" in first:
                    codes = [str(item.get("MS", "")) for item in fact if item.get("MS")]
                    return ", ".join(ISO2_COUNTRY.get(c, c) for c in codes)
                # EASIN outermost regions: [{Region: "FRY3"}, ...]  E3.3
                if "Region" in first:
                    codes = [str(item.get("Region", "")) for item in fact if item.get("Region")]
                    return ", ".join(NUTS_OUTERMOST.get(c, c) for c in codes)
                # Generic: first dict's first non-empty value
                first_val = next((v for v in first.values() if v), None)
                return str(first_val) if first_val is not None else "—"
            return ", ".join(str(v) for v in fact if v)
        return str(fact)

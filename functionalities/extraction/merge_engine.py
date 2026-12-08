# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Merge Engine for Research Data
================================

Merges research facts extracted from one source into a species' categorized data.

merge_extracted_data_dict() is called by the per-source Merge button
(frontend/pages/research/source_extraction.py::_run_source_merge), which then
saves the data and re-runs geo-normalization. It:
1. maps the research topic to a dashboard category
2. converts each extracted field {value, reasoning} to the categorized format
3. skips fields the user rejected and entries already present

"""

import json
import re
from typing import Dict, List, Any, Tuple

# Import topic registry for normalization
from core.registries.topic_registry import StandardTopicRegistry


def detect_data_type(value: Any) -> str:
    """
    Detect the data type of a value.

    Args:
        value: The value to inspect

    Returns:
        String indicating type: "null", "boolean", "number", "string", "list", "dict"
    """
    if value is None:
        return "null"
    elif isinstance(value, bool):
        return "boolean"
    elif isinstance(value, (int, float)):
        return "number"
    elif isinstance(value, str):
        return "string"
    elif isinstance(value, list):
        return "list"
    elif isinstance(value, dict):
        return "dict"
    else:
        return "string"


def normalize_value(value: Any) -> str:
    """
    Normalize a value for comparison in deduplication.

    Args:
        value: The value to normalize

    Returns:
        Normalized string representation
    """
    if isinstance(value, str):
        return value.strip().lower()
    elif isinstance(value, (list, dict)):
        return json.dumps(value, sort_keys=True)
    else:
        return str(value)


def map_research_topic_to_category(research_topic: str, topic_type: str = "standard") -> str:
    """
    Map a research topic name to its corresponding category name.

    For standard topics, uses StandardTopicRegistry for normalization.
    For custom topics, directly converts to snake_case format.

    Args:
        research_topic: Topic name (e.g., "morphological traits" or "Economic impact")
        topic_type: "standard" or "custom" (default: "standard")

    Returns:
        Category name (e.g., "biological_traits" or "economic_impact")

    Raises:
        ValueError: If standard topic cannot be mapped
    """
    # Handle custom topics - directly normalize to snake_case
    if topic_type == "custom":
        key = research_topic.lower().replace(' ', '_').replace('&', '')
        # Collapse every underscore run and trim the ends: a fixed .replace('__', '_')
        # left '___' and leading/trailing '_' behind, splitting one topic into two keys.
        return re.sub(r'_+', '_', key).strip('_')

    # Handle standard topics - use registry
    normalized = StandardTopicRegistry.normalize_topic_name(research_topic)

    if normalized:
        return normalized

    # Topic not recognized
    raise ValueError(
        f"Cannot map research topic '{research_topic}' to a category. "
        f"Valid topics: {StandardTopicRegistry.get_all_topic_keys()}"
    )


def convert_extracted_field_to_categorized(
    field_name: str,
    field_data: Dict[str, Any],
    metadata: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Convert an extracted field to categorized format.

    Args:
        field_name: Name of the field
        field_data: Dict with 'value' and 'reasoning' keys
        metadata: Extraction metadata (source_title, extraction_timestamp, etc.)

    Returns:
        Dict in categorized format with value, data_type, source, etc.
    """
    value = field_data.get('value')
    reasoning = field_data.get('reasoning', '')

    entry = {
        'value': value,
        'data_type': detect_data_type(value),
        'source': metadata.get('source_title', 'Research Source'),
        'categorization_method': 'ai',
        'ai_reasoning': reasoning,
        'extraction_timestamp': metadata.get('extraction_timestamp'),
        'is_research_data': True
    }

    # Propagate verification quality metadata when available
    if 'verification_confidence' in field_data:
        entry['verification_confidence'] = field_data['verification_confidence']
    if 'verification_verdict' in field_data:
        entry['verification_verdict'] = field_data['verification_verdict']
    # A value read from a figure and approved by the user (#150): where it was read.
    if 'figure' in field_data:
        entry['figure'] = field_data['figure']

    return entry


def is_duplicate(new_entry: Dict[str, Any], existing_entries: List[Dict[str, Any]]) -> bool:
    """
    Check if a new entry is a duplicate of existing entries.

    Duplicate = same source AND same normalized value

    Args:
        new_entry: Entry to check
        existing_entries: List of existing entries for this field

    Returns:
        True if duplicate found, False otherwise
    """
    new_source = new_entry['source']
    new_value = normalize_value(new_entry['value'])

    for existing in existing_entries:
        if existing['source'] == new_source:
            if normalize_value(existing['value']) == new_value:
                return True

    return False


def merge_extracted_data_dict(
    extracted_data: Dict[str, Any],
    metadata: Dict[str, Any],
    categorized_data: Dict[str, Any],
    rejected_fields: set = None
) -> Tuple[int, int]:
    """
    Merge an in-memory extracted_data dict into categorized data.
    Used for per-source merges where the caller controls which fields to include.

    Args:
        extracted_data: {field_name: {value, reasoning}, ...}
        metadata: Extraction metadata (research_topic, source_title, topic_type, etc.)
        categorized_data: Categorized data dict (modified in place)
        rejected_fields: Set of field names to exclude (opt-out facts)

    Returns:
        Tuple of (fields_added, fields_skipped)
    """
    rejected_fields = rejected_fields or set()

    research_topic = metadata.get('research_topic', 'unknown')
    topic_type = metadata.get('topic_type', 'standard')
    category_name = map_research_topic_to_category(research_topic, topic_type)

    source_name = metadata.get('source_title', 'Research Source')

    if source_name not in categorized_data.get('sources', []):
        if 'sources' not in categorized_data:
            categorized_data['sources'] = []
        categorized_data['sources'].append(source_name)

    if 'categorized_fields' not in categorized_data:
        categorized_data['categorized_fields'] = {}

    if category_name not in categorized_data['categorized_fields']:
        categorized_data['categorized_fields'][category_name] = {}

    category_dict = categorized_data['categorized_fields'][category_name]

    fields_added = 0
    fields_skipped = 0

    for field_name, field_data in extracted_data.items():
        if field_name in rejected_fields:
            continue

        new_entry = convert_extracted_field_to_categorized(field_name, field_data, metadata)

        if field_name not in category_dict:
            category_dict[field_name] = []

        if is_duplicate(new_entry, category_dict[field_name]):
            fields_skipped += 1
        else:
            category_dict[field_name].append(new_entry)
            fields_added += 1

    return fields_added, fields_skipped

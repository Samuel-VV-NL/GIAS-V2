#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Species Data Functions
Core data retrieval functions for species information across all categories.
This module contains the actual implementations for all get_*_data() functions.
"""

import json
from typing import Any, Dict, List, Optional

from core.dashboard.data_loaders import extract_multi_source_field, merge_multi_source_list
from core.utils.cache_manager import get_cache_manager


def get_taxonomic_data(species_name: str, tax_identity: Dict[str, Any]) -> Dict[str, Any]:
    """Get complete structured taxonomic data with multi-source support.

    `tax_identity` is the topic's {field: [entries]} from the fact memory (#145).
    """
    default_data = {
        "species_name": species_name,
        "kingdom": "Unknown",
        "phylum": "Unknown",
        "class": "Unknown",
        "order": "Unknown",
        "family": "Unknown",
        "genus": "Unknown",
        "authority": "Unknown",
        "taxonomic_rank": "Unknown",
        "taxonomic_status": "Unknown",
        "synonyms": [],
        "synonyms_count": 0,
        "vernacular_names": {},
        "vernacular_names_count": 0,
        "children_taxa": [],
        "children_count": 0,
        "etymology": None,
        "conflicts": {},
    }

    data = default_data.copy()
    if not tax_identity:
        data["error"] = f"No taxonomic identity facts for '{species_name}'"
        return data

    # Process all taxonomic ranks: collect values from BOTH individual fields AND taxonomy dict
    # Then merge them and detect conflicts across ALL sources

    for field in ['kingdom', 'phylum', 'class', 'order', 'family', 'genus']:
        rank_values = {}

        # Step 1: Collect values from individual fields (if present)
        if field in tax_identity:
            individual_field_data = tax_identity[field]

            if isinstance(individual_field_data, list):
                for entry in individual_field_data:
                    if not isinstance(entry, dict):
                        continue

                    value = entry.get('value')
                    source = entry.get('source', 'Unknown')

                    if value:
                        # Normalize for comparison (case-insensitive)
                        normalized_key = str(value).lower().strip()

                        if normalized_key not in rank_values:
                            rank_values[normalized_key] = {
                                'original_value': value,
                                'sources': []
                            }
                        rank_values[normalized_key]['sources'].append(source)

        # Step 2: Collect values from taxonomy dict (if present)
        if 'taxonomy' in tax_identity:
            taxonomy_sources = tax_identity['taxonomy']

            for source_entry in taxonomy_sources:
                if not isinstance(source_entry, dict):
                    continue

                source = source_entry.get('source', 'Unknown')
                taxonomy_dict = source_entry.get('value')

                if not isinstance(taxonomy_dict, dict):
                    continue

                # Try lowercase field name first, then uppercase
                value = taxonomy_dict.get(field) or taxonomy_dict.get(field.upper())

                if value:
                    # Normalize for comparison (case-insensitive)
                    normalized_key = str(value).lower().strip()

                    if normalized_key not in rank_values:
                        rank_values[normalized_key] = {
                            'original_value': value,
                            'sources': []
                        }
                    rank_values[normalized_key]['sources'].append(source)

        # Step 3: Analyze collected values and detect conflicts
        if rank_values:
            # Check if there's a conflict (multiple unique values)
            if len(rank_values) > 1:
                # Conflict detected! Store it
                data['conflicts'][field] = [
                    {'value': info['original_value'], 'sources': info['sources']}
                    for info in rank_values.values()
                ]

            # Set primary value (most common, or first if tied)
            primary = max(rank_values.values(), key=lambda x: len(x['sources']))
            data[field] = primary['original_value']

    # Extract other taxonomic fields with multi-source support
    for field in ['species_name', 'authority', 'taxonomic_rank', 'taxonomic_status']:
        if field in tax_identity:
            field_info = extract_multi_source_field(tax_identity[field])
            if field_info['primary_value']:
                data[field] = field_info['primary_value']

    # Extract synonyms — union across ALL sources, not just the primary one
    if 'synonyms' in tax_identity:
        data['synonyms'] = merge_multi_source_list(tax_identity['synonyms'])

    # Extract vernacular names — union across ALL sources, grouped by language.
    # Dedup on (name, language) so the same name from two sources counts once;
    # the frontend normalizes language codes/names for display.
    if 'vernacular_names' in tax_identity:
        merged = merge_multi_source_list(
            tax_identity['vernacular_names'],
            key_fn=lambda it: (it['name'].strip().lower(), str(it.get('language', '')).strip().lower()),
        )
        for item in merged:
            if isinstance(item, dict) and 'name' in item and 'language' in item:
                data['vernacular_names'].setdefault(item['language'], []).append(item['name'])

    # Extract children taxa — union across ALL sources
    if 'children_taxa' in tax_identity:
        data['children_taxa'] = merge_multi_source_list(tax_identity['children_taxa'])

    # Extract etymology data
    if 'etymology' in tax_identity:
        field_info = extract_multi_source_field(tax_identity['etymology'])
        if field_info['primary_value']:
            # Etymology is stored as a dict with classification, value, reference, and quality_status
            if isinstance(field_info['primary_value'], dict):
                data['etymology'] = field_info['primary_value']
            else:
                data['etymology'] = None
        else:
            data['etymology'] = None
    else:
        data['etymology'] = None

    # Calculate counts
    data['synonyms_count'] = len(data['synonyms'])
    data['vernacular_names_count'] = sum(len(v) for v in data['vernacular_names'].values())
    data['children_count'] = len(data['children_taxa'])


    return data


# Database folders whose stored URL field does not follow the "{folder}_url"
# convention. WRiMS data is fetched from the WoRMS REST API, so its link is
# stored under 'worms_url' (the key used throughout the rest of the codebase),
# not 'wrims_url'.
_DB_URL_KEY_OVERRIDES = {
    'WRiMS': 'worms_url',
}


def get_available_databases(species_name: str, universal_id: Optional[str] = None) -> List[str]:
    """
    Get list of databases that have raw API data for this species.

    Dynamically discovers databases by scanning the raw_api_data folder structure.

    Args:
        species_name: Scientific name of the species
        universal_id: Optional universal species identifier

    Returns:
        List of database names (e.g., ['GBIF', 'WRiMS', 'IUCN', 'EASIN', 'AquaNIS'])
    """
    if not universal_id:
        return []

    # Use session-aware cache manager
    cache_manager = get_cache_manager()
    raw_data_dir = cache_manager.raw_api_data_dir() / universal_id

    if not raw_data_dir.exists():
        return []

    # Get all subdirectories (each represents a database)
    databases = []
    try:
        for item in raw_data_dir.iterdir():
            if item.is_dir():
                # Check if directory has any JSON files (actual data)
                json_files = list(item.glob('*.json'))
                if json_files:
                    databases.append(item.name)
    except Exception as e:
        print(f"Error scanning raw_api_data directory: {e}")
        return []

    return sorted(databases)


def _build_wrims_introduced_url(envelope: Dict[str, Any], worms_url: str) -> Optional[str]:
    """Build the WRiMS introduced-register URL for a WoRMS record.

    Prefers the AphiaID stored in the data envelope's metadata; falls back to
    parsing it out of the WoRMS taxonomy URL (…/aphia.php?p=taxdetails&id=NNN).
    Returns None if no AphiaID can be determined.
    """
    aphia_id = None
    data_section = envelope.get('data')
    if isinstance(data_section, dict):
        meta = data_section.get('metadata')
        if isinstance(meta, dict):
            aphia_id = meta.get('aphia_id')

    if not aphia_id and worms_url and 'id=' in worms_url:
        aphia_id = worms_url.split('id=')[-1].split('&')[0]

    if not aphia_id:
        return None
    return f"https://www.marinespecies.org/introduced/aphia.php?p=taxdetails&id={aphia_id}"


def get_all_database_links_with_species(universal_id: str) -> List[Dict[str, str]]:
    """
    Get all database URLs with their associated species names (synonym variants).

    Scans the raw_api_data folder structure to find all database+species combinations.

    Args:
        universal_id: Universal species identifier (e.g., "2227300_procambarus_clarkii")

    Returns:
        List of dicts with 'database', 'species_name', and 'url' keys
    """
    if not universal_id:
        return []

    # Use session-aware cache manager
    cache_manager = get_cache_manager()
    raw_data_dir = cache_manager.raw_api_data_dir() / universal_id
    if not raw_data_dir.exists():
        return []

    links = []

    # Scan each database folder
    for db_folder in raw_data_dir.iterdir():
        if not db_folder.is_dir():
            continue

        database_name = db_folder.name

        # Scan each JSON file in the database folder
        for json_file in db_folder.glob('*.json'):
            try:
                with open(json_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)

                # Extract species name from metadata
                species_name = data.get('metadata', {}).get('species_name', 'Unknown')

                # Look for URL in multiple locations. The URL field usually
                # matches the folder name ("{db}_url"), but the WRiMS folder
                # stores its link under 'worms_url' (the data comes from the
                # WoRMS REST API) — the rest of the codebase uses that key too.
                url_key = _DB_URL_KEY_OVERRIDES.get(database_name, f"{database_name.lower()}_url")
                url = None

                # Priority 1: Check data.metadata section (most common location)
                if 'data' in data and isinstance(data['data'], dict):
                    if 'metadata' in data['data'] and isinstance(data['data']['metadata'], dict):
                        url = data['data']['metadata'].get(url_key)

                    # Priority 2: Check top level of data section (EASIN uses this)
                    if not url:
                        url = data['data'].get(url_key)

                # Add to links if URL exists and is valid
                if url and url not in ['Unknown', 'None', None, '']:
                    link = {
                        'database': database_name,
                        'species_name': species_name,
                        'url': url
                    }
                    # WRiMS: also expose the WRiMS introduced-register page
                    # (a different view from the general WoRMS taxonomy page),
                    # derived from the AphiaID.
                    if database_name == 'WRiMS':
                        introduced_url = _build_wrims_introduced_url(data, url)
                        if introduced_url:
                            link['introduced_url'] = introduced_url
                    links.append(link)

            except Exception as e:
                print(f"Error reading {json_file}: {e}")
                continue

    return links



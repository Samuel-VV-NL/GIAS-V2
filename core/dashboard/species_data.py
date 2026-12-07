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
from pathlib import Path

from core.dashboard.data_loaders import (
    load_categorized_species_json,
    get_category_data,
    extract_multi_source_field,
    merge_multi_source_list,
)
from core.utils.cache_manager import get_cache_manager


def get_taxonomic_data(species_name: str, universal_id: Optional[str] = None,
                       tax_identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Get complete structured taxonomic data with multi-source support.

    `tax_identity` is the topic's {field: [entries]}; when not given it is read
    from the AI-categorized JSON (Streamlit). Shiny passes it from the fact memory (#145).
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
        "data_sources": []
    }

    data = default_data.copy()
    if tax_identity is None:
        tax_identity = get_category_data(species_name, 'taxonomic_identity', universal_id=universal_id)

    if not tax_identity:
        data["error"] = f"Species '{species_name}' not found in categorized cache"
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

    # Add data sources
    categorized_data = load_categorized_species_json(species_name, universal_id=universal_id)
    if categorized_data:
        data['data_sources'] = categorized_data.get('sources', [])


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


def get_database_url_from_raw_data(database_name: str, species_name: str, universal_id: Optional[str] = None) -> Optional[str]:
    """
    Extract database URL from raw API data JSON files.

    Looks for URL fields like 'easin_url', 'gbif_url', etc. in the raw data.

    Args:
        database_name: Name of the database (e.g., 'EASIN', 'GBIF')
        species_name: Scientific name of the species
        universal_id: Optional universal species identifier

    Returns:
        URL string or None if not found
    """
    if not universal_id:
        return None

    # Use session-aware cache manager
    cache_manager = get_cache_manager()
    raw_data_dir = cache_manager.raw_api_data_dir() / universal_id / database_name

    if not raw_data_dir.exists():
        return None

    # Look for JSON files in the database directory
    json_files = list(raw_data_dir.glob('*.json'))
    if not json_files:
        return None

    # Read the first JSON file (usually there's one per species name variant)
    try:
        with open(json_files[0], 'r', encoding='utf-8') as f:
            raw_data = json.load(f)

        # Try to find URL field (common patterns: easin_url, gbif_url, worms_url, etc.)
        url_key = _DB_URL_KEY_OVERRIDES.get(database_name, f"{database_name.lower()}_url")

        # Check in data section (incl. the metadata envelope WRiMS/WoRMS uses)
        if 'data' in raw_data and isinstance(raw_data['data'], dict):
            if url_key in raw_data['data']:
                return raw_data['data'][url_key]
            data_metadata = raw_data['data'].get('metadata')
            if isinstance(data_metadata, dict) and url_key in data_metadata:
                return data_metadata[url_key]

        # Check at root level
        if url_key in raw_data:
            return raw_data[url_key]

    except Exception as e:
        print(f"Error reading raw data for {database_name}: {e}")
        return None

    return None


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


def get_species_metadata(species_name: str, universal_id: Optional[str] = None) -> Dict[str, Any]:
    """Get species metadata including database keys."""
    default_data = {
        "gbif_key": None,
        "aphia_id": None,
        "iucn_taxon_id": None,
        "match_type": "Unknown",
        "data_source": "Unknown"
    }

    data = default_data.copy()
    categorized_data = load_categorized_species_json(species_name, universal_id=universal_id)

    if not categorized_data:
        data["error"] = f"Species '{species_name}' not found in categorized cache"
        return data

    # Get sources
    sources = categorized_data.get('sources', [])
    if sources:
        data['data_source'] = ', '.join(sources)

    # Extract metadata
    metadata_category = get_category_data(species_name, 'data_metadata', universal_id=universal_id)

    # The metadata is stored in a 'metadata' field as an array with nested dict values
    if 'metadata' in metadata_category:
        metadata_info = extract_multi_source_field(metadata_category['metadata'])
        metadata_dict = metadata_info['primary_value']

        if isinstance(metadata_dict, dict):
            if 'gbif_key' in metadata_dict:
                data['gbif_key'] = metadata_dict['gbif_key']
            if 'aphia_id' in metadata_dict:
                data['aphia_id'] = metadata_dict['aphia_id']
            if 'iucn_taxon_id' in metadata_dict:
                data['iucn_taxon_id'] = metadata_dict['iucn_taxon_id']
            if 'match_type' in metadata_dict:
                data['match_type'] = metadata_dict['match_type']

    # Fallback: Try direct field access (legacy format or alternate structure)
    if data['gbif_key'] is None and 'gbif_key' in metadata_category:
        field_info = extract_multi_source_field(metadata_category['gbif_key'])
        if field_info['primary_value']:
            data['gbif_key'] = field_info['primary_value']

    if data['aphia_id'] is None and 'aphia_id' in metadata_category:
        field_info = extract_multi_source_field(metadata_category['aphia_id'])
        if field_info['primary_value']:
            data['aphia_id'] = field_info['primary_value']

    if data['iucn_taxon_id'] is None and 'iucn_taxon_id' in metadata_category:
        field_info = extract_multi_source_field(metadata_category['iucn_taxon_id'])
        if field_info['primary_value']:
            data['iucn_taxon_id'] = field_info['primary_value']

    if data['match_type'] == 'Unknown' and 'match_type' in metadata_category:
        field_info = extract_multi_source_field(metadata_category['match_type'])
        if field_info['primary_value']:
            data['match_type'] = field_info['primary_value']

    return data


# New category data fetchers
def get_species_interactions_data(species_name: str, universal_id: Optional[str] = None) -> Dict[str, Any]:
    """Get species interactions data from AI-categorized JSON."""
    default_data = {
        "interactions": [],
        "predators": [],
        "prey": [],
        "competitors": [],
        "parasites": [],
        "conflicts": {},
        "data_sources": []
    }

    data = default_data.copy()
    interactions = get_category_data(species_name, 'species_interactions', universal_id=universal_id)

    if not interactions:
        data["error"] = f"Species '{species_name}' not found in categorized cache"
        return data

    # Extract interactions data (to be implemented when data becomes available)
    # This will be populated as the AI categorizes relevant fields

    # Add data sources
    categorized_data = load_categorized_species_json(species_name, universal_id=universal_id)
    if categorized_data:
        data['data_sources'] = categorized_data.get('sources', [])

    return data


def get_impacts_data(species_name: str, universal_id: Optional[str] = None) -> Dict[str, Any]:
    """Get ecological and economic impacts data from AI-categorized JSON."""
    default_data = {
        "impact_remarks": [],
        "ecological_impacts": [],
        "data_sources": []
    }

    data = default_data.copy()
    impacts = get_category_data(species_name, 'impacts', universal_id=universal_id)

    if not impacts:
        data["error"] = f"Species '{species_name}' not found in categorized cache"
        return data

    # Extract ALL impact remarks (general/mixed impact information)
    if 'impact_remarks' in impacts:
        remark_entries = impacts['impact_remarks']
        if isinstance(remark_entries, list):
            for entry in remark_entries:
                if isinstance(entry, dict) and 'value' in entry:
                    remark_value = entry['value']
                    if isinstance(remark_value, dict):
                        description = remark_value.get('description', '')
                        source = remark_value.get('source', 'Unknown')
                        remark_type = remark_value.get('type', '')
                        note = entry.get('note', '')

                        if description:
                            data['impact_remarks'].append({
                                'description': description,
                                'source': source,
                                'type': remark_type,
                                'note': note
                            })

    # Extract ALL ecological impacts
    if 'ecological_impacts' in impacts:
        impact_entries = impacts['ecological_impacts']
        if isinstance(impact_entries, list):
            for entry in impact_entries:
                if isinstance(entry, dict) and 'value' in entry:
                    impact_value = entry['value']
                    if isinstance(impact_value, dict):
                        description = impact_value.get('description', '')
                        source = impact_value.get('source', 'Unknown')
                        impact_type = impact_value.get('type', '')

                        if description:
                            data['ecological_impacts'].append({
                                'description': description,
                                'source': source,
                                'type': impact_type
                            })

    # Add data sources
    categorized_data = load_categorized_species_json(species_name, universal_id=universal_id)
    if categorized_data:
        data['data_sources'] = categorized_data.get('sources', [])

    return data


def get_management_data(species_name: str, universal_id: Optional[str] = None) -> Dict[str, Any]:
    """Get management and biosecurity data from AI-categorized JSON."""
    default_data = {
        "prevention_measures": [],
        "control_methods": [],
        "eradication_attempts": [],
        "regulations": [],
        "legal_status": "Unknown",
        "is_eu_concern": None,       # EU IAS Regulation Union Concern list (bool or None)
        "is_ms_concern": None,       # Member State concern list (bool or None)
        "is_horizon_scanning": None, # EU horizon scanning list (bool or None)
        "pathways": [],
        "invasion_stage": "",
        "dispersal_vectors": [],
        "establishment_degree": "",
        "abundance": [],
        "conflicts": {},
        "data_sources": []
    }

    data = default_data.copy()
    management = get_category_data(species_name, 'management_biosecurity', universal_id=universal_id)

    if not management:
        data["error"] = f"Species '{species_name}' not found in categorized cache"
        return data

    # Extract EU regulatory status flags (direct boolean values from EASIN)
    for flag in ('is_eu_concern', 'is_ms_concern', 'is_horizon_scanning'):
        if flag in management:
            field_info = extract_multi_source_field(management[flag])
            if field_info['primary_value'] is not None:
                data[flag] = field_info['primary_value']

    # Extract ALL introduction pathways
    if 'pathways' in management:
        pathway_entries = management['pathways']
        if isinstance(pathway_entries, list):
            for entry in pathway_entries:
                if isinstance(entry, dict) and 'value' in entry:
                    pathway_value = entry['value']
                    if isinstance(pathway_value, dict):
                        description = pathway_value.get('description', '')
                        source = pathway_value.get('source', 'Unknown')
                        if description:
                            data['pathways'].append({
                                'description': description,
                                'source': source
                            })

    # Extract invasion stage (primary value)
    if 'invasion_stage' in management:
        field_info = extract_multi_source_field(management['invasion_stage'])
        if field_info['primary_value'] and isinstance(field_info['primary_value'], dict):
            data['invasion_stage'] = field_info['primary_value'].get('description', '')

    # Extract ALL dispersal vectors
    if 'dispersal_vectors' in management:
        vector_entries = management['dispersal_vectors']
        if isinstance(vector_entries, list):
            for entry in vector_entries:
                if isinstance(entry, dict) and 'value' in entry:
                    vector_value = entry['value']
                    if isinstance(vector_value, dict):
                        description = vector_value.get('description', '')
                        source = vector_value.get('source', 'Unknown')
                        if description:
                            data['dispersal_vectors'].append({
                                'description': description,
                                'source': source
                            })

    # Extract establishment degree (primary value)
    if 'establishment_degree' in management:
        field_info = extract_multi_source_field(management['establishment_degree'])
        if field_info['primary_value'] and isinstance(field_info['primary_value'], dict):
            data['establishment_degree'] = field_info['primary_value'].get('description', '')

    # Extract ALL abundance information
    if 'abundance' in management:
        abundance_entries = management['abundance']
        if isinstance(abundance_entries, list):
            for entry in abundance_entries:
                if isinstance(entry, dict) and 'value' in entry:
                    abundance_value = entry['value']
                    if isinstance(abundance_value, dict):
                        description = abundance_value.get('description', '')
                        source = abundance_value.get('source', 'Unknown')
                        if description:
                            data['abundance'].append({
                                'description': description,
                                'source': source
                            })

    # Add data sources
    categorized_data = load_categorized_species_json(species_name, universal_id=universal_id)
    if categorized_data:
        data['data_sources'] = categorized_data.get('sources', [])

    return data


def get_detection_monitoring_data(species_name: str, universal_id: Optional[str] = None) -> Dict[str, Any]:
    """Get detection and monitoring data from AI-categorized JSON."""
    default_data = {
        "identification_methods": [],
        "survey_protocols": [],
        "edna_markers": [],
        "early_detection_indicators": [],
        "conflicts": {},
        "data_sources": []
    }

    data = default_data.copy()
    detection = get_category_data(species_name, 'detection_monitoring', universal_id=universal_id)

    if not detection:
        data["error"] = f"Species '{species_name}' not found in categorized cache"
        return data

    # Extract detection/monitoring data (to be implemented when data becomes available)
    # This will be populated as the AI categorizes relevant fields

    # Add data sources
    categorized_data = load_categorized_species_json(species_name, universal_id=universal_id)
    if categorized_data:
        data['data_sources'] = categorized_data.get('sources', [])

    return data

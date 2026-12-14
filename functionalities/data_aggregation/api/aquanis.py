#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
AquaNIS API Module
Interface for retrieving aquatic invasive species data from the AquaNIS database
Provides comprehensive information on introduced aquatic species with geographic and temporal data.

IMPORTANT: This module intentionally EXCLUDES taxonomy data from AquaNIS.
Rationale: AquaNIS taxonomic classifications should not be merged with other database sources.
Other databases (GBIF, WoRMS) provide more authoritative taxonomy.
By not extracting it, we ensure it never gets categorised or merged.

NEW DATA FIELDS (API v2):
- Dual pathway/vector terminology:
  * PathwaysVectorsAquaNIS: Original AquaNIS terminology (Pathway → Vectors)
  * PathwaysVectorsEASIN: Harmonised EASIN terminology for cross-database compatibility (Category → Subcategory)
- Hierarchical source region data:
  * Can contain Country, LME (Large Marine Ecosystem), Sea
  * Can contain Ocean, Ocean region
  * Multiple source regions can be associated with a single introduction record
"""

from core.utils.http_client import http_get
import requests
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Dict, List, Any, Optional
from urllib.parse import quote

from core.utils.config_loader import get_secret, get_contact_email
from core.utils.species_name_utils import binomial_key

# ============================================================================
# AQUANIS API CONFIGURATION
# ============================================================================
AQUANIS_API_BASE = "https://api.aquanisresearch.com"

# Request headers to be a good API citizen
HEADERS = {
    'User-Agent': f'GuardIAS/1.0 (contact: {get_contact_email()})',
    'Accept': 'application/json',
    'Accept-Language': 'en-US,en;q=0.9',
}

REQUEST_TIMEOUT = 30

# ============================================================================
# INTERNAL HELPER FUNCTIONS
# ============================================================================

def _get_aquanis_api_key() -> Optional[str]:
    """Retrieve AquaNIS API key using centralized config loader."""
    return get_secret("AQUANIS_API_KEY")


def _make_aquanis_request(endpoint: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Internal helper to make a request to the AquaNIS API.
    Handles authentication and standard error handling.

    Args:
        endpoint: API endpoint path (without base URL)
        params: Optional query parameters

    Returns:
        Response JSON data or None on error
    """
    api_key = _get_aquanis_api_key()
    if not api_key:
        return None

    headers = HEADERS.copy()
    headers['Authorization'] = f'Bearer {api_key}'

    if params is None:
        params = {}

    try:
        url = f"{AQUANIS_API_BASE}/{endpoint}"
        response = http_get(url, params=params, headers=headers, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        print(f"Error making AquaNIS request to {endpoint}: {e}")
        return None


def _format_species_name_for_aquanis(species_name: str) -> str:
    """
    URL-encode a species name for an AquaNIS path, as the API docs ask (#239):
    "Acartia (Acanthacartia) tonsa" -> "Acartia%20(Acanthacartia)%20tonsa".
    The old '+' form worked but is not documented.
    """
    return quote(species_name.strip(), safe="()")


# AquaNIS's own species list (`GET /species`: every name in one reply, ~450 KB),
# kept in memory for a day. A failed fetch is retried after an hour, not on
# every name searched.
SPECIES_LIST_TTL_S = 24 * 3600
SPECIES_LIST_RETRY_S = 3600
_species_list: Dict[str, Any] = {"until": 0.0, "by_binomial": None}
_species_list_lock = threading.Lock()


def _species_by_binomial() -> Optional[Dict[str, Dict[str, dict]]]:
    """AquaNIS list entries by 'genus species' key, then by name (a name listed
    twice upstream is kept once), or None when the list is unavailable."""
    with _species_list_lock:
        if time.time() < _species_list["until"]:
            return _species_list["by_binomial"]
        data = _make_aquanis_request("species")
        rows = data.get("data") if isinstance(data, dict) else None
        if isinstance(rows, list):
            by_binomial: Dict[str, Dict[str, dict]] = {}
            for row in rows:
                name = row.get("Species") if isinstance(row, dict) else None
                if name:
                    by_binomial.setdefault(binomial_key(name), {}).setdefault(" ".join(name.split()), row)
            _species_list.update(until=time.time() + SPECIES_LIST_TTL_S, by_binomial=by_binomial)
        else:
            _species_list.update(until=time.time() + SPECIES_LIST_RETRY_S, by_binomial=None)
        return _species_list["by_binomial"]


def _without_subgenus(name: str) -> str:
    return " ".join(re.sub(r"\([^)]*\)", " ", name).split()).lower()


def subgenus_entry(species_name: str) -> Optional[dict]:
    """AquaNIS's list entry for a species it files with a subgenus, when the
    searched name has none: "Acartia tonsa" -> "Acartia (Acanthacartia) tonsa" (#239).

    Only a subgenus may differ: that is the same taxon. Trinomials, var. and f.
    are other taxa and never match (precision over recall). None when AquaNIS
    has no such form, or more than one.

    The entry (Species, Authority, AphiaID, Link) stands in for the species
    reply: `/species/{name}` answers 404 for a subgenus name, while
    `/introductions/{name}` finds it (checked 2026-12-14).
    """
    by_binomial = _species_by_binomial()
    if not by_binomial:
        return None
    wanted = _without_subgenus(species_name)
    forms = {n: row for n, row in by_binomial.get(binomial_key(species_name), {}).items()
             if _without_subgenus(n) == wanted and n.lower() != " ".join(species_name.split()).lower()}
    if len(forms) > 1:
        print(f"AquaNIS: '{species_name}' has {len(forms)} subgenus forms {sorted(forms)}; none used")
    return next(iter(forms.values())) if len(forms) == 1 else None


# ============================================================================
# DATA EXTRACTION FUNCTIONS
# ============================================================================

def get_species_data(species_name: str) -> Optional[Dict[str, Any]]:
    """
    Fetch basic species information from AquaNIS.

    Args:
        species_name: Scientific name of the species

    Returns:
        Species record dictionary or None if not found
    """
    try:
        formatted_name = _format_species_name_for_aquanis(species_name)
        endpoint = f"species/{formatted_name}"

        data = _make_aquanis_request(endpoint)

        if data:
            return data
        else:
            return None

    except Exception as e:
        print(f"Error fetching AquaNIS species data for {species_name}: {e}")
        return None


def _clean_introduction_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """
    Remove taxonomic classification fields from a single introduction record.

    Removes 'Species' and 'Authority' fields to prevent AquaNIS taxonomy from
    being merged with authoritative sources during categorization.

    Args:
        record: Introduction record dictionary

    Returns:
        Cleaned record without taxonomic fields
    """
    cleaned = record.copy()
    # Remove taxonomic fields
    cleaned.pop('Species', None)
    cleaned.pop('Authority', None)
    return cleaned


def _clean_introduction_records(introductions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Clean introduction records by removing taxonomic classification fields.

    Handles both nested array structures and flat list structures.

    Args:
        introductions: List of introduction record dictionaries

    Returns:
        List of cleaned introduction records
    """
    cleaned_introductions = []

    for intro in introductions:
        # Handle nested structure with 'data' key (as seen in API response)
        if isinstance(intro, dict) and 'data' in intro:
            cleaned_intro = intro.copy()
            if isinstance(intro['data'], list):
                cleaned_intro['data'] = [_clean_introduction_record(rec) for rec in intro['data']]
            cleaned_introductions.append(cleaned_intro)
        # Handle flat structure (single introduction record)
        else:
            cleaned_introductions.append(_clean_introduction_record(intro))

    return cleaned_introductions


def _analyze_introduction_records(introductions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Analyze introduction records to extract pathway and source region summary statistics.

    Args:
        introductions: List of introduction record dictionaries

    Returns:
        Dictionary with summary statistics about pathways and source regions
    """
    has_aquanis_pathways = False
    has_easin_pathways = False
    unique_source_regions = set()
    total_pathway_records = 0
    total_source_regions = 0

    for intro in introductions:
        # Check for PathwaysVectorsAquaNIS
        if 'PathwaysVectorsAquaNIS' in intro and intro['PathwaysVectorsAquaNIS']:
            has_aquanis_pathways = True
            total_pathway_records += len(intro['PathwaysVectorsAquaNIS'])

        # Check for PathwaysVectorsEASIN
        if 'PathwaysVectorsEASIN' in intro and intro['PathwaysVectorsEASIN']:
            has_easin_pathways = True

        # Check for SourceRegion
        if 'SourceRegion' in intro and intro['SourceRegion']:
            source_regions = intro['SourceRegion']
            if isinstance(source_regions, list):
                total_source_regions += len(source_regions)
                # Track unique regions (by converting each to a frozen representation)
                for region in source_regions:
                    if isinstance(region, dict):
                        # Create a hashable representation
                        region_key = tuple(sorted(region.items()))
                        unique_source_regions.add(region_key)

    return {
        'has_aquanis_pathways': has_aquanis_pathways,
        'has_easin_pathways': has_easin_pathways,
        'total_pathway_records': total_pathway_records,
        'total_source_regions': total_source_regions,
        'unique_source_regions_count': len(unique_source_regions)
    }


def get_introduction_records(species_name: str) -> List[Dict[str, Any]]:
    """
    Fetch introduction records for a species from AquaNIS.

    Each introduction record now includes enhanced data fields:
    - PathwaysVectorsAquaNIS: Original AquaNIS pathway terminology (Pathway → Vectors)
    - PathwaysVectorsEASIN: Harmonised EASIN terminology (Category → Subcategory)
    - SourceRegion: Array of hierarchical source regions (can contain Country, LME, Sea, Ocean, Ocean region)

    Args:
        species_name: Scientific name of the species

    Returns:
        List of introduction records with pathway and source region data (empty list if none found)
    """
    try:
        formatted_name = _format_species_name_for_aquanis(species_name)
        endpoint = f"introductions/{formatted_name}"

        data = _make_aquanis_request(endpoint)

        if data:
            # API returns {"data": [{...record1...}, ...]}
            if isinstance(data, list):
                introductions = data
            elif isinstance(data, dict):
                if 'data' in data and isinstance(data['data'], list):
                    # Standard API response: unwrap the nested data array
                    introductions = data['data']
                else:
                    introductions = data.get('introductions', [])
            else:
                introductions = []

            return introductions

        return []

    except Exception as e:
        print(f"Error fetching AquaNIS introduction records for {species_name}: {e}")
        return []


def _extract_introduction_subfields(introductions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Extract categorically distinct sub-fields from introduction records into
    flat top-level lists. This allows direct_mappings in database_field_mapping.json
    to route them to the correct categories without AI involvement.

    Sub-fields extracted:
    - HabitatType     → strings, goes to habitat_ecology
    - Ports           → objects {PortName, DateFrom, DateTo}, goes to introduction_pathways
    - PortsVicinity   → objects {PortName, DateFrom, DateTo}, goes to introduction_pathways
    - SourceRegion    → objects {Country/LME/Sea/Ocean}, goes to distribution_and_status
    - PathwaysVectorsAquaNIS → objects, goes to introduction_pathways
    - PathwaysVectorsEASIN   → objects, goes to introduction_pathways

    Args:
        introductions: Cleaned introduction records

    Returns:
        Dict with one flat list per sub-field (only keys with data are included)
    """
    extracted: Dict[str, list] = {
        'habitat_types': [],
        'introduction_ports': [],
        'introduction_ports_vicinity': [],
        'source_regions': [],
        'pathways_aquanis': [],
        'pathways_easin': [],
    }

    for record in introductions:
        # HabitatType is a list of strings
        for val in record.get('HabitatType') or []:
            if val and val not in extracted['habitat_types']:
                extracted['habitat_types'].append(val)

        # Ports — array of {PortName, DateFrom, DateTo}
        extracted['introduction_ports'].extend(record.get('Ports') or [])

        # PortsVicinity — same structure as Ports
        extracted['introduction_ports_vicinity'].extend(record.get('PortsVicinity') or [])

        # SourceRegion — hierarchical geographic objects
        extracted['source_regions'].extend(record.get('SourceRegion') or [])

        # PathwaysVectorsAquaNIS
        extracted['pathways_aquanis'].extend(record.get('PathwaysVectorsAquaNIS') or [])

        # PathwaysVectorsEASIN
        extracted['pathways_easin'].extend(record.get('PathwaysVectorsEASIN') or [])

    # Drop empty lists so the output stays clean
    return {k: v for k, v in extracted.items() if v}


def _fetch_species_and_introductions(name: str) -> tuple:
    """Species reply and introduction records for one name, fetched in parallel.
    copy_context: workers keep the job's workspace and run id (#125)."""
    with ThreadPoolExecutor(max_workers=2) as executor:
        species_future = executor.submit(copy_context().run, get_species_data, name)
        intros_future = executor.submit(copy_context().run, get_introduction_records, name)
        return species_future.result(), intros_future.result()


def _species_record(species_data) -> Optional[Dict[str, Any]]:
    """The species record from a reply, or None when the species was not found."""
    if not isinstance(species_data, dict):
        return None  # no data, or an unexpected top-level array
    # Unwrap {"data": [{...}]} envelope — API wraps all responses in a data array
    if isinstance(species_data.get('data'), list):
        return species_data['data'][0] if species_data['data'] else None
    return species_data


def get_comprehensive_aquanis_data(species_name: str) -> Dict[str, Any]:
    """
    Get comprehensive structured aquatic invasive species data from AquaNIS.

    IMPORTANT: Taxonomy data is intentionally EXCLUDED. AquaNIS taxonomy should not be
    merged with other authoritative sources (GBIF, WoRMS).

    Includes:
    - Basic species information (name, authority)
    - Array of introduction records (full nested structure preserved)
    - Flat extracted sub-fields from introduction records:
      * habitat_types        → list of habitat type strings (→ habitat_ecology)
      * introduction_ports   → list of port objects {PortName, DateFrom, DateTo} (→ introduction_pathways)
      * introduction_ports_vicinity → same structure as ports (→ introduction_pathways)
      * source_regions       → list of geographic source objects (→ distribution_and_status)
      * pathways_aquanis     → AquaNIS-terminology pathway objects (→ introduction_pathways)
      * pathways_easin       → EASIN-harmonised pathway objects (→ introduction_pathways)
    - Metadata with pathway/source region summary statistics

    Args:
        species_name: Scientific name of the species

    Returns:
        Dictionary with comprehensive AquaNIS data (empty dict if species not found)
    """
    queried_name = species_name
    species_data, introductions = _fetch_species_and_introductions(queried_name)
    species_record = _species_record(species_data)
    if species_record is None:
        # Not under this name: AquaNIS may file it with a subgenus (#239).
        entry = subgenus_entry(species_name)
        if entry:
            queried_name = entry["Species"]
            print(f"AquaNIS: '{species_name}' not found, asking for AquaNIS's name '{queried_name}'")
            species_data = {"data": [entry]}  # the species list entry is the species record
            species_record = entry
            introductions = get_introduction_records(queried_name)
    if species_record is None:
        return {}

    # Clean introduction records to remove taxonomic fields
    # This prevents AquaNIS species names from being merged during categorization
    cleaned_introductions = _clean_introduction_records(introductions)

    # The species page: `Link` on an AphiaID lookup, `Reference` on a name lookup (API docs, #239).
    aquanis_url = species_record.get('Link') or species_record.get('Reference')
    species_scientific_name = species_record.get('Species') or species_name

    # Analyze introduction records for pathway and source region data
    intro_analysis = _analyze_introduction_records(cleaned_introductions)

    # Extract categorically distinct sub-fields from introduction records into
    # flat top-level fields so direct_mappings can route them without AI
    intro_subfields = _extract_introduction_subfields(cleaned_introductions)

    # Structure the comprehensive data
    result = {
        'species_name': species_scientific_name,
        'authority': species_record.get('Authority'),

        # The API sends no native range for a species (#49, #239): the source region
        # of each introduction is in its record, and that is not a native range.
        'introduction_records': cleaned_introductions,  # Use cleaned records without Species/Authority

        # Extracted introduction sub-fields (flat, for direct categorization)
        **intro_subfields,

        # Metadata
        'metadata': {
            'aphia_id': species_record.get('AphiaID'),
            'aquanis_url': aquanis_url,
            # The name AquaNIS answered to, when it is not the one searched (#239).
            **({'queried_name': queried_name} if queried_name != species_name else {}),
            'data_source': 'AquaNIS',
            'total_introductions': len(cleaned_introductions),
            # New pathway and source region summary statistics
            'has_aquanis_pathways': intro_analysis['has_aquanis_pathways'],
            'has_easin_pathways': intro_analysis['has_easin_pathways'],
            'total_pathway_records': intro_analysis['total_pathway_records'],
            'total_source_regions': intro_analysis['total_source_regions'],
            'unique_source_regions_count': intro_analysis['unique_source_regions_count']
        },

        # Keep full raw data for reference
        'raw_aquanis_data': species_data
    }

    return result


# ============================================================================
# DATABASE CLASS (one of the six the species search queries)
# ============================================================================


class AquaNISComponent:
    """
    AquaNIS Component that handles fetching and caching of aquatic invasive species data.
    Provides European aquatic invasion data including introduction records and risk assessment.
    """

    def __init__(self):
        """
        Initialize AquaNIS component.

        Note: raw_store must be set externally by the pipeline before use.
        This ensures session-isolated, species-specific cache paths are used.
        """
        self.raw_store = None  # Must be set by pipeline before use

    def run(self, species_name: str, raw_store=None) -> Dict[str, Any]:
        """
        Fetch AquaNIS data and save it as raw JSON (the fact memory reads it).

        Args:
            species_name: Scientific name to query
            raw_store: RawDataStore instance (set by the species search)

        Returns:
            Dictionary with cached_data, aquanis_data, and cache_status
        """
        try:

            # Use provided raw_store if available, otherwise use instance variable
            if raw_store is not None:
                self.raw_store = raw_store

            raw_aquanis_data = get_comprehensive_aquanis_data(species_name)

            if not raw_aquanis_data:
                return {
                    "cached_data": {},
                    "aquanis_data": {},
                    "cache_status": "no_data"
                }

            # Save raw data (the fact memory reads it)
            self.raw_store.save_raw_data(species_name, "AquaNIS", raw_aquanis_data)

            return {
                "cached_data": raw_aquanis_data,
                "aquanis_data": raw_aquanis_data,
                "cache_status": "raw_saved"
            }

        except Exception as e:
            print(f"Error in AquaNISComponent: {str(e)}")
            import traceback
            traceback.print_exc()
            return {
                "cached_data": {},
                "aquanis_data": {},
                "cache_status": "error"
            }

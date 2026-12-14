#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
IUCN Comprehensive Species Data Retrieval Module
Standalone module for retrieving conservation status, population trends, threats,
habitats, and conservation measures from the IUCN Red List API, wrapped for Haystack.
Focuses on data essential for assessing a species' conservation profile.
"""

from core.utils.http_client import http_get
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from typing import Dict, List, Any, Optional

from core.utils.config_loader import get_secret, get_contact_email

# ============================================================================
# IUCN API CONFIGURATION
# ============================================================================
IUCN_API_BASE = "https://api.iucnredlist.org/api/v4"
# Set a user-agent to be a good internet citizen.
HEADERS = {
    "User-Agent": f"GuardIAS/1.0 (contact: {get_contact_email()})"
}
# Standard timeout for all API requests to prevent hanging
REQUEST_TIMEOUT = 15

# ============================================================================
# INTERNAL HELPER FUNCTIONS
# ============================================================================

def _get_iucn_api_key() -> Optional[str]:
    """Retrieves the IUCN API token using centralized config loader."""
    return get_secret("IUCN_API_KEY")

def _make_iucn_request(endpoint: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Internal helper to make a request to the IUCN v4 API."""
    token = _get_iucn_api_key()
    if not token:
        return None

    # v4 API uses Bearer token authentication in headers
    headers = HEADERS.copy()
    headers['Authorization'] = f'Bearer {token}'
    
    if params is None:
        params = {}
    
    try:
        response = http_get(f"{IUCN_API_BASE}/{endpoint}", params=params, headers=headers, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException:
        return None

# ============================================================================
# DATA-FETCHING SUB-FUNCTIONS
# ============================================================================

def _parse_genus_species(species_name: str):
    """Split scientific name into (genus, species), filtering subgenus notation.
    e.g. "Procambarus (Scapulicambarus) clarkii" → ("Procambarus", "clarkii")
    Returns (None, None) if the name has fewer than two meaningful parts.
    """
    parts = [p for p in species_name.strip().split() if not p.startswith('(')]
    if len(parts) < 2:
        return None, None
    return parts[0], parts[1]


def get_species_assessment(species_name: str) -> Dict[str, Any]:
    """Fetches the core assessment data using v4 taxa endpoint."""
    genus_name, species_name_part = _parse_genus_species(species_name)
    if not genus_name:
        return {}
    
    params = {
        'genus_name': genus_name,
        'species_name': species_name_part
    }
    
    data = _make_iucn_request("taxa/scientific_name", params)
    
    if not data:
        return {}
    
    # v4 API structure: data has 'taxon' and 'assessments'
    if "taxon" not in data or "assessments" not in data:
        return {}
    
    taxon_data = data["taxon"]
    assessments = data["assessments"]
    
    # Get the latest assessment (marked as latest=True)
    latest_assessment = None
    for assessment in assessments:
        if assessment.get("latest"):
            latest_assessment = assessment
            break
    
    # If no latest assessment found, use the first one
    if not latest_assessment and assessments:
        latest_assessment = assessments[0]
    
    if not latest_assessment:
        return {}
    
    # Combine taxon data with latest assessment data, mapping v4 field names to expected names
    combined_data = {
        # Basic species info from taxon
        'species_name': taxon_data.get('scientific_name'),
        'authority': taxon_data.get('authority'),
        
        # Taxonomy - map v4 field names
        'kingdom_name': taxon_data.get('kingdom_name'),
        'phylum_name': taxon_data.get('phylum_name'), 
        'class_name': taxon_data.get('class_name'),
        'order_name': taxon_data.get('order_name'),
        'family_name': taxon_data.get('family_name'),
        'genus_name': taxon_data.get('genus_name'),
        
        # Assessment data - map v4 field names  
        'category': latest_assessment.get('red_list_category_code'),
        'assessment_date': latest_assessment.get('year_published'),
        'assessment_id': latest_assessment.get('assessment_id'),
        
        # ID fields - map v4 field names
        'taxonid': taxon_data.get('sis_id'),  # v4 uses sis_id instead of taxonid
    }
    
    return combined_data

def get_assessment_details(assessment_id: int) -> Dict[str, Any]:
    """Fetches detailed assessment data using v4 assessment endpoint."""
    data = _make_iucn_request(f"assessment/{assessment_id}")
    
    if not data:
        return {}
        
    return data


def get_species_common_names(species_name: str, assessment_data: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Fetches common/vernacular names for a species.

    Args:
        species_name: Scientific name of the species
        assessment_data: Pre-fetched assessment dict (avoids redundant HTTP call if already retrieved)
    """
    # Use provided assessment data to skip redundant HTTP call
    if assessment_data is None:
        assessment_data = get_species_assessment(species_name)
    if not assessment_data or 'taxonid' not in assessment_data:
        return []

    genus_name, species_name_part = _parse_genus_species(species_name)
    if not genus_name:
        return []

    params = {
        'genus_name': genus_name,
        'species_name': species_name_part
    }

    data = _make_iucn_request("taxa/common_names", params)

    if not data:
        return []

    return data.get("common_names", [])

def get_species_synonyms(species_name: str) -> List[Dict[str, Any]]:
    """Fetches taxonomic synonyms for a species."""
    genus_name, species_name_part = _parse_genus_species(species_name)
    if not genus_name:
        return []

    params = {
        'genus_name': genus_name,
        'species_name': species_name_part
    }

    data = _make_iucn_request("taxa/synonyms", params)

    if not data:
        return []

    return data.get("synonyms", [])

def get_species_citation(species_name: str) -> Dict[str, Any]:
    """Fetches the proper citation for a species assessment."""
    genus_name, species_name_part = _parse_genus_species(species_name)
    if not genus_name:
        return {}

    params = {
        'genus_name': genus_name,
        'species_name': species_name_part
    }

    data = _make_iucn_request("taxa/citation", params)

    if not data:
        return {}

    return data.get("citation", {})

def get_red_list_version() -> Optional[str]:
    """The current Red List version ("2026-2"): IUCN's citation must name it (#248)."""
    data = _make_iucn_request("information/red_list_version")
    return (data or {}).get("red_list_version")


def get_species_historical_assessments(species_name: str) -> List[Dict[str, Any]]:
    """Fetches historical assessment data to show status changes over time."""
    genus_name, species_name_part = _parse_genus_species(species_name)
    if not genus_name:
        return []

    params = {
        'genus_name': genus_name,
        'species_name': species_name_part
    }

    data = _make_iucn_request("taxa/historical", params)

    if not data:
        return []

    return data.get("assessments", [])

def get_species_countries(species_name: str) -> List[Dict[str, Any]]:
    """Fetches country occurrence data with origin and presence information."""
    genus_name, species_name_part = _parse_genus_species(species_name)
    if not genus_name:
        return []

    params = {
        'genus_name': genus_name,
        'species_name': species_name_part
    }

    data = _make_iucn_request("taxa/countries", params)

    if not data:
        return []

    return data.get("countries", [])

def extract_detailed_narrative_data(narrative_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extracts additional detailed information from the narrative/assessment details
    that wasn't being captured before.
    """
    extracted = {}

    # Geographic range information
    if 'range' in narrative_data:
        range_data = narrative_data['range']
        extracted['range_size_km2'] = range_data.get('range_size')
        extracted['elevation_upper'] = range_data.get('elevation_upper')
        extracted['elevation_lower'] = range_data.get('elevation_lower')
        extracted['depth_upper'] = range_data.get('depth_upper')
        extracted['depth_lower'] = range_data.get('depth_lower')

    # Population information (more detailed than just trend)
    if 'population' in narrative_data:
        pop_data = narrative_data['population']
        extracted['population_size'] = pop_data.get('population_size')
        extracted['population_severely_fragmented'] = pop_data.get('severely_fragmented')
        extracted['number_of_locations'] = pop_data.get('number_of_locations')
        extracted['number_of_mature_individuals'] = pop_data.get('number_of_mature_individuals')

    # Use and Trade
    if 'use_trade' in narrative_data:
        extracted['use_trade'] = narrative_data['use_trade']

    # Stresses (impacts of threats)
    if 'stresses' in narrative_data:
        extracted['stresses'] = narrative_data['stresses']

    # Rationale for Red List category
    extracted['rationale'] = narrative_data.get('rationale', '')

    # Additional narrative texts
    extracted['geographic_range_text'] = narrative_data.get('geographic_range', '')
    extracted['population_text'] = narrative_data.get('population', '')
    extracted['habitat_ecology_text'] = narrative_data.get('habitat_and_ecology', '')

    return extracted

# ============================================================================
# MASTER FUNCTION FOR THE TOOL
# ============================================================================

def get_comprehensive_iucn_data(species_name: str) -> Dict[str, Any]:
    """
    Get comprehensive structured conservation data for a species from the IUCN Red List.
    Includes taxonomy, conservation status, threats, habitats, conservation measures,
    common names, synonyms, historical assessments, country occurrence, use/trade,
    systems, stresses, and detailed population/range information.

    Makes 7 HTTP calls in 3 rounds (down from 15 sequential in the naive cascade):
      Round 1 (sequential): get_species_assessment      — need assessment_id before anything else
      Round 2 (sequential): get_assessment_details      — need it for threats/habitats/conservation
      Round 3 (parallel):   common_names, synonyms, countries, historical, citation — all independent
    """
    # Round 1: resolve taxon + latest assessment ID (must be sequential)
    assessment_data = get_species_assessment(species_name)
    if not assessment_data:
        return {}

    assessment_id = assessment_data.get('assessment_id')

    # Round 2: full assessment details (sequential — needed before extracting sub-fields)
    assessment_details = get_assessment_details(assessment_id) if assessment_id else {}

    # Extract all nested data from the single assessment_details response
    detailed_data = extract_detailed_narrative_data(assessment_details) if assessment_details else {}
    threats = assessment_details.get('threats', [])
    habitats_list = assessment_details.get('habitats', [])
    conservation_measures = assessment_details.get('conservation_actions', [])

    # Round 3: independent endpoints — fire in parallel
    # common_names receives pre-fetched assessment_data to skip redundant get_species_assessment call
    independent_tasks = {
        'common_names':         (get_species_common_names,           species_name),
        'synonyms':             (get_species_synonyms,               species_name),
        'countries':            (get_species_countries,              species_name),
        'historical_assessments': (get_species_historical_assessments, species_name),
        'citation':             (get_species_citation,               species_name),
    }

    ind_results = {}
    # copy_context: workers keep the job's workspace and run id (#125).
    with ThreadPoolExecutor(max_workers=4) as executor:
        future_to_key = {}
        for key, (fn, arg) in independent_tasks.items():
            if key == 'common_names':
                # Pass pre-fetched assessment_data to avoid redundant HTTP call inside
                fut = executor.submit(copy_context().run, fn, arg, assessment_data)
            else:
                fut = executor.submit(copy_context().run, fn, arg)
            future_to_key[fut] = key
        future_to_key[executor.submit(copy_context().run, get_red_list_version)] = 'red_list_version'
        for future in as_completed(future_to_key):
            k = future_to_key[future]
            try:
                ind_results[k] = future.result()
            except Exception:
                ind_results[k] = [] if k != 'citation' else {}

    common_names          = ind_results.get('common_names', [])
    synonyms              = ind_results.get('synonyms', [])
    countries             = ind_results.get('countries', [])
    historical_assessments = ind_results.get('historical_assessments', [])
    citation              = ind_results.get('citation', {})

    return {
        'species_name': assessment_data.get('species_name'),
        'taxonomy': {
            'kingdom': assessment_data.get('kingdom_name'),
            'phylum': assessment_data.get('phylum_name'),
            'class': assessment_data.get('class_name'),
            'order': assessment_data.get('order_name'),
            'family': assessment_data.get('family_name'),
            'genus': assessment_data.get('genus_name')
        },
        'conservation_status': {
            'iucn_category': assessment_data.get('category'),
            'population_trend': assessment_details.get('population_trend'),
            'assessment_date': assessment_data.get('assessment_date'),
            'rationale': detailed_data.get('rationale', '')
        },
        'threats': threats,
        'stresses': detailed_data.get('stresses', []),
        'habitats_list': habitats_list,
        'conservation_measures': conservation_measures,
        'common_names': common_names,
        'synonyms': synonyms,
        'countries': countries,
        'historical_assessments': historical_assessments,
        'citation': citation,
        'geographic_range': {
            'range_size_km2': detailed_data.get('range_size_km2'),
            'elevation_upper': detailed_data.get('elevation_upper'),
            'elevation_lower': detailed_data.get('elevation_lower'),
            'depth_upper': detailed_data.get('depth_upper'),
            'depth_lower': detailed_data.get('depth_lower'),
            'text': detailed_data.get('geographic_range_text', '')
        },
        'population': {
            'size': detailed_data.get('population_size'),
            'severely_fragmented': detailed_data.get('population_severely_fragmented'),
            'number_of_locations': detailed_data.get('number_of_locations'),
            'number_of_mature_individuals': detailed_data.get('number_of_mature_individuals'),
            'text': detailed_data.get('population_text', '')
        },
        'use_trade': detailed_data.get('use_trade', []),
        'habitat_ecology_text': detailed_data.get('habitat_ecology_text', ''),
        'metadata': {
            'iucn_taxon_id': assessment_data.get('taxonid'),
            'iucn_url': f"https://www.iucnredlist.org/search?searchType=species&query={species_name.replace(' ', '+')}" if species_name else None,
            'published_year': assessment_data.get('assessment_date'),
            'red_list_version': ind_results.get('red_list_version') or None,
        }
    }

# ============================================================================
# DATABASE CLASS (one of the six the species search queries)
# ============================================================================


class IUCNComponent:
    """
    IUCN Component that handles data fetching, flattening, and caching.
    """
    
    def __init__(self):
        """
        Initialize IUCN component.

        Note: raw_store must be set externally by the pipeline before use.
        This ensures session-isolated, species-specific cache paths are used.
        """
        self.raw_store = None  # Must be set by pipeline before use
    
    def run(self, species_name: str, raw_store=None) -> Dict[str, Any]:
        """
        Fetch IUCN data and save it as raw JSON (the fact memory reads it).

        Args:
            species_name: Scientific name to query
            raw_store: RawDataStore instance (set by the species search)
        """
        try:
            # Use provided raw_store if available, otherwise use instance variable (backward compatibility)
            if raw_store is not None:
                self.raw_store = raw_store

            raw_iucn_data = get_comprehensive_iucn_data(species_name)

            if not raw_iucn_data:
                return {
                    "cached_data": {}, "iucn_data": {},
                    "cache_status": "no_data"
                }

            # Save raw data (the fact memory reads it)
            self.raw_store.save_raw_data(species_name, "IUCN", raw_iucn_data)

            return {
                "cached_data": raw_iucn_data, "iucn_data": raw_iucn_data,
                "cache_status": "raw_saved"
            }

        except Exception as e:
            return {
                "cached_data": {}, "iucn_data": {}, "cache_status": "error"
            }

# ============================================================================
# TEST EXECUTION BLOCK
# ============================================================================


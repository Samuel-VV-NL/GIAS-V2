#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
GBIF Core Species Data Retrieval Module
A streamlined module to retrieve core taxonomic data, synonyms, vernacular names,
habitat details, distribution records, and a sample of occurrence records
from the GBIF API. Wrapped for Haystack integration.
"""

import io
import os
import re

import requests
from core.utils.http_client import http_get
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
from typing import Dict, Any, Optional, Tuple

from PIL import Image

from core.services.locality_blob_splitter import split_locality_blob
from core.utils.species_name_utils import binomial_key, get_binomial_name, get_author_string
from core.utils.config_loader import get_contact_email
from core.utils.subrequest_failures import record_failure, submit_in_context

# ============================================================================
# GBIF API CONFIGURATION
# ============================================================================
GBIF_API_BASE = "https://api.gbif.org/v1"
# Name matching uses v2 (v1 /species/match is deprecated), pinned to the GBIF
# backbone: its keys are the ones the v1 data calls below accept. Catalogue of
# Life XR answers with string ids (e.g. "7WLRT") that those calls reject (#160).
GBIF_MATCH_URL = "https://api.gbif.org/v2/species/match"
GBIF_BACKBONE_KEY = "d7dddbf4-2cf0-4f39-9b2a-bb099caae36c"
# Set a user-agent to be a good internet citizen.
HEADERS = {
    "User-Agent": f"GuardIAS/1.0 (contact: {get_contact_email()})"
}
# Standard timeout for all API requests to prevent hanging
REQUEST_TIMEOUT = 15
# GBIF species endpoints send 20 records per call unless asked; 1000 is their
# largest page. Five pages bound the loop (no species seen so far needs two).
PAGE_SIZE = 1000
MAX_PAGES = 5
# Test mode (#175): GIAS_GBIF_TEST_MODE=1 reads only GBIF's first page of each
# species list (20 records) with the same request as before paging, so test
# searches stay small and HTTP recordings still replay. Fetching is not the
# slow part (one call per list either way); what follows is: the AI judges and
# the report's translations get a fraction of the items. tests/conftest.py sets it.
TEST_MODE = os.environ.get("GIAS_GBIF_TEST_MODE") == "1"
if TEST_MODE:
    print("GBIF test mode: first 20 records per species list only (GIAS_GBIF_TEST_MODE=1)")

# ============================================================================
# INTERNAL HELPER FUNCTIONS
# ============================================================================

def _get_gbif_species_match(species_name: str) -> Optional[Dict[str, Any]]:
    """Internal helper to match a species name and get its core data and usageKey."""
    try:
        match_params = {"scientificName": species_name, "checklistKey": GBIF_BACKBONE_KEY, "verbose": True}

        match_response = http_get(GBIF_MATCH_URL, params=match_params, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        match_response.raise_for_status()
        match_data = _flat_match(match_response.json())

        if match_data.get("matchType") == "NONE" or not match_data.get("usageKey"):
            return None
        
        return match_data

    except requests.exceptions.RequestException as e:
        print(f"Error matching species '{species_name}': {e}")
        record_failure("match")
        return None


def _flat_match(answer: Dict[str, Any]) -> Dict[str, Any]:
    """
    A v2 match answer in the flat field names GIAS reads (#160).

    `acceptedName` is the accepted usage's own name. v1 only gave `species`,
    the species-rank parent, so a synonym of a variety came out wrong
    (Pueraria lobata → "Pueraria montana" instead of P. montana var. lobata).
    Backbone keys come as numeric strings; they go back to ints.
    """
    usage = answer.get("usage") or {}
    accepted = answer.get("acceptedUsage") or {}
    diagnostics = answer.get("diagnostics") or {}
    ranks = {c.get("rank"): c.get("name") for c in answer.get("classification") or []}
    return {
        "usageKey": int(usage["key"]) if usage.get("key") else None,
        "acceptedUsageKey": int(accepted["key"]) if accepted.get("key") else None,
        "scientificName": usage.get("name"),
        "canonicalName": usage.get("canonicalName"),
        "acceptedName": (accepted or usage).get("canonicalName"),
        "rank": usage.get("rank"),
        "status": usage.get("status"),
        "matchType": diagnostics.get("matchType"),
        "confidence": diagnostics.get("confidence"),
        **{rank.lower(): ranks.get(rank) for rank in ("KINGDOM", "PHYLUM", "CLASS", "ORDER", "FAMILY", "GENUS")},
        "alternatives": [_flat_match(a) for a in diagnostics.get("alternatives") or []],
    }


def points_to(match_data: Dict[str, Any], accepted_key: int) -> bool:
    """
    True when GBIF files the matched name under accepted_key: the accepted
    record itself or one of its synonyms (#112).

    A synonym that GBIF can only match at a higher rank (Congeria polymorpha →
    kingdom Animalia) or that is an accepted species of its own (Dreissena
    caspia) points elsewhere, and its data is not about our species.
    """
    return accepted_key in (match_data.get("usageKey"), match_data.get("acceptedUsageKey"))


def _all_results(url: str) -> list:
    """Every record a GBIF species endpoint holds, page by page (#130, #175).

    Without paging GBIF sends its first 20: Leucaena leucocephala has 779
    distribution records and 92 descriptions. Test mode: the first page only.
    """
    if TEST_MODE:
        response = http_get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        return response.json().get("results", [])
    results = []
    for offset in range(0, PAGE_SIZE * MAX_PAGES, PAGE_SIZE):
        response = http_get(url, params={"limit": PAGE_SIZE, "offset": offset},
                            headers=HEADERS, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        page = response.json()
        results.extend(page.get("results", []))
        if page.get("endOfRecords", True) or not page.get("results"):
            break
    return results

# ============================================================================
# RELIABLE DATA-FETCHING SUB-FUNCTIONS
# ============================================================================

def get_species_distributions(usage_key: int) -> list:
    """Fetches curated distribution records, focusing on locality-based statuses."""
    distributions = []
    try:
        results = _all_results(f"{GBIF_API_BASE}/species/{usage_key}/distributions")

        for dist in results:
            locality = dist.get('locality')
            if locality:
                # Some sources (Catalogue of Life / WCVP via GBIF) pack an entire
                # range into one locality string. Split blobs into atomic records;
                # an atomic locality passes through as a single record unchanged.
                #
                # GBIF is an aggregator: 'database' is the authority we queried,
                # 'source' is the contributing dataset that asserted the record
                # (e.g. "Catalogue of Life"). Keeping them separate lets the report
                # show provenance clearly instead of dumping a raw dataset title.
                base = {
                    'database': 'GBIF',
                    'country': dist.get('country'),
                    'countryCode': dist.get('countryCode'),
                    'establishment_status': dist.get('status'),
                    'establishment_means': dist.get('establishmentMeans'),
                    'threatStatus': dist.get('threatStatus'),
                    'source': dist.get('source', 'GBIF')
                }
                distributions.extend(split_locality_blob(locality, base))

        return distributions
    except requests.exceptions.RequestException:
        record_failure("distributions")
        return []

def get_habitat_from_profiles(usage_key: int) -> str:
    """
    Fetches habitat information from species profiles and returns it as a clean,
    comma-separated string of unique values.
    """
    try:
        profiles_data = _all_results(f"{GBIF_API_BASE}/species/{usage_key}/speciesProfiles")

        unique_habitats = set()
        for profile in profiles_data:
            if 'habitat' in profile and profile['habitat']:
                # Publishers join terms with "|" or ";" ("freshwater; freshwater-marine").
                habitats = re.split(r'[|;]', profile['habitat'])
                for hab in habitats:
                    if hab.strip():
                        unique_habitats.add(hab.strip().lower())

        if not unique_habitats:
            return "No habitat details available."

        return ", ".join(sorted(list(unique_habitats)))

    except requests.exceptions.RequestException:
        record_failure("habitat")
        return "Could not fetch habitat details."

def get_species_synonyms(usage_key: int) -> list:
    """Fetches synonyms for a species.

    Not paged (#175): these names become the search's name list, and every
    name is queried in every database. Paging takes Dreissena polymorpha from
    17 to 69 names to search; that belongs with the search rework (#160).
    """
    try:
        synonyms_url = f"{GBIF_API_BASE}/species/{usage_key}/synonyms"
        synonyms_response = http_get(synonyms_url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        synonyms_response.raise_for_status()
        synonyms_data = synonyms_response.json().get("results", [])

        return [s.get("scientificName") for s in synonyms_data if s.get("scientificName")]
    
    except requests.exceptions.RequestException:
        record_failure("synonyms")
        return []

def get_vernacular_names(usage_key: int) -> list:
    """Fetches raw vernacular/common names for a species."""
    try:
        vernacular_data = _all_results(f"{GBIF_API_BASE}/species/{usage_key}/vernacularNames")
        
        names_list = []
        for name_entry in vernacular_data:
            if name_entry.get("vernacularName"):
                names_list.append({
                    'name': name_entry.get("vernacularName"),
                    'language': name_entry.get("language", "unknown")
                })
        return names_list
    
    except requests.exceptions.RequestException:
        record_failure("vernacular_names")
        return []

def get_records_per_name(usage_key: int, names: list) -> Dict[str, int]:
    """
    Occurrence records of a taxon published under each of `names` (#177).

    Shows which names data publishers actually use: Faxonius limosus has more
    records under its synonym Orconectes limosus than under its own name. One
    call; spellings, subgenus and authors of the same name count together.
    Raises requests.RequestException when GBIF does not answer.
    """
    response = http_get(f"{GBIF_API_BASE}/occurrence/search", headers=HEADERS, timeout=REQUEST_TIMEOUT,
                        params={"taxonKey": usage_key, "limit": 0,
                                "facet": "verbatimScientificName", "facetLimit": 1000})
    response.raise_for_status()
    by_key: Dict[str, int] = {}
    for facet in response.json().get("facets") or []:
        for entry in facet.get("counts") or []:
            key = binomial_key(entry.get("name") or "")
            by_key[key] = by_key.get(key, 0) + entry.get("count", 0)
    return {name: by_key.get(binomial_key(name), 0) for name in names}


def get_occurrence_sample(usage_key: int, limit: int = 50) -> list:
    """Gets a sample of occurrence records with comprehensive data fields.

    Filters to coordinate-bearing PRESENT records only — no-coordinate records
    carry no geographic signal for an invasive species intelligence system.
    Limit raised from 5 → 50 for meaningful geographic coverage.
    """
    try:
        search_url = f"{GBIF_API_BASE}/occurrence/search"
        params = {
            "taxonKey": usage_key,
            "limit": limit,
            "hasCoordinate": True,
            "occurrenceStatus": "PRESENT"
        }
        search_response = http_get(search_url, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        search_response.raise_for_status()
        results = search_response.json().get("results", [])

        occurrences = []
        for occ in results:
            occurrences.append({
                'key': occ.get('key'),
                'decimalLatitude': occ.get('decimalLatitude'),
                'decimalLongitude': occ.get('decimalLongitude'),
                'coordinateUncertaintyInMeters': occ.get('coordinateUncertaintyInMeters'),
                'depth': occ.get('depth'),
                'depthAccuracy': occ.get('depthAccuracy'),
                'eventDate': occ.get('eventDate'),
                'year': occ.get('year'),
                'month': occ.get('month'),
                'day': occ.get('day'),
                'countryCode': occ.get('countryCode'),
                'stateProvince': occ.get('stateProvince'),
                'locality': occ.get('locality'),
                'verbatimLocality': occ.get('verbatimLocality'),
                'waterBody': occ.get('waterBody'),
                'habitat': occ.get('habitat'),
                'basisOfRecord': occ.get('basisOfRecord'),
                'samplingProtocol': occ.get('samplingProtocol'),
                'degreeOfEstablishment': occ.get('degreeOfEstablishment'),
                'pathway': occ.get('pathway'),
                'recordedBy': occ.get('recordedBy'),
                'identifiedBy': occ.get('identifiedBy'),
                'dateIdentified': occ.get('dateIdentified'),
                'institutionCode': occ.get('institutionCode'),
                'collectionCode': occ.get('collectionCode'),
                'catalogNumber': occ.get('catalogNumber'),
                'typeStatus': occ.get('typeStatus'),
                'establishmentMeans': occ.get('establishmentMeans'),
                'occurrenceStatus': occ.get('occurrenceStatus'),
                'individualCount': occ.get('individualCount')
            })
        return occurrences

    except requests.exceptions.RequestException:
        record_failure("occurrence_sample")
        return []


def get_occurrence_summary(usage_key: int, top: int = 5) -> dict:
    """GBIF's count of every occurrence record of the species, from one facet call (#175).

    The numbers beside the map's density layer: all records, records per
    country (map hover), and the datasets holding most of them, by name. The
    names show how much is citizen science (iNaturalist, Observation.org);
    GBIF's metadata does not flag that reliably, so we do not label it.
    Test mode: nothing (a request the recordings do not hold).
    """
    if TEST_MODE:
        return {}
    try:
        params = [("taxonKey", usage_key), ("limit", 0), ("occurrenceStatus", "PRESENT"),
                  ("facet", "country"), ("facet", "datasetKey"), ("facetLimit", 300)]
        response = http_get(f"{GBIF_API_BASE}/occurrence/search", params=params,
                            headers=HEADERS, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        facets = {f["field"]: f["counts"] for f in data.get("facets", [])}
        datasets = [{"title": _dataset_title(count["name"]), "records": count["count"],
                     "url": f"https://www.gbif.org/dataset/{count['name']}"}
                    for count in facets.get("DATASET_KEY", [])[:top]]
        return {
            "taxon_key": usage_key,  # the density tiles' taxonKey
            "records": data.get("count", 0),
            "by_country": {c["name"]: c["count"] for c in facets.get("COUNTRY", [])},
            "top_datasets": datasets,
            "url": f"https://www.gbif.org/occurrence/search?taxon_key={usage_key}&occurrence_status=present",
        }
    except requests.exceptions.RequestException:
        record_failure("occurrence_summary")
        return {}


@lru_cache(maxsize=512)
def _dataset_title(dataset_key: str) -> Optional[str]:
    """A dataset's title, asked once per app process: titles do not change, and
    the big datasets (iNaturalist, Observation.org) come back for many species.
    A failed request raises, so it is not cached."""
    response = http_get(f"{GBIF_API_BASE}/dataset/{dataset_key}", headers=HEADERS, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.json().get("title")


# GBIF Maps API v2 in plate carrée (EPSG:4326): zoom z has 2^(z+1) x 2^z tiles of
# 180/2^z degrees each, TILE_PX pixels at @2x.
MAPS_API = "https://api.gbif.org/v2/map/occurrence/density"
TILE_PX = 1024


def get_density_image(taxon_key: int, lon: Tuple[float, float], lat: Tuple[float, float],
                      zoom: int) -> Optional[bytes]:
    """PNG of every georeferenced GBIF occurrence record in a lon/lat box (#175).

    GBIF draws the records itself (Maps API density tiles), so the map shows all
    of them, not a sample. Style `blueHeat.point`: unbinned points, blue as the
    map's GBIF colour. The tiles are stitched and cropped to the box. None in
    test mode or when GBIF does not answer.
    """
    if TEST_MODE:
        return None
    try:
        return _density_png(taxon_key, tuple(lon), tuple(lat), zoom)
    except requests.exceptions.RequestException:
        record_failure("density_map")
        return None


@lru_cache(maxsize=32)
def _density_png(taxon_key: int, lon: tuple, lat: tuple, zoom: int) -> bytes:
    """The stitched, cropped image; cached per app process, so the Knowledge base
    map and the report map of a species fetch the tiles once. A failed request
    raises, so it is not cached."""
    deg = 180 / 2 ** zoom
    xs = range(int((lon[0] + 180) // deg), int((lon[1] + 180 - 1e-9) // deg) + 1)
    ys = range(int((90 - lat[1]) // deg), int((90 - lat[0] - 1e-9) // deg) + 1)
    canvas = Image.new("RGBA", (len(xs) * TILE_PX, len(ys) * TILE_PX))
    for i, x in enumerate(xs):
        for j, y in enumerate(ys):
            response = http_get(f"{MAPS_API}/{zoom}/{x}/{y}@2x.png",
                                params={"srs": "EPSG:4326", "taxonKey": taxon_key, "style": "blueHeat.point"},
                                headers=HEADERS, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            canvas.paste(Image.open(io.BytesIO(response.content)).convert("RGBA"), (i * TILE_PX, j * TILE_PX))
    px = TILE_PX / deg  # pixels per degree
    west, north = xs[0] * deg - 180, 90 - ys[0] * deg
    box = (round((lon[0] - west) * px), round((north - lat[1]) * px),
           round((lon[1] - west) * px), round((north - lat[0]) * px))
    out = io.BytesIO()
    canvas.crop(box).save(out, format="PNG")
    return out.getvalue()


def get_species_descriptions(usage_key: int) -> list:
    """Fetches taxonomic and biological descriptions for a species.

    `source` is the title of the dataset that wrote the text (a checklist or a
    Plazi treatment); `source_url` is that dataset's own record of the taxon
    on gbif.org (its `sourceTaxonKey`), the page to cite (#130).
    """
    try:
        descriptions_data = _all_results(f"{GBIF_API_BASE}/species/{usage_key}/descriptions")

        descriptions = []
        for desc in descriptions_data:
            description_text = desc.get('description')
            if description_text:
                descriptions.append({
                    'description': description_text,
                    'type': desc.get('type'),
                    'language': desc.get('language'),
                    'source': desc.get('source'),
                    'source_url': (f"https://www.gbif.org/species/{desc['sourceTaxonKey']}"
                                   if desc.get('sourceTaxonKey') else None),
                })
        return descriptions

    except requests.exceptions.RequestException:
        record_failure("descriptions")
        return []

def get_species_media(usage_key: int) -> list:
    """Fetches media (images, videos, sounds) for a species."""
    try:
        media_data = _all_results(f"{GBIF_API_BASE}/species/{usage_key}/media")

        media = []
        for item in media_data:
            identifier = item.get('identifier')
            if identifier:
                media.append({
                    'identifier': identifier,
                    'type': item.get('type'),
                    'format': item.get('format'),
                    'title': item.get('title'),
                    'description': item.get('description'),
                    'creator': item.get('creator'),
                    'publisher': item.get('publisher'),
                    'license': item.get('license'),
                    'references': item.get('references')
                })
        return media

    except requests.exceptions.RequestException:
        record_failure("media")
        return []

def get_species_references(usage_key: int) -> list:
    """Fetches bibliographic references for a species."""
    try:
        references_data = _all_results(f"{GBIF_API_BASE}/species/{usage_key}/references")

        references = []
        for ref in references_data:
            citation = ref.get('citation')
            if citation:
                references.append({
                    'citation': citation,
                    'type': ref.get('type'),
                    'source': ref.get('source'),
                    'link': ref.get('link')
                })
        return references

    except requests.exceptions.RequestException:
        record_failure("references")
        return []

def get_type_specimens(usage_key: int) -> list:
    """Fetches type specimen information for a species."""
    try:
        type_specimens_data = _all_results(f"{GBIF_API_BASE}/species/{usage_key}/typeSpecimens")

        specimens = []
        for specimen in type_specimens_data:
            specimens.append({
                'typeStatus': specimen.get('typeStatus'),
                'scientificName': specimen.get('scientificName'),
                'locality': specimen.get('locality'),
                'catalogNumber': specimen.get('catalogNumber'),
                'institutionCode': specimen.get('institutionCode'),
                'collectionCode': specimen.get('collectionCode'),
                'recordedBy': specimen.get('recordedBy'),
                'source': specimen.get('source')
            })
        return specimens

    except requests.exceptions.RequestException:
        record_failure("type_specimens")
        return []

def get_species_children(usage_key: int) -> list:
    """Fetches child taxa (subspecies, varieties, forms) for a species."""
    try:
        children_data = _all_results(f"{GBIF_API_BASE}/species/{usage_key}/children")

        children = []
        for child in children_data:
            scientific_name = child.get('scientificName')
            if scientific_name:
                children.append({
                    'scientificName': scientific_name,
                    'rank': child.get('rank'),
                    'taxonomicStatus': child.get('taxonomicStatus'),
                    'key': child.get('key'),
                    'canonicalName': child.get('canonicalName')
                })
        return children

    except requests.exceptions.RequestException:
        record_failure("children_taxa")
        return []

# ============================================================================
# MASTER FUNCTION FOR THE TOOL
# ============================================================================

def get_core_species_data(species_name: str, accepted_key: Optional[int] = None) -> Dict[str, Any]:
    """
    Get comprehensive structured data for a species from GBIF.
    Includes taxonomy, distributions, habitat, synonyms, vernacular names,
    descriptions, media, references, type specimens, children taxa, and occurrence samples.

    Phase 1 (sequential): resolve species match → usage_key
    Phase 2 (parallel): the endpoint calls fire concurrently via ThreadPoolExecutor

    With accepted_key (the resolved species), a name GBIF files under another
    taxon returns no data (#112).
    """
    match_data = _get_gbif_species_match(species_name)
    if not match_data:
        return {}
    if accepted_key is not None and not points_to(match_data, accepted_key):
        print(f"  GBIF: '{species_name}' matches {match_data.get('rank')} "
              f"{match_data.get('scientificName')} ({match_data.get('usageKey')}), "
              f"not species {accepted_key}: skipped")
        return {}

    usage_key = match_data["usageKey"]
    gbif_url = f"https://www.gbif.org/species/{usage_key}" if usage_key else None
    raw_scientific_name = match_data.get('scientificName', '')

    # The data-fetch calls are independent — run in parallel
    fetch_tasks = {
        'distribution_records': (get_species_distributions, usage_key),
        'habitat':              (get_habitat_from_profiles, usage_key),
        'synonyms':             (get_species_synonyms, usage_key),
        'vernacular_names':     (get_vernacular_names, usage_key),
        'descriptions':         (get_species_descriptions, usage_key),
        'media':                (get_species_media, usage_key),
        'references':           (get_species_references, usage_key),
        'type_specimens':       (get_type_specimens, usage_key),
        'children_taxa':        (get_species_children, usage_key),
        'occurrence_sample':    (get_occurrence_sample, usage_key),
    }
    # GBIF's count of all records: once, for the accepted taxon, whose records
    # include every synonym's; the map and legend read that one (#175).
    if accepted_key is None or usage_key == accepted_key:
        fetch_tasks['occurrence_summary'] = (get_occurrence_summary, usage_key)

    results = {}
    # submit_in_context: workers keep the job's workspace, run id (#125) and failure scope.
    with ThreadPoolExecutor(max_workers=6) as executor:
        future_to_key = {
            submit_in_context(executor, fn, arg): key
            for key, (fn, arg) in fetch_tasks.items()
        }
        for future in as_completed(future_to_key):
            key = future_to_key[future]
            try:
                results[key] = future.result()
            except Exception:
                record_failure(key)
                results[key] = {'habitat': "Could not fetch habitat details.",
                                'occurrence_summary': {}}.get(key, [])

    return {
        'species_name': get_binomial_name(raw_scientific_name) if raw_scientific_name else raw_scientific_name,
        'taxonomy': {
            'kingdom': match_data.get('kingdom'),
            'phylum': match_data.get('phylum'),
            'class': match_data.get('class'),
            'order': match_data.get('order'),
            'family': match_data.get('family'),
            'genus': match_data.get('genus')
        },
        'distribution_records': results.get('distribution_records', []),
        'habitat':              results.get('habitat', 'No habitat details available.'),
        'synonyms':             results.get('synonyms', []),
        'vernacular_names':     results.get('vernacular_names', []),
        'descriptions':         results.get('descriptions', []),
        'media':                results.get('media', []),
        'references':           results.get('references', []),
        'type_specimens':       results.get('type_specimens', []),
        'children_taxa':        results.get('children_taxa', []),
        'occurrence_sample':    results.get('occurrence_sample', []),
        'occurrence_summary':   results.get('occurrence_summary', {}),
        'metadata': {
            'gbif_key': usage_key,
            'gbif_url': gbif_url,
            'match_type': match_data.get('matchType'),
            'taxonomic_status': match_data.get('status'),
            'rank': match_data.get('rank'),
            'author': get_author_string(raw_scientific_name) if raw_scientific_name else ''
        }
    }

# ============================================================================
# DATABASE CLASS (one of the six the species search queries)
# ============================================================================


class GBIFComponent:
    """
    GBIF Component that handles fetching, flattening, and caching of core species data.
    """
    
    def __init__(self):
        """
        Initialize GBIF component.

        Note: raw_store must be set externally by the pipeline before use.
        This ensures session-isolated, species-specific cache paths are used.
        """
        self.raw_store = None  # Must be set by pipeline before use
        # GBIF key of the resolved species; set by the pipeline so synonyms GBIF
        # files under another taxon bring no data (#112). None = no check.
        self.accepted_key = None
    
    def run(self, species_name: str, raw_store=None) -> Dict[str, Any]:
        """
        Fetch GBIF data and save it as raw JSON (the fact memory reads it).

        Args:
            species_name: Scientific name to query
            raw_store: RawDataStore instance (set by the species search)
        """
        try:

            # Use provided raw_store if available, otherwise use instance variable (backward compatibility)
            if raw_store is not None:
                self.raw_store = raw_store

            raw_gbif_data = get_core_species_data(species_name, self.accepted_key)

            if not raw_gbif_data:
                return {
                    "cached_data": {}, "gbif_data": {},
                    "cache_status": "no_data"
                }

            # Save raw data (the fact memory reads it)
            self.raw_store.save_raw_data(species_name, "GBIF", raw_gbif_data)

            return {
                "cached_data": raw_gbif_data, "gbif_data": raw_gbif_data,
                "cache_status": "raw_saved"
            }

        except Exception as e:
            print(f"Error in GBIFComponent: {str(e)}")
            return {
                "cached_data": {}, "gbif_data": {}, "cache_status": "error"
            }

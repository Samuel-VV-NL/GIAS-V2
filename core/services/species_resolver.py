#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Species Resolver Service

Resolves a user's species input into a validated scientific name and a complete,
authoritative synonym list sourced from GBIF and WoRMS taxonomic databases.

Runs once per research session (keyed by universal_id) and caches the result.
All subsequent calls within the same session load from cache — no API or LLM calls made.

The resolved data is the single source of truth for species identity across all pipelines:
- data_aggregation: uses synonym_list as query targets for all database APIs
- extraction: uses synonym_list to identify all valid name variants in documents
- report_generation: uses synonym_list for source traceability (which name found what)

Cache location:
    cache/{session_id}/species_context/{universal_id}_species_resolution.json

Usage:
    from core.services.species_resolver import resolve_species

    resolution = resolve_species("Red Swamp Crayfish", universal_id="abc123", session_id="xyz")
    # {
    #   "corrected_name": "Procambarus clarkii",
    #   "synonym_list": ["Procambarus clarkii", "Cambarus clarkii", "Astacus clarkii"],
    #   "gbif_key": 2227868,
    #   "confidence": "high",
    #   "original_input": "Red Swamp Crayfish",
    #   "synonym_sources_failed": [],
    #   "synonym_origin": {"Cambarus clarkii": ["GBIF", "WoRMS"], "Astacus clarkii": ["GBIF"]}
    # }
"""

import json
from typing import Callable, Dict, List, Any, Optional
from core.utils.cache_manager import get_cache_manager
from core.utils.json_io import write_json_atomic


def resolve_species(
    user_input: str,
    universal_id: str,
    session_id: Optional[str] = None,
    on_step: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    Resolve a species input to a validated name and authoritative synonym list.

    Loads from session cache if already resolved for this universal_id.
    Otherwise runs the full resolution pipeline and caches the result.

    Args:
        user_input: Raw user input (common name, misspelled name, or scientific name)
        universal_id: Universal species ID used for cache file naming
        session_id: Explicit session ID for cache path (pass from main thread in Streamlit)
        on_step: Called with a short label as each resolution step starts, so a
            frontend can show where a slow resolution is (#94)

    Returns:
        Dict with:
            - corrected_name: Accepted scientific name in Latin binomial format
            - synonym_list: [corrected_name] + all synonyms from GBIF and WoRMS (deduplicated)
            - gbif_key: GBIF usageKey integer
            - confidence: "high", "medium", or "low"
            - original_input: The raw user input
            - synonym_origin: {name: [sources]} — which of GBIF/WoRMS reported each synonym
            - synonym_sources_failed: list of sources whose synonym fetch errored
              (empty = synonym_list is complete; non-empty = it may be incomplete)
    """
    cache_manager = get_cache_manager(session_id=session_id)
    cache_dir = cache_manager.species_context_dir()
    cache_file = cache_dir / f"{universal_id}_species_resolution.json"

    if cache_file.exists():
        print(f"  [species_resolver] Loading from cache: {cache_file.name}")
        with open(cache_file, "r", encoding="utf-8") as f:
            return json.load(f)

    print(f"  [species_resolver] Resolving '{user_input}'...")
    result = _build_resolution(user_input, on_step or (lambda _label: None))

    write_json_atomic(cache_file, result, ensure_ascii=True)

    return result


_SPECIES_RANKS = {"SPECIES", "SUBSPECIES", "VARIETY", "FORM"}


def _reject_higher_rank(user_input: str) -> None:
    """
    Stop when GBIF knows the input itself as a genus, family or higher (#112).

    Without this the name check silently swaps "Dreissena" for one species of the
    genus. Only an EXACT match counts: a HIGHERRANK answer means GBIF did not know
    the name, which is for the name check to handle (common names, typos).
    """
    if not user_input.strip():
        return  # nothing to look up; the name check reports it (#81)
    from functionalities.data_aggregation.api.gbif import _get_gbif_species_match
    match = _get_gbif_species_match(user_input.strip())
    rank = (match or {}).get("rank")
    if match and match.get("matchType") == "EXACT" and rank and rank not in _SPECIES_RANKS:
        raise ValueError(f"'{user_input}' is a {rank.lower()}, not a species. "
                         f"Enter one species name (Genus species).")


def _build_resolution(user_input: str, on_step: Callable[[str], None]) -> Dict[str, Any]:
    """
    Run the full species resolution pipeline:
    1. Validate/correct name with Mistral AI
    2. Get GBIF usageKey
    3. Fetch synonyms from GBIF and WoRMS
    4. Clean synonyms (strip author annotations, discard non-binomial strings)
    5. Build deduplicated synonym list with corrected_name first

    Args:
        user_input: Raw user input string
        on_step: Called with a label as each step starts

    Returns:
        Resolved species dict (same shape as resolve_species return value)
    """
    # Step 1: Validate and correct the species name
    on_step("Checking the name")
    _reject_higher_rank(user_input)
    from functionalities.data_aggregation.agents.species_name_validator_agent import SpeciesNameValidatorAgent
    validator = SpeciesNameValidatorAgent()
    validation = validator.run(user_input=user_input)
    corrected_name = validation["corrected_name"]
    confidence = validation.get("confidence", "low")
    print(f"  Corrected name: '{corrected_name}' (confidence: {confidence})")

    if not corrected_name:
        # The name check found no species in the input (gibberish, a number):
        # name what the user typed, not the empty correction.
        raise ValueError(f"'{user_input}' was not recognised as a species name. Try the Latin name.")

    # Step 2: Get GBIF usageKey — required for GBIF synonym lookup
    on_step(f"Matching {corrected_name} in GBIF")
    from functionalities.data_aggregation.api.gbif import _get_gbif_species_match, get_species_synonyms as get_gbif_synonyms
    gbif_match = _get_gbif_species_match(corrected_name)
    if not gbif_match or not gbif_match.get("usageKey"):
        raise ValueError(f"Could not find '{corrected_name}' in GBIF database")
    # Anchor on the accepted record: a synonym's key has no synonyms of its own, and
    # the #112 check would then turn away the accepted name's data.
    gbif_key = gbif_match.get("acceptedUsageKey") or gbif_match["usageKey"]
    print(f"  GBIF key: {gbif_key}")

    # Step 3: Fetch synonyms from GBIF and WoRMS
    raw_by_source, sources_failed = _fetch_db_synonyms(corrected_name, gbif_key, get_gbif_synonyms, on_step)
    raw_synonyms = [name for names in raw_by_source.values() for name in names]

    from functionalities.data_aggregation.agents.synonym_cleaner_agent import SynonymCleanerAgent

    # Step 4: Clean synonyms — strip author strings and discard non-latin-binomial entries
    if raw_synonyms:
        on_step(f"Cleaning {len(raw_synonyms)} synonyms")
        print(f"  Cleaning {len(raw_synonyms)} raw synonyms...")
        cleaned_synonyms = SynonymCleanerAgent().run(raw_synonyms=raw_synonyms)["cleaned_synonyms"]
    else:
        cleaned_synonyms = []

    # Step 5: Build deduplicated list — corrected name is always first
    synonym_list = [corrected_name]
    seen = {corrected_name.lower().strip()}
    for syn in cleaned_synonyms:
        key = syn.lower().strip()
        if key not in seen:
            seen.add(key)
            synonym_list.append(syn)

    print(f"  Final synonym list ({len(synonym_list)} names): {synonym_list}")
    # Which database(s) reported each name, keyed by the cleaned name as it appears in
    # synonym_list (cleaning strips authors, so match on the cleaned form).
    synonym_origin: Dict[str, List[str]] = {}
    for source, names in raw_by_source.items():
        for raw in names:
            cleaned = SynonymCleanerAgent._clean_one(raw)
            if cleaned and source not in synonym_origin.setdefault(cleaned, []):
                synonym_origin[cleaned].append(source)

    if sources_failed:
        print(f"  ⚠ Synonym list may be incomplete — fetch failed for: {sources_failed}")

    return {
        "corrected_name": corrected_name,
        "synonym_list": synonym_list,
        "gbif_key": gbif_key,
        "confidence": confidence,
        "original_input": user_input,
        "synonym_origin": synonym_origin,
        # Sources whose synonym fetch raised an error (network/API failure). Empty list
        # means every source was reached — so an empty synonym_list is then a genuine
        # "this species has no synonyms", not a silent outage. Non-empty means the
        # synonym_list may be incomplete.
        "synonym_sources_failed": sources_failed
    }


# WoRMS synonyms are a bonus here (GBIF gives synonyms too), so a slow or
# unreachable WoRMS gets one short try instead of 4 × 30 s per call (#94).
WORMS_RESOLVE_TIMEOUT_S = 10


def _fetch_db_synonyms(corrected_name: str, gbif_key: int, get_gbif_synonyms,
                       on_step: Callable[[str], None]) -> tuple:
    """
    Fetch raw synonyms from GBIF and WoRMS. Failures are non-fatal but reported.

    A source is only recorded as failed when its fetch raises an error (network/API
    failure). A source legitimately returning no synonyms — or WoRMS having no record
    for a non-marine species — is normal, not a failure.

    Args:
        corrected_name: Validated scientific name for WoRMS lookup
        gbif_key: GBIF usageKey for GBIF synonym lookup
        get_gbif_synonyms: The GBIF synonym function (passed to avoid re-import)
        on_step: Called with a label before each source (outside the try blocks,
            so a cancel raised there is not taken for a source failure)

    Returns:
        Tuple of:
        - raw_by_source: {"GBIF": [...], "WoRMS": [...]} raw synonym strings (may contain authors);
          a source with no synonyms is absent
        - sources_failed: list of "<Source>: <error>" strings for sources whose fetch
          raised. Empty when every source was reached successfully.
    """
    from functionalities.data_aggregation.api.wrims import get_aphia_id, get_species_synonyms as get_worms_synonyms

    raw_by_source: Dict[str, List[str]] = {}
    sources_failed = []

    # GBIF synonyms
    on_step("Finding synonyms in GBIF")
    try:
        gbif_synonyms = get_gbif_synonyms(gbif_key)
        if gbif_synonyms:
            print(f"  GBIF: {len(gbif_synonyms)} synonyms")
            raw_by_source["GBIF"] = list(gbif_synonyms)
        else:
            print("  GBIF: no synonyms returned")
    except Exception as e:
        print(f"  ⚠ GBIF synonym fetch failed: {e}")
        sources_failed.append(f"GBIF: {e}")

    # WoRMS synonyms
    on_step("Finding synonyms in WoRMS")
    try:
        aphia_id = get_aphia_id(corrected_name, timeout=WORMS_RESOLVE_TIMEOUT_S, retry=False)
        if aphia_id:
            print(f"  WoRMS AphiaID: {aphia_id}")
            worms_result = get_worms_synonyms(aphia_id, timeout=WORMS_RESOLVE_TIMEOUT_S, retry=False)
            if worms_result.get("status") == "error":
                # Not "no synonyms": WoRMS did not answer, so the list may be incomplete.
                raise RuntimeError(worms_result.get("message", "WoRMS did not answer"))
            worms_synonyms = [
                entry["scientificname"]
                for entry in worms_result.get("synonyms", [])
                if entry.get("scientificname")
            ]
            if worms_synonyms:
                print(f"  WoRMS: {len(worms_synonyms)} synonyms")
                raw_by_source["WoRMS"] = worms_synonyms
            else:
                print("  WoRMS: no synonyms returned")
        else:
            # Non-marine species have no WoRMS record — expected, not a failure.
            print(f"  WoRMS: no AphiaID for '{corrected_name}' (non-marine species)")
    except Exception as e:
        print(f"  ⚠ WoRMS synonym fetch failed: {e}")
        sources_failed.append(f"WoRMS: {e}")

    return raw_by_source, sources_failed

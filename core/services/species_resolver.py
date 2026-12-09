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
import re
from typing import Callable, Dict, List, Any, Optional
from core.utils.cache_manager import get_cache_manager
from core.utils.json_io import write_json_atomic

# A scientific name: genus (or "D." as papers abbreviate it), optional "(Subgenus)",
# epithet ("novae-angliae"). One pattern for the synonym cleaner (full names from
# GBIF/WoRMS, which rejects the abbreviation) and the fact memory (names in paper text).
# "Dreissena spp." / "Dreissena sp." name a genus: no epithet, no match.
SCIENTIFIC_NAME = re.compile(r"\b(?P<genus>[A-Z][a-z-]+|[A-Z][a-z]?\.)\s+(?:\((?P<subgenus>[A-Z][a-z-]+)\)\s+)?"
                             r"(?!spp?\b)(?P<epithet>[a-z][a-z-]+)\b")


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
        session_id: Explicit session ID for cache path (pass from the calling thread)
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
            - research_names: corrected_name + the synonyms the literature search
              also uses (#177); name_records: {name: GBIF records under it}, None if GBIF failed
    """
    cache_file = _resolution_file(universal_id, session_id)

    if cache_file.exists():
        print(f"  [species_resolver] Loading from cache: {cache_file.name}")
        with open(cache_file, "r", encoding="utf-8") as f:
            return json.load(f)

    print(f"  [species_resolver] Resolving '{user_input}'...")
    result = _build_resolution(user_input, on_step or (lambda _label: None))

    write_json_atomic(cache_file, result, ensure_ascii=True)

    return result


def _resolution_file(universal_id: str, session_id: Optional[str] = None):
    """Where a species' resolution is cached in the (given or current) workspace."""
    return get_cache_manager(session_id=session_id).species_context_dir() / f"{universal_id}_species_resolution.json"


def research_synonyms(universal_id: Optional[str]) -> List[str]:
    """
    The synonyms the literature search uses with the species name (#177).

    Read from the resolution cached in the current workspace; [] when there
    is none, or for a search resolved before #177 (accepted name only).
    """
    if not universal_id or not _resolution_file(universal_id).exists():
        return []
    with open(_resolution_file(universal_id), "r", encoding="utf-8") as f:
        return json.load(f).get("research_names", [])[1:]


_SPECIES_RANKS = {"SPECIES", "SUBSPECIES", "VARIETY", "FORM"}


def _reject_higher_rank(user_input: str) -> Optional[Dict[str, Any]]:
    """
    Stop when GBIF knows the input itself as a genus, family or higher (#112).

    Without this the name check silently swaps "Dreissena" for one species of the
    genus. An EXACT match counts, and so does an EXACT alternative: GBIF answers
    "Elodea" with a phylum and lists the genus only among the alternatives.
    Returns GBIF's match for the input (None when GBIF knows nothing), which the
    name verdict reuses.
    """
    if not user_input.strip():
        return None  # nothing to look up; the name check reports it (#81)
    from functionalities.data_aggregation.api.gbif import _get_gbif_species_match
    match = _get_gbif_species_match(user_input.strip())
    for m in [match or {}] + list((match or {}).get("alternatives") or []):
        rank = m.get("rank")
        if m.get("matchType") == "EXACT" and rank and rank not in _SPECIES_RANKS:
            raise ValueError(f"'{user_input}' is a {rank.lower()}, not a species. "
                             f"Enter one species name (Genus species).")
    return match


_SYNONYM_STATUSES = {"SYNONYM", "HETEROTYPIC_SYNONYM", "HOMOTYPIC_SYNONYM", "PROPARTE_SYNONYM"}


def name_verdict(user_input: str, chosen: str, input_match: Optional[Dict[str, Any]],
                 chosen_match: Dict[str, Any], checker_confidence: str) -> Dict[str, Any]:
    """Which name GIAS searches for, and why, decided by code from GBIF's answers (#112).

    `level`: "ok" (GBIF knows the name as typed), "info" (GIAS changed it for a
    reason GBIF gives), "check" (the user should look: ambiguous, doubtful, or
    the AI name check decided alone). The message is written by code; the AI's
    only part is the name check that turned free text into `chosen`.
    """
    accepted = chosen_match.get("acceptedName") or chosen
    gbif = {k: chosen_match.get(k) for k in ("matchType", "confidence", "status", "rank")}
    typed = user_input.strip()

    def verdict(category: str, level: str, message: str) -> Dict[str, Any]:
        return {"category": category, "level": level, "message": message, "input": typed,
                "chosen": chosen, "accepted_name": accepted, "gbif": gbif}

    rivals = sorted({a.get("acceptedName") for a in chosen_match.get("alternatives") or []
                     if a.get("matchType") == "EXACT" and a.get("rank") in _SPECIES_RANKS
                     and a.get("acceptedName") not in (None, accepted)})
    if rivals:
        return verdict("ambiguous", "check", f"GBIF also matches this name to {', '.join(rivals)}: check manually.")
    if chosen_match.get("status") == "DOUBTFUL":
        return verdict("doubtful", "check", f"GBIF marks {chosen} as a doubtful name: check manually.")
    if (chosen_match.get("confidence") or 0) < 90:
        return verdict("low_confidence", "check",
                       f"GBIF matched {chosen} with low confidence ({chosen_match.get('confidence')}): check manually.")
    if chosen_match.get("status") in _SYNONYM_STATUSES:
        return verdict("synonym", "info", f"{chosen} is a synonym in GBIF; searched under the accepted name {accepted}.")
    if typed.lower() == chosen.lower():
        if chosen_match.get("matchType") == "VARIANT":
            return verdict("spelling", "info", f"GBIF reads it as {accepted} (spelling variant).")
        return verdict("exact", "ok", f"Exact match in GBIF ({(chosen_match.get('status') or '').lower()}).")
    if input_match and input_match.get("matchType") == "VARIANT" and \
            (input_match.get("canonicalName") or "").lower() == chosen.lower():
        return verdict("spelling", "info", f"Spelling variant of {chosen} (GBIF).")
    if not input_match or input_match.get("matchType") in (None, "NONE", "HIGHERRANK"):
        level = "info" if checker_confidence == "high" else "check"
        return verdict("common_name", level, f"Not a scientific name in GBIF; the AI name check read it as {chosen}"
                       f" (confidence {checker_confidence})." + ("" if level == "info" else " Check it is the species you mean."))
    return verdict("changed", "check", f"The AI name check changed '{typed}' to {chosen}: check it is the species you mean.")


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
    input_match = _reject_higher_rank(user_input)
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
    if gbif_match.get("matchType") == "HIGHERRANK":
        # GBIF only knows a genus or higher by this name: its data would not be about one species (#112).
        read_as = "" if corrected_name.lower() == user_input.strip().lower() else f" (read as '{corrected_name}')"
        raise ValueError(f"GBIF knows '{user_input.strip()}'{read_as} only at {str(gbif_match.get('rank')).lower()} "
                         f"level ({gbif_match.get('canonicalName')}). Check the spelling or enter another species name.")
    name_match = name_verdict(user_input, corrected_name, input_match, gbif_match, confidence)
    print(f"  Name: {name_match['message']}")
    # A synonym GBIF files under one accepted name, with no doubt flagged, is
    # searched under that name; the typed name stays in the list (#160).
    # Ambiguous or doubtful synonyms keep the typed name for the user to check.
    typed_synonym = None
    if name_match["category"] == "synonym":
        typed_synonym, corrected_name = corrected_name, name_match["accepted_name"]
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

    # Step 5: Build deduplicated list — corrected name is always first, then the typed synonym
    synonym_list = [corrected_name]
    seen = {corrected_name.lower().strip()}
    for syn in ([typed_synonym] if typed_synonym else []) + cleaned_synonyms:
        key = syn.lower().strip()
        if key not in seen:
            seen.add(key)
            synonym_list.append(syn)

    print(f"  Final synonym list ({len(synonym_list)} names): {synonym_list}")
    research_names, name_records = _research_names(corrected_name, synonym_list[1:], gbif_key, on_step)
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
        # Which name was searched and why, decided by code from GBIF's answers (#112).
        "name_match": name_match,
        "synonym_origin": synonym_origin,
        # Names the literature search uses: the accepted name, then the synonyms
        # people use, with the GBIF record counts behind the choice (#177).
        "research_names": research_names,
        "name_records": name_records,
        # Sources whose synonym fetch raised an error (network/API failure). Empty list
        # means every source was reached — so an empty synonym_list is then a genuine
        # "this species has no synonyms", not a silent outage. Non-empty means the
        # synonym_list may be incomplete.
        "synonym_sources_failed": sources_failed
    }


# A synonym joins the literature search when GBIF holds at least this share of
# records under it, relative to the accepted name (Orconectes limosus: 292% of
# Faxonius limosus; Rana catesbeiana: 13%; Cambarus clarkii: 0.01%). The
# most-used ones first, at most RESEARCH_SYNONYMS_MAX (#177).
RESEARCH_SYNONYM_MIN_SHARE = 0.05
RESEARCH_SYNONYMS_MAX = 3


def _research_names(accepted: str, synonyms: List[str], gbif_key: int,
                    on_step: Callable[[str], None]) -> tuple:
    """
    Pick the synonyms the literature search also uses (#177): the valid names
    people actually use, by the GBIF occurrence records published under each.

    Every name here is valid already (the #112 gate). One free GBIF call, no
    literature-API credits. When GBIF does not answer, the search keeps the
    accepted name only.

    Returns:
        (research_names, name_records): [accepted, synonyms used...] and
        {name: records} for the accepted name and each synonym (None when GBIF failed)
    """
    if not synonyms:
        return [accepted], {}
    on_step("Counting GBIF records per name")
    import requests
    from core.utils.species_name_utils import binomial_key
    from functionalities.data_aggregation.api.gbif import get_records_per_name
    try:
        records = get_records_per_name(gbif_key, [accepted] + synonyms)
    except requests.exceptions.RequestException as e:
        print(f"  ⚠ GBIF record count per name failed: {e}")
        return [accepted], None
    base = max(records[accepted], 1)
    # One name per genus + species, the plain form first: a subgenus form
    # ("Orconectes (Faxonius) limosus") counts as the same name.
    seen, used = {binomial_key(accepted)}, []
    for name in sorted(synonyms, key=lambda n: (-records[n], len(n))):
        if binomial_key(name) not in seen and records[name] / base >= RESEARCH_SYNONYM_MIN_SHARE:
            seen.add(binomial_key(name))
            used.append(name)
    used = used[:RESEARCH_SYNONYMS_MAX]
    print(f"  Literature search names: {[accepted] + used}")
    return [accepted] + used, records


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

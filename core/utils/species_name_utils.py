#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Species Name Utilities
Functions for standardizing and validating scientific species names.
"""
import re

def standardize_species_name(species_name: str) -> str:
    """
    Standardize a scientific species name to proper taxonomic format.

    Rules:
    - Genus: First letter capitalized, rest lowercase
    - Species: All lowercase
    - Handle subspecies and varieties properly
    - Remove extra whitespace

    Args:
        species_name: Raw species name input

    Returns:
        Standardized species name in proper format

    Examples:
        'APALONE SPINIFERA' -> 'Apalone spinifera'
        'apalone spinifera' -> 'Apalone spinifera'
        'Apalone Spinifera' -> 'Apalone spinifera'
        'Apalone   spinifera' -> 'Apalone spinifera'
    """
    if not species_name or not species_name.strip():
        return species_name

    # Remove extra whitespace and split into parts
    parts = species_name.strip().split()

    if len(parts) == 0:
        return species_name

    standardized_parts = []

    for i, part in enumerate(parts):
        if i == 0:
            # First part (genus) - capitalize first letter, rest lowercase
            standardized_parts.append(part.capitalize())
        else:
            # All other parts (species, subspecies, etc.) - all lowercase
            standardized_parts.append(part.lower())

    return ' '.join(standardized_parts)


def get_species_name_variations(species_name: str) -> list:
    """
    Generate common variations of a species name for fallback searches.

    Args:
        species_name: Base species name

    Returns:
        List of name variations to try
    """
    standardized = standardize_species_name(species_name)
    variations = [standardized]

    # Add original if different
    if species_name.strip() != standardized:
        variations.append(species_name.strip())

    # Add all lowercase version
    all_lower = species_name.strip().lower()
    if all_lower not in variations:
        variations.append(all_lower)

    # Add all uppercase version
    all_upper = species_name.strip().upper()
    if all_upper not in variations:
        variations.append(all_upper)

    return variations


def get_binomial_name(full_string):
    """
    Extracts the first two words (Genus species) using a regex pattern.
    Pattern: Starts with a Capitalized word, followed by a lowercase word.
    """
    match = re.match(r'^([A-Z][a-z]+ [a-z\-]+)', full_string)
    if match:
        return match.group(1)

    # Fallback: If the regex doesn't match, return the first two words split by space
    return " ".join(full_string.split()[:2])


def binomial_key(name: str) -> str:
    """
    Lowercase 'genus species' of a name in any written form, to count names alike (#177).

    'procambarus (scapulicambarus) clarkii girard, 1852' (GBIF's verbatim names
    come lowercased, with subgenus and authors) and 'Procambarus clarkii' give
    the same key.
    """
    bare = " ".join(re.sub(r"\([^)]*\)", " ", name).split()).capitalize()
    return get_binomial_name(bare).lower()


def get_author_string(full_string: str) -> str:
    """
    Extracts the authorship string from a full scientific name.
    Returns everything after the binomial (Genus species), stripped of leading whitespace.

    Examples:
        'Apalone spinifera (Lesueur, 1827)' -> '(Lesueur, 1827)'
        'Lepomis gibbosus (Linnaeus, 1758)'  -> '(Linnaeus, 1758)'
        'Apalone spinifera'                  -> ''
    """
    match = re.match(r'^([A-Z][a-z]+ [a-z\-]+)\s*(.*)', full_string)
    if match:
        return match.group(2).strip()
    return ''

_INFRASPECIFIC_MARKERS = {"subsp.", "ssp.", "var.", "subvar.", "f.", "forma"}


def strip_authorship(text: str) -> str:
    """Reduce a name string to its scientific name (genus + epithets, with any
    'subsp.'/'var.' marker), dropping author/year. 'Oncorhynchus scouleri
    (Richardson, 1836)' and 'Oncorhynchus scouleri' → 'Oncorhynchus scouleri'.
    Non-name strings return unchanged."""
    t = re.sub(r'\([^)]*\)', ' ', text)   # parenthetical author, e.g. (Richardson, 1836)
    t = t.split(',')[0]                    # trailing ", 1836" / author after a comma
    tokens = t.split()
    out = []
    for i, tok in enumerate(tokens):
        if i == 0:
            out.append(tok)                       # genus (or the whole single word)
        elif (tok.isalpha() and tok[:1].islower()) or tok in _INFRASPECIFIC_MARKERS:
            out.append(tok)                       # epithet, or the rank marker before one
        else:
            break                                 # author token (Capitalised / & / year) → stop
    return ' '.join(out) if out else text.strip()


def merge_name_variants(sources_by_name: dict, accepted_name: str = None) -> dict:
    """One display list of name variants from several databases (#129).

    `sources_by_name`: {name as a source wrote it: [sources]}, in display order.
    - A name with authorship stays its own entry: for taxonomists *A. leucocephala*
      (Lam.) Link and (Lam.) F.Dietr. are different names.
    - A bare name joins the entry with authorship for the same name, so the
      sources that gave no author still show on it. With two authorships to
      choose from it stays apart: the source did not say which one it meant.
    - A name whose bare form is the accepted name is dropped: an authority
      variant of the species is not a synonym of it.
    Returns a new {name: [sources]} dict; the input is not changed.
    """
    def norm(s: str) -> str:
        return ' '.join(s.split()).lower()

    accepted = norm(strip_authorship(accepted_name)) if accepted_name else None
    kept = {name: srcs for name, srcs in sources_by_name.items()
            if norm(strip_authorship(name)) != accepted}
    authored = {}
    for name in kept:
        bare = norm(strip_authorship(name))
        if bare != norm(name):
            authored.setdefault(bare, []).append(name)
    only_authored = {bare: names[0] for bare, names in authored.items() if len(names) == 1}
    merged = {}
    for name, srcs in kept.items():
        bucket = merged.setdefault(only_authored.get(norm(name), name), [])
        for s in srcs:
            if s not in bucket:
                bucket.append(s)
    return merged

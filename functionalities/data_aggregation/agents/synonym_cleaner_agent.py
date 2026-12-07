#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Synonym Cleaner Agent

Filters a raw list of synonym strings returned from taxonomic databases (GBIF, WoRMS),
keeping only valid latin binomial names and removing:
- Author annotations (e.g. "Cambarus clarkii Girard, 1852")
- Parenthesized author strings (e.g. "Procambarus clarkii (Girard, 1852)")
- Botanical authorship incl. "ex" / multiple authors (e.g. "... Gillies ex Hook. & Arn.")
- Database codes (e.g. "BOLD:8502", "urn:lsid:...")
- Infraspecific names (subspecies, varieties): cutting "Dreissena caspia pallasi"
  to its first two words names another species, D. caspia (#112)
- Any string that is not a recognizable scientific name

Deterministic — no AI/LLM. Each name is parsed by regex so valid binomials are never
silently lost, which an LLM-based cleaner can do when it chokes on messy botanical
author strings and returns an empty list.
"""

import re
from typing import Dict, List, Any
from haystack import component

# Leading binomial: capitalized genus, optional (Subgenus), lowercase species epithet.
# Anything after (author/year) is ignored and dropped.
_BINOMIAL_RE = re.compile(r"^([A-Z][a-z-]+)\s+(?:\(([A-Z][a-z-]+)\)\s+)?([a-z-]+)\b")
# After the epithet, a rank marker or another lowercase word starts an infraspecific
# name; authors start with a capital, "(" or one of these lowercase particles.
_INFRA_MARKER_RE = re.compile(r"^\s+(?:var|subsp|ssp|f|forma|morpha|ab)\.?\s")
_NEXT_LOWER_WORD_RE = re.compile(r"^\s+([a-z][a-z-]*)\b")
_AUTHOR_PARTICLES = {"d", "da", "das", "de", "del", "della", "den", "der", "di", "do", "dos",
                     "du", "et", "ex", "in", "la", "le", "van", "von", "y", "zu"}


def _is_infraspecific(rest: str) -> bool:
    """True when the text after 'Genus species' continues the name, not the author."""
    if _INFRA_MARKER_RE.match(rest):
        return True
    word = _NEXT_LOWER_WORD_RE.match(rest)
    return bool(word) and word.group(1) not in _AUTHOR_PARTICLES


@component
class SynonymCleanerAgent:
    """
    Filters raw synonym strings from taxonomic databases, keeping only valid
    latin binomial names and stripping author annotations.
    """

    @component.output_types(cleaned_synonyms=List[str])
    def run(self, raw_synonyms: List[str]) -> Dict[str, Any]:
        """
        Filter and clean a list of raw synonym strings.

        Args:
            raw_synonyms: Raw strings from GBIF/WoRMS synonym endpoints

        Returns:
            Dict with cleaned_synonyms: valid latin binomial names with author strings stripped.
        """
        cleaned: List[str] = []
        for raw in raw_synonyms:
            name = self._clean_one(raw)
            if name:
                cleaned.append(name)

        print(f"  Synonym cleaner: {len(raw_synonyms)} in → {len(cleaned)} out")
        return {"cleaned_synonyms": cleaned}

    @staticmethod
    def _clean_one(raw: str) -> str:
        """Return the cleaned 'Genus species' (or 'Genus (Subgenus) species'), or '' to discard.

        Subspecies and varieties are discarded, not cut to two words: the first two
        words can be another accepted species (#112).
        """
        if not raw:
            return ""
        candidate = raw.strip()
        # Discard database codes / lsids (BOLD:..., urn:lsid:...)
        if ":" in candidate:
            return ""

        match = _BINOMIAL_RE.match(candidate)
        if not match or _is_infraspecific(candidate[match.end():]):
            return ""

        genus, subgenus, species = match.groups()
        if subgenus:
            return f"{genus} ({subgenus}) {species}"
        return f"{genus} {species}"


# ============================================================================
# TEST EXECUTION BLOCK
# ============================================================================

if __name__ == "__main__":
    test_input = [
        "Cambarus clarkii",
        "Cambarus clarkii Girard, 1852",
        "Procambarus (Scapulicambarus) clarkii",
        "Procambarus clarkii (Girard, 1852)",
        "Astacus clarkii",
        "BOLD:8502345",
        "urn:lsid:marinespecies.org:taxname:12345",
        # Botanical authorship — a tricky case for LLM-based cleaning
        "Enydria aquatica Vell.",
        "Myriophyllum brasiliense Cambess.",
        "Myriophyllum mattogrossense Hoehne",
        "Myriophyllum proserpinacoides Gillies",
        "Myriophyllum proserpinacoides Gillies ex Hook. & Arn.",
    ]

    print("Input:")
    for name in test_input:
        print(f"  {name}")

    agent = SynonymCleanerAgent()
    result = agent.run(raw_synonyms=test_input)["cleaned_synonyms"]

    print("\nCleaned output:")
    for name in result:
        print(f"  {name}")

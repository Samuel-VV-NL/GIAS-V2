# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Gazetteer: places in text, found and mapped by code (#54).

Replaces "the LLM writes ISO codes" as the first step of location handling:
code finds every place name with its character span, decides its type
(country / admin-1 region / water body / continent-scale region) and maps it to
ISO-2 (plus an ISO 3166-2 code for admin-1). A name code cannot decide is
marked `ambiguous` for a judge, never guessed.

Status per place is code too: the nearest status cue in the same clause
(native, endemic / introduced, invasive, established, ...), else `uncertain`.
"""

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.registries.vocab import lookup, table
from core.utils.admin1 import ADMIN1
from core.utils.country_codes import ISO2_TO_ISO3, ISO3_TO_ISO2

_GEOJSON_PATH = Path(__file__).resolve().parents[1] / "assets" / "world_countries.geojson"
# Short forms papers use for countries on the map list.
_COUNTRY_ALIASES = {
    "United States": "US", "USA": "US", "U.S.": "US", "U.S.A.": "US",
    "UK": "GB", "Great Britain": "GB", "England": "GB", "Scotland": "GB",
    "Wales": "GB", "Northern Ireland": "GB", "Tanzania": "TZ",
    # The map list uses long or old forms for these.
    "Serbia": "RS", "Czechia": "CZ", "North Macedonia": "MK", "Bahamas": "BS",
    "Russian Federation": "RU", "Côte d'Ivoire": "CI", "Viet Nam": "VN", "Türkiye": "TR",
    "DR Congo": "CD", "Bosnia": "BA",
    # AquaNIS splits the UK by coast (#239).
    "United Kingdom (Britain)": "GB", "United Kingdom (Northern Ireland)": "GB",
    # Small states and territories missing from the map list.
    "Singapore": "SG", "Hong Kong": "HK", "Macau": "MO", "Macao": "MO", "Andorra": "AD",
    "Monaco": "MC", "Liechtenstein": "LI", "San Marino": "SM", "Bahrain": "BH",
    "Mauritius": "MU", "Seychelles": "SC", "Maldives": "MV", "Cape Verde": "CV",
    "Barbados": "BB", "Guam": "GU", "Réunion": "RE", "Reunion": "RE", "Guadeloupe": "GP",
    "Martinique": "MQ", "Mayotte": "YT", "Faroe Islands": "FO", "Gibraltar": "GI",
    "Isle of Man": "IM", "French Polynesia": "PF", "Samoa": "WS", "Tonga": "TO",
}
# Names for display only (#255): codes the map list and the aliases above lack. Not
# matched in text: "Jersey" would catch "New Jersey", "Dominica" the Dominican Republic.
_DISPLAY_ONLY_NAMES = {
    "AG": "Antigua and Barbuda", "AI": "Anguilla", "AS": "American Samoa", "AW": "Aruba", "CK": "Cook Islands",
    "CW": "Curaçao", "DM": "Dominica", "FM": "Micronesia", "GD": "Grenada", "GG": "Guernsey", "JE": "Jersey",
    "KI": "Kiribati", "KM": "Comoros", "KN": "Saint Kitts and Nevis", "KY": "Cayman Islands", "LC": "Saint Lucia",
    "MF": "Saint Martin", "MH": "Marshall Islands", "MP": "Northern Mariana Islands", "MS": "Montserrat",
    "NR": "Nauru", "NU": "Niue", "PM": "Saint Pierre and Miquelon", "PW": "Palau", "SH": "Saint Helena",
    "ST": "São Tomé and Príncipe", "SX": "Sint Maarten", "TC": "Turks and Caicos Islands", "TK": "Tokelau",
    "TV": "Tuvalu", "VA": "Vatican City", "VC": "Saint Vincent and the Grenadines",
    "VG": "British Virgin Islands", "VI": "U.S. Virgin Islands", "WF": "Wallis and Futuna",
}
_REGIONS = (
    "Africa", "Europe", "Asia", "North America", "South America", "Central America",
    "Middle America", "Latin America", "Oceania", "Antarctica", "Caribbean",
    "Scandinavia", "Iberian Peninsula", "Balkans", "Middle East",
)
# Water bodies are matched before countries: "Gulf of Mexico" is not Mexico,
# "Mississippi River" not the state. The water words and their types live in
# vocab/water_words.json; after a capitalised name they match in any case
# ("Danube basin", "Rhine-Main-Danube canal").
_NAME = r"[A-Z][\w'-]+"
# Words a water-body prefix pattern may catch in front of the name ("The Gulf").
_LEADING_WORDS = re.compile(r"^(?:The|In|At|From|Of|And|Into|To|Northern|Southern|Eastern|Western|Central)\s+")
_WATER_PREFIX_PATTERNS = (
    rf"(?:Gulf|Sea|Bay|Lake|Strait|Straits) of (?:the )?{_NAME}(?: {_NAME})?",
    rf"(?:Lake|River) {_NAME}",
    r"Mediterranean",
)


@lru_cache(maxsize=1)
def water_words() -> Dict[str, str]:
    """Water word -> water type (vocab/water_words.json)."""
    return table("water_words")["word"]


def water_type(name: str) -> Optional[str]:
    """Type of a named water body from its water word ("Danube basin" -> basin)."""
    words = name.replace("-", " ").split()
    # Last word first ("Danube basin"), then first ("Lake Naivasha"), then any ("East Gulf of Finland").
    for word in [*words[-1:], *words[:1], *words]:
        found = water_words().get(word.lower())
        if found:
            return found
    return "sea" if "Mediterranean" in name else None


def _water_patterns() -> list:
    alts = "|".join(sorted(map(re.escape, water_words()), key=len, reverse=True))
    return [*_WATER_PREFIX_PATTERNS, rf"{_NAME}(?: {_NAME})? (?i:{alts})(?![\w])"]
# Names whose place type code cannot settle alone: left to the judge (#54).
AMBIGUOUS = {"Georgia", "Victoria", "Washington", "Jordan", "Chad", "Guinea"}

_US_CONTEXT = re.compile(r"(?<![A-Za-z])(?:USA|U\.S\.A?\.?|United States)(?![A-Za-z])")


@lru_cache(maxsize=1)
def country_names() -> Dict[str, str]:
    """Country name (map list + short forms) -> ISO-2."""
    with open(_GEOJSON_PATH, encoding="utf-8") as f:
        features = json.load(f)["features"]
    names = {feat["properties"]["name"]: ISO3_TO_ISO2[feat["id"]]
             for feat in features
             if feat.get("properties", {}).get("name") and feat.get("id") in ISO3_TO_ISO2}
    names.update(_COUNTRY_ALIASES)
    return names


@lru_cache(maxsize=1)
def _iso2_names() -> Dict[str, str]:
    names = {}
    for name, iso2 in country_names().items():  # map names first, short aliases after
        names.setdefault(iso2, name)
    for iso2, name in _DISPLAY_ONLY_NAMES.items():  # then the display-only names (#255)
        names.setdefault(iso2, name)
    return names


def country_name(iso2: str) -> str:
    """Display name for an ISO-2 code as the map list writes it ("United States of
    America", not a title-cased "Of"), else the code itself (#228)."""
    return _iso2_names().get(iso2, iso2)


def _alternation(names) -> "re.Pattern":
    # Letter lookarounds instead of \b, so "U.S." also matches before a space.
    alts = "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
    return re.compile(rf"(?<![A-Za-z])(?:{alts})(?![A-Za-z])")


@lru_cache(maxsize=1)
def _patterns():
    admin1 = {name: (iso2, code) for iso2, regions in ADMIN1.items() for name, code in regions.items()}
    return {
        "water_body": [re.compile(p) for p in _water_patterns()],
        "region": [_alternation(_REGIONS)],
        "admin1": [_alternation(admin1)],
        "country": [_alternation(country_names())],
    }, admin1


def place_code(scheme: str, code: Optional[str]) -> Optional[dict]:
    """A database's own place code (EASIN "EL", "8B") from vocab/place_codes.json, else None.

    Codes are matched in upper case only: "el" in a text field is not Greece.
    """
    if not code or not isinstance(code, str) or not code.strip().isupper():
        return None
    value, _ = lookup("place_codes", scheme, code.strip())
    return value


def country_iso2(name: Optional[str]) -> Optional[str]:
    """ISO-2 for an exact country name, ISO-2 code or EU code, else None (never guessed)."""
    if not name or not isinstance(name, str):
        return None
    name = name.strip()
    coded = place_code("easin", name)  # EU codes EASIN uses: EL is Greece, not GR (#133)
    if coded and coded.get("iso2"):
        return coded["iso2"]
    if len(name) == 2 and name.upper() in ISO2_TO_ISO3:
        return name.upper()
    return country_names().get(name)


def find_places(text: str) -> List[dict]:
    """Every place named in the text, in order, longest match first, no overlaps.

    Each place: start, end, name, type, iso2 (None for water bodies and regions),
    admin1 (ISO 3166-2 or None), ambiguous.
    """
    if not text:
        return []
    patterns, admin1 = _patterns()
    priority = {"water_body": 0, "admin1": 1, "country": 2, "region": 3}
    candidates = []
    for kind, regexes in patterns.items():
        if kind == "water_body":
            continue
        for rx in regexes:
            for m in rx.finditer(text):
                candidates.append((m.start(), -(m.end() - m.start()), priority[kind], kind, m.group(0)))
    # Water-body patterns overlap ("The Gulf" + "Gulf of Mexico", "In Lake" + "Lake
    # Victoria"): merge them into one span, so a country name inside stays masked.
    water = sorted((m.start(), m.end()) for rx in patterns["water_body"] for m in rx.finditer(text))
    merged = []
    for start, end in water:
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    for start, end in merged:
        lead = _LEADING_WORDS.match(text[start:end])
        if lead and start + lead.end() < end:
            start += lead.end()
        if text[start:end].lower() in water_words():
            continue  # "The canal": a water word alone names no water body
        candidates.append((start, -(end - start), priority["water_body"], "water_body", text[start:end]))
    # "Georgia" is the US state when the text names another state or the US (#47);
    # otherwise the country. Either way it stays flagged for the judge.
    other_state = any(c[3] == "admin1" and c[4] != "Georgia" and admin1[c[4]][0] == "US" for c in candidates)
    georgia_is_state = other_state or bool(_US_CONTEXT.search(text))
    places, taken_until = [], -1
    for start, neg_len, _, kind, name in sorted(candidates):
        end = start - neg_len
        if start < taken_until:
            continue
        if name == "Georgia" and kind != ("admin1" if georgia_is_state else "country"):
            continue
        iso2, code = None, None
        if kind == "admin1":
            iso2, code = admin1[name]
        elif kind == "country":
            iso2 = country_names()[name]
        # Georgia settled by US context is not ambiguous; alone it is (country or state?).
        ambiguous = name in AMBIGUOUS and not (name == "Georgia" and georgia_is_state)
        places.append({"start": start, "end": end, "name": name, "type": kind,
                       "iso2": iso2, "admin1": code, "ambiguous": ambiguous,
                       "water_type": water_type(name) if kind == "water_body" else None})
        taken_until = end
    return places


def named_countries(text: str) -> set:
    """ISO-2 codes of the countries named in the text; admin-1 regions count as their country.

    Ambiguous names are left out, except Georgia: with no US context it is the
    country, as the geo normaliser has always read it (#47).
    """
    return {p["iso2"] for p in find_places(text)
            if p["iso2"] and (not p["ambiguous"] or p["name"] == "Georgia")}


# ── Status per place ────────────────────────────────────────────────────────

_INTRODUCED_CUES = re.compile(
    r"\b(?:introduc\w*|invasive|invaded|invasion|non-?native|non-?indigenous|alien|exotic|"
    r"established|first record\w*|first recorded|colonized|colonised|spread to)\b", re.I)
_NATIVE_CUES = re.compile(r"\b(?:native|endemic|indigenous)\b", re.I)
_NEGATION = re.compile(r"\b(?:not|never|no longer)\s+$", re.I)
# A full stop ends a clause unless it closes a common abbreviation ("Fig. 3", "et al.").
_CLAUSE_BREAK = re.compile(
    r"(?<!Fig)(?<!Figs)(?<!\bal)(?<!e\.g)(?<!i\.e)(?<!\bca)(?<!\bvs)(?<!\bsp)(?<!spp)\.\s"
    r"|[;:!?]\s|\b(?:but|whereas|while|however)\b", re.I)


def clause_bounds(text: str, start: int, end: int) -> Tuple[int, int]:
    """Start and end of the clause holding text[start:end]."""
    clause_start = max((m.end() for m in _CLAUSE_BREAK.finditer(text, 0, start)), default=0)
    after = _CLAUSE_BREAK.search(text, end)
    return clause_start, (after.start() if after else len(text))


def place_status(text: str, start: int, end: int) -> str:
    """native / introduced / uncertain for the place at text[start:end].

    The nearest cue before the place in its clause wins, else the first cue after
    it; no cue in the clause means `uncertain`. "non-native" counts as introduced.
    """
    clause_start, clause_end = clause_bounds(text, start, end)
    cues = [(m.start(), "introduced") for m in _INTRODUCED_CUES.finditer(text, clause_start, clause_end)]
    taken = [(m.start(), m.end()) for m in _INTRODUCED_CUES.finditer(text, clause_start, clause_end)]
    cues += [(m.start(), "native") for m in _NATIVE_CUES.finditer(text, clause_start, clause_end)
             if not any(s <= m.start() < e for s, e in taken)]
    # "not native" / "not introduced" negate the cue: it says nothing usable.
    cues = [c for c in cues if not _NEGATION.search(text, max(clause_start, c[0] - 8), c[0])]
    before = [c for c in cues if c[0] < start]
    if before:
        return max(before)[1]
    following = [c for c in cues if c[0] >= end]
    return min(following)[1] if following else "uncertain"

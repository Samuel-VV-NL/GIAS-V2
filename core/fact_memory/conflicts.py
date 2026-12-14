# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Where sources disagree (#25 step 1): one record shape for every code rule.

A record compares one attribute of the species, at one place when the place
matters, across the sources that state it. Code fills it wherever values are
normalised. It flags and never resolves: every side stays, with its source
and the fact ids behind it.

    {
      "conflict_id": "C-3f2a9c01de",          # stable: rule + attribute + place
      "rule": "country_status",              # the code rule that built it
      "attribute": "establishment_status",   # what the sources state
      "place": "US",                         # ISO-2, None when no place applies
      "verdict": "conflict",                 # one of VERDICTS
      "explained_by": None,                  # the field behind an explained_difference
      "reason": None,                        # an explained_difference in plain words
      "sides": [{"value": "NATIVE", "source": "Papers", "fact_ids": [...]}, ...],
    }

`sides` holds one entry per (value, source): every statement is kept, also
the ones the verdict did not need. Records are built when the memory is read,
like the other views; the AI's reasons (#25 step 2) will be stored apart,
keyed by `conflict_id`.
"""

from typing import Dict, List, Optional

from core.fact_memory.ids import short_hash
from core.utils.admin1 import ADMIN1

VERDICTS = ("agree", "explained_difference", "conflict")


def conflict_id(rule: str, attribute: str, place: Optional[str]) -> str:
    return "C-" + short_hash(f"{rule}|{attribute}|{place or ''}")


def record(rule: str, attribute: str, place: Optional[str], sides: List[dict], verdict: str,
           explained_by: Optional[str] = None, reason: Optional[str] = None) -> dict:
    return {"conflict_id": conflict_id(rule, attribute, place), "rule": rule, "attribute": attribute,
            "place": place, "verdict": verdict, "explained_by": explained_by, "reason": reason, "sides": sides}


# ISO 3166-2 code -> region name, for the reason a reader sees.
_REGION_NAMES = {code: name for regions in ADMIN1.values() for name, code in regions.items()}


def _different_regions(statements: List[dict]) -> Optional[str]:
    """Why native and introduced statements for one country need not clash, or
    None (#234): every one of them names a region (admin-1) and no region is on
    both sides. A statement with no region may mean any part of the country, so
    it keeps the conflict (precision over recall)."""
    regions: Dict[str, set] = {"NATIVE": set(), "INTRODUCED": set()}
    for s in statements:
        if s["status"] in regions:
            if not s.get("admin1"):
                return None
            regions[s["status"]].add(s["admin1"])
    if regions["NATIVE"] & regions["INTRODUCED"]:
        return None
    native, introduced = (", ".join(sorted(_REGION_NAMES.get(c, c) for c in regions[k]))
                          for k in ("NATIVE", "INTRODUCED"))
    return f"Different regions of the country: native in {native}; introduced in {introduced}."


def country_status_records(per_country: Dict[str, Dict[str, str]],
                           statements: Dict[str, List[dict]]) -> List[dict]:
    """The country-status rule (#111): one record per country that two or more
    sources give a status for.

    `per_country` is {iso2: {source: status}}, each source at its highest status
    (the map's colour); `statements` is {iso2: [{source, status, fact_ids, …}]},
    one per row. `conflict` when one source says native and another introduced,
    else `agree`. A source that says both for one country (native in part of
    it) is no conflict by itself, but each of its statements is still a side.
    Native and introduced in different regions of the country is an
    `explained_difference` with its reason (`_different_regions`, #234).
    """
    out = []
    for iso2, per in sorted(per_country.items()):
        if len(per) < 2:
            continue
        sides: Dict[tuple, List[str]] = {}
        for s in statements.get(iso2, []):
            ids = sides.setdefault((s["status"], s["source"]), [])
            ids.extend(f for f in s["fact_ids"] if f not in ids)
        verdict, reason = "agree", None
        if {"NATIVE", "INTRODUCED"} <= set(per.values()):
            reason = _different_regions(statements.get(iso2, []))
            verdict = "explained_difference" if reason else "conflict"
        out.append(record("country_status", "establishment_status", iso2,
                          [{"value": v, "source": src, "fact_ids": ids} for (v, src), ids in sorted(sides.items())],
                          verdict, "admin1" if reason else None, reason))
    return out

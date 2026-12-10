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
      "sides": [{"value": "NATIVE", "source": "Papers", "fact_ids": [...]}, ...],
    }

`sides` holds one entry per (value, source): every statement is kept, also
the ones the verdict did not need. Records are built when the memory is read,
like the other views; the AI's reasons (#25 step 2) will be stored apart,
keyed by `conflict_id`.
"""

from typing import Dict, List, Optional

from core.fact_memory.ids import short_hash

VERDICTS = ("agree", "explained_difference", "conflict")


def conflict_id(rule: str, attribute: str, place: Optional[str]) -> str:
    return "C-" + short_hash(f"{rule}|{attribute}|{place or ''}")


def record(rule: str, attribute: str, place: Optional[str], sides: List[dict], verdict: str,
           explained_by: Optional[str] = None) -> dict:
    return {"conflict_id": conflict_id(rule, attribute, place), "rule": rule, "attribute": attribute,
            "place": place, "verdict": verdict, "explained_by": explained_by, "sides": sides}


def country_status_records(per_country: Dict[str, Dict[str, str]],
                           statements: Dict[str, List[dict]]) -> List[dict]:
    """The country-status rule (#111): one record per country that two or more
    sources give a status for.

    `per_country` is {iso2: {source: status}}, each source at its highest status
    (the map's colour); `statements` is {iso2: [{source, status, fact_ids, …}]},
    one per row. `conflict` when one source says native and another introduced,
    else `agree`. A source that says both for one country (native in part of
    it) is no conflict by itself, but each of its statements is still a side.
    """
    out = []
    for iso2, per in sorted(per_country.items()):
        if len(per) < 2:
            continue
        sides: Dict[tuple, List[str]] = {}
        for s in statements.get(iso2, []):
            ids = sides.setdefault((s["status"], s["source"]), [])
            ids.extend(f for f in s["fact_ids"] if f not in ids)
        verdict = "conflict" if {"NATIVE", "INTRODUCED"} <= set(per.values()) else "agree"
        out.append(record("country_status", "establishment_status", iso2,
                          [{"value": v, "source": src, "fact_ids": ids} for (v, src), ids in sorted(sides.items())],
                          verdict))
    return out

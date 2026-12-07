# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Small AI judge for places code cannot settle (#54).

The gazetteer, the code tables and Marine Regions ids place almost every
database locality. What is left ("Madeira", "Canary Is.", "Java", "Manche")
goes to one batched call per search. The judge answers closed questions only:
what kind of place it is, the ISO-2 code of the country it lies in, and the
water type if it is a water body. Code checks every answer against the ISO
list and the fixed types; it never writes a name.

Answers are saved per species (`species_context/<uid>_place_judgements.json`),
an input of the fact memory, so its rebuild stays code-only and free.
"""

import json
import re
from pathlib import Path
from typing import Dict, List

from haystack.dataclasses import ChatMessage

from core.utils.country_codes import ISO2_TO_ISO3
from core.utils.json_io import write_json_atomic

KINDS = ("country", "subnational_region", "island", "locality", "water_body", "biogeographic_region",
         "not_a_place")
WATER_TYPES = ("sea", "river", "lake", "estuary_lagoon", "canal", "basin", "wetland", "reservoir")

PROMPT = """You check place names from biodiversity database records about the species {species}.
For each numbered place, answer only with choices from the lists:
- kind: one of {kinds}
- country: the ISO 3166-1 alpha-2 code of the one country the place lies in, or null if it spans several countries, is a sea, or you are not sure
- water_type: if kind is water_body, one of {water_types}; else null

Names may be abbreviated ("Is." = Islands, "Isl." = Islands) or in another language ("Manche" = English Channel).
Do not guess: when unsure, use null.

Answer with only a JSON array: [{{"i": 1, "kind": "...", "country": "..." or null, "water_type": "..." or null}}]

Places:
{places}"""


def judgements_path(workspace: Path, uid: str) -> Path:
    return Path(workspace) / "species_context" / f"{uid}_place_judgements.json"


def place_key(place: str) -> str:
    return re.sub(r"\s+", " ", str(place)).strip().lower()


def load_judgements(workspace: Path, uid: str) -> Dict[str, dict]:
    path = judgements_path(workspace, uid)
    if not path.is_file():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _valid(answer: dict) -> dict:
    """Keep only answers inside the closed lists; anything else is rejected, not repaired."""
    kind = answer.get("kind")
    if kind not in KINDS:
        return {"verdict": "rejected", "reason": f"kind {kind!r} not allowed"}
    country = answer.get("country")
    if country is not None and (not isinstance(country, str) or country.upper() not in ISO2_TO_ISO3):
        return {"verdict": "rejected", "reason": f"country {country!r} is not an ISO-2 code"}
    water = answer.get("water_type")
    if water is not None and (kind != "water_body" or water not in WATER_TYPES):
        water = None
    return {"verdict": "accepted", "kind": kind, "country": country.upper() if country else None,
            "water_type": water}


def judge(generator, species: str, places: List[str]) -> Dict[str, dict]:
    """One batched call for the given place names -> {place_key: checked answer}."""
    listing = "\n".join(f"{i}. {p}" for i, p in enumerate(places, 1))
    prompt = PROMPT.format(species=species, kinds=", ".join(KINDS), water_types=", ".join(WATER_TYPES),
                           places=listing)
    reply = generator.run(messages=[ChatMessage.from_user(prompt)])["replies"][0].text
    text = re.sub(r"^```(?:json)?|```$", "", reply.strip(), flags=re.M).strip()
    match = re.search(r"\[.*\]", text, re.S)
    answers = json.loads(match.group(0)) if match else []
    out = {}
    for answer in answers:
        i = answer.get("i") if isinstance(answer, dict) else None
        if isinstance(i, int) and 1 <= i <= len(places):
            out[place_key(places[i - 1])] = {"place": places[i - 1], **_valid(answer)}
    for place in places:  # no answer is an answer too: logged, not guessed
        out.setdefault(place_key(place), {"place": place, "verdict": "no_answer"})
    return out


def judge_unsettled_places(workspace: Path, uid: str, generator=None) -> int:
    """Judge the occurrences the fact memory left unmapped; save the answers.

    Called after a search. Never raises: a failed call leaves the places
    unmapped, as before. Returns how many new places were judged.
    """
    from core.fact_memory import load_memory
    try:
        memory = load_memory(workspace, uid)
        known = load_judgements(workspace, uid)
        places = sorted({o["slots"]["place"] for o in memory["observations"]
                         if o["kind"] == "occurrence" and o["slots"].get("unmapped")
                         and o["slots"].get("place") and place_key(o["slots"]["place"]) not in known})
        if not places:
            return 0
        if generator is None:
            from core.utils.generator_factory import create_generator
            generator = create_generator("place_judge")
        species = (memory.get("resolution") or {}).get("corrected_name") or uid
        known.update(judge(generator, species, places))
        write_json_atomic(judgements_path(workspace, uid), known)
        return len(places)
    except Exception as exc:  # the search must not fail on a judge problem
        print(f"  [place_judge] skipped: {type(exc).__name__}: {exc}")
        return 0

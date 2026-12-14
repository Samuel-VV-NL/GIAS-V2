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
A place from a paper comes with its passage: judge it as the place meant there ("Kingston" next to Massachusetts is in the US).
Do not guess: when unsure, use null.

Answer with only a JSON array: [{{"i": 1, "kind": "...", "country": "..." or null, "water_type": "..." or null}}]

Places:
{places}"""


def judgements_path(workspace: Path, uid: str) -> Path:
    return Path(workspace) / "species_context" / f"{uid}_place_judgements.json"


def place_key(place: str) -> str:
    return re.sub(r"\s+", " ", str(place)).strip().lower()


def judgement_key(obs: dict) -> str:
    """Key of the answer for one occurrence. A database locality is judged by its name;
    a paper place in its passage, since the same name can mean another place elsewhere."""
    place = obs["slots"]["place"]
    return place_key(f"{place} @ {obs['derived_from']}") if obs.get("derived_from") else place_key(place)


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


def judge(generator, species: str, places: List) -> Dict[str, dict]:
    """One batched call -> {key: checked answer}.

    Each place is a name, or (key, name, passage) for a place read in a paper.
    """
    places = [(place_key(p), p, None) if isinstance(p, str) else p for p in places]
    listing = "\n".join(f"{i}. {name}" + (f' (in: "{passage[:500]}")' if passage else "")
                        for i, (_, name, passage) in enumerate(places, 1))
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
            key, name, _ = places[i - 1]
            out[key] = {"place": name, **_valid(answer)}
    for key, name, _ in places:  # no answer is an answer too: logged, not guessed
        out.setdefault(key, {"place": name, "verdict": "no_answer"})
    return out


def judge_unsettled_places(workspace: Path, uid: str, generator=None) -> int:
    """Judge the occurrences the fact memory left unmapped; save the answers.

    Called after a search. Never raises: a failed call leaves the places
    unmapped, as before. Returns how many new places were judged.
    """
    from core.fact_memory import load_memory
    try:
        memory = load_memory(workspace, uid, all_sources=True)  # judge every source (#238)
        known = load_judgements(workspace, uid)
        quotes = {e["fact_id"]: e.get("quote") for e in memory["evidence"]}
        places = sorted({(judgement_key(o), o["slots"]["place"], quotes.get(o.get("derived_from")))
                         for o in memory["observations"]
                         if o["kind"] == "occurrence" and o["slots"].get("unmapped")
                         and o["slots"].get("place") and judgement_key(o) not in known},
                        key=lambda p: p[0])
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

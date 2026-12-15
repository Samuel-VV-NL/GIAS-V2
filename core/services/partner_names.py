# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Who an interaction partner is (#266, #263 a): one partner for names that are one organism.

The passage tagger copies a partner's name as the paper writes it ("A. astaci",
"crayfish plague", "Orconectes limosus"). Code then names the partner:
- a disease name becomes the organism that causes it, through a crosswalk written
  once for all species (`vocab/organisms.json`: "crayfish plague" -> Aphanomyces astaci);
- an abbreviated genus is spelled out from a full name the species' own papers use
  ("A. astaci" -> "Aphanomyces astaci"), when exactly one fits;
- a scientific name is matched once against the GBIF backbone, with the v2 match GIAS
  uses for the species itself. Only an exact match counts (or GBIF's HIGHERRANK answer
  that is the very name asked, as it answers a genus): its accepted name joins
  synonyms ("Orconectes limosus" -> "Faxonius limosus"), its rank says what it is.

The GBIF answers are saved per species (`species_context/<uid>_partner_names.json`)
after the tagger runs, so the fact memory build stays offline and applies them by
code, as it does the place judge's answers (#54).

What a partner is (`kind`): species, genus or group from an exact match's rank,
disease for a crosswalk agent GBIF does not match (a virus), group from a broad-group word ("tadpoles", "fish
predators"). When none fits (no exact match, "eels", "humans"), nothing is
claimed: the name shows as written.
"""

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from core.registries.vocab import table
from core.utils.json_io import write_json_atomic

# A whole name in scientific form: "Faxonius limosus", "Procambarus (Scapulicambarus) clarkii",
# or one capitalised word ("Paragonimus", "Paragonimidae"). Common names are left to the word lists.
_FULL = re.compile(r"[A-Z][a-z-]+(?: \([A-Z][a-z-]+\))?(?: [a-z][a-z-]+(?: (?:subsp|var)\. [a-z][a-z-]+)?)?")
_ABBREVIATED = re.compile(r"(?P<initial>[A-Z])[a-z]?\. (?P<epithet>[a-z][a-z-]+)")
_SPECIES_RANKS = {"SPECIES", "SUBSPECIES", "VARIETY", "FORM", "INFRASPECIFIC_NAME"}
_GENUS_RANKS = {"GENUS", "SUBGENUS"}


def names_path(workspace: Path, uid: str) -> Path:
    return Path(workspace) / "species_context" / f"{uid}_partner_names.json"


def load_partner_names(workspace: Path, uid: str) -> Dict[str, dict]:
    """{scientific name: saved GBIF answer} for one species; {} before the first match."""
    path = names_path(workspace, uid)
    if not path.is_file():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("names") or {}


def _plain(name: str) -> str:
    """'White Spot Syndrome Virus (WSSV)' -> 'white spot syndrome virus'."""
    return re.sub(r"\s*\([^)]*\)", "", name).strip().lower()


def disease_agent(name: str) -> Optional[str]:
    """The organism behind a disease name, from the crosswalk; None for any other name."""
    diseases = table("organisms")["disease"]
    return diseases.get(_plain(name)) or diseases.get(name.strip().lower())


def _listed_word(name: str, section: str) -> Optional[str]:
    """The first word of `name` a word list holds, singular or plural ("methods" -> "method")."""
    words = set(table("organisms")[section])
    for word in re.findall(r"[a-z]+", name.lower()):
        for form in (word, word[:-1] if word.endswith("s") else None, word[:-2] if word.endswith("es") else None):
            if form in words:
                return form
    return None


def is_group(name: str) -> bool:
    """A name built on a broad-group word ("fish fingerlings", "wild and domestic animals")."""
    return _listed_word(name, "group") is not None


def not_organism(name: str) -> Optional[str]:
    """Why a marked partner is no organism (#270): a product name (® or ™), a control
    chemical named whole ("glyphosate", "2,4-D") or a class word ("herbicide",
    "PCR-based methods"). None for anything else: the lists claim nothing more."""
    if re.search(r"[®™]", name):
        return "a product name"
    plain = _plain(name)
    if plain in table("organisms")["not_organism_name"]:
        return plain
    return _listed_word(plain, "not_organism_word")


def name_key(name: str) -> str:
    """A common name compared without case, spaces, hyphens or a possessive 's:
    "Parrot's-feather", "parrot feather" and "parrotfeather" are one name (#270)."""
    plain = re.sub(r"['’]s\b", "", _plain(name))
    return re.sub(r"[\W\d_]+", "", plain)


def own_name_keys(common_names: Iterable[str]) -> frozenset:
    """The species' own common names as (key, several words) pairs, for `is_own_name`."""
    return frozenset((name_key(n), len(n.split()) > 1) for n in common_names if n and name_key(n))


def is_own_name(name: str, own: frozenset) -> bool:
    """The partner is the species under one of its common names (#270): the same name,
    or a longer one ending in a common name of several words ("invasive parrot-feather").
    A one-word common name must match whole: "grass carp" is not "carp"."""
    key = name_key(name)
    return bool(key) and any(key == k or (several and key.endswith(k)) for k, several in own)


def full_name(name: str, known_full: Iterable[str] = ()) -> Optional[str]:
    """The name in full scientific form, or None. "A. astaci" is spelled out from the
    one full name in `known_full` with that initial and epithet; two candidates leave it None."""
    name = name.strip()
    if _FULL.fullmatch(name):
        return name
    short = _ABBREVIATED.fullmatch(name)
    if not short:
        return None
    fits = {n for n in known_full if n.split(" ")[0][:1] == short["initial"] and n.split(" ")[-1] == short["epithet"]}
    return fits.pop() if len(fits) == 1 else None


def _query(name: str, known_full: Iterable[str]) -> Optional[str]:
    """The scientific name GBIF is asked about for one partner name, if any."""
    agent = disease_agent(name)
    if agent:
        return agent if _FULL.fullmatch(agent) else None  # a virus name is not matched
    if is_group(name) and " " not in name.strip():
        return None  # "Algae" opening a sentence is a word, not a genus
    return full_name(name, known_full)


def partner(name: str, answers: Dict[str, dict], known_full: Iterable[str] = ()) -> dict:
    """{"partner": the name rows merge under, "kind": species | genus | group | disease | None}."""
    agent = disease_agent(name)
    query = _query(name, known_full)
    answer = answers.get(query or "") or {}
    # GBIF answers a genus asked alone with HIGHERRANK at that genus: the name itself, so it counts.
    exact = answer.get("match_type") == "EXACT" or (answer.get("match_type") == "HIGHERRANK"
                                                    and answer.get("accepted_name") == query)
    shown = (answer.get("accepted_name") if exact else None) or query or agent or name.strip()
    if exact:
        rank = answer.get("rank")
        kind = "species" if rank in _SPECIES_RANKS else "genus" if rank in _GENUS_RANKS else "group"
    elif agent:
        kind = "disease"  # an agent GBIF does not match, e.g. a virus
    elif is_group(name):  # before an unmatched binomial: "Native crayfish" opening a sentence
        kind = "group"
    else:
        kind = None
    return {"partner": shown, "kind": kind}


def _full_names(names: Iterable[str]) -> set:
    """Full binomials the papers name, a disease's agent included ("crayfish plague" names
    Aphanomyces astaci): the names an abbreviation ("A. astaci") may stand for."""
    out = set()
    for n in names:
        n = disease_agent(n) or n.strip()
        if _FULL.fullmatch(n) and " " in n:
            out.add(n)
    return out


def apply_partner_names(observations: List[dict], answers: Dict[str, dict]) -> int:
    """Set `partner` and `partner_kind` on every interaction row; returns how many
    rows name their partner differently from the paper (merged or spelled out)."""
    rows = [o for o in observations if o["kind"] == "interaction"]
    known_full = _full_names(o["slots"]["organism"] for o in rows)
    n = 0
    for o in rows:
        named = partner(o["slots"]["organism"], answers, known_full)
        o["slots"]["partner"] = named["partner"]
        if named["kind"]:
            o["slots"]["partner_kind"] = named["kind"]
        n += named["partner"] != o["slots"]["organism"]
    return n


def _gbif_match(name: str) -> Optional[dict]:
    """GBIF's flat backbone match, {} for no match; None when the request failed."""
    from core.utils.subrequest_failures import collect
    from functionalities.data_aggregation.api.gbif import _get_gbif_species_match
    with collect() as failed:
        answer = _get_gbif_species_match(name)
    return None if failed else (answer or {})


def resolve_partner_names(workspace: Path, uid: str, match: Callable[[str], Optional[dict]] = _gbif_match) -> int:
    """Match every partner name not matched yet; save the answers. Returns how many
    names were asked. Never raises: the search must not fail on a name problem."""
    from core.fact_memory import load_memory
    try:
        memory = load_memory(workspace, uid, all_sources=True)
        written = [o["slots"]["organism"] for o in memory["observations"] if o["kind"] == "interaction"]
        known_full = _full_names(written)
        answers = load_partner_names(workspace, uid)
        todo = sorted({q for q in (_query(n, known_full) for n in written) if q and q not in answers})
        asked = 0
        for name in todo:
            found = match(name)
            if found is None:  # a failed request is asked again next time, not saved as "no match"
                continue
            asked += 1
            answers[name] = {"match_type": found.get("matchType") or "NONE", "rank": found.get("rank"),
                             "accepted_name": found.get("acceptedName"), "usage_key": found.get("usageKey")}
        if asked:
            write_json_atomic(names_path(workspace, uid), {
                "_about": "GBIF backbone matches of interaction partner names (#266); applied by code "
                          "when the fact memory is built. Only an EXACT match names a partner.",
                "matched_at": datetime.now().isoformat(timespec="seconds"),
                "names": answers})
        return asked
    except Exception as exc:
        print(f"  [partner_names] {uid} skipped: {type(exc).__name__}: {exc}")
        return 0

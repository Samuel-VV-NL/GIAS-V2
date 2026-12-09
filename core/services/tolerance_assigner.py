# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""AI marks every measured condition in kept paper passages, with its role (#143).

No code list decides which values exist: a list of notations breaks on the
first one nobody wrote down (brackets, a value after a species name, "16,9 a
28,5 °C"). So the AI marks every number that gives a condition (temperature,
salinity, oxygen, nutrients, depth, time out of water, a dose, ...), copying
from the quote the words that state it, the value and the unit as written, and
saying what is measured, what the value is for the species (a role from the
lists in vocab/tolerance.json, or "other" with a note) and which species the
value is for, as written. It never writes a number of its own. Marks are saved
raw per paper (`tolerance_marks.json`), keyed by quote hash, and checked by code
when the fact memory is built: the copied text must be in the quote and the
value a number inside it; a value whose copied species is another species gets
the role other_species; everything else only normalises.

Runs after the passage tagger, on every kept passage whose marks are missing or
were made by another prompt or model (`prompt_key`), so a better prompt reaches
old passages too. A failed call leaves those passages for the next run.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple

from haystack.dataclasses import ChatMessage

from core.registries.vocab import table
from core.services.passage_tagger import BATCH, kept_quotes, parse_reply, quote_key
from core.utils.json_io import write_json_atomic

AGENT = "tolerance_assigner"
MARKS_FILE = "tolerance_marks.json"
TEXT_SLOTS = ("life_stage", "acclimation", "duration")
FIELDS = ("text", "value", "unit", "variable", "role", "note", "species", "setting", *TEXT_SLOTS)

PROMPT = """You read quotes from scientific papers about the invasive aquatic species {species}.

Mark every number in a quote that gives a condition of the water, air, sediment or an experiment:
temperature, salinity, oxygen, pH, nutrients (nitrate, ammonia, phosphate), calcium, conductivity,
turbidity, depth, flow, time out of water, a chemical dose, or any other condition. Tables count too.
Do not mark counts, body sizes, densities, percentages of animals, years, coordinates, sample sizes
or statistics, unless the number is itself the condition.

For each value give:
- text: the few words that state the value, copied from the quote ("may be inhibited under 10 °C").
  For a value in a list, copy the whole list ("salinities of 15, 20 and 30 ppt").
- value: the number or range as written inside text ("10", "20–29", "16,9 a 28,5", "two").
  One mark per number: "20 and 30 ppt" is two marks; a range ("between 5 and 15", "13 to 16 °C",
  "from 37.6 to 40.8") is one mark.
- unit: the unit as written in the quote ("°C", "ppt", "mg L-1", "°F"), or "" when the quote gives none.
- variable: what is measured, in a few words ("water temperature", "salinity", "dissolved oxygen", "nitrate").
- role: what the value is for {species}, one of:
{roles}
  A test level with a result reported at it (death, survival, growth, eggs) gets the role of that
  result; context is only for a condition with no result of its own. Check which species each value
  is for: a value for another species, also a related species named next to {species}, is other_species.
- note: when role is "other", what the value is, in a few words; else "".
- species: the scientific name of the species the value is for, copied from the quote ("D. polymorpha",
  "Mytilopsis leucophaeata"), or "" when the quote gives no scientific name for it ("crayfish",
  "the species"). Never write a name the quote does not hold.
- life_stage: the life stage or size it applies to, copied from the quote ("juveniles", "40-120 mm"), or "".
- acclimation: the acclimation condition, copied from the quote, or "".
- duration: how long the exposure lasted, copied from the quote ("2-3 days"), or "".
- setting: one of {settings}.

Rules:
- text, value, unit, species, life_stage, acclimation and duration are copied EXACTLY from the quote, character
  for character. Never write a number of your own and never convert a unit.
- Go through EVERY quote, one by one. Most quotes hold no condition: they get "marks": [].

Answer with only a JSON array with one entry per quote, in order:
[{{"q": 1, "marks": []}}, {{"q": 2, "marks": [{{"text": "...", "value": "...", "unit": "...", "variable": "...", "role": "...", "note": "", "species": "", "life_stage": "", "acclimation": "", "duration": "", "setting": "..."}}]}}]

Quotes:
{quotes}"""


def _prompt(species: str, quotes: str) -> str:
    tol = table("tolerance")
    roles = {**tol["metric"], **tol["role"]}
    return PROMPT.format(
        species=species, quotes=quotes,
        roles="\n".join(f"  - {name}: {meaning}" for name, meaning in roles.items()),
        settings=", ".join(f"{name} ({meaning})" for name, meaning in tol["setting"].items()))


def prompt_key() -> str:
    """Hash of the prompt, its role lists and the agent's model: marks made under another
    key are asked again, so a better prompt or model is never stuck behind old answers."""
    from core.fact_memory.ids import short_hash
    from core.utils.generator_factory import get_agent_config
    return short_hash(_prompt("{species}", "") + get_agent_config(AGENT)["model"])


def load_marks(folder: Path) -> Dict[str, dict]:
    """{quote_key: {"marks": [raw marks], "prompt": key}} saved for one paper folder."""
    path = Path(folder) / MARKS_FILE
    if not path.is_file():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("passages") or {}


def mark_quotes(generator, species: str, quotes: List[str]) -> Tuple[Dict[str, dict], List]:
    """One call for the given quotes -> ({quote_key: {"marks": [...], "prompt": key}}, unplaced).

    The model answers every quote, also with no marks: in a batch where one
    passage of fifteen holds a value, a free-form list came back empty (live,
    2026-12-09). A quote the reply skips is left out, so it is asked again next
    run. Marks are kept raw (string fields only); the fact memory build checks
    them. An entry that names no quote of this call, or is no mark, is returned
    in `unplaced` with the reason, so the caller keeps it on file.
    """
    listing = "\n".join(f'{i}. """{q}"""' for i, q in enumerate(quotes, 1))
    reply = generator.run(messages=[ChatMessage.from_user(_prompt(species, listing))])["replies"][0].text
    key = prompt_key()
    out, unplaced = {}, []
    for entry in parse_reply(reply):
        i = entry.get("q") if isinstance(entry, dict) else None
        if not (isinstance(i, int) and 1 <= i <= len(quotes) and isinstance(entry.get("marks"), list)):
            unplaced.append({"entry": entry, "reason": "no quote with this number, or no marks list"})
            continue
        marks = out.setdefault(quote_key(quotes[i - 1]), {"marks": [], "prompt": key})["marks"]
        for mark in entry["marks"]:
            if isinstance(mark, dict):
                marks.append({k: mark[k] if isinstance(mark.get(k), str) else None for k in FIELDS})
            else:
                unplaced.append({"entry": mark, "q": i, "reason": "not a mark"})
    return out, unplaced


def mark_new_passages(species_dir: Path, species: str, generator=None) -> int:
    """Mark the kept passages of every paper of one species that have no marks under the
    current prompt key yet.

    `species_dir` is `extracted_data/<uid>`. Never raises: the extraction must
    not fail on this. Returns how many passages were sent.
    """
    species_dir = Path(species_dir)
    if not species_dir.is_dir():
        return 0
    n = 0
    for folder in sorted(p for p in species_dir.iterdir() if p.is_dir()):
        try:
            known, key = load_marks(folder), prompt_key()
            todo = [q for q in kept_quotes(folder) if (known.get(quote_key(q)) or {}).get("prompt") != key]
            if not todo:
                continue
            if generator is None:
                from core.utils.generator_factory import create_generator
                generator = create_generator(AGENT)
            unplaced = []
            for start in range(0, len(todo), BATCH):
                marks, lost = mark_quotes(generator, species, todo[start:start + BATCH])
                known.update(marks)
                unplaced += lost
                n += len(todo[start:start + BATCH])
                # Saved per batch: a later failed batch keeps the earlier marks.
                write_json_atomic(folder / MARKS_FILE, {
                    "_about": "Raw AI marks of the measured conditions in kept passages (#143), keyed by "
                              "quote hash; checked by code when the fact memory is built.",
                    "marked_at": datetime.now().isoformat(timespec="seconds"),
                    "passages": known, "unplaced": unplaced})
            if unplaced:
                print(f"  [tolerance_marker] {folder.name}: {len(unplaced)} marks named no quote (kept on file)")
        except Exception as exc:  # an extra: a failure leaves the passages for the next run
            print(f"  [tolerance_marker] {folder.name} skipped: {type(exc).__name__}: {exc}")
    return n

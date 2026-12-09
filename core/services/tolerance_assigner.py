# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""AI gives each code-found tolerance value its role (#143).

Code finds the values (`literature.tolerance_candidates`: a number and unit
for temperature, salinity, oxygen, pH or desiccation). The AI only says what
each value is: a metric from a closed list (lethal, survived, embryo_limit, ...)
or none, plus the life stage, acclimation and duration copied from the quote,
and the setting. It never writes a number. Answers are saved raw per paper
(`tolerance_marks.json`), keyed by quote hash and by the value's span, and
checked by code when the fact memory is built, like the passage tagger's marks.

Runs after the passage tagger, on kept passages that have candidates and no
answers yet. A failed call leaves those passages without tolerance rows.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Dict, List

from haystack.dataclasses import ChatMessage

from core.registries.vocab import table
from core.services.passage_tagger import BATCH, kept_quotes, parse_reply, quote_key
from core.utils.json_io import write_json_atomic

ANSWERS_FILE = "tolerance_marks.json"
TEXT_SLOTS = ("life_stage", "acclimation", "duration")

PROMPT = """You read quotes from scientific papers about the invasive aquatic species {species}.
In each quote, code has numbered values that may be a limit of the conditions the species lives in.
For EVERY value, answer:
- metric: what the value is for {species}, one of:
{metrics}
  or "none" when it is no such limit (an acclimation or holding condition, another species' value, a water sample).
- life_stage: the life stage or size it applies to, copied from the quote ("juveniles", "40-120 mm"), or "".
- acclimation: the acclimation condition, copied from the quote, or "".
- duration: how long the exposure lasted, copied from the quote ("2-3 days"), or "".
- setting: one of {settings}.

Rules:
- Copied text must be EXACTLY as in the quote, character for character. Never write a number of your own.
- Answer every value, also when the metric is "none".

Answer with only a JSON array: [{{"q": 1, "v": 1, "metric": "...", "life_stage": "...", "acclimation": "...", "duration": "...", "setting": "..."}}]

Quotes:
{quotes}"""


def load_answers(folder: Path) -> Dict[str, dict]:
    """{quote_key: {"answers": [raw answers]}} saved for one paper folder."""
    path = Path(folder) / ANSWERS_FILE
    if not path.is_file():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("passages") or {}


def assign_quotes(generator, species: str, quotes: List[str]) -> Dict[str, dict]:
    """One call for the given quotes -> {quote_key: {"answers": [...]}}.

    Each answer is tied to its value's span in the quote, not to the number the
    model saw, so a later change to the candidate finder cannot shift answers
    onto other values. Only the shape is kept here; the build checks the meaning.
    """
    from core.fact_memory.literature import tolerance_candidates  # the fact memory imports this module
    tol = table("tolerance")
    candidates = [tolerance_candidates(q) for q in quotes]
    listing = "\n".join(
        f'{i}. """{q}"""\n' + "\n".join(f"   v{j}: {c['label']} ({c['variable']})" for j, c in enumerate(cands, 1))
        for i, (q, cands) in enumerate(zip(quotes, candidates), 1))
    prompt = PROMPT.format(
        species=species, quotes=listing,
        metrics="\n".join(f"  - {name}: {meaning}" for name, meaning in tol["metric"].items()),
        settings=", ".join(f"{name} ({meaning})" for name, meaning in tol["setting"].items()))
    reply = generator.run(messages=[ChatMessage.from_user(prompt)])["replies"][0].text
    out = {quote_key(q): {"answers": []} for q in quotes}
    for answer in parse_reply(reply):
        if not isinstance(answer, dict):
            continue
        i, j = answer.get("q"), answer.get("v")
        if not (isinstance(i, int) and 1 <= i <= len(quotes) and isinstance(j, int) and 1 <= j <= len(candidates[i - 1])):
            continue
        value = candidates[i - 1][j - 1]
        out[quote_key(quotes[i - 1])]["answers"].append(
            {"span": value["span"], "text": value["label"],
             **{k: answer[k] if isinstance(answer.get(k), str) else None for k in ("metric", "setting", *TEXT_SLOTS)}})
    return out


def assign_new_passages(species_dir: Path, species: str, generator=None) -> int:
    """Assign the tolerance values of every paper of one species that has no answers yet.

    `species_dir` is `extracted_data/<uid>`. Never raises: the extraction must
    not fail on this. Returns how many passages were sent.
    """
    from core.fact_memory.literature import tolerance_candidates
    species_dir = Path(species_dir)
    if not species_dir.is_dir():
        return 0
    n = 0
    for folder in sorted(p for p in species_dir.iterdir() if p.is_dir()):
        try:
            known = load_answers(folder)
            todo = [q for q in kept_quotes(folder) if quote_key(q) not in known and tolerance_candidates(q)]
            if not todo:
                continue
            if generator is None:
                from core.utils.generator_factory import create_generator
                generator = create_generator("tolerance_assigner")
            for start in range(0, len(todo), BATCH):
                known.update(assign_quotes(generator, species, todo[start:start + BATCH]))
                n += len(todo[start:start + BATCH])
                # Saved per batch: a later failed batch keeps the earlier answers.
                write_json_atomic(folder / ANSWERS_FILE, {
                    "_about": "Raw AI roles for the tolerance values code found in kept passages (#143), "
                              "keyed by quote hash; checked by code when the fact memory is built.",
                    "assigned_at": datetime.now().isoformat(timespec="seconds"),
                    "passages": known})
        except Exception as exc:  # an extra: a failure leaves the passage without tolerance rows
            print(f"  [tolerance_assigner] {folder.name} skipped: {type(exc).__name__}: {exc}")
    return n

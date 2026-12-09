# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""AI marks the pieces of kept paper passages that become typed facts (#55).

Code alone is blind outside its lists (it missed "Kingston", "the lake",
"fish ponds" in the 2026-12-07 tagging test), so an AI marks the pieces:
places, water bodies, years with their role, measurements and pathways. It
copies each piece from the quote; it never writes a value. The marks are saved
raw, next to the paper's extraction files (`passage_tags.json`), keyed by a
hash of the quote. The fact memory build checks every mark by code (in the
quote? in the gazetteer? a real year, not a citation? a known unit?), so a
better check never needs a new AI call.

Runs after a paper's topics are extracted; only passages not tagged yet are
sent, batched. A failed call leaves those passages untagged: the fact memory
then falls back to code alone, as before.
"""

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List

from haystack.dataclasses import ChatMessage

from core.utils.json_io import write_json_atomic

TAGS_FILE = "passage_tags.json"
TAG_TYPES = ("place", "water_body", "year", "measurement", "pathway")
YEAR_ROLES = ("introduction", "first_record", "survey_or_sampling", "publication_citation", "other")
# CBD pathway categories (CBD 2014), spelled as AquaNIS and EASIN send them, so
# paper and database pathways group together.
PATHWAY_CATEGORIES = ("Release in nature", "Escape from confinement", "Transport - contaminant",
                      "Transport - stowaway", "Corridor", "Unaided")
BATCH = 15  # passages per call: keeps the answer short enough to come back whole

PROMPT = """You mark pieces of quotes from scientific papers about the invasive aquatic species {species}.

For each numbered quote, mark every piece that is one of these:
- place: a country, region, province, city or locality that is not a water body. detail: country, region or locality.
- water_body: a named or described water system (river, lake, sea, lagoon, estuary, canal, basin, wetland, reservoir, pond, ditch). detail: its type.
- year: a year. detail: its role, one of {roles}.
- measurement: a number with a unit (size, temperature, salinity, density, percentage, duration, ...). detail: what is measured, in a few words.
- pathway: how the species is moved or introduced (aquaculture escape, aquarium release, ballast water, bait, stocking, canal ...). detail: one of {pathways}.

Rules:
- "text" must be copied EXACTLY from the quote, character for character. Never rephrase.
- Only mark what is in the quote. A quote with nothing to mark gets no entries.
- A year inside a reference to another paper ("Smith, 1927", "Yan et al., 2001") has role publication_citation.

Answer with only a JSON array: [{{"q": 1, "text": "...", "tag": "...", "detail": "..."}}]

Quotes:
{quotes}"""


def quote_key(quote: str) -> str:
    # Imported here: the fact memory imports this module, so no fact-memory import at the top.
    from core.fact_memory.ids import short_hash
    return short_hash(quote)


def load_tags(folder: Path) -> Dict[str, dict]:
    """{quote_key: {"tags": [raw marks], ...}} saved for one paper folder."""
    path = Path(folder) / TAGS_FILE
    if not path.is_file():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("passages") or {}


def parse_reply(reply: str) -> list:
    """The JSON array in a model reply (code fences stripped); [] when there is none."""
    text = re.sub(r"^```(?:json)?|```$", "", reply.strip(), flags=re.M).strip()
    match = re.search(r"\[.*\]", text, re.S)
    answers = json.loads(match.group(0)) if match else []
    return answers if isinstance(answers, list) else []


def tag_quotes(generator, species: str, quotes: List[str]) -> Dict[str, dict]:
    """One call for the given quotes -> {quote_key: {"tags": [...]}}.

    Only the shape is kept here (tag in the list, text a string); the meaning
    is checked by the fact memory build. A quote the model left out gets an
    empty list too: "nothing to mark" is a normal answer.
    """
    listing = "\n".join(f"{i}. \"\"\"{q}\"\"\"" for i, q in enumerate(quotes, 1))
    prompt = PROMPT.format(species=species, roles=", ".join(YEAR_ROLES),
                           pathways=", ".join(PATHWAY_CATEGORIES), quotes=listing)
    reply = generator.run(messages=[ChatMessage.from_user(prompt)])["replies"][0].text
    out = {quote_key(q): {"tags": []} for q in quotes}
    for mark in parse_reply(reply):
        if not isinstance(mark, dict):
            continue
        i, text, tag = mark.get("q"), mark.get("text"), mark.get("tag")
        if isinstance(i, int) and 1 <= i <= len(quotes) and isinstance(text, str) and tag in TAG_TYPES:
            detail = mark.get("detail")
            out[quote_key(quotes[i - 1])]["tags"].append(
                {"text": text, "tag": tag, "detail": detail if isinstance(detail, str) else None})
    return out


def kept_quotes(folder: Path) -> List[str]:
    """Quotes of the kept passages in one paper folder (latest file per topic)."""
    from core.fact_memory.literature import _KEPT, _latest_per_topic, _read, passage_text
    quotes = []
    for topic, path in sorted(_latest_per_topic(folder, _KEPT).items()):
        if topic.startswith("context_"):
            continue
        for item in (_read(path).get("extracted_data") or {}).values():
            quote = isinstance(item, dict) and passage_text(item)
            if quote and quote not in quotes:
                quotes.append(quote)
    return quotes


def tag_new_passages(species_dir: Path, species: str, generator=None) -> int:
    """Tag the kept passages of every paper of one species that have no marks yet.

    `species_dir` is `extracted_data/<uid>`. Never raises: the extraction must
    not fail on a tagging problem. Returns how many passages were tagged. Then
    runs the tolerance assigner (#143) on the same papers.
    """
    species_dir = Path(species_dir)
    if not species_dir.is_dir():
        return 0
    n = 0
    for folder in sorted(p for p in species_dir.iterdir() if p.is_dir()):
        try:
            known = load_tags(folder)
            todo = [q for q in kept_quotes(folder) if quote_key(q) not in known]
            if not todo:
                continue
            if generator is None:
                from core.utils.generator_factory import create_generator
                generator = create_generator("passage_tagger")
            for start in range(0, len(todo), BATCH):
                known.update(tag_quotes(generator, species, todo[start:start + BATCH]))
                n += len(todo[start:start + BATCH])
                # Saved per batch: a later failed batch keeps the earlier answers.
                write_json_atomic(folder / TAGS_FILE, {
                    "_about": "Raw AI marks per kept passage (#55), keyed by quote hash; checked by code "
                              "when the fact memory is built.",
                    "tagged_at": datetime.now().isoformat(timespec="seconds"),
                    "passages": known})
        except Exception as exc:  # tagging is an extra: a failure leaves code-only rows
            print(f"  [passage_tagger] {folder.name} skipped: {type(exc).__name__}: {exc}")
    # #143: the same passages' tolerance values get their roles here, so the extract
    # job needs no second hook. Never raises either.
    from core.services.tolerance_assigner import assign_new_passages
    assign_new_passages(species_dir, species)
    return n

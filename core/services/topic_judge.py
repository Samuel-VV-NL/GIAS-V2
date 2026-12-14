# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""AI fallback for database facts the mapping table does not know (#148).

The mapping table files every database field it knows. Databases add fields
and description types over time, and some types (a GBIF "description") hold
text about any topic, so whatever the table leaves at `needs_review` goes to
one batched call per search. The AI picks one topic and optional tags from the
closed topic list, using the topic registry's criteria and exclusion rules (the
prompt the categoriser used); code checks every answer. It never writes a value.

Answers are saved per species (`species_context/<uid>_topic_judgements.json`),
an input of the fact memory, so its rebuild stays code-only and free.
"""

import hashlib
import json
import re
from pathlib import Path
from typing import Dict, List

from haystack.dataclasses import ChatMessage

from core.registries.topic_registry import StandardTopicRegistry
from core.utils.json_io import write_json_atomic

BATCH = 40          # items per call
PREVIEW_CHARS = 300  # value text the AI sees per item

PROMPT = """You are a data categorization expert for biological species databases.

{guide}

AVAILABLE CATEGORIES WITH STRICT CRITERIA:
{categories}

Species: {species}

Database fields the mapping table does not know (number. database / field: value):
{items}

TASK: For each numbered item, categorize using the strict criteria and exclusion rules.
- Apply the FIRST category that matches based on priority order
- Each item goes to EXACTLY ONE category; use needs_review only when no category fits
- tags: other categories the item ALSO says something about (may be empty)
- Provide brief reasoning referencing the criteria

IMPORTANT: Your response must be ONLY a valid JSON array with this exact structure:
[{{"i": 1, "suggested_category": "category_key", "tags": ["category_key"], "reasoning": "brief explanation citing criteria/exclusion"}}]

Do not include any other text, markdown formatting, or explanations outside the JSON array."""


def judgements_path(workspace: Path, uid: str) -> Path:
    return Path(workspace) / "species_context" / f"{uid}_topic_judgements.json"


def item_key(rec: dict) -> str:
    """One answer per database, field and value: the same text found under two
    synonyms is judged once."""
    value = json.dumps(rec.get("value"), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(f"{rec['db']}|{rec['field']}|{value}".encode()).hexdigest()[:16]


def load_judgements(workspace: Path, uid: str) -> Dict[str, dict]:
    path = judgements_path(workspace, uid)
    if not path.is_file():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _preview(rec: dict) -> str:
    value = rec.get("value")
    if isinstance(value, dict):
        # A typed list item (GBIF descriptions): its type names the field, its text is the content.
        label = value.get("type")
        text = value.get("description") or json.dumps(value, ensure_ascii=False, default=str)
        field = f"{rec['field']} ({label})" if label else rec["field"]
    else:
        field, text = rec["field"], json.dumps(value, ensure_ascii=False, default=str)
    text = re.sub(r"\s+", " ", str(text)).strip()
    return f"{rec['db']} / {field}: {text[:PREVIEW_CHARS]}{'…' if len(text) > PREVIEW_CHARS else ''}"


def _categories() -> str:
    criteria = StandardTopicRegistry.get_strict_criteria()
    exclusions = StandardTopicRegistry.get_exclusion_rules()
    blocks = []
    for i, (key, short) in enumerate(StandardTopicRegistry.get_full_schema().items(), 1):
        if key in criteria:
            blocks.append(f"{i}. {key}:\n   Description: {short}\n   Criteria: {criteria[key]}\n"
                          f"   Exclusions: {exclusions[key]}")
        else:
            blocks.append(f"{i}. {key}: {short}")
    return "\n\n".join(blocks)


def _valid(answer: dict) -> dict:
    """Keep only answers inside the closed topic list; anything else is rejected, not repaired."""
    topics = set(StandardTopicRegistry.get_all_topic_keys())
    topic = answer.get("suggested_category")
    reasoning = str(answer.get("reasoning") or "")[:300]
    if topic in StandardTopicRegistry.SYSTEM_CATEGORIES:  # needs_review, data_metadata: the AI says no topic fits
        return {"verdict": "none_fits", "answer": topic, "reasoning": reasoning}
    if topic not in topics:
        return {"verdict": "rejected", "reason": f"topic {topic!r} not allowed", "reasoning": reasoning}
    tags = answer.get("tags") if isinstance(answer.get("tags"), list) else []
    tags = sorted({t for t in tags if t in topics and t != topic})
    return {"verdict": "accepted", "topic": topic, "tags": tags, "reasoning": reasoning}


def judge(generator, species: str, records: List[dict]) -> Dict[str, dict]:
    """One batched call -> {item key: checked answer}."""
    listing = "\n".join(f"{i}. {_preview(r)}" for i, r in enumerate(records, 1))
    prompt = PROMPT.format(guide=StandardTopicRegistry.get_categorisation_guide(), categories=_categories(),
                           species=species, items=listing)
    reply = generator.run(messages=[ChatMessage.from_user(prompt)])["replies"][0].text
    text = re.sub(r"^```(?:json)?|```$", "", reply.strip(), flags=re.M).strip()
    match = re.search(r"\[.*\]", text, re.S)
    answers = json.loads(match.group(0)) if match else []
    out = {}
    for answer in answers:
        i = answer.get("i") if isinstance(answer, dict) else None
        if isinstance(i, int) and 1 <= i <= len(records):
            rec = records[i - 1]
            out[item_key(rec)] = {"db": rec["db"], "field": rec["field"], **_valid(answer)}
    for rec in records:  # no answer is an answer too: logged, not guessed
        out.setdefault(item_key(rec), {"db": rec["db"], "field": rec["field"], "verdict": "no_answer"})
    return out


def judge_unplaced_facts(workspace: Path, uid: str, generator=None) -> int:
    """Judge the database facts the mapping table left at needs_review; save the answers.

    Called after a search, and when a search made before this judge is opened.
    Never raises: a failed call leaves the facts at needs_review. Returns how
    many new items were judged.
    """
    from core.fact_memory import load_memory
    try:
        memory = load_memory(workspace, uid, all_sources=True)  # judge every source (#238)
        known = load_judgements(workspace, uid)
        todo: Dict[str, dict] = {}
        for rec in memory["evidence"]:
            if (rec["source_type"] == "database" and rec["status"] == "kept" and rec["topic"] == "needs_review"
                    and rec.get("method") != "ai_fallback" and item_key(rec) not in known):
                todo.setdefault(item_key(rec), rec)
        if not todo:
            return 0
        if generator is None:
            from core.utils.generator_factory import create_generator
            generator = create_generator("topic_judge")
        species = (memory.get("resolution") or {}).get("corrected_name") or uid
        records = list(todo.values())
        for start in range(0, len(records), BATCH):
            known.update(judge(generator, species, records[start:start + BATCH]))
        write_json_atomic(judgements_path(workspace, uid), known)
        return len(records)
    except Exception as exc:  # a search or a view must not fail on a judge problem
        print(f"  [topic_judge] skipped: {type(exc).__name__}: {exc}")
        return 0

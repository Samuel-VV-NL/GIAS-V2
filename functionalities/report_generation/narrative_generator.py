#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Narrative Generator Component
==============================

Writes each report chapter's summary with Mistral AI (#159), one call per
chapter. The model sees the chapter's facts under short aliases
(f1, f2, …) and cites them; code maps the aliases back to fact ids and checks
every sentence before it reaches the report:

- a sentence citing no fact, or an id that is not in the chapter, is dropped;
- a sentence with a number that its cited facts do not contain is dropped.

Each drop is kept with its reason, so the report can say what was removed.
Citation markers are written by the report code in the user's reference style,
never by the model.
"""

import json
import re
import time
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from haystack.dataclasses import ChatMessage
from core.utils.generator_factory import create_generator
from functionalities.report_generation.data_cleaner import DataCleanerComponent
from functionalities.report_generation.display_utils import INTERNAL_SOURCE_LABELS, humanize_field_name


# Section ordering — taxonomic_identity first, then the standard dossier flow.
# This is the order sections appear in the rendered report.
_CATEGORY_PRIORITY = [
    'taxonomic_identity',
    'distribution_and_status',
    'habitat_ecology',
    'habitat_and_ecology',
    'impacts',
    'impact_and_risk',
    'introduction_pathways',
    'pathways_and_introduction',
    'management_biosecurity',
    'management_and_biosecurity',
    'species_interactions',
    'biological_traits',
    'detection_monitoring',
]

# Fact values exceeding this byte threshold are replaced with a placeholder.
# Raw record lists (occurrence_sample, introduction_records) are table data —
# sending 80KB of GBIF occurrence rows to the LLM gains nothing and causes timeouts.
_FIELD_SIZE_LIMIT = 10_000

_FENCE_RE = re.compile(r'^\s*```(?:json)?\s*|\s*```\s*$')


def _empty_section(is_ai: bool, error: Optional[str] = None) -> Dict[str, Any]:
    return {"summary": [], "dropped": [], "is_ai": is_ai, "error": error}


class NarrativeGeneratorComponent:
    """Writes each chapter's summary from its facts, cited by fact id."""

    def __init__(self):
        """Load the narrative LLM generator and the prompt from disk."""
        self.generator = create_generator("narrative_generator")
        prompt_path = Path(__file__).parent / "report_generation_prompt.md"
        with open(prompt_path, 'r', encoding='utf-8') as f:
            self.base_prompt = f.read()
        # Set by pipeline before run() when a UI progress callback is wired in.
        # Signature: callback(fraction: float, message: str) where fraction is 0.0–1.0.
        self.progress_callback = None

    def run(self, cleaned_data: Dict[str, Any], species_name: str) -> Dict[str, Any]:
        """
        Write every chapter's summary.

        Args:
            cleaned_data: {category: {field: [{fact, sources, agreement, fact_ids}]}}
            species_name: Scientific name of the species

        Returns:
            {"sections": {category: {summary, dropped, is_ai, error}}}.
            summary is [{text, fact_ids}]; dropped is [{text, reason}].
        """
        ordered = [(c, d) for c, d in self._order_categories(cleaned_data or {}) if d]
        print(f"\n[DIAG] NarrativeGenerator: {len(ordered)} categories")

        sections: Dict[str, Dict[str, Any]] = {}
        for idx, (category_name, category_data) in enumerate(ordered, start=1):
            if self.progress_callback:
                fraction = 0.05 + (idx - 1) / max(len(ordered), 1) * 0.75
                self.progress_callback(
                    fraction, f"Writing section {idx}/{len(ordered)}: {humanize_field_name(category_name)}")
            sections[category_name] = self._generate_section(category_name, category_data, species_name)
        return {"sections": sections}

    def _order_categories(self, cleaned_data: Dict[str, Any]) -> List[Tuple[str, Any]]:
        def sort_key(item: Tuple[str, Any]) -> Tuple[int, str]:
            """Order categories by their position in _CATEGORY_PRIORITY, unknown ones last (alphabetical)."""
            name = item[0]
            try:
                return (_CATEGORY_PRIORITY.index(name), name)
            except ValueError:
                return (len(_CATEGORY_PRIORITY), name)

        return sorted(cleaned_data.items(), key=sort_key)

    # -------------------------------------------------------------------------
    # Per-section generation
    # -------------------------------------------------------------------------

    def _generate_section(
        self, category_name: str, category_data: Dict[str, Any], species_name: str,
    ) -> Dict[str, Any]:
        rows, by_alias = self._alias_facts(category_name, category_data)
        if not rows:
            return _empty_section(is_ai=False)
        display_name = humanize_field_name(category_name)
        prompt = (
            f"{self.base_prompt}\n\n---\n\n"
            f"## Chapter: {display_name}\n\nSpecies: *{species_name}*\n\n"
            f"```json\n{json.dumps(rows, indent=1, ensure_ascii=False)}\n```\n"
        )

        t0 = time.monotonic()
        print(f"[DIAG] Section '{category_name}': {len(rows)} facts, prompt {len(prompt)} chars")
        try:
            result = self.generator.run(messages=[ChatMessage.from_user(prompt)])
            reply = result["replies"][0]
            meta = getattr(reply, 'meta', {}) or {}
            print(f"[DIAG] Section '{category_name}': {time.monotonic() - t0:.1f}s  "
                  f"finish={meta.get('finish_reason', '?')}  response {len(reply.text)} chars")
            parsed = self._parse_reply(reply.text)
        except Exception as e:
            print(f"ERROR NarrativeGeneratorComponent: section '{category_name}' failed after "
                  f"{time.monotonic() - t0:.1f}s: {e}")
            return _empty_section(is_ai=False, error=str(e))

        section = _empty_section(is_ai=True)
        for item in parsed["summary"]:
            kept, reason = self._check(item, by_alias)
            if kept:
                section["summary"].append(kept)
            else:
                text = str(item.get("text", "")) if isinstance(item, dict) else str(item)
                print(f"[DIAG] Section '{category_name}': dropped sentence ({reason}): {text!r}")
                section["dropped"].append({"text": text, "reason": reason})
        return section

    @staticmethod
    def _alias_facts(category_name: str, category_data: Dict[str, Any]) -> Tuple[List[dict], Dict[str, dict]]:
        """The chapter's facts as prompt rows under short aliases, and alias -> entry.

        Entries without fact ids (values code derived from several records, such as
        the country-status list) cannot be cited back to a record, so the model
        does not see them; the report shows them in its own blocks."""
        rows: List[dict] = []
        by_alias: Dict[str, dict] = {}
        for field_name, entries in category_data.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or entry.get('fact') is None or not entry.get('fact_ids'):
                    continue
                alias = f"f{len(rows) + 1}"
                fact = entry['fact']
                size = len(json.dumps(fact, ensure_ascii=False, default=str))
                if size > _FIELD_SIZE_LIMIT:
                    print(f"[DIAG] oversized fact in '{category_name}.{field_name}' ({size} bytes) "
                          "sent as a placeholder")
                    fact = "[large dataset: shown as a table in the report]"
                rows.append({
                    "id": alias, "field": humanize_field_name(field_name), "value": fact,
                    "sources": [s for s in entry.get('sources', []) if s not in INTERNAL_SOURCE_LABELS],
                    "agreement": entry.get('agreement', 'single'),
                })
                by_alias[alias] = entry
        return rows, by_alias

    @staticmethod
    def _parse_reply(text: str) -> Dict[str, Any]:
        """The model's JSON reply; a reply that is not JSON of the agreed shape raises."""
        parsed = json.loads(_FENCE_RE.sub('', text.strip()))
        if not isinstance(parsed, dict) or not isinstance(parsed.get("summary"), list):
            raise ValueError("reply is not {summary: [...]}")
        return parsed

    @staticmethod
    def _check(item: Any, by_alias: Dict[str, dict]) -> Tuple[Optional[Dict[str, Any]], str]:
        """(kept sentence, '') or (None, why it was dropped). Precision over recall:
        a sentence is kept only if every fact it cites exists and every number
        in it appears in those facts."""
        if not isinstance(item, dict) or not str(item.get("text", "")).strip():
            return None, "no text"
        text = str(item["text"]).strip()
        aliases = item.get("facts") or []
        if not isinstance(aliases, list) or not aliases:
            return None, "cites no fact"
        unknown = [a for a in aliases if a not in by_alias]
        if unknown:
            # the alias stays internal: readers see the reason, not "f9" (#240)
            return None, "cites a fact that is not in this chapter"
        entries = [by_alias[a] for a in dict.fromkeys(aliases)]
        cited_text = json.dumps([e['fact'] for e in entries], ensure_ascii=False, default=str)
        sources = {s for e in entries for s in e.get('sources', [])}
        # Counts code can verify exactly: cited facts, their sources, the items of a cited list.
        counts = {len(entries), len(sources)} | {len(e['fact']) for e in entries if isinstance(e['fact'], list)}
        allowed = set(DataCleanerComponent._numeric_tokens(cited_text)) | {str(n) for n in counts}
        missing = [n for n in DataCleanerComponent._numeric_tokens(text) if n not in allowed]
        if missing:
            return None, f"the number {missing[0]} is not in the facts it cites"
        fact_ids = list(dict.fromkeys(fid for e in entries for fid in e['fact_ids']))
        return {"text": text, "fact_ids": fact_ids}, ""

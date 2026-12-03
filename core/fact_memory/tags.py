# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Secondary topic tags from observation kinds (#58).

A fact keeps one primary topic; its observations add tags by a fixed table,
never by an LLM. "Introduced to Japan in 1927", filed under pathways, also
belongs to distribution. Counts use the primary topic only; a chapter shows
tagged facts as cross-references.
"""

from typing import Dict, List, Tuple

KIND_TOPICS = {
    "introduction_event": ("introduction_pathways", "distribution_and_status"),
    "pathway": ("introduction_pathways",),
    "occurrence": ("distribution_and_status",),
    "listing": ("management_biosecurity",),
    "impact": ("impacts",),
}


def apply_tags(evidence: List[dict], observations: List[dict]) -> None:
    """Set each evidence record's `tags`: topics of its observations, minus its primary topic."""
    by_id: Dict[str, dict] = {e["fact_id"]: e for e in evidence}
    for obs in observations:
        for fid in obs["fact_ids"]:
            rec = by_id.get(fid)
            if rec is None:
                continue
            for topic in KIND_TOPICS.get(obs["kind"], ()):
                if topic != rec["topic"] and topic not in rec["tags"]:
                    rec["tags"].append(topic)
    for rec in evidence:
        rec["tags"].sort()


def facts_for_topic(evidence: List[dict], topic: str) -> Tuple[List[dict], List[dict]]:
    """(primary, cross-references) for a chapter: facts filed under the topic, and
    facts filed elsewhere but tagged with it."""
    primary = [e for e in evidence if e["topic"] == topic]
    tagged = [e for e in evidence if e["topic"] != topic and topic in e["tags"]]
    return primary, tagged

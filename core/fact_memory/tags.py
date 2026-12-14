# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Chapters as views over observation kinds (#53, #58).

A fact keeps one primary topic, used for counting. A chapter shows every
observation whose kind is in its view, so
"Introduced to Japan in 1927", filed under pathways, also appears in
distribution. The table is fixed code, never an LLM. A fact's `tags` are the
other chapters its observations appear in.
"""

from typing import Dict, List

# chapter -> observation kinds it shows. Listings show in both distribution and
# management (#136); their primary topic, used for counting, comes from the
# field: regulatory lists (EASIN flags) -> management, conservation status
# (IUCN Red List) -> distribution. `list_type` on the observation says which.
CHAPTER_VIEWS = {
    # IUCN threats and stresses are what threatens the species (its conservation
    # context), not harm it causes: never in the impacts view.
    "distribution_and_status": ("occurrence", "introduction_event", "listing", "threat"),
    # Where an introduction came from (AquaNIS SourceRegion, #239): pathways only,
    # never distribution, so it is never read as where the species lives.
    "introduction_pathways": ("pathway", "introduction_event", "source_region"),
    "habitat_ecology": ("habitat",),
    "impacts": ("impact",),
    "management_biosecurity": ("listing",),
    # Another organism named with its role in a passage (#195), whatever topic the passage is under.
    "species_interactions": ("interaction",),
}


def chapters_for(obs: dict) -> List[str]:
    """Chapters whose view includes this observation."""
    return [chapter for chapter, kinds in CHAPTER_VIEWS.items() if obs["kind"] in kinds]


def apply_tags(evidence: List[dict], observations: List[dict]) -> None:
    """Set each evidence record's `tags`: chapters of its observations, minus its primary topic."""
    by_id: Dict[str, dict] = {e["fact_id"]: e for e in evidence}
    for obs in observations:
        for fid in obs["fact_ids"]:
            rec = by_id.get(fid)
            if rec is None:
                continue
            for topic in chapters_for(obs):
                if topic != rec["topic"] and topic not in rec["tags"]:
                    rec["tags"].append(topic)
    for rec in evidence:
        rec["tags"].sort()


def apply_entity_tags(evidence: List[dict], observations: List[dict]) -> None:
    """Set each evidence record's `entity_tags`: what kind of thing its observations name (#54).

    `water_system`: an occurrence in a named water body (sea, river, lake,
    basin, canal ...), so water-system facts can be found across chapters.
    Habitat rows name a habitat type (their `water_body` axis), not a place.
    """
    by_id: Dict[str, dict] = {e["fact_id"]: e for e in evidence}
    for rec in evidence:
        rec["entity_tags"] = []
    for obs in observations:
        if obs["slots"].get("water_system"):
            for fid in obs["fact_ids"]:
                rec = by_id.get(fid)
                if rec is not None and "water_system" not in rec["entity_tags"]:
                    rec["entity_tags"].append("water_system")

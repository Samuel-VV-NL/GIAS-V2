# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Paper input -> evidence records (#53).

One evidence record per extracted passage, kept or removed by the verifier,
read from the extraction files the pipelines already write per source folder
(`extracted_data/{uid}/{source_id}_{slug}/`). When the prepared markdown of the
paper is in the workspace snapshot (both apps keep the prepared document there),
the passage gets exact character offsets in it, which the evidence package
(#57) highlights from.
"""

import json
import re
import unicodedata
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.fact_memory.ids import fact_id, observation_id, paper_source_id, short_hash
from core.registries.topic_registry import StandardTopicRegistry
from core.registries.vocab import lookup, table
from core.services.gazetteer import clause_bounds, find_places, place_status, water_type, water_words
from core.services.partner_names import is_own_name, not_organism, own_name_keys
from core.services.passage_tagger import ORGANISM_ROLES, PATHWAY_CATEGORIES, YEAR_ROLES, load_tags, quote_key
from core.services.species_resolver import SCIENTIFIC_NAME
from core.services.tolerance_assigner import TEXT_SLOTS, load_marks

# "<topic>_<YYYYMMDD>_<HHMMSS>_<micro>_extraction.json" and
# "removed_fields_<topic>_<YYYYMMDD>_<HHMMSS>.json"
_KEPT = re.compile(r"^(?P<topic>.+?)_(?P<ts>\d{8}_\d{6}(?:_\d+)?)_extraction\.json$")
_REMOVED = re.compile(r"^removed_fields_(?P<topic>.+?)_(?P<ts>\d{8}_\d{6})\.json$")
# "figures_<YYYYMMDD>_<HHMMSS>_reading.json": figure readings and the values the user approved (#150)
_FIGURES = re.compile(r"^figures_\d{8}_\d{6}_reading\.json$")
# A paper held twice (found and uploaded, same DOI) is one source: a fact read again
# from the second copy gets the first copy's id. It is skipped and listed in the
# build log with this reason (Sam, #214), so the memory never holds one id twice.
REPEAT_REASON = "same passage already read from another copy of this paper"


def _latest_per_topic(folder: Path, pattern: "re.Pattern") -> Dict[str, Path]:
    """A re-run topic writes a new file; the newest one is the current result."""
    latest: Dict[str, Tuple[str, Path]] = {}
    for path in folder.glob("*.json"):
        m = pattern.match(path.name)
        if m and (m["topic"] not in latest or m["ts"] > latest[m["topic"]][0]):
            latest[m["topic"]] = (m["ts"], path)
    return {topic: path for topic, (_, path) in latest.items()}


def passage_text(item: dict) -> Optional[str]:
    """The passage an extracted fact rests on. Older extractions stored it as
    `source_quote`; since #50 code copies the passage itself into `value`."""
    quote = item.get("source_quote") or item.get("candidate_source_quote")
    if not quote and isinstance(item.get("value"), str):
        quote = item["value"].strip() or None
    return quote


def _read(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _approved_figure_values(folder: Path) -> List[dict]:
    """The figure values the user approved and merged, from the paper's latest figures file."""
    files = sorted(p for p in folder.glob("figures_*_reading.json") if _FIGURES.match(p.name))
    approved = _read(files[-1]).get("approved") if files else None
    return [a for a in approved or [] if isinstance(a, dict) and a.get("topic")]


def quote_offsets(markdown: Optional[str], quote: Optional[str]) -> Optional[Tuple[int, int]]:
    """Exact offsets of the quote in the stored markdown, or None.

    Computed once at build time and stored, so highlighting reads positions and
    never searches. Only an exact match counts: the resolver's normalised text
    (#57 audit) may not occur verbatim, and then no offsets are claimed.
    """
    if not markdown or not quote:
        return None
    start = markdown.find(quote)
    return (start, start + len(quote)) if start >= 0 else None


def _source_record(meta: dict, local_id: str, pdf_dir: Path) -> dict:
    pdf = pdf_dir / f"{local_id}.pdf"
    url = meta.get("source_url") or meta.get("url")
    upload = (url or "").startswith("manual_upload://")
    return {
        "source_id": paper_source_id(meta.get("doi"), url, pdf),
        "source_type": "literature", "label": meta.get("source_title") or meta.get("title"),
        "local_id": local_id, "doi": meta.get("doi"), "url": None if upload else url,
        "authors": meta.get("authors") or [], "year": meta.get("publication_year"),
        "journal": meta.get("journal_name"), "user_upload": upload,
        "upload_name": url.removeprefix("manual_upload://") if upload else None,
        # Nothing about licences is stored by the source finders yet (#57).
        "licence": None, "context": {},
    }


def literature_evidence(extracted_dir: Path, approvals: Dict[str, Dict[str, set]], pdf_dir: Path,
                        markdown_by_id: Dict[str, str],
                        restored: Optional[Dict[str, Dict[str, set]]] = None,
                        topic_choices: Optional[Dict[str, Dict[str, dict]]] = None) -> Tuple[list, list, list]:
    """`approvals`: {source id: {topic: fields the user unticked}} for the papers
    the user merged (`store.paper_decisions`); a kept passage of a merged paper
    that was not unticked is in the knowledge base.
    `restored`: {source id: {topic: removed fields the user kept anyway}} (#194):
    such a passage is kept, with the verifier's reason in `restored_reason`.
    `topic_choices`: {source id: {"topic|field": {suggested topic: "added" | "dismissed"}}} (#196):
    the tagger's `fits` becomes `suggested_topic` when it is a real topic other than
    the passage's own; an added one is a tag (`user_tags`), counted under its own topic still.
    Returns (evidence, sources, repeats): repeats are the facts skipped as read
    again from another copy of a paper (`REPEAT_REASON`)."""
    restored, topic_choices = restored or {}, topic_choices or {}
    topic_keys = set(StandardTopicRegistry.get_all_topic_keys())
    evidence, sources, ids, repeats = [], {}, set(), []
    if not extracted_dir.is_dir():
        return evidence, [], repeats
    sources_meta = {}
    if (extracted_dir / "sources_metadata.json").is_file():
        sources_meta = _read(extracted_dir / "sources_metadata.json")

    for folder in sorted(p for p in extracted_dir.iterdir() if p.is_dir()):
        kept_files = _latest_per_topic(folder, _KEPT)
        removed_files = _latest_per_topic(folder, _REMOVED)
        any_file = next(iter(kept_files.values()), None) or next(iter(removed_files.values()), None)
        if not any_file:
            continue
        meta = _read(any_file).get("metadata") or {}
        local_id = meta.get("source_id") or folder.name.split("_")[0]
        meta = {**sources_meta.get(local_id, {}), **meta}
        src = _source_record(meta, local_id, pdf_dir)
        markdown = markdown_by_id.get(local_id) or None
        src["has_markdown"] = bool(markdown)
        # The same paper re-found under a new uuid is the same source (same DOI).
        src = sources.setdefault(src["source_id"], src)
        if src["local_id"] != local_id:
            # Offsets would point into this copy's markdown, which the package does not show.
            markdown = None
        marks = load_tags(folder)  # the passage tagger's raw marks (#55), checked in passage_observations
        conditions = load_marks(folder)  # the tolerance marker's raw marks (#143), checked there too

        choices = topic_choices.get(local_id, {})

        def repeated(fid: str, topic: str, field: Optional[str], status: str) -> bool:
            """True, and logged, when another copy of this paper already gave this fact id."""
            if fid in ids:
                repeats.append({"fact_id": fid, "copy": local_id, "topic": topic, "field": field,
                                "status": status, "reason": REPEAT_REASON})
                return True
            ids.add(fid)
            return False

        def add(topic: str, field: str, item: dict, status: str, reason: Optional[str],
                restored_reason: Optional[str] = None):
            quote = passage_text(item)
            fits = (marks.get(quote_key(quote)) or {}).get("fits") if quote and status == "kept" else None
            suggested = fits if fits in topic_keys and fits != topic else None
            choice = (choices.get(f"{topic}|{field}") or {}).get(suggested) if suggested else None
            user_tags = [suggested] if choice == "added" else []
            page = item.get("pdf_page_index")
            offsets = quote_offsets(markdown, quote)
            # Position, not the LLM-chosen field name: page plus the passage itself.
            locator = f"page {page}" + (f", chars {offsets[0]}-{offsets[1]}" if offsets
                                        else f", quote {short_hash(quote or field)}")
            value = item.get("value")
            fid = fact_id("literature", src["source_id"], f"{topic}|{locator}")
            if fid in ids:  # one passage under two field names (or kept and removed)
                fid = fact_id("literature", src["source_id"], f"{topic}|{locator}|{status}|{field}")
            if repeated(fid, topic, field, status):
                return
            evidence.append({
                "fact_id": fid,
                "source_id": src["source_id"], "source_type": "literature", "db": None,
                "found_by_names": [], "also_in_sources": [], "locator": locator,
                "field": field, "field_kind": "content",
                "method": "tool_call_extraction", "topic": topic, "tags": list(user_tags),
                # The tagger's better-fitting topic (#196), what the user chose, and the tag it made.
                "suggested_topic": suggested, "topic_choice": choice, "user_tags": user_tags,
                "value": value, "quote": quote, "page": page,
                "char_start": offsets[0] if offsets else None,
                "char_end": offsets[1] if offsets else None,
                "verdict": item.get("verification_verdict"),
                # Why the extraction picked this passage ("Morphology section | body structure").
                "reasoning": item.get("reasoning"),
                "status": status, "drop_reason": reason,
                # The verifier removed it and the user kept it anyway (#194).
                "restored_reason": restored_reason,
                "in_knowledge_base": (status == "kept" and local_id in approvals
                                      and field not in approvals[local_id].get(topic, ())),
                # Raw AI marks, or None when the passage was never tagged; replaced by
                # a summary of the checks in passage_observations.
                "ai_marks": (marks.get(quote_key(quote)) or {}).get("tags") if quote and status == "kept" else None,
                # Raw tolerance marks (#143), or None; folded into the ai_marks summary.
                "tolerance_marks": ((conditions.get(quote_key(quote)) or {}).get("marks")
                                    if quote and status == "kept" else None),
            })

        for topic, path in sorted(kept_files.items()):
            data = _read(path).get("extracted_data") or {}
            if topic.startswith("context_"):
                # Study location, scale, period: context for the source, not facts.
                src["context"] = {k: v.get("value") for k, v in data.items() if isinstance(v, dict)}
                continue
            for field, item in data.items():
                if isinstance(item, dict):
                    add(topic, field, item, "kept", None)
        kept_anyway = restored.get(local_id, {})
        for topic, path in sorted(removed_files.items()):
            for field, item in (_read(path).get("removed_fields") or {}).items():
                if not isinstance(item, dict):
                    continue
                reason = item.get("removal_reason") or "unverified"
                if field in kept_anyway.get(topic, ()):
                    add(topic, field, item, "kept", None, restored_reason=reason)
                else:
                    add(topic, field, item, "removed", reason)
        # Values read from a figure (#150): no passage in the text, so no quote and no
        # passage marks. Only values the user approved next to the image get here.
        for fig in _approved_figure_values(folder):
            locator = f"page {fig.get('page')}, figure {fig.get('figure_id')}, value {fig.get('id')}"
            fid = fact_id("literature", src["source_id"], f"{fig['topic']}|{locator}")
            if repeated(fid, fig["topic"], fig.get("refers_to"), "kept"):
                continue
            evidence.append({
                "fact_id": fid,
                "source_id": src["source_id"], "source_type": "literature", "db": None,
                "found_by_names": [], "also_in_sources": [], "locator": locator,
                "field": fig.get("refers_to"), "field_kind": "content",
                "method": "figure_reader", "topic": fig["topic"], "tags": [],
                "value": fig.get("value"), "quote": None, "page": fig.get("page"),
                "char_start": None, "char_end": None, "verdict": None,
                "reasoning": f"Read by {fig.get('read_by')} from figure {fig.get('figure_id')}"
                             f" ({fig.get('caption') or 'no caption'}); approved by the user.",
                "status": "kept", "drop_reason": None, "restored_reason": None,
                # Approved values reach the figures file only at merge (#150), so they are in
                # the knowledge base while their paper stays merged: the review rule (#108).
                "in_knowledge_base": local_id in approvals,
                "ai_marks": None,
            })
    return evidence, list(sources.values()), repeats


# ── Typed rows from paper passages (#54, #55) ───────────────────────────────

_YEAR = re.compile(r"(?<![\d.])(1[5-9]\d\d|20\d\d)(?![\d])")
_NUMBER = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?"
# "27.58 ± 0.62 °C", "11.0 (± 0.1) °C": the mean is the value; the spread after ± is skipped.
_SPREAD = rf"(?:\s*\(?\s*±\s*(?:{_NUMBER})\s*\)?)?"
_MEASURE = re.compile(rf"(?P<lo>{_NUMBER})(?:\s*(?:-|–|to)\s*(?P<hi>{_NUMBER}))?{_SPREAD}\s*-?(?P<unit>[^\s\d,;:()]+)?")
# Unnamed water bodies ("fish ponds") -> habitat axes, by their water word.
_HABITAT_WATER = table("habitat")["water_word"]
_DASHES = re.compile(r"\\-|[–—]")  # a dash as re.escape writes it, or an en/em dash
_ARTICLES = {"the", "a", "an", "this", "that", "these", "those", "its", "their", "many", "some"}


def _number(text: str) -> float:
    """'1,000' -> 1000; '1,5' -> 1.5 (a comma before exactly 3 digits groups thousands)."""
    return float(text.replace(",", "") if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", text)
                 else text.replace(",", "."))


def _text_pattern(text: str) -> "re.Pattern":
    """A copied text as a pattern: any run of whitespace, and any dash for a dash."""
    return re.compile(r"\s+".join(_DASHES.sub("[-–—]", re.escape(w)) for w in text.split()))


def _locate(quote: str, text: str, taken: set) -> Optional[Tuple[int, int]]:
    """Span of the marked text in the quote, ignoring runs of whitespace and which dash
    is used ("67-69%" marks "67–69%"); every other character must match.

    A text marked twice takes its next occurrence, so two marks never share a span.
    """
    if not text.strip():
        return None
    for m in _text_pattern(text).finditer(quote):
        if (m.start(), m.end()) not in taken:
            taken.add((m.start(), m.end()))
            return m.start(), m.end()
    return None


def _in_citation(quote: str, start: int, end: int) -> bool:
    """The year sits in a reference to another paper: '(Smith, 1927)', 'Parker et al. (2007)'.

    Inside parentheses that also hold a capitalised word which is not a place,
    or right after 'et al.'. "(introduced in 1927)" is not a citation.
    """
    if re.search(r"et\s+al\.?,?\s*\(?\s*$", quote[max(0, start - 12):start]):
        return True
    open_at = quote.rfind("(", 0, start)
    close_at = quote.find(")", end)
    if open_at < 0 or close_at < 0 or ")" in quote[open_at:start]:
        return False
    inside = quote[open_at + 1:close_at]
    places = {p["name"] for p in find_places(inside)}
    return any(w not in places for w in re.findall(r"\b[A-Z][a-zA-Z]+", inside))


def _water_word(text: str) -> Optional[str]:
    """The water word in an unnamed water body ('fish ponds' -> 'pond'), or None."""
    known = set(water_words()) | set(_HABITAT_WATER)
    for word in reversed(re.findall(r"[a-z]+", text.lower())):
        for form in (word, word[:-1] if word.endswith("s") else None, word[:-2] if word.endswith("es") else None):
            if form and form in known:
                return form
    return None


def _is_named(text: str) -> bool:
    """'Lake Biwa', 'the Ebro' are names; 'the lake', 'fish ponds' are not."""
    return any(w[0].isupper() and w.lower() not in _ARTICLES and w.lower() not in water_words()
               for w in re.findall(r"[A-Za-z][\w'-]*", text))


# A negation right before an interaction partner (#266): "does not prey on", "no predation on".
# "not only", "not as much studied as" compare or add; they deny nothing.
_NEGATION = re.compile(r"\b(?:not|no|never|neither|nor|without|cannot)\b|n't\b", re.I)
_NOT_DENIAL = re.compile(r"\s+(?:only|just|as|so|less|least)\b", re.I)


def _negated(quote: str, span: Tuple[int, int]) -> bool:
    """A negation among the six words before the partner, in its clause. Marked on
    the row, never a reason to drop it: "no biocontrol agent approved" is news too."""
    start = clause_bounds(quote, *span)[0]
    before = quote[start:span[0]]
    words = list(re.finditer(r"\S+", before))[-6:]
    window = before[words[0].start():] if words else ""
    return any(not _NOT_DENIAL.match(window, m.end()) for m in _NEGATION.finditer(window))


def _check_mark(quote: str, mark: dict, taken: set, epithets: set = frozenset(), own: frozenset = frozenset()) -> dict:
    """One AI mark -> {'ok': True, ...parsed} or {'ok': False, 'reason': ...}. Code only."""
    span = _locate(quote, mark["text"], taken)
    if span is None:
        return {"ok": False, "reason": "text not in quote"}
    tag, detail, text = mark["tag"], (mark.get("detail") or "").strip(), quote[span[0]:span[1]]
    if tag == "organism":  # #195
        if detail.lower() not in ORGANISM_ROLES:
            return {"ok": False, "reason": f"role not in list: {detail or 'none'}"}
        if _is_ours(text, epithets) or is_own_name(text, own):  # its scientific or common names (#270)
            return {"ok": False, "reason": "the species itself"}
        why = not_organism(text)  # a herbicide or a method is no partner (#270)
        if why:
            return {"ok": False, "reason": f"not an organism: {why}"}
        return {"ok": True, "span": span, "role": detail.lower()}
    if tag == "year":
        years = [(m.start() + span[0], m.end() + span[0], int(m.group(0))) for m in _YEAR.finditer(text)]
        years = [y for y in years if 1500 <= y[2] <= date.today().year]
        if not years:
            return {"ok": False, "reason": "no year between 1500 and now"}
        role = detail if detail in YEAR_ROLES else "other"
        if role == "publication_citation":
            return {"ok": False, "reason": "citation year"}
        if role in ("introduction", "first_record") and any(_in_citation(quote, s, e) for s, e, _ in years):
            return {"ok": False, "reason": f"{role} year inside a citation"}
        return {"ok": True, "span": span, "years": [y for _, _, y in years], "role": role}
    if tag == "measurement":
        m = _MEASURE.search(text)
        if not m:
            return {"ok": False, "reason": "no number"}
        unit_word = (m.group("unit") or "").rstrip(".")
        unit, miss = lookup("units", "unit", unit_word) if unit_word else (None, None)
        if not unit:
            return {"ok": False, "reason": f"unit not in table: {miss or 'none'}"}
        lo = _number(m.group("lo"))
        hi = _number(m.group("hi")) if m.group("hi") else None
        if hi is not None and hi < lo:
            return {"ok": False, "reason": "range ends below its start"}
        return {"ok": True, "span": span, "value": lo, "value_to": hi, **unit, "quantity": detail or None}
    if tag == "pathway":
        category = next((c for c in PATHWAY_CATEGORIES if c.lower() == detail.lower()), None)
        return {"ok": True, "span": span, "category": category, "unmapped": None if category else detail or "none"}
    if tag == "water_body" and not _is_named(text):
        word = _water_word(text)  # "fish ponds" is a habitat; "freshwater" names no water body
        return {"ok": True, "span": span, "water_word": word} if word else {"ok": False, "reason": "no water word"}
    return {"ok": True, "span": span}  # a named place: checked against the gazetteer by the caller


def _occurrence_slots(quote: str, place: Optional[dict], span: Tuple[int, int], text: str) -> dict:
    """Occurrence slots for a gazetteer place, or for an AI-found name the gazetteer lacks."""
    if place:
        slots = {"country": place["iso2"], "admin1": place["admin1"], "place": place["name"],
                 "place_type": place["type"]}
        if place["ambiguous"]:
            slots["needs_judge"] = True
        if place["type"] == "water_body":  # a named water body is a placement (#54)
            slots["water_system"], slots["water_type"] = place["name"], place["water_type"]
        elif not place["iso2"]:
            slots["unmapped"] = place["type"].replace("_", " ")
    else:  # left for the place judge (#54), which reads `unmapped`
        slots = {"place": text, "unmapped": "not in gazetteer"}
    slots["origin"] = place_status(quote, *span)
    slots["span"] = list(span)
    return slots


def passage_observations(evidence: List[dict], sources: List[dict] = (), names: List[str] = (),
                         common_names: List[str] = ()) -> List[dict]:
    """Typed rows from kept paper passages: code finds plus the AI's marks, each checked by code.

    - Places: the gazetteer finds what its lists know; an AI place or water body
      on the same span confirms it (`found_by` both). An AI place the gazetteer
      lacks is kept as unmapped for the place judge; a code find the AI missed
      is kept too. Status per place comes from a cue in its clause (code).
    - An unnamed water body ("fish ponds") is a habitat row, if it holds a water word.
    - Years with role introduction or first record give an introduction event,
      linked to the nearest place in the same clause; citation years are dropped.
    - Measurements need a number and a unit from vocab/units.json.
    - Pathways keep the marked words; the category must be a CBD category.
    - Measured conditions (#143): every value the tolerance marker marked becomes a
      `measure` row with variable, metric (role) and context slots (`_tolerance_rows`),
      merged into the tagger's measure row on the same value; unknown variables and
      units stay on the row as `unmapped`. `sources` give each paper's own citation
      key, for values the passage does not cite from another paper. `names` (the
      species' accepted name and synonyms) tell a limit of another species named in
      the passage (`_other_species`). `names` and `common_names` (#270) also keep the
      species itself from becoming its own interaction partner.

    A rejected mark is dropped and its reason kept on the evidence record
    (`ai_marks.rejected`). Passages never tagged get code finds only, as before.
    """
    out = []
    own_keys = {s["source_id"]: citation_key(s.get("authors"), s.get("year")) or s["source_id"] for s in sources}
    epithets, own = _epithets(names), own_name_keys(common_names)
    for rec in evidence:
        raw = rec.pop("ai_marks", None)
        conditions = rec.pop("tolerance_marks", None)
        if rec["source_type"] != "literature" or rec["status"] != "kept" or not rec.get("quote"):
            continue
        quote, fid = rec["quote"], rec["fact_id"]

        def add(kind, slots, method, **extra):
            slots = {k: v for k, v in slots.items() if v not in (None, "", [])}
            out.append({"obs_id": observation_id([fid], kind, slots), "kind": kind, "fact_ids": [fid],
                        "source_id": rec["source_id"], "source_type": "derived", "method": method,
                        "derived_from": fid, "slots": slots, **extra})
            return out[-1]

        places = [{"place": p, "span": (p["start"], p["end"]), "found_by": ["gazetteer"]} for p in find_places(quote)]
        years, rows, summary = _sort_marks(quote, raw or [], places, epithets, own)
        tolerance, rejected = _tolerance_rows(quote, conditions or [], own_keys.get(rec["source_id"], rec["source_id"]),
                                              epithets)
        for slots in tolerance:
            # Not a tagger row that already took a value: "20 and 30 ppt" can be one tagger row.
            same = next((s for k, s in rows if k == "measure" and "metric" not in s
                         and _overlap(s["span"], slots["span"])), None)
            if same:  # the tagger marked this value too: its text and span stay, the marker's slots join
                same.update({k: v for k, v in slots.items() if k not in ("text", "span") and v not in (None, "", [])})
            else:
                rows.append(("measure", slots))
        summary = {"accepted": summary["accepted"] + len(tolerance), "rejected": summary["rejected"] + rejected}
        place_rows = [add("occurrence", _occurrence_slots(quote, p["place"], p["span"], quote[slice(*p["span"])]),
                          "gazetteer" if "gazetteer" in p["found_by"] else "ai_tag", found_by=p["found_by"])
                      for p in sorted(places, key=lambda p: p["span"])]
        for span, year, role in years:
            slots = {"year_from": year, "event": role, "span": list(span)}
            near = _nearest_place(quote, span, place_rows)
            if near:
                s = near["slots"]
                slots.update(to_country=s.get("country"), to_place=s.get("place"),
                             to_water_system=s.get("water_system"), linked_by="nearest_place_in_clause")
            add("introduction_event", slots, "ai_tag")
        for kind, slots in rows:
            add(kind, slots, "ai_tag")
        if raw is not None or conditions is not None:
            rec["ai_marks"] = summary
    return out


def _overlap(a: List[int], b: List[int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _sort_marks(quote: str, marks: List[dict], places: List[dict], epithets: set = frozenset(),
                own: frozenset = frozenset()) -> Tuple[list, list, dict]:
    """Check each AI mark and sort it: places join `places` (in place), introduction
    years and the other rows are returned, with the accepted / rejected summary."""
    taken, rejected, years, rows = set(), [], [], []
    for mark in marks:
        checked = _check_mark(quote, mark, taken, epithets, own)
        if not checked["ok"]:
            rejected.append({"text": mark["text"], "tag": mark["tag"], "reason": checked["reason"]})
            continue
        span, tag = checked["span"], mark["tag"]
        text = quote[span[0]:span[1]]
        if tag in ("place", "water_body"):
            hit = next((p for p in places if p["span"][0] < span[1] and span[0] < p["span"][1]), None)
            if hit:
                hit["found_by"] = sorted(set(hit["found_by"]) | {"ai_tag"})
            elif checked.get("water_word"):
                rows.append(("habitat", {"scheme": "paper", "term": text,
                                         **(_HABITAT_WATER.get(checked["water_word"]) or {}), "span": list(span)}))
            elif tag == "water_body":
                places.append({"place": {"name": text, "type": "water_body", "iso2": None, "admin1": None,
                                         "ambiguous": False, "water_type": water_type(text) or mark.get("detail")},
                               "span": span, "found_by": ["ai_tag"]})
            else:
                places.append({"place": None, "span": span, "found_by": ["ai_tag"]})
        elif tag == "year" and checked["role"] in ("introduction", "first_record"):
            years.extend((span, y, checked["role"]) for y in checked["years"])
        elif tag == "measurement":
            rows.append(("measure", {k: checked.get(k) for k in ("value", "value_to", "unit", "dimension", "quantity")}
                         | {"text": text, "span": list(span)}))
        elif tag == "pathway":
            rows.append(("pathway", {"category": checked["category"], "term": text, "span": list(span),
                                     "unmapped_terms": [checked["unmapped"]] if checked["unmapped"] else None}))
        elif tag == "organism":
            rows.append(("interaction", {"organism": text, "role": checked["role"], "span": list(span),
                                         "negated": _negated(quote, span) or None}))
    return years, rows, {"accepted": len(marks) - len(rejected), "rejected": rejected}


def _nearest_place(quote: str, span: Tuple[int, int], place_rows: List[dict]) -> Optional[dict]:
    """The place closest before the year in its clause, else the closest after it."""
    lo, hi = clause_bounds(quote, *span)
    inside = [r for r in place_rows if lo <= r["slots"]["span"][0] and r["slots"]["span"][1] <= hi]
    before = [r for r in inside if r["slots"]["span"][1] <= span[0]]
    if before:
        return max(before, key=lambda r: r["slots"]["span"][1])
    after = [r for r in inside if r["slots"]["span"][0] >= span[1]]
    return min(after, key=lambda r: r["slots"]["span"][0]) if after else None


# ── Tolerance values (#143) ─────────────────────────────────────────────────

_TOLERANCE = table("tolerance")
_SIGNED = rf"[-−]?(?:{_NUMBER})"
# "survive out of water for more than two days": numbers written as words.
_WORDS = {w: n for n, w in enumerate("one two three four five six seven eight nine ten eleven twelve".split(), 1)}
# A full stop ends a sentence unless it closes an abbreviation ("et al.", "P. clarkii").
_SENTENCE_END = re.compile(r"(?<!Fig)(?<!\bal)(?<!e\.g)(?<!i\.e)(?<!\bca)(?<!\bvs)(?<!\bsp)(?<!spp)(?<!\b[A-Z])"
                           r"[.!?](?=\s+[A-Z])")


def _sentence(text: str, start: int, end: int) -> Tuple[int, int]:
    """Start and end of the sentence holding text[start:end]."""
    ends = [m.end() for m in _SENTENCE_END.finditer(text)]
    return (max((e for e in ends if e <= start), default=0),
            min((e for e in ends if e >= end), default=len(text)))


def _signed(text: str) -> float:
    return -_number(text[1:]) if text[0] in "-−" else _number(text)


# A number or a number word in a marked value; a number never starts inside another
# ("2" is not in "25" or "2.5"), but may follow a comma ("0,10,20 ppt" in an old scan).
_TOKEN = re.compile(rf"[-−]?(?:{_NUMBER})|\b(?:{'|'.join(_WORDS)})\b", re.I)


def _token_pattern(token: str) -> "re.Pattern":
    if token.lower() in _WORDS:
        return re.compile(rf"\b{token}\b", re.I)
    sign = r"[-−]" if token[0] in "-−" else ""
    return re.compile(rf"(?<![\d.]){sign}{re.escape(token.lstrip('-−'))}(?![\d]|\.\d)")


def _chain(quote: str, tokens: List[str], lo: int, hi: int, taken: set) -> Optional[List[Tuple[int, int]]]:
    """Spans of the value's numbers, in order, inside quote[lo:hi], each within 40 characters
    of the one before, none taken by an earlier mark. None when there is no such chain."""
    first, rest = _token_pattern(tokens[0]), [_token_pattern(t) for t in tokens[1:]]
    for m in first.finditer(quote, lo, hi):
        spans = [(m.start(), m.end())]
        for pattern in rest:
            nxt = pattern.search(quote, spans[-1][1], min(hi, spans[-1][1] + 40))
            if not nxt:
                break
            spans.append((nxt.start(), nxt.end()))
        if len(spans) == len(tokens) and not taken & set(spans):
            return spans
    return None


def _value_span(quote: str, text: str, value: str, unit: str, taken: set):
    """Span of the marked value in the quote, else the reason.

    Inside the marked text first: its numbers in order ("7.5 ppm to 3.0 ppm" for the value
    "7.5-3.0"), at the first occurrence whose numbers no earlier mark took ("20 and 30 ppt"
    marked twice gives 20, then 30). When the text is not in the quote ("15 ppt" from "15,
    20 and 30 ppt"), the value itself, with its unit right after it or after the list it is in.
    """
    # "7.5-3.0": a minus right after a digit is a range dash, not a sign
    tokens = [m.group(0).lstrip("-−") if re.search(r"\d\s*$", value[:m.start()]) else m.group(0)
              for m in _TOKEN.finditer(value)]
    if not tokens:
        return "no number in the value"
    regions = [(m.start(), m.end()) for m in _text_pattern(text).finditer(quote)] if text.strip() else []
    for lo, hi in regions:
        spans = _chain(quote, tokens, lo, hi, taken)
        if spans:
            break
    else:
        spans = None
        if not regions:
            # The unit right after the value, or after the list it ends ("15, 20 and 30 ppt").
            unit_after = re.compile(rf"(?:[\s\d.,−–-]|\band\b|\bor\b|\bto\b|&)*{_text_pattern(unit).pattern}") if unit else None
            start = 0
            while spans is None or (unit_after and not unit_after.match(quote, spans[-1][1])):
                spans = _chain(quote, tokens, start, len(quote), taken)
                if spans is None:
                    break
                start = spans[0][1]
    if not spans:
        return ("text not in quote" if not regions
                else "value marked twice" if any(_chain(quote, tokens, lo, hi, set()) for lo, hi in regions)
                else "value not in text")
    taken.update(spans)
    return spans[0][0], spans[-1][1]


def _parse_value(quote: str, span: Tuple[int, int]):
    """The value(s) at quote[span] -> [(start, end, low, high or None)], else the reason.

    '10' -> one value; '20–29', '16,9 a 28,5', 'between 5 and 15' -> one range, low first
    also when written high to low; a list ('20 and 30', '18.7 and 25.7', '0, 10, 20') ->
    one value per number; '27.58 ± 0.62' -> the mean; '−2' -> -2 (a minus right after a
    digit is a range dash); 'two' -> 2.
    """
    nums = []
    for m in _TOKEN.finditer(quote, *span):
        token = m.group(0)
        if re.search(r"±\s*$", quote[span[0]:m.start()]):
            continue  # the spread after a mean
        if token.lower() in _WORDS:
            nums.append((m.start(), m.end(), float(_WORDS[token.lower()])))
            continue
        start = m.start()
        if token[0] in "-−" and re.search(r"\d\s*$", quote[span[0]:m.start()]):
            token, start = token[1:], start + 1  # "20-29": the dash joins, it is no minus
        nums.append((start, m.end(), _signed(token)))
    if not nums:
        return "no number in the value"
    joiners = [quote[a[1]:b[0]] for a, b in zip(nums, nums[1:])]
    listed = all(re.search(r",|\band\b|\bor\b|&", j) for j in joiners)
    between = re.search(r"\b(?:between|from)\s*$", quote[max(0, nums[0][0] - 12):nums[0][0]], re.I)
    if len(nums) == 1 or (listed and not (between and len(nums) == 2)):
        return [(s, e, n, None) for s, e, n in nums]
    if len(nums) == 2:
        low, high = sorted((nums[0][2], nums[1][2]))
        return [(nums[0][0], nums[1][1], low, high)]
    return "more than two numbers in one value"


def _in_quote(quote: str, text: str) -> bool:
    """The text appears in the quote, ignoring whitespace ("°C" in "20 ° C")."""
    return re.sub(r"\s+", "", text) in re.sub(r"\s+", "", quote)


def _tolerance_unit(text: str) -> Optional[dict]:
    """'mg L-1' -> mg/L; '° C' -> °C; via vocab/units.json. None when the table lacks it."""
    key = re.sub(r"\s+", "", text.lower())
    if "/" not in key:
        key = re.sub(r"·?l(?:-1|−1|⁻¹)?$", "/l", key) if re.match(r"m?g·?l", key) else key
    return lookup("units", "unit", key)[0]


def _epithets(names: List[str]) -> set:
    """The epithets of the species' accepted name and synonyms ('Cambarus clarkii' -> 'clarkii')."""
    return {m["epithet"] for name in names for m in SCIENTIFIC_NAME.finditer(name or "")}


def _is_ours(copied: str, epithets: set) -> Optional[bool]:
    """Whether a scientific name in `copied` is the species' own: compared by epithet
    only, a letter off allowed ('P. clarki'), so a genus the synonym list lacks never
    makes the species another. None when `copied` holds no scientific name
    ('crayfish', 'Dreissena') or the species' names are unknown."""
    found = [m["epithet"] for m in SCIENTIFIC_NAME.finditer(copied)]
    if not (found and epithets):
        return None
    return any(SequenceMatcher(None, e, ours).ratio() >= 0.85 for e in found for ours in epithets)


def _other_species(copied: str, epithets: set) -> bool:
    """The species the marker copied for a value is a scientific name, and not the species'."""
    return _is_ours(copied, epithets) is False


def _variable(words: str, unit: Optional[dict]) -> Optional[str]:
    """The variable a value measures: from its unit when the unit names one (°C, ‰, pH),
    else from the marker's words ("dissolved oxygen" -> oxygen). None when nothing fits."""
    if unit and unit["dimension"] in _TOLERANCE["by_dimension"]:
        return _TOLERANCE["by_dimension"][unit["dimension"]]
    return next((variable for variable, keys in _TOLERANCE["variable"].items()
                 if any(re.search(rf"\b{re.escape(k)}\b", words, re.I) for k in keys)), None)


def _tolerance_rows(quote: str, marks: List[dict], own_key: str, epithets: set = frozenset()
                    ) -> Tuple[List[dict], List[dict]]:
    """Measure slots for every condition the marker marked, and what code rejected.

    Code checks only what it can prove: the value's numbers are in the quote,
    inside the marked text, or, when the AI did not copy the text exactly, followed
    by the marked unit in the same sentence (`_value_span`); a mark that fails is
    dropped with its reason. A list in one mark gives one row per number. The rest
    normalises and never drops a row:
    - unit: as written, normalised by vocab/units.json; a unit the table lacks
      stays as `unit_as_written` and is listed in `unmapped`. A unit not in the
      quote is dropped (with its reason); salinity and pH without a unit get ‰ and
      pH, g/L of salt is ‰.
    - variable: from the unit or the marker's words (kept as `quantity`); none fits
      -> `unmapped`.
    - metric: a role from vocab/tolerance.json; anything else becomes "other"
      with the marker's words as `note`, as does CTmax for a non-temperature. A
      limit for another species the marker named (`for_species`, copied from the
      quote) becomes "other_species", the marked limit kept in `note`.
    - setting and copied context (life stage, acclimation, duration): dropped with
      their reason when not in the list / not in the quote.
    """
    rows, rejected, taken = [], [], set()
    roles = {**_TOLERANCE["metric"], **_TOLERANCE["role"]}
    for mark in marks:
        text, value = (mark.get("text") or "").strip(), (mark.get("value") or "").strip()
        written = (mark.get("unit") or "").strip()
        span = _value_span(quote, text, value, written, taken)
        values = _parse_value(quote, span) if isinstance(span, tuple) else span
        if isinstance(values, str):
            rejected.append({"text": value or text, "tag": "tolerance", "reason": values})
            continue
        if written and not _in_quote(quote, written):
            rejected.append({"text": written, "tag": "tolerance", "reason": "unit not in quote"})
            written = ""
        unit = _tolerance_unit(written) if written else None
        words = (mark.get("variable") or "").strip()
        variable = _variable(words, unit)
        if variable == "salinity" and unit and unit["unit"] == "g/L":
            unit = {"unit": "‰", "dimension": "salinity"}  # 1 g/L ≈ 1 ‰ in the brackish range; unit_as_written keeps g/L
        if not written:
            unit = _TOLERANCE["default_unit"].get(variable)  # salinity is unitless as a rule
        metric, note = (mark.get("role") or "").strip(), (mark.get("note") or "").strip()
        if metric not in roles:
            metric, note = "other", note or metric or "no role"
        elif variable not in _TOLERANCE["metric_variables"].get(metric, [variable]):
            metric, note = "other", f"{metric} given for {variable or words}"
        # A list ("D. polymorpha, M. leucophaeata") is checked name by name.
        names = [n.strip() for n in re.split(r",|;|\band\b", mark.get("species") or "") if n.strip()]
        rejected += [{"text": n, "tag": "tolerance", "reason": "species not in quote"}
                     for n in names if not _in_quote(quote, n)]
        species = ", ".join(n for n in names if _in_quote(quote, n))
        if metric in _TOLERANCE["metric"] and _other_species(species, epithets):
            # The marker named another species and still gave a limit: van der Gaag's
            # Mytilopsis ranges came as D. polymorpha's "survived" (live, 2026-12-09).
            metric, note = "other_species", f"{metric} for {species}"
        setting = mark.get("setting") if mark.get("setting") in _TOLERANCE["setting"] else None
        if mark.get("setting") and not setting:
            rejected.append({"text": mark["setting"], "tag": "tolerance", "reason": "setting not in list"})
        common = {"unit": unit and unit["unit"], "unit_as_written": written, "dimension": unit and unit["dimension"],
                  "variable": variable, "quantity": words, "metric": metric,
                  "note": note if metric in ("other", "other_species") else None, "for_species": species,
                  "setting": setting, "text": text,
                  "unmapped": [k for k, miss in (("variable", not variable), ("unit", written and not unit)) if miss],
                  "source_keys": _cited_keys(quote[slice(*_sentence(quote, *span))]) or [own_key]}
        for slot in TEXT_SLOTS:
            copied = (mark.get(slot) or "").strip()
            located = _locate(quote, copied, set()) if copied else None
            if copied and not located:
                rejected.append({"text": copied, "tag": "tolerance", "reason": f"{slot} not in quote"})
            common[slot] = quote[located[0]:located[1]] if located else None
        rows += [{"value": low, "value_to": high, "span": [start, end], **common} for start, end, low, high in values]
    return rows, rejected


# "(Sukô, 1953)", "(Hobbs et al., 1989; Gherardi, 2006)", "Penn (1943)", "Holdich and Lowery (1988)"
_NAME = r"[A-Z][^\W\d_][\w'’-]*"
_CITED = re.compile(rf"(?P<name>{_NAME})(?:\s+et\s+al\.?|\s+(?:and|&)\s+{_NAME})?"
                    r"(?:,?\s+|\s*\()(?P<year>1[5-9]\d\d|20\d\d)[a-z]?\b")


def _fold(name: str) -> str:
    """'Sukô' -> 'suko'; 'Gutiérrez-Yurrita' -> 'gutierrezyurrita'."""
    return re.sub(r"[^a-z]", "", unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower())


def _cited_keys(sentence: str) -> List[str]:
    """Citation keys of the works a sentence cites: the source a review repeats (#143).

    Only inside parentheses or right before a bracketed year, so "introduced in
    Spain in 1973" cites nothing.
    """
    keys = []
    for group in re.findall(r"\(([^()]*)\)", sentence):
        keys += [_fold(m["name"]) + m["year"] for m in _CITED.finditer(group)]
    keys += [_fold(m["name"]) + m["year"] for m in _CITED.finditer(sentence)
             if sentence[m.end("name"):m.start("year")].rstrip().endswith("(")]
    return list(dict.fromkeys(keys))


def citation_key(authors: Optional[List[str]], year) -> Optional[str]:
    """First author's surname plus year ('Becker, Y. M.' / 'Shen N' / 'Tânia G. Loureiro'),
    the same form as a citation to it, so a review repeating a value and the paper
    it repeats share one key. None without both."""
    if not authors or not year or not str(authors[0]).strip():
        return None
    name = str(authors[0]).strip()
    if "," in name:
        surname = name.split(",")[0]
    else:
        words = name.split()
        initials = len(words) > 1 and re.fullmatch(r"(?:[A-Z]\.?){1,3}", words[-1])
        surname = words[0] if initials else words[-1]
    return (_fold(surname) + str(year)[:4]) or None

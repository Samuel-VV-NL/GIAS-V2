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
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.fact_memory.ids import fact_id, observation_id, paper_source_id, short_hash
from core.registries.vocab import lookup, table
from core.services.gazetteer import clause_bounds, find_places, place_status, water_type, water_words
from core.services.passage_tagger import PATHWAY_CATEGORIES, YEAR_ROLES, load_tags, quote_key
from core.services.tolerance_assigner import TEXT_SLOTS, load_answers

# "<topic>_<YYYYMMDD>_<HHMMSS>_<micro>_extraction.json" and
# "removed_fields_<topic>_<YYYYMMDD>_<HHMMSS>.json"
_KEPT = re.compile(r"^(?P<topic>.+?)_(?P<ts>\d{8}_\d{6}(?:_\d+)?)_extraction\.json$")
_REMOVED = re.compile(r"^removed_fields_(?P<topic>.+?)_(?P<ts>\d{8}_\d{6})\.json$")
# "figures_<YYYYMMDD>_<HHMMSS>_reading.json": figure readings and the values the user approved (#150)
_FIGURES = re.compile(r"^figures_\d{8}_\d{6}_reading\.json$")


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
                        markdown_by_id: Dict[str, str]) -> Tuple[list, list]:
    """`approvals`: {source id: {topic: fields the user unticked}} for the papers
    the user merged (`store.paper_approvals`); a kept passage of a merged paper
    that was not unticked is in the knowledge base."""
    evidence, sources, ids = [], {}, set()
    if not extracted_dir.is_dir():
        return evidence, []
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
        roles = load_answers(folder)  # the tolerance assigner's raw answers (#143), checked there too

        def add(topic: str, field: str, item: dict, status: str, reason: Optional[str]):
            quote = passage_text(item)
            page = item.get("pdf_page_index")
            offsets = quote_offsets(markdown, quote)
            # Position, not the LLM-chosen field name: page plus the passage itself.
            locator = f"page {page}" + (f", chars {offsets[0]}-{offsets[1]}" if offsets
                                        else f", quote {short_hash(quote or field)}")
            value = item.get("value")
            fid = fact_id("literature", src["source_id"], f"{topic}|{locator}")
            if fid in ids:  # one passage under two field names (or kept and removed)
                fid = fact_id("literature", src["source_id"], f"{topic}|{locator}|{status}|{field}")
            ids.add(fid)
            evidence.append({
                "fact_id": fid,
                "source_id": src["source_id"], "source_type": "literature", "db": None,
                "found_by_names": [], "also_in_sources": [], "locator": locator,
                "field": field, "field_kind": "content",
                "method": "tool_call_extraction", "topic": topic, "tags": [],
                "value": value, "quote": quote, "page": page,
                "char_start": offsets[0] if offsets else None,
                "char_end": offsets[1] if offsets else None,
                "verdict": item.get("verification_verdict"),
                # Why the extraction picked this passage ("Morphology section | body structure").
                "reasoning": item.get("reasoning"),
                "status": status, "drop_reason": reason,
                "in_knowledge_base": (status == "kept" and local_id in approvals
                                      and field not in approvals[local_id].get(topic, ())),
                # Raw AI marks, or None when the passage was never tagged; replaced by
                # a summary of the checks in passage_observations.
                "ai_marks": (marks.get(quote_key(quote)) or {}).get("tags") if quote and status == "kept" else None,
                # Raw tolerance roles (#143), or None; folded into the ai_marks summary.
                "tolerance_marks": (roles.get(quote_key(quote)) or {}).get("answers") if quote and status == "kept" else None,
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
        for topic, path in sorted(removed_files.items()):
            for field, item in (_read(path).get("removed_fields") or {}).items():
                if isinstance(item, dict):
                    add(topic, field, item, "removed", item.get("removal_reason") or "unverified")
        # Values read from a figure (#150): no passage in the text, so no quote and no
        # passage marks. Only values the user approved next to the image get here.
        for fig in _approved_figure_values(folder):
            locator = f"page {fig.get('page')}, figure {fig.get('figure_id')}, value {fig.get('id')}"
            evidence.append({
                "fact_id": fact_id("literature", src["source_id"], f"{fig['topic']}|{locator}"),
                "source_id": src["source_id"], "source_type": "literature", "db": None,
                "found_by_names": [], "also_in_sources": [], "locator": locator,
                "field": fig.get("refers_to"), "field_kind": "content",
                "method": "figure_reader", "topic": fig["topic"], "tags": [],
                "value": fig.get("value"), "quote": None, "page": fig.get("page"),
                "char_start": None, "char_end": None, "verdict": None,
                "reasoning": f"Read by {fig.get('read_by')} from figure {fig.get('figure_id')}"
                             f" ({fig.get('caption') or 'no caption'}); approved by the user.",
                "status": "kept", "drop_reason": None,
                # Approved values reach the figures file only at merge (#150), so they are in
                # the knowledge base while their paper stays merged: the review rule (#108).
                "in_knowledge_base": local_id in approvals,
                "ai_marks": None,
            })
    return evidence, list(sources.values())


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


def _locate(quote: str, text: str, taken: set) -> Optional[Tuple[int, int]]:
    """Span of the marked text in the quote, ignoring runs of whitespace and which dash
    is used ("67-69%" marks "67–69%"); every other character must match.

    A text marked twice takes its next occurrence, so two marks never share a span.
    """
    if not text.strip():
        return None
    pattern = re.compile(r"\s+".join(_DASHES.sub("[-–—]", re.escape(w)) for w in text.split()))
    for m in pattern.finditer(quote):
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


def _check_mark(quote: str, mark: dict, taken: set) -> dict:
    """One AI mark -> {'ok': True, ...parsed} or {'ok': False, 'reason': ...}. Code only."""
    span = _locate(quote, mark["text"], taken)
    if span is None:
        return {"ok": False, "reason": "text not in quote"}
    tag, detail, text = mark["tag"], (mark.get("detail") or "").strip(), quote[span[0]:span[1]]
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


def passage_observations(evidence: List[dict], sources: List[dict] = ()) -> List[dict]:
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
    - Tolerance values (#143): a code candidate the assigner gave a metric becomes
      a `measure` row with variable, metric and context slots, merged into the
      tagger's measure row on the same value. `sources` give each paper's own
      citation key, for values the passage does not cite from another paper.

    A rejected mark is dropped and its reason kept on the evidence record
    (`ai_marks.rejected`). Passages never tagged get code finds only, as before.
    """
    out = []
    own_keys = {s["source_id"]: citation_key(s.get("authors"), s.get("year")) or s["source_id"] for s in sources}
    for rec in evidence:
        raw = rec.pop("ai_marks", None)
        roles = rec.pop("tolerance_marks", None)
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
        years, rows, summary = _sort_marks(quote, raw or [], places)
        tolerance, rejected = _tolerance_rows(quote, roles or [], own_keys.get(rec["source_id"], rec["source_id"]))
        for slots in tolerance:
            same = next((s for k, s in rows if k == "measure" and _overlap(s["span"], slots["span"])), None)
            if same:  # the tagger marked this value too: its text and span stay, the roles join
                same.update({k: v for k, v in slots.items() if k not in ("text", "span")})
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
        if raw is not None or roles is not None:
            rec["ai_marks"] = summary
    return out


def _overlap(a: List[int], b: List[int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _sort_marks(quote: str, marks: List[dict], places: List[dict]) -> Tuple[list, list, dict]:
    """Check each AI mark and sort it: places join `places` (in place), introduction
    years and the other rows are returned, with the accepted / rejected summary."""
    taken, rejected, years, rows = set(), [], [], []
    for mark in marks:
        checked = _check_mark(quote, mark, taken)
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
# Numbers sharing one unit: "10 °C", "20-29 °C", "20 and 30 ppt". No commas: in
# "Table 2, 30 ppt" or "pH 7, 20 °C" a comma joins numbers that do not belong together.
_SEQ = rf"{_SIGNED}(?:\s*(?:-|–|—|to|and|or)\s*{_SIGNED})*"
_SEQ_TOKEN = re.compile(rf"(?:^|(?P<sep>\s*(?:-|–|—|to|and|or)\s*))(?P<num>{_SIGNED})")
_UNIT = r"[°º]\s?C|‰|ppt|psu"
_RANGE_TWICE = re.compile(rf"(?<![\w.,−-])(?P<seq>{_SIGNED}\s*(?:{_UNIT})\s*(?:-|–|—|to)\s*{_SIGNED})\s*(?P<unit>{_UNIT})"
                          r"(?![a-zA-Z])", re.I)
_UNIT_AFTER = re.compile(
    rf"(?<![\w.,−-])(?<!±)(?<!±\s)(?P<seq>{_SEQ}){_SPREAD}\s*(?P<unit>[°º]\s?C|‰|ppt|psu|ppm|m?g\s?(?:/\s?|·\s?|\s)L(?:-1|−1|⁻¹)?"
    r"|hours?|h|days?|d|weeks?|months?)(?![a-zA-Z])", re.I)
_PH = re.compile(rf"\bpH\s*\(?\s*(?:values?\s+)?(?:of\s+|=\s*|between\s+|from\s+)?(?P<seq>{_SEQ}){_SPREAD}(?![\w])")
# Salinity is often written without a unit ("salinities from 10–34", "Salinity and oxygen
# ranged from 31–35 and 5.6–7.6 mg L⁻¹, respectively"): a value or range shortly after the
# word, not in a [citation] and not followed by another unit. Read before the unit rule, so
# a "respectively" list does not give the salinity the next value's unit.
_SALINITY = re.compile(
    rf"\bsalinit(?:y|ies)\b[^.;()\[\]\d]{{0,60}}?(?<![\w.,−-])"
    rf"(?P<seq>{_SIGNED}(?:\s*(?:-|–|—|to)\s*{_SIGNED}|\s+and\s+{_SIGNED}(?=\s*(?:PSU|psu|‰|ppt)?\s*[),.;]))?)"
    rf"{_SPREAD}(?![\d.,]?\d)(?!\s*(?:[°º%µ]|mg|mm|cm|km|m\b|\]))", re.I)
# "survive out of water for more than two days": durations written as words.
_WORDS = {w: n for n, w in enumerate("one two three four five six seven eight nine ten eleven twelve".split(), 1)}
_WORD_DURATION = re.compile(rf"\b(?P<word>{'|'.join(_WORDS)})\s+(?P<unit>hours?|days?|weeks?|months?)\b", re.I)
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


def _seq_values(quote: str, m: "re.Match") -> List[Tuple[int, int, float, Optional[float]]]:
    """(start, end, low, high) per value: '20-29' and 'between 20 and 30' are one range,
    '20 and 30' are two values."""
    base = m.start("seq")
    tokens = [(base + t.start("num"), base + t.end("num"), (t["sep"] or "").strip(), _signed(t["num"]))
              for t in _SEQ_TOKEN.finditer(m["seq"])]
    between = re.search(r"\b(?:between|from)\s*$", quote[max(0, base - 10):base], re.I)
    out, i = [], 0
    while i < len(tokens):
        start, end, _, low = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if nxt and (nxt[2] in ("-", "–", "—", "to") or (between and i == 0 and nxt[2] == "and")):
            out.append((start, nxt[1], low, nxt[3]))
            i += 2
        else:
            out.append((start, end, low, None))
            i += 1
    return out


def _tolerance_unit(text: str) -> Optional[dict]:
    """'mg L-1' -> mg/L; '° C' -> °C; via vocab/units.json."""
    key = re.sub(r"\s+", "", text.lower())
    if "/" not in key:
        key = re.sub(r"·?l(?:-1|−1|⁻¹)?$", "/l", key) if re.match(r"m?g·?l", key) else key
    return lookup("units", "unit", key)[0]


def _variable(sentence: str, unit: dict) -> Optional[str]:
    """The variable a value measures: from its unit (°C, ‰, pH), or from an ambiguous
    unit plus a keyword in the same sentence (mg/L + oxygen, days + out of water)."""
    if unit["dimension"] in _TOLERANCE["by_dimension"]:
        return _TOLERANCE["by_dimension"][unit["dimension"]]
    for variable, rule in _TOLERANCE["by_keyword"].items():
        if unit["unit"] in rule["units"] and any(re.search(rf"\b{re.escape(k)}\b", sentence, re.I)
                                                 for k in rule["keywords"]):
            return variable
    return None


def tolerance_candidates(quote: str) -> List[dict]:
    """Values in a passage that may be a tolerance limit (#143), found by code.

    Each is a number, range or list sharing a unit, whose unit names a variable
    (°C, ‰/ppt/PSU, pH) or is ambiguous with a keyword for the variable in the
    same sentence. No value is dropped for its size: a PCR step at 95 °C or hot
    water at 60 °C reaches the assigner, which judges its role. A range written
    high to low ("from 30 to 20 °C") keeps both ends, low first. Units are
    normalised (PSU -> ‰, g/L salt -> ‰) and the unit as written is kept.
    The assigner gives each value a role; it never writes a value.
    """
    out, taken = [], []
    for m in [*_PH.finditer(quote), *_SALINITY.finditer(quote), *_RANGE_TWICE.finditer(quote), *_UNIT_AFTER.finditer(quote),
              *_WORD_DURATION.finditer(quote)]:
        unit = _tolerance_unit({_PH: "ph", _SALINITY: "‰"}.get(m.re) or m["unit"])
        if not unit:
            continue
        variable = _variable(quote[slice(*_sentence(quote, m.start(), m.end()))], unit)
        if not variable:
            continue
        if m.re is _SALINITY:  # unitless as a rule; a unit right after it is recorded as written
            after = re.match(r"\s*(‰|ppt|psu|g\s?/\s?l)\b", quote[m.end():], re.I)
            written = after.group(1) if after else ""
        else:
            written = "pH" if m.re is _PH else m["unit"]
        if variable == "salinity" and unit["unit"] == "g/L":
            unit = {"unit": "‰", "dimension": "salinity"}  # 1 g/L ≈ 1 ‰ in the brackish range; unit_as_written keeps g/L
        values = ([(m.start("word"), m.end("word"), float(_WORDS[m["word"].lower()]), None)]
                  if m.re is _WORD_DURATION else _seq_values(quote, m))
        for start, end, low, high in values:
            if any(start < e and s < end for s, e in taken):
                continue  # the same digits, already read by an earlier pattern
            taken.append((start, end))
            text = quote[start:end]
            label = {_PH: f"pH {text}", _SALINITY: f"salinity {text}"}.get(m.re) or f"{text} {m['unit']}"
            if high is not None and high < low:
                low, high = high, low
            out.append({"span": [start, end], "text": text, "label": label,
                        "value": low, "value_to": high, "unit": unit["unit"], "unit_as_written": written,
                        "dimension": unit["dimension"], "variable": variable})
    return sorted(out, key=lambda c: c["span"])


def _tolerance_rows(quote: str, answers: List[dict], own_key: str) -> Tuple[List[dict], List[dict]]:
    """Checked measure slots for the values the assigner gave a metric, and the rejected answers.

    Code only: the value must still be a candidate (same span), the metric in the
    list and fit the variable (CTmax needs temperature), the setting in the list.
    A copied context text or a setting that fails is dropped with its reason; the row
    stays. "none" leaves no row but is listed with its reason, so every value the
    assigner saw is accounted for.
    """
    candidates = {tuple(c["span"]): c for c in tolerance_candidates(quote)}
    rows, rejected = [], []
    for answer in answers:
        metric = answer.get("metric")
        if metric in (None, "", "none"):
            rejected.append({"text": answer.get("text"), "tag": "tolerance", "reason": "assigner: not a tolerance value"})
            continue
        value = candidates.get(tuple(answer.get("span") or ()))
        reason = ("value no longer a candidate" if not value
                  else f"metric not in list: {metric}" if metric not in _TOLERANCE["metric"]
                  else f"{metric} is not for {value['variable']}"
                  if value["variable"] not in _TOLERANCE["metric_variables"].get(metric, [value["variable"]])
                  else None)
        if reason:
            rejected.append({"text": answer.get("text"), "tag": "tolerance", "reason": reason})
            continue
        setting = answer.get("setting") if answer.get("setting") in _TOLERANCE["setting"] else None
        if answer.get("setting") and not setting:
            rejected.append({"text": answer["setting"], "tag": "tolerance", "reason": "setting not in list"})
        slots = {k: value[k] for k in ("value", "value_to", "unit", "unit_as_written", "dimension", "variable")}
        slots.update(metric=metric, setting=setting, text=value["label"], span=value["span"],
                     source_keys=_cited_keys(quote[slice(*_sentence(quote, *value["span"]))]) or [own_key])
        for slot in TEXT_SLOTS:
            copied = (answer.get(slot) or "").strip()
            span = _locate(quote, copied, set()) if copied else None
            if copied and not span:
                rejected.append({"text": copied, "tag": "tolerance", "reason": f"{slot} not in quote"})
            slots[slot] = quote[span[0]:span[1]] if span else None
        rows.append(slots)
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

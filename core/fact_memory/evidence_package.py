# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Evidence package (#57, #104): one zip with the report, every fact, its source
and the passage. Built with every report.

Layout: one folder named after the zip, so unzipping never spills files (links
work after unzipping; open START_HERE.html):

    START_HERE.html       what this is, how to use and read it, section x source
                          table, sources and facts, each fact linking to its source
    report.pdf            the report the package was built with
    provenance.html       sections <-> sources as a diagram, each section opening
                          into its facts (offline, no library)
    README.txt            two lines: unzip, open START_HERE.html
    sources/papers/<title>.html  a paper with every extracted passage highlighted
    sources/papers/<title>.md    the same as markdown, highlights as Obsidian ^block ids
    sources/databases/<DB>/<name>.json  the API replies as received, with timestamps
    sources/uploads/      user-uploaded PDFs only (see licence policy)
    notes/                Obsidian notes: Report.md, topics/, databases/; with the
                          papers' .md they form a vault whose graph is the provenance
    data/                 the machine-readable layer, with its own README.txt
                          (quick start and every column explained):
        facts.csv / .jsonl, observations.csv / .jsonl (fact memory, #53),
        evidence.sqlite (the same as one linked database, #95), sources.json
        (a source's "file" is its path from the package folder), build_log.json,
        run_log.jsonl (when the search logged one)

Highlights are placed by code from the character offsets stored in the fact
memory, never by searching the text again. Overlapping passages are split into
segments; each <mark> lists every fact that covers it.

Licence policy (proposal in #57, legal questions still open): nothing about
licences is stored by the source finders yet, so by default the full text of a
paper is included only for the user's own uploads; for every other paper the
package holds its citation, DOI, page and the extracted passages. `full_text`
includes the full markdown of every paper, for the user's own use.
"""

import csv
import html
import io
import json
import os
import math
import re
import sqlite3
import tempfile
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable, Dict, List, Optional

from markdown_it import MarkdownIt

from core.fact_memory.field_kinds import FACT_KINDS
from core.fact_memory.store import load_memory, paper_markdown
from core.fact_memory.views import facts, key_numbers, provenance, source_labels
from core.registries.topic_registry import StandardTopicRegistry

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")

_PAPERS, _DATABASES, _UPLOADS, _DATA = "sources/papers", "sources/databases", "sources/uploads", "data"
_TOPICS = "topics"


def _slug(source_id: str) -> str:
    return _SAFE.sub("_", source_id).strip("._")[:80] or "source"


def _unique(name: str, used: set) -> str:
    """`name`, or name_2, name_3… when two papers share a title."""
    candidate, n = name, 2
    while candidate in used:
        candidate, n = f"{name}_{n}", n + 1
    used.add(candidate)
    return candidate


def paper_pages(memory: dict) -> Dict[str, str]:
    """Each paper's page in the package, without extension (sources/papers/<title>),
    named after its title. The report links to these too (#104), so both read the
    names from here and never disagree."""
    used: set = set()
    return {src["source_id"]: f"{_PAPERS}/{_unique(_slug(src.get('label') or src['source_id']), used)}"
            for src in memory["sources"] if src["source_type"] == "literature"}


def topic_pages(memory: dict) -> Dict[str, str]:
    """Each topic's page in the package, without extension (topics/<topic>, #186).

    Only topics with facts: record metadata (ids, timestamps) is never a fact, so
    its topic would get an empty page."""
    used: set = set()
    topics = {e["topic"] for e in memory["evidence"] if e.get("topic") and e["field_kind"] in FACT_KINDS}
    return {t: f"{_TOPICS}/{_unique(_slug(t), used)}" for t in sorted(topics)}


def source_files(memory: dict) -> Dict[str, str]:
    """Each source's file in the package, from the package folder: a paper's
    highlighted page, a database's reply as received. The report links to these
    too (#202), so both read the paths from here and never disagree."""
    uid = memory["build_log"]["universal_id"]
    pages = paper_pages(memory)
    return {src["source_id"]: (f"{_DATABASES}/{src['file'].split(f'{uid}/', 1)[1]}"
                               if src["source_type"] == "database" else f"{pages[src['source_id']]}.html")
            for src in memory["sources"]}


def package_routes(memory: dict) -> Dict[str, str]:
    """Where each package path the report links to opens inside the interactive
    file (#209): a source's file -> #source/<id>, a topic page -> #topic/<topic>,
    START_HERE -> #facts. A fact's link (path#F-...) opens #fact/F-... whatever its
    path. Read from source_files and topic_pages, so the PDF and the file agree."""
    routes = {path: f"#source/{sid}" for sid, path in source_files(memory).items()}
    routes.update({f"{path}.html": f"#topic/{topic}" for topic, path in topic_pages(memory).items()})
    routes["START_HERE.html"] = "#facts"
    return routes


def export_index(memory: dict, markdown: Optional[Dict[str, str]] = None, full_text: bool = False) -> dict:
    """What the interactive file shows about each fact, source and topic (#209):
    {facts: {fact_id: {...}}, sources: {source_id: {...}}, topics: {key: label},
    papers: {source_id: highlighted full text}}. Every fact row is listed, counted
    or not, so no citation opens nothing. A database fact carries its record: the
    value at its locator's JSON pointer, as the reply holds it (#210)."""
    counted = {e["fact_id"] for e in facts(memory)}
    names = _source_names(memory)
    rows = [e for e in memory["evidence"] if e["field_kind"] in FACT_KINDS]
    return {
        "facts": {e["fact_id"]: {"topic": e["topic"], "field": (e["field"] or "").replace("_", " "),
                                 "value": _readable(e["value"]), "quote": _passage_text(e) if e["source_type"] == "literature" else "",
                                 "page": e.get("page"), "source": e["source_id"], "status": e["status"],
                                 "counted": e["fact_id"] in counted, "locator": e.get("locator") or "",
                                 "placed": e.get("char_start") is not None,
                                 "record": e["value"] if e["source_type"] == "database" else None}
                  for e in rows},
        "sources": {s["source_id"]: {"name": names.get(s["source_id"], s["source_id"]), "type": s["source_type"],
                                     "citation": _citation(s) if s["source_type"] == "literature" else (s.get("label") or ""),
                                     "url": f"https://doi.org/{s['doi']}" if s.get("doi") else (s.get("url") or ""),
                                     "retrieved": (s.get("retrieved_at") or "")[:10],
                                     "upload": bool(s.get("user_upload"))}
                    for s in memory["sources"]},
        "topics": {t: _topic_label(t) for t in sorted({e["topic"] for e in rows if e.get("topic")})},
        "papers": paper_views(memory, markdown or {}, full_text),
    }


def full_text_allowed(src: dict, full_text: bool) -> bool:
    """A paper's full text may be shown: the user's own upload, or the user chose
    full text for their own use (licence policy, #57). The package and the
    interactive file follow the same rule."""
    return full_text or bool(src.get("user_upload"))


def _spans(passages: List[dict]) -> List[dict]:
    """The highlight spans of a paper's placed passages (stored char positions)."""
    return [{"start": p["char_start"], "end": p["char_end"], "fact_id": p["fact_id"],
             "status": highlight_status(p), "topic": p["topic"]}
            for p in passages if p.get("char_start") is not None]


def paper_views(memory: dict, markdown: Dict[str, str], full_text: bool) -> Dict[str, str]:
    """{source_id: the paper's text as HTML, every extracted passage highlighted}
    for each paper whose full text may be shown (#210): the same highlight_html,
    colours and states as the app and the package; topic tags open the topic
    inside the interactive file (#topic/<key>)."""
    out = {}
    for src in memory["sources"]:
        text = markdown.get(src.get("local_id"))
        if src["source_type"] != "literature" or not text or not full_text_allowed(src, full_text):
            continue
        passages = [e for e in memory["evidence"] if e["source_id"] == src["source_id"]]
        tints = topic_tints(p["topic"] for p in passages)
        out[src["source_id"]] = page_dividers(highlight_html(text, _spans(passages), tints,
                                                             lambda topic: f"#topic/{topic}"))
    return out


def _topic_label(key: str) -> str:
    topic = StandardTopicRegistry.get_topic(key)
    return topic.display_name if topic else key.replace("_", " ").title()


def _value_text(value) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return "" if value is None else str(value)


def _csv_cell(value) -> str:
    """A list of plain values reads as "a; b" in a spreadsheet (empty: blank); records stay JSON."""
    if isinstance(value, list) and all(isinstance(v, (str, int, float)) for v in value):
        return "; ".join(str(v) for v in value)
    return value if isinstance(value, str) else _value_text(value)


def _csv(rows: List[dict], columns: List[str]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({c: _csv_cell(row.get(c)) for c in columns})
    return buf.getvalue()


# Reading order for a person: what, from where, does it count, then the detail.
# data/README.txt explains each column; keep the two in step.
_FACT_COLUMNS = ["fact_id", "topic", "field", "value", "source", "source_type", "status", "in_knowledge_base",
                 "drop_reason", "quote", "page", "locator", "tags", "entity_tags", "field_kind", "found_by_names",
                 "method", "reasoning", "db", "source_id", "char_start", "char_end"]
_OBS_COLUMNS = ["obs_id", "kind", "source_type", "source_id", "method", "fact_ids", "slots"]


def _export_facts(memory: dict) -> List[dict]:
    """Evidence rows as the package gives them: the source's readable name next to
    its id, and `in_knowledge_base` set on every row by the one counting rule
    (views.facts), so a spreadsheet filter on it gives the facts the report counts."""
    labels = source_labels(memory)
    counted = {e["fact_id"] for e in facts(memory)}
    return [{**e, "source": labels.get(e["source_id"], e["source_id"]), "in_knowledge_base": e["fact_id"] in counted}
            for e in memory["evidence"]]


def highlight_status(e: dict) -> str:
    """A passage's highlight: kept (used in the knowledge base), unticked (kept by
    the verifier but not used: unticked, or its paper not merged) or removed (by
    the verifier). The app and the package colour them the same (#102, #173)."""
    if e["status"] != "kept":
        return "removed"
    return "kept" if e.get("in_knowledge_base") else "unticked"


# Topic tints for highlights (#102): the dataviz reference palette's eight
# categorical hues in its fixed order (blue, orange, aqua, yellow, magenta, green,
# violet, red), mixed 55 % toward white so dark text keeps >= 7:1 contrast. Pale
# tints cannot tell topics apart on colour alone (the palette validator fails them
# all-pairs), so every highlight also carries its topic's name (`hl-tag`).
_TOPIC_TINTS = ["#9fc2ed", "#f6bba4", "#98dbc3", "#f7d58c", "#f5c4d6", "#8cc78c", "#b8b0ed", "#f2adad"]
_OTHER_TINT = "#e3ded3"  # a ninth topic in one paper folds here; its tag still names it


def topic_tints(topics) -> Dict[str, str]:
    """Each topic in one paper gets a tint, in a fixed order: standard topics in
    registry order, then custom topics alphabetically; past eight, a neutral tint.
    The app and the package call this with the same paper's topics, so a paper
    looks the same in both."""
    order = StandardTopicRegistry.get_all_topic_keys()
    ranked = sorted(set(topics), key=lambda t: (order.index(t) if t in order else len(order), t))
    return {t: _TOPIC_TINTS[i] if i < len(_TOPIC_TINTS) else _OTHER_TINT for i, t in enumerate(ranked)}


_STATUS_RANK = {"kept": 0, "unticked": 1, "removed": 2}


def _md_image(self, tokens, idx, options, env):
    """A figure the OCR names but the page does not hold: its name, not a broken image."""
    return f'<span class="hl-figure">[{html.escape(tokens[idx].content or "figure")}]</span>'


def _md_link_open(self, tokens, idx, options, env):
    """Links in a paper open in a new tab, so the app stays open."""
    tokens[idx].attrSet("target", "_blank")
    tokens[idx].attrSet("rel", "noopener")
    return self.renderToken(tokens, idx, options, env)


# The paper is OCR markdown, shown rendered (#184): headings, lists and tables as
# the paper has them. markdown-it is Shiny's own dependency; raw HTML is off, so a
# paper's text can never add markup or script to the page.
_MD = MarkdownIt("commonmark", {"html": False}).enable("table")
_MD.add_render_rule("image", _md_image)
_MD.add_render_rule("link_open", _md_link_open)

# Highlights go into the markdown as private-use markers and become HTML after it
# is rendered, so each one stays on its exact characters whatever markdown does
# around it. A marker never sits where markdown reads syntax: a line's block marker
# (heading, list, quote), a table row's pipes, a table rule, a page marker, a
# link's brackets or address, an escape, emphasis (* _) or code (`). A highlight is cut there into pieces, each within one
# line and never across emphasis or code marks, so the HTML always nests.
_OPEN, _ANCHOR, _END, _CLOSE = "", "", "", ""
_MARKERS = re.compile("[-]")
_MARKER_OUT = re.compile("(|)(\\d+)|")
_LEFTOVER = re.compile("[-]|%EE%80%8[0-3]")  # one markdown moved into an address
_BLOCK_MARK = re.compile(r"[ \t]{0,3}(?:#{1,6}[ \t]+|[-*+][ \t]+|\d{1,9}[.)][ \t]+|>[ \t]?)*")
_NO_HIGHLIGHT_LINE = re.compile(r"(?:## Page \d+|\s*\|?[\s:|-]*-[\s:|-]*\|?)[ \t]*$")
_SYNTAX = re.compile(r"\]\([^)\n]*\)|<[a-zA-Z][a-zA-Z0-9+.-]*:[^>\s]*>|!\[|\\[!-/:-@\[-`{-~]|\*+|_+|`+|[\[\]]")


def _blocked(text: str) -> bytearray:
    """1 for each character a highlight marker may not sit before (see above)."""
    blocked = bytearray(len(text))
    for m in _SYNTAX.finditer(text):
        blocked[m.start():m.end()] = b"\x01" * (m.end() - m.start())
    start = 0
    while start <= len(text):
        end = text.find("\n", start)
        end = len(text) if end < 0 else end
        line = text[start:end]
        if _NO_HIGHLIGHT_LINE.match(line) and ("|" in line or line.startswith("## Page")):
            blocked[start:end + 1] = b"\x01" * (min(end + 1, len(text)) - start)
        else:
            prefix = _BLOCK_MARK.match(line).end()
            blocked[start:start + prefix] = b"\x01" * prefix
            if line.lstrip().startswith("|"):
                for i, ch in enumerate(line):
                    if ch == "|":
                        blocked[start + i] = 1
            if end < len(text):
                blocked[end] = 1  # the newline: a piece never crosses lines
        start = end + 1
    return blocked


def _runs(text: str, blocked: bytearray, a: int, b: int):
    """[a, b) as the runs of characters a marker may wrap; whitespace-only runs dropped."""
    i = a
    while i < b:
        while i < b and blocked[i]:
            i += 1
        j = i
        while j < b and not blocked[j]:
            j += 1
        if j > i and text[i:j].strip():
            yield i, j
        i = j


def _ordered_topics(spans: List[dict], tints: Dict[str, str]) -> List[str]:
    order = list(tints)
    return sorted({s.get("topic") or "" for s in spans}, key=lambda t: (order.index(t) if t in order else len(order), t))


def _mark_open(covering: List[dict], tints: Optional[Dict[str, str]]) -> str:
    """A highlight piece: its facts, the most used one's status, and with `tints`
    every topic's colour (stripes when several topics cover the same words)."""
    ids = " ".join(s["fact_id"] for s in covering)
    lead = min(covering, key=lambda s: _STATUS_RANK.get(s["status"], 2))
    cls = {"kept": "", "unticked": ' class="unticked"'}.get(lead["status"], ' class="removed"')
    if tints is None:
        return f'<mark{cls} title="{html.escape(ids)}" data-facts="{html.escape(ids)}">'
    topics = _ordered_topics(covering, tints)
    colours = [tints.get(t, _OTHER_TINT) for t in topics]
    stripes = ("" if len(colours) == 1 else ";background:repeating-linear-gradient(135deg,"
               + ",".join(f"{c} {i * .5:g}em {(i + 1) * .5:g}em" for i, c in enumerate(colours)) + ")")
    title = " · ".join(_topic_label(t) for t in topics)
    return (f'<mark{cls} style="--hl:{colours[0]}{stripes}" data-topic="{html.escape(" ".join(topics))}" '
            f'title="{html.escape(title)}" data-facts="{html.escape(ids)}">')


def short_label(label: str) -> str:
    """A topic's code for a narrow margin: its words' initials ("Detection &
    Monitoring" -> "DM"), or a one-word topic's first three letters ("Imp")."""
    words = [w for w in re.split(r"[\s&/,-]+", label) if w and w.lower() not in ("and", "of", "the")]
    return "".join(w[0] for w in words).upper() if len(words) > 1 else label[:3]


def _anchor_html(facts_here: List[dict], tints: Optional[Dict[str, str]],
                 tag_href: Optional[Callable[[str], str]] = None) -> str:
    """Where facts start: an anchor per fact (`#F-...` links land here) and, with
    `tints`, their topics' tags, which the page's CSS puts in the left margin
    (full names, or codes when the margin is narrow; the name stays on hover)."""
    out = "".join(f'<span id="{html.escape(s["fact_id"])}"></span>' for s in facts_here)
    if tints is None:
        return out
    tags = []
    for t in _ordered_topics(facts_here, tints):
        label = html.escape(_topic_label(t))
        href = tag_href(t) if tag_href else ""
        tag = "a" if href else "span"
        tags.append(f'<{tag} class="hl-tag" style="--hl:{tints.get(t, _OTHER_TINT)}" title="{label}"'
                    + (f' href="{html.escape(href)}"' if href else "")
                    + f'><span class="hl-full">{label}</span><span class="hl-short">'
                    f'{html.escape(short_label(_topic_label(t)))}</span></{tag}>')
    return f'{out}<span class="hl-tags">{"".join(tags)}</span>'


def highlight_html(text: str, spans: List[dict], tints: Optional[Dict[str, str]] = None,
                   tag_href: Optional[Callable[[str], str]] = None) -> str:
    """The paper's markdown rendered as HTML, with <mark> pieces for the spans
    (start, end, fact_id, status: kept, unticked or removed; topic when `tints` is
    given). Each fact gets an anchor where its first piece starts, so `#F-...`
    links land on it, and with `tints` a tag group naming its topics (linking to
    `tag_href(topic)` when given: the package's topic pages, #186). Shared by the
    evidence package and the app (#102, #184).
    """
    text = _MARKERS.sub(" ", text)  # same length: the offsets still hold
    blocked = _blocked(text)
    bounds = sorted({0, len(text)} | {s["start"] for s in spans} | {s["end"] for s in spans})
    pieces = []
    for a, b in zip(bounds, bounds[1:]):
        covering = [s for s in spans if s["start"] <= a and s["end"] >= b]
        if covering:
            pieces += [(x, y, covering) for x, y in _runs(text, blocked, a, b)]
    starts: Dict[int, List[dict]] = defaultdict(list)
    for s in spans:
        first = next((p for p in pieces if p[0] >= s["start"] and any(c is s for c in p[2])), None)
        if first:  # a fact with no piece (only syntax or blank) has no anchor: "not placed"
            starts[first[0]].append(s)
    groups = list(starts.items())
    inserts = [(y, 0, _CLOSE) for x, y, _ in pieces]  # at one spot: close, then anchor, then open
    inserts += [(pos, 1, f"{_ANCHOR}{n}{_END}") for n, (pos, _) in enumerate(groups)]
    inserts += [(x, 2, f"{_OPEN}{n}{_END}") for n, (x, y, _) in enumerate(pieces)]
    source, last = [], 0
    for pos, _, marker in sorted(inserts, key=lambda t: (t[0], t[1])):
        source += [text[last:pos], marker]
        last = pos
    source.append(text[last:])

    def put(m) -> str:
        if m.group(0) == _CLOSE:
            return "</mark>"
        n = int(m.group(2))
        return _mark_open(pieces[n][2], tints) if m.group(1) == _OPEN else _anchor_html(groups[n][1], tints, tag_href)

    return _LEFTOVER.sub("", _MARKER_OUT.sub(put, _MD.render("".join(source))))


_PAGE_HEADING = re.compile(r"<h2>Page (\d+)</h2>")


def page_dividers(highlighted: str) -> str:
    """The OCR's "## Page N" lines (pdf_to_markdown), rendered as headings by
    highlight_html, as page dividers, each with an id (page-N) so links can jump to
    the start of a page. The text offsets are untouched."""
    return _PAGE_HEADING.sub(r'<div class="hl-page" id="page-\1" data-page="\1">Page \1</div>', highlighted)


# Margin tags never overlap (#184): each tag group starts below the one before it.
# Shared by the app (shell.HEAD) and the package's paper pages; reads layout only.
TAG_STACK_JS = """function giasStackTags(root){var prev=-1e9;
(root||document).querySelectorAll('.hl-tags').forEach(function(g){g.style.marginTop='';
if(getComputedStyle(g).position!=='absolute')return;var r=g.getBoundingClientRect();
if(r.height&&r.top<prev+2)g.style.marginTop=(prev+2-r.top)+'px';if(r.height)prev=g.getBoundingClientRect().bottom;});}"""


_PAGE_CSS = """:root{color-scheme:light}body{background:#fff;font-family:system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;color:#102A38}
.paper{position:relative;padding-left:8.5rem;line-height:1.55}.paper h1{font-size:1.3rem}.paper h2{font-size:1.1rem}
.paper h3,.paper h4,.paper h5,.paper h6{font-size:1rem}
.hl-tags{position:absolute;left:0;width:7.75rem;display:flex;flex-direction:column;align-items:flex-end;gap:2px;margin-top:.2em}
.hl-tags .hl-tag{white-space:normal;text-align:right;margin-right:0}.hl-figure{color:#6A828F;font-style:italic}
.hl-short,.hl-code{display:none}.hl-code{font-weight:700;margin-right:.3em}
@media (max-width:40rem){.paper{padding-left:3.2rem}.hl-tags{width:2.6rem}.hl-tags .hl-full{display:none}
.hl-tags .hl-short,.hl-code{display:inline}}
mark{background:var(--hl,#CFEAF0);color:inherit;padding:0 1px;border-radius:2px}mark.unticked{opacity:.45}
mark.removed{opacity:.55;text-decoration:line-through;text-decoration-color:#C0392B;text-decoration-thickness:1.5px}
.hl-tag{display:inline-block;font:600 .68rem system-ui,sans-serif;background:var(--hl,#CFEAF0);color:#102A38;
border:1px solid rgba(16,42,56,.25);border-radius:3px;padding:0 .3rem;margin-right:3px;vertical-align:1px;white-space:nowrap}
.hl-page{display:block;margin:1rem 0 .4rem;padding-top:.3rem;border-top:1px solid #DBE6EA;color:#6A828F;
font:600 .75rem system-ui,sans-serif}table{border-collapse:collapse;width:100%;font-size:.85rem}
td,th{border:1px solid #DBE6EA;padding:.3rem .4rem;vertical-align:top;text-align:left}
.muted{color:#6A828F}.report-link a{font-weight:600}.wide{overflow-x:auto}.num{text-align:right}
.report{display:inline-block;margin:.5rem 0 1rem;padding:.5rem 1rem;border-radius:6px;background:#102A38;color:#fff;
text-decoration:none}a.hl-tag{text-decoration:none}
.pkg-nav{position:sticky;top:0;z-index:10;background:#fff;display:flex;flex-wrap:wrap;gap:.3rem 1.1rem;align-items:center;
padding:.55rem 0;margin:-1rem 0 1rem;border-bottom:1px solid #DBE6EA;font-size:.92rem}.pkg-nav details{position:relative}
.pkg-nav summary{cursor:pointer;color:#0B5CAD}.pkg-nav ul{position:absolute;left:0;top:1.7rem;z-index:11;background:#fff;
border:1px solid #DBE6EA;border-radius:6px;box-shadow:0 4px 14px rgba(16,42,56,.12);margin:0;padding:.4rem .8rem;
list-style:none;min-width:16rem;max-width:min(32rem,90vw);max-height:60vh;overflow:auto}.pkg-nav li{padding:.15rem 0}
.facts li{margin:.25rem 0}"""


def _page(title: str, body: str, extra_css: str = "") -> str:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f"<style>{_PAGE_CSS}{extra_css}</style></head><body>{body}</body></html>")


def _citation(src: dict) -> str:
    authors = ", ".join(src.get("authors") or [])
    parts = [authors, f"({src['year']})" if src.get("year") else "", src.get("label") or "",
             src.get("journal") or "", f"doi:{src['doi']}" if src.get("doi") else (src.get("url") or "")]
    # Strip each part's own full stop so initials do not end in "..".
    return ". ".join(p.rstrip(".") for p in parts if p)


def _passage_text(p: dict) -> str:
    """The quoted passage; a value read from a figure (#150) has none, so say where it was read."""
    if p.get("method") == "figure_reader":
        return f"[{p.get('locator')}] {p.get('field')}: {p.get('value')} (read from the figure, approved by the user)"
    return p.get("quote") or ""


def _topic_tag(topic: str, tint: str, href: str = "") -> str:
    """A topic's tag in a legend or list: its code (shown when the margin is narrow)
    and name; a link to its topic page when `href` is given (#186)."""
    tag = "a" if href else "span"
    return (f'<{tag} class="hl-tag" style="--hl:{tint}"' + (f' href="{html.escape(href)}"' if href else "")
            + f'><span class="hl-code">{html.escape(short_label(_topic_label(topic)))}</span>'
            f'{html.escape(_topic_label(topic))}</{tag}>')


def _highlight_legend(tints: Dict[str, str], tag_href: Optional[Callable[[str], str]] = None) -> str:
    """Which colour is which topic on this paper, and what faded and struck mean."""
    if not tints:
        return ""
    topics = "".join(_topic_tag(t, tint, tag_href(t) if tag_href else "") for t, tint in tints.items())
    return (f"<p class='muted'>{topics} · striped: several topics · <mark class='unticked'>faded</mark> not used · "
            "<mark class='removed'>struck</mark> removed by the verifier</p>")


def _paper_files(src: dict, passages: List[dict], markdown: Optional[str], full_text: bool,
                 topic_links: Optional[Dict[str, str]] = None):
    """(html, md) for one paper: full text with highlights when allowed, else passages only.
    `topic_links`: each topic's page from the package folder; its tags link there (#186)."""
    topic_links = topic_links or {}

    def tag_href(topic: str) -> str:
        return f"../../{topic_links[topic]}" if topic in topic_links else ""

    include_full = bool(markdown) and full_text_allowed(src, full_text)
    head = (f"<h1>{html.escape(src.get('label') or src['source_id'])}</h1>"
            f"<p class='muted'>{html.escape(_citation(src))}</p>")
    if src.get("user_upload"):
        head += "<p class='muted'>Provided by the user (upload).</p>"
    md_lines = [f"# {src.get('label') or src['source_id']}", "", _citation(src), ""]
    tints = topic_tints(p["topic"] for p in passages)
    head += _highlight_legend(tints, tag_href)
    if include_full:
        body = (head + f'<div class="paper">{page_dividers(highlight_html(markdown, _spans(passages), tints, tag_href))}</div>'
                f"<script>{TAG_STACK_JS}giasStackTags();addEventListener('resize',function(){{giasStackTags();}});</script>")
        md_lines += [markdown, ""]
    else:
        body = head + ("<p class='muted'>Full text not included (licence unknown). "
                       "Extracted passages, with page:</p>")
    unplaced = [p for p in passages if not include_full or p.get("char_start") is None]
    for p in unplaced:
        cls = {"kept": "", "unticked": ' class="unticked"', "removed": ' class="removed"'}[highlight_status(p)]
        tint = tints.get(p["topic"], _OTHER_TINT)
        body += (f'<p id="{html.escape(p["fact_id"])}">{_topic_tag(p["topic"], tint, tag_href(p["topic"]))}'
                 f'<mark{cls} style="--hl:{tint}">{html.escape(_passage_text(p))}</mark>'
                 f' <span class="muted">— page {p.get("page")}, {p["topic"]}, {p["status"]}</span></p>')
    # Back into the package: each fact to its highlight on this page, or its row in START_HERE.
    rows = "".join(f"<tr><td><a href='#{html.escape(p['fact_id'])}'>{html.escape(p['fact_id'])}</a></td>"
                   f"<td>{_topic_tag(p['topic'], tints.get(p['topic'], _OTHER_TINT), tag_href(p['topic']))}</td>"
                   f"<td>{html.escape(p['status'])}</td>"
                   f"<td><a href='../../START_HERE.html#{html.escape(p['fact_id'])}'>row in START_HERE</a></td></tr>"
                   for p in passages)
    if rows:
        body += f"<h2>Facts from this paper</h2><table>{rows}</table>"
    md_lines += ["## Highlights", ""]
    for p in passages:
        quote = _passage_text(p).replace("\n", " ")
        md_lines += [f"> {quote}", f"> — page {p.get('page')}, {p['topic']}, {p['status']} ^{p['fact_id']}", ""]
    return _page(src.get("label") or src["source_id"], body), "\n".join(md_lines)


_NOTES = "notes"
_NOTE_UNSAFE = re.compile(r'[\\/:*?"<>|#^\[\]]+')


def _note_name(text: str) -> str:
    """A title safe as an Obsidian note name and link target."""
    return _NOTE_UNSAFE.sub(" ", text).strip()[:100] or "note"


def _wikilink(target: str, alias: str) -> str:
    return f"[[{target}|{alias.replace('|', '/').replace(']', ')')}]]"


def _obsidian_notes(memory: dict, links: Dict[str, str], report_topics: Optional[List[str]],
                    has_report: bool) -> tuple:
    """Obsidian notes (#104): open the package folder as a vault and its graph view
    shows what provenance.html shows. Papers and databases link to the topics they
    feed, topics link to the report note, and each fact links to its highlighted
    block in the paper's .md (^fact-id). Returns ({path: text} for notes/, and
    {source_id: "Feeds: ..." line} for each paper's .md)."""
    p = provenance(memory)
    rows = p["rows"]
    in_report = set(report_topics) if report_topics is not None else {r["topic"] for r in rows}
    names, labels = _source_names(memory), source_labels(memory)
    kind = {s["source_id"]: s["source_type"] for s in memory["sources"]}
    used: set = set()
    topic_note = {r["topic"]: f"{_NOTES}/topics/{_unique(_note_name(_topic_label(r['topic'])), used)}" for r in rows}
    target = {}  # source_id -> what a link to the source opens
    for s in p["sources"]:
        sid = s["source_id"]
        if kind.get(sid) == "literature" and sid in links:
            target[sid] = links[sid].removesuffix(".html")
        else:
            target[sid] = f"{_NOTES}/databases/{_unique(_note_name(labels.get(sid, sid)), used)}"
    by_pair = defaultdict(list)
    for e in facts(memory):
        by_pair[(e["topic"], e["source_id"])].append(e)
    species = memory["build_log"].get("species_name") or memory["build_log"]["universal_id"]
    report = f"{_NOTES}/Report"
    notes = {}

    def topic_line(r: dict) -> str:
        return (f"- {_wikilink(topic_note[r['topic']], _topic_label(r['topic']))} · "
                f"{_count(r['total'], 'fact')} from {_count(r['n_sources'], 'source')}")

    notes[f"{report}.md"] = "\n".join(
        [f"# Report · {species}", "",
         ("[[report.pdf|Open the report (PDF)]] · " if has_report else "")
         + f"Built by GIAS on {memory['build_log'].get('built_at', '')[:10]}.", "",
         "Open the graph view: papers and databases feed the topics, and the topics feed this report.", "",
         "## Topics in the report", *[topic_line(r) for r in rows if r["topic"] in in_report], ""]
        + (["## Not in this report", *[topic_line(r) for r in rows if r["topic"] not in in_report], ""]
           if any(r["topic"] not in in_report for r in rows) else []))
    for r in rows:
        lines = [f"# {_topic_label(r['topic'])}", "",
                 (f"Part of {_wikilink(report, 'the report')}." if r["topic"] in in_report
                  else "Not in this report."),
                 f"{_count(r['total'], 'fact')} from {_count(r['n_sources'], 'source')}.", ""]
        for s in p["sources"]:
            group = by_pair[(r["topic"], s["source_id"])]
            if not group:
                continue
            lines += [f"## {_wikilink(target[s['source_id']], names[s['source_id']])} · {_count(len(group), 'fact')}"]
            for e in group:
                ref = (_wikilink(f"{target[e['source_id']]}#^{e['fact_id']}", e["fact_id"])
                       if e["source_type"] == "literature" else e["fact_id"])
                lines.append(f"- {ref} {e['field'] or ''}: {_short(_value_text(e['value']), 200)}")
            lines.append("")
        notes[f"{topic_note[r['topic']]}.md"] = "\n".join(lines)
    feeds = {}
    for s in p["sources"]:
        sid = s["source_id"]
        fed = [r for r in rows if r["counts"].get(sid)]
        line = "Feeds: " + ", ".join(_wikilink(topic_note[r["topic"]], _topic_label(r["topic"])) for r in fed)
        if kind.get(sid) == "literature":
            feeds[sid] = line
        else:
            reply = f"[{links[sid].rsplit('/', 1)[-1]}](../../{links[sid]})" if sid in links else "not kept"
            notes[f"{target[sid]}.md"] = "\n".join(
                [f"# {labels.get(sid, sid)}", "", f"Database reply as received: {reply}", "", line, ""])
    return notes, feeds


def _provenance_table(memory: dict) -> str:
    """Which sources each report section rests on (#59), as plain HTML: one row per
    source and one column per section, so any number of papers grows the table
    down, not across. The Shiny page draws the same view (insights.provenance_ui);
    core cannot import Shiny code."""
    p = provenance(memory)
    if not p["rows"]:
        return "<p class='muted'>No facts in any section yet.</p>"
    names, kind = _source_names(memory), {s["source_id"]: s["source_type"] for s in memory["sources"]}
    mark = {"database": "◆ ", "literature": "¶ "}
    head = "".join(f"<th>{html.escape(_topic_label(r['topic']))}</th>" for r in p["rows"])
    body = "".join(
        f"<tr><th title='{html.escape(s['label'])}'>{html.escape(mark.get(kind.get(s['source_id']), '') + names[s['source_id']])}</th>"
        + "".join(f"<td class='num'>{r['counts'].get(s['source_id'], '')}</td>" for r in p["rows"])
        + f"<td class='num'><strong>{s['facts']}</strong></td></tr>"
        for s in p["sources"] if s["facts"])
    totals = "".join(f"<td class='num'><strong>{r['total']}</strong></td>" for r in p["rows"])
    note = (f"<p class='muted'>Sections resting on one source: "
            f"{html.escape(', '.join(_topic_label(t) for t in p['single_source_sections']))}.</p>"
            if p["single_source_sections"] else "")
    return (f"<div class='wide'><table><tr><th>Source</th>{head}<th>Total</th></tr>{body}"
            f"<tr><th>Total</th>{totals}<td></td></tr></table></div>{note}")


_GRAPH_CSS = """svg{width:100%;height:auto;font:13px system-ui,sans-serif}
.node{cursor:pointer;outline:none}.node rect{fill:#F4F8F9;stroke:#93A7B1}.node.sec rect{fill:#E6F1F4;stroke:#102A38}
.node text{fill:#102A38;dominant-baseline:middle}.edge{fill:none;stroke:#6A828F;stroke-opacity:.45}
.node.rep rect{fill:#D99A1E;stroke:#102A38}.node.rep text{font-weight:700}.edge.to-report{stroke:#D99A1E;stroke-opacity:.7}
svg.focus .edge{stroke-opacity:.07}svg.focus .edge.on{stroke-opacity:.9;stroke:#102A38}
svg.focus .node{opacity:.3}svg.focus .node.on{opacity:1}
details{margin:.35rem 0}summary{cursor:pointer}details details{margin-left:1.2rem}"""

# Point at a box: only its lines stay; click a section: its facts open below.
# Reads ids from data attributes only, never writes HTML.
_GRAPH_JS = """const svg=document.querySelector('svg.prov');
function clear(){svg.classList.remove('focus');svg.querySelectorAll('.on').forEach(x=>x.classList.remove('on'));}
svg.querySelectorAll('[data-node]').forEach(n=>{const id=n.dataset.node;
 function show(){clear();svg.classList.add('focus');n.classList.add('on');
  svg.querySelectorAll('.edge').forEach(e=>{if(e.dataset.a===id||e.dataset.b===id){e.classList.add('on');
   svg.querySelector('[data-node="'+(e.dataset.a===id?e.dataset.b:e.dataset.a)+'"]').classList.add('on');}});}
 n.addEventListener('mouseenter',show);n.addEventListener('focus',show);
 n.addEventListener('mouseleave',clear);n.addEventListener('blur',clear);
 n.addEventListener('click',()=>{const d=document.getElementById(id);if(d){d.open=true;d.scrollIntoView({behavior:'smooth'});}});});"""


_NET_CSS = """svg.net{width:100%;height:auto;max-height:80vh;border:1px solid #DBE6EA;border-radius:8px;
background:#FBFDFD;touch-action:none;cursor:grab;user-select:none;-webkit-user-select:none;font:13px system-ui,sans-serif}
svg.net .gnode{cursor:pointer;outline:none}svg.net .gnode circle{stroke:#fff;stroke-width:1.5}svg.net .gnode text{
font-size:11px;fill:#3C5867;text-anchor:middle;pointer-events:none;paint-order:stroke;stroke:#FBFDFD;stroke-width:3px;
stroke-linejoin:round}svg.net .gnode text.out-r{text-anchor:start}svg.net .gnode text.out-l{text-anchor:end}svg.net .g-topic circle{fill:#102A38}
svg.net .g-topic text{font-weight:600;fill:#102A38}svg.net .g-topic.out circle{fill:#93A7B1}
svg.net .g-literature circle{fill:#C2703D}svg.net .g-database circle{fill:#0E7C86}
svg.net .g-report circle{fill:#D99A1E;stroke:#102A38;stroke-width:2}svg.net .g-report text{font-size:13px;font-weight:700;
fill:#102A38}svg.net .link{stroke:#93A7B1;stroke-opacity:.6}svg.net .link.to-report{stroke:#D99A1E;stroke-opacity:.8}
svg.net.focus .link{stroke-opacity:.07}svg.net.focus .link.on{stroke-opacity:.95;stroke:#102A38}
svg.net.focus .gnode{opacity:.25}svg.net.focus .gnode.on{opacity:1}
.gias-graph-legend{color:#6A828F;font-size:.85rem;margin:.4rem 0}.gias-graph-legend span{display:inline-block;width:.7rem;
height:.7rem;border-radius:50%;margin:0 .3rem 0 .9rem;vertical-align:-1px}"""

# The graph is drawn where code placed it (#185): nothing moves. Hover follows
# the arrows: a paper lights the topics it feeds and the report; a topic its
# sources and the report. Click opens a paper, a topic's facts, or the report;
# in the app (data-input on the svg) it sends the dot's kind and key to that
# Shiny input instead (#197). Drag the background to pan; Ctrl/Cmd+scroll or
# pinch to zoom (plain scroll moves the page). Reads ids from data attributes
# only, never writes HTML.
_NET_JS = """(()=>{const svg=document.querySelector('svg.net');if(!svg)return;const vb=svg.viewBox.baseVal;
const nodes=[...svg.querySelectorAll('.gnode')];const by=Object.fromEntries(nodes.map(g=>[g.dataset.id,g]));
const links=[...svg.querySelectorAll('.link')].map(l=>({l,a:by[l.dataset.a],b:by[l.dataset.b]}));let pan=null,moved=false;
function pt(e){const p=svg.createSVGPoint();p.x=e.clientX;p.y=e.clientY;return p.matrixTransform(svg.getScreenCTM().inverse());}
function clear(){svg.classList.remove('focus');svg.querySelectorAll('.on').forEach(x=>x.classList.remove('on'));}
function show(n){clear();svg.classList.add('focus');const on=new Set([n]),todo=[n];
 while(todo.length){const x=todo.pop();links.forEach(k=>{if(k.a===x&&!on.has(k.b)){on.add(k.b);todo.push(k.b);}});}
 links.forEach(k=>{if(k.b===n)on.add(k.a);});
 on.forEach(m=>m.classList.add('on'));links.forEach(k=>{if(on.has(k.a)&&on.has(k.b))k.l.classList.add('on');});}
function open(n){const inp=svg.dataset.input;if(inp){if(n.dataset.kind&&window.Shiny)Shiny.setInputValue(inp,
 {kind:n.dataset.kind,id:n.dataset.key},{priority:'event'});return;}
 const h=n.dataset.href;if(!h)return;if(h[0]==='#'){const d=document.getElementById(h.slice(1));
 if(d){d.open=true;d.scrollIntoView({behavior:'smooth'});}}else window.location.href=h;}
nodes.forEach(n=>{n.addEventListener('mouseenter',()=>{if(!pan)show(n);});n.addEventListener('mouseleave',()=>{if(!pan)clear();});
 n.addEventListener('focus',()=>show(n));n.addEventListener('blur',clear);
 n.addEventListener('click',()=>{if(!moved)open(n);});n.addEventListener('keydown',e=>{if(e.key==='Enter')open(n);});});
svg.addEventListener('pointerdown',e=>{if(e.button)return;pan={x:e.clientX,y:e.clientY,vx:vb.x,vy:vb.y};moved=false;});
svg.addEventListener('pointermove',e=>{if(!pan)return;const s=vb.width/svg.clientWidth,dx=e.clientX-pan.x,dy=e.clientY-pan.y;
 if(Math.abs(dx)+Math.abs(dy)>4){moved=true;svg.setPointerCapture(e.pointerId);}if(moved){vb.x=pan.vx-dx*s;vb.y=pan.vy-dy*s;}});
svg.addEventListener('pointerup',()=>{pan=null;setTimeout(()=>{moved=false;},0);});
svg.addEventListener('wheel',e=>{if(!e.ctrlKey&&!e.metaKey)return;e.preventDefault();const p=pt(e),k=e.deltaY>0?1.12:1/1.12;
 vb.x=p.x-(p.x-vb.x)*k;vb.y=p.y-(p.y-vb.y)*k;vb.width*=k;vb.height*=k;},{passive:false});})();"""


def _source_name(src: Optional[dict], label: str) -> str:
    """A paper as a reader cites it ("Loureiro et al. 2015"); a database by its label."""
    if not src or src.get("source_type") != "literature" or not src.get("authors"):
        return label

    def surname(author: str) -> str:
        return author.split(",")[0].strip() if "," in author else author.split()[-1]

    names = [surname(a) for a in src["authors"] if a and a.strip()]
    if not names:
        return label
    who = names[0] if len(names) == 1 else f"{names[0]} & {names[1]}" if len(names) == 2 else f"{names[0]} et al."
    return f"{who} {src['year']}" if src.get("year") else who


def _source_names(memory: dict) -> Dict[str, str]:
    """Every source's short name, unique within the package: two papers that both
    read "Smith et al. 2020" become 2020a and 2020b, as in a reference list."""
    labels = source_labels(memory)
    meta = {s["source_id"]: s for s in memory["sources"]}
    base = {sid: _source_name(meta[sid], label) for sid, label in labels.items()}
    clashes, seen, names = Counter(base.values()), Counter(), {}
    for sid, name in base.items():
        if clashes[name] > 1:
            seen[name] += 1
            n = seen[name]
            year = str(meta[sid].get("year") or "")
            name = f"{name}{chr(96 + n)}" if year and name.endswith(year) and n <= 26 else f"{name} ({n})"
        names[sid] = name
    return names


# Smallest distances from the report, in graph units; the rings grow when their
# dots need more room, so any number of papers fits without overlapping.
_TOPIC_RING, _SOURCE_RING, _RING_GAP = 190, 325, 30
_LABEL_ROOM = 175  # outside the source ring: the source names point outwards


def _rings(rows: List[dict], sources: List[dict], arcs: Dict[str, float]):
    """Fixed rings (#185): (topic ring, source ring, {node: angle}). Each topic
    gets a slice of the circle, big enough for its own dot and for the sources
    that feed it most, plus an equal share of the room left. The topic sits in the
    middle of its slice and those sources fan out around it on the outer ring, so
    most lines run straight outwards. Same data, same picture: nothing moves.
    `arcs`: the room each dot needs along its ring (a topic's includes its name)."""
    home: Dict[int, List[int]] = defaultdict(list)
    for j, s in enumerate(sources):
        feeds = [(r["counts"].get(s["source_id"], 0), -i) for i, r in enumerate(rows)]
        home[-max(feeds)[1]].append(j)
    for js in home.values():
        js.sort(key=lambda j: (-sources[j]["facts"], sources[j]["label"]))

    arc = arcs.__getitem__
    topic_ring = max(_TOPIC_RING, sum(arc(f"t{i}") for i in range(len(rows))) / (2 * math.pi))
    source_ring = max(_SOURCE_RING, topic_ring + 135, sum(arc(f"s{j}") for j in range(len(sources))) / (2 * math.pi))
    while True:
        need = [max(arc(f"t{i}") / topic_ring, sum(arc(f"s{j}") for j in home[i]) / source_ring)
                for i in range(len(rows))]
        if sum(need) <= 2 * math.pi:
            break
        topic_ring, source_ring = topic_ring * 1.05, source_ring * 1.05
    spare = (2 * math.pi - sum(need)) / max(len(rows), 1)
    angle, start = {}, -math.pi / 2
    for i, slice_ in enumerate(need):
        middle = start + (slice_ + spare) / 2
        angle[f"t{i}"] = middle
        fan = sum(arc(f"s{j}") for j in home[i]) / source_ring
        at = middle - fan / 2
        for j in home[i]:
            step = arc(f"s{j}") / source_ring
            angle[f"s{j}"] = at + step / 2
            at += step
        start += slice_ + spare
    return topic_ring, source_ring, angle


def _network_svg(rows: List[dict], sources: List[dict], meta: Dict[str, dict], names: Dict[str, str],
                 links: Dict[str, str], in_report: set, has_report: bool, topic_links: Dict[str, str],
                 click_input: str = "") -> str:
    """The graph's SVG: the report fixed in the middle, the topics around it
    (each topic in the report pointing into it), and the papers and databases on
    the outside, each beside the topic it feeds most, pointing into the topics they
    feed. Bigger dots hold more facts; source names point outwards (#185).
    Topic and source dots carry their kind and key; `click_input` (the app) is the
    Shiny input a click sends them to (#197)."""
    def size(n_facts: int) -> float:
        return round(5 + 2.2 * math.sqrt(n_facts), 1)

    radii = {"report": 26.0}
    radii.update({f"t{i}": size(r["total"]) for i, r in enumerate(rows)})
    radii.update({f"s{j}": size(s["facts"]) for j, s in enumerate(sources)})
    # A source's name points outwards, so it needs only its dot's room; a topic's
    # name sits under its dot, so its neighbours keep the name's width clear.
    arcs = {node: 2 * r + _RING_GAP for node, r in radii.items()}
    for i, r in enumerate(rows):
        arcs[f"t{i}"] = max(arcs[f"t{i}"], 6.4 * len(_short(_topic_label(r["topic"]), 28)) + 16)
    topic_ring, source_ring, angle = _rings(rows, sources, arcs)
    width = height = 2 * (source_ring + _LABEL_ROOM)
    cx, cy = width / 2, height / 2
    pos = {"report": (cx, cy)}
    for node, a in angle.items():
        ring = topic_ring if node[0] == "t" else source_ring
        pos[node] = (round(cx + ring * math.cos(a), 1), round(cy + ring * math.sin(a), 1))

    def line(a: str, b: str, cls: str, weight: float, title: str) -> str:
        (x1, y1), (x2, y2) = pos[a], pos[b]
        d = math.hypot(x2 - x1, y2 - y1) or 1
        ux, uy = (x2 - x1) / d, (y2 - y1) / d
        return (f'<line class="link {cls}" data-a="{a}" data-b="{b}" marker-end="url(#net-arrow)" '
                f'x1="{x1 + ux * radii[a]:.1f}" y1="{y1 + uy * radii[a]:.1f}" x2="{x2 - ux * (radii[b] + 6):.1f}" '
                f'y2="{y2 - uy * (radii[b] + 6):.1f}" stroke-width="{weight:.1f}"><title>{title}</title></line>')

    lines = []
    for i, r in enumerate(rows):
        topic = html.escape(_topic_label(r["topic"]))
        for j, s in enumerate(sources):
            n = r["counts"].get(s["source_id"])
            if n:
                lines.append(line(f"s{j}", f"t{i}", "", 1 + math.log2(1 + n),
                                  f"{html.escape(s['label'])} → {topic}: {_count(n, 'fact')}"))
        if r["topic"] in in_report:
            lines.append(line(f"t{i}", "report", "to-report", 2.5, f"{topic} → the report"))

    def dot(node_id: str, cls: str, label: str, title: str, href: str, kind: str = "", key: str = "") -> str:
        x, y = pos[node_id]
        r = radii[node_id]
        if node_id[0] == "s":  # along the radius, outwards, upright on both halves
            deg = math.degrees(angle[node_id])
            left = math.cos(angle[node_id]) < 0
            text = (f'<text class="{"out-l" if left else "out-r"}" x="{-(r + 6) if left else r + 6}" dy=".35em" '
                    f'transform="rotate({deg + 180 if left else deg:.1f})">{html.escape(_short(label, 26))}</text>')
        else:
            text = f'<text y="{r + 13}">{html.escape(_short(label, 28))}</text>'
        node = f'data-kind="{kind}" data-key="{html.escape(key)}" ' if kind else ""
        return (f'<g class="gnode {cls}" data-id="{node_id}" data-x="{x}" data-y="{y}" data-r="{r}" '
                f'data-href="{html.escape(href)}" {node}tabindex="0" transform="translate({x},{y})">'
                f'<title>{html.escape(title)}</title><circle r="{r}"/>{text}</g>')

    dots = [dot("report", "g-report", "Report", f"The report: {_count(len(in_report & {r['topic'] for r in rows}), 'section')}",
                "report.pdf" if has_report else "")]
    for i, r in enumerate(rows):
        label = _topic_label(r["topic"])
        out = r["topic"] not in in_report
        dots.append(dot(f"t{i}", "g-topic" + (" out" if out else ""), label,
                        f"{label}: {_count(r['total'], 'fact')}" + (" (not in this report)" if out else ""),
                        topic_links.get(r["topic"], f"#t{i}"), "topic", r["topic"]))
    for j, s in enumerate(sources):
        src = meta.get(s["source_id"])
        dots.append(dot(f"s{j}", f"g-{(src or {}).get('source_type', 'database')}", names[s["source_id"]],
                        f"{s['label']}: {_count(s['facts'], 'fact')}", links.get(s["source_id"], ""), "source",
                        s["source_id"]))
    arrow = ('<defs><marker id="net-arrow" viewBox="0 0 8 8" refX="1" refY="4" markerWidth="7" markerHeight="7" '
             'markerUnits="userSpaceOnUse" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#6A828F"/></marker></defs>')
    clicks = f' data-input="{html.escape(click_input)}"' if click_input else ""
    return (f'<svg class="net"{clicks} viewBox="0 0 {width:.0f} {height:.0f}" role="img" aria-label="Graph: sources feed topics, '
            f'topics feed the report">{arrow}{"".join(lines)}{"".join(dots)}</svg>')


_GRAPH_LEGEND = ("<p class='gias-graph-legend'><span style='background:#D99A1E'></span>the report"
                 "<span style='background:#102A38'></span>topic (report section)<span style='background:#C2703D'></span>"
                 "paper<span style='background:#0E7C86'></span>database · a bigger dot holds more facts</p>")


def provenance_graph_html(memory: dict, links: Optional[Dict[str, str]] = None,
                          report_topics: Optional[List[str]] = None, has_report: bool = False,
                          topic_links: Optional[Dict[str, str]] = None, click_input: str = "") -> str:
    """The sources -> topics -> report graph as one self-contained HTML fragment
    (legend, SVG, its scoped styles and script), from any species' fact memory.
    The package's provenance.html and the app's Knowledge base both show this
    (#104). `links` maps sources to their files in the package; the app passes
    none and opens a dot's facts through `click_input` instead.
    `topic_links`: each topic's page (#186); without it a topic dot opens its
    section further down the page.
    `report_topics`: the sections the report includes; None counts every one.
    `click_input`: the app's Shiny input that a click on a topic or source sends
    {kind, id} to (#197), instead of following the dot's link."""
    p = provenance(memory)
    rows, sources = p["rows"], [s for s in p["sources"] if s["facts"]]
    if not rows:
        return "<p class='gias-graph-legend'>No facts in any section yet.</p>"
    meta = {s["source_id"]: s for s in memory["sources"]}
    in_report = set(report_topics) if report_topics is not None else {r["topic"] for r in rows}
    svg = _network_svg(rows, sources, meta, _source_names(memory), links or {}, in_report, has_report,
                       topic_links or {}, click_input)
    return f"<style>{_NET_CSS}</style>{_GRAPH_LEGEND}{svg}<script>{_NET_JS}</script>"


def _count(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _short(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def _fact_target(e: dict, links: Dict[str, str]) -> str:
    """Where a fact id links: its highlighted passage, or the database reply it came from."""
    link = links.get(e["source_id"], "")
    return f"{link}#{e['fact_id']}" if e["source_type"] == "literature" else link


def _nav(up: str, has_report: bool, topics: List[tuple], papers: List[tuple]) -> str:
    """The link bar at the top of every page (#186): the start page, the report,
    the graph, and menus of every topic and every paper, so any page is one click
    from any other. `up` leads from the page to the package folder; `topics` and
    `papers` are (name, path from the package folder). Plain HTML, no script."""
    def menu(title: str, items: List[tuple]) -> str:
        return (f"<details><summary>{title} ({len(items)})</summary><ul>"
                + "".join(f'<li><a href="{up}{html.escape(path)}">{html.escape(name)}</a></li>' for name, path in items)
                + "</ul></details>") if items else ""
    return (f'<nav class="pkg-nav"><a href="{up}START_HERE.html">Start</a>'
            + (f'<a href="{up}report.pdf">Report</a>' if has_report else "")
            + f'<a href="{up}provenance.html">Graph</a>{menu("Topics", topics)}{menu("Papers", papers)}</nav>')


def _readable(value) -> str:
    """A value as a person reads it: a record's filled fields as "key: value; …"."""
    if isinstance(value, dict):
        return "; ".join(f"{k}: {_readable(v)}" for k, v in value.items() if v not in (None, "", [], {}))
    if isinstance(value, list):
        return "; ".join(_readable(v) for v in value)
    return _value_text(value)


_NOT_COUNTED = {"unticked": "not used: unticked, or its paper not merged", "removed": "removed by the verifier",
                "dropped": "dropped: empty, a duplicate or a code default"}


def _not_counted_reason(e: dict) -> str:
    state = highlight_status(e) if e["source_type"] == "literature" else e["status"]
    return _NOT_COUNTED.get(state, state)


def _counted_split(memory: dict, keep: Callable[[dict], bool]):
    """The fact rows `keep` picks, as (counted in the knowledge base, not counted)."""
    counted_ids = {e["fact_id"] for e in facts(memory)}
    rows = [e for e in memory["evidence"] if keep(e) and e["field_kind"] in FACT_KINDS]
    return [e for e in rows if e["fact_id"] in counted_ids], [e for e in rows if e["fact_id"] not in counted_ids]


def _cite(text: str, href: Optional[str]) -> str:
    """A link in the package; plain text in the app, which has no files to open."""
    return html.escape(text) if href is None else f'<a href="{html.escape(href)}">{html.escape(text)}</a>'


def _fact_li(text: str, cite: str, why: str) -> str:
    """One fact: its value, where it came from (`cite`, HTML) and, if not counted, why."""
    return (f"<li>{html.escape(_short(text, 300))}" + (f" — {cite}" if cite else "")
            + (f' <span class="muted">({html.escape(why)})</span>' if why else "") + "</li>")


def _fact_lists(rows: List[dict], key: Callable[[dict], str], heading: Callable[[str], str],
                item: Callable[[dict], str]) -> str:
    """Facts under one heading per group (a field, or a topic), groups in key order."""
    groups: Dict[str, List[dict]] = defaultdict(list)
    for e in rows:
        groups[key(e)].append(e)
    return "".join(f"<h3>{html.escape(heading(k))}</h3><ul class='facts'>" + "".join(map(item, group)) + "</ul>"
                   for k, group in sorted(groups.items()))


def topic_facts_html(topic: str, memory: dict, names: Dict[str, str], in_report: bool,
                     links: Optional[Dict[str, str]] = None, report_page: Optional[int] = None) -> str:
    """One topic's facts (#186, #197): the sources that feed it, its facts grouped
    by field, then the facts the knowledge base does not count, each with the
    reason, so a highlight's tag never leads to a page without its passage.
    The body of the package's topics/<topic>.html and of the app's graph panel.
    `links`: the package's files (source -> path from the package folder), so each
    fact links to its passage or database reply from topics/; None in the app.
    `report_page`: in the package, the page its chapter starts on in report.pdf,
    linked (#202)."""
    package = links is not None
    counted, left_out = _counted_split(memory, lambda e: e["topic"] == topic)
    per_source = Counter(e["source_id"] for e in counted)
    kind = {s["source_id"]: s["source_type"] for s in memory["sources"]}
    mark = {"database": "◆ ", "literature": "¶ "}

    def item(e: dict, why: str = "") -> str:
        page = f", p. {e['page']}" if e.get("page") and e["source_type"] == "literature" else ""
        href = f"../{_fact_target(e, links)}" if package else None
        return _fact_li(_readable(e["value"]), _cite(names.get(e["source_id"], e["source_id"]) + page, href), why)

    def by_field(rows: List[dict], why=lambda e: "") -> str:
        return _fact_lists(rows, lambda e: e["field"] or "", lambda f: f.replace("_", " ") or "other",
                           lambda e: item(e, why(e)))

    def source(sid: str, n: int) -> str:
        href = "../" + links.get(sid, "") if package else None
        return (f'<li>{mark.get(kind.get(sid), "")}{_cite(names.get(sid, sid), href)} '
                f'<span class="muted">· {_count(n, "fact")}</span></li>')

    sources = "".join(source(sid, n) for sid, n in per_source.most_common())
    where = "In the package, but not" if package else "Not"
    return (f"<p class='muted'>{_count(len(counted), 'fact')} from {_count(len(per_source), 'source')} in the "
            f"knowledge base · {'a section of the report' if in_report else 'not in this report'}."
            + (" Each fact links to the passage highlighted in its paper, or to the database reply." if package else "")
            + "</p>"
            + (f'<p class="report-link"><a href="../report.pdf#page={report_page}">&#9656; Read this chapter in the '
               f'report (page {report_page})</a></p>' if package and in_report and report_page else "")
            + (f"<h2>Sources</h2><ul>{sources}</ul><h2>Facts</h2>{by_field(counted)}" if counted
               else "<p class='muted'>No facts in the knowledge base for this topic.</p>")
            + (f"<h2>Not counted ({len(left_out)})</h2><p class='muted'>{where} in the knowledge base or the "
               f"report; each says why.</p>{by_field(left_out, _not_counted_reason)}" if left_out else ""))


def _source_facts_html(source_id: str, memory: dict) -> str:
    """One source's facts grouped by topic (#197), then the ones the knowledge base
    does not count, each with the reason. The app's graph panel; in the package a
    source's dot opens its own page instead."""
    counted, left_out = _counted_split(memory, lambda e: e["source_id"] == source_id)
    src = next(s for s in memory["sources"] if s["source_id"] == source_id)

    def item(e: dict, why: str = "") -> str:
        page = f"p. {e['page']}" if e.get("page") and e["source_type"] == "literature" else ""
        return _fact_li(f"{(e['field'] or 'other').replace('_', ' ')}: {_readable(e['value'])}", html.escape(page), why)

    def by_topic(rows: List[dict], why=lambda e: "") -> str:
        return _fact_lists(rows, lambda e: e["topic"] or "", lambda t: _topic_label(t) or "other",
                           lambda e: item(e, why(e)))

    head = f"<p>{html.escape(_citation(src))}</p>" if src["source_type"] == "literature" else ""
    return (f"{head}<p class='muted'>{_count(len(counted), 'fact')} in the knowledge base, in "
            f"{_count(len({e['topic'] for e in counted}), 'topic')}.</p>"
            + (by_topic(counted) if counted else "<p class='muted'>No facts in the knowledge base from this source.</p>")
            + (f"<h2>Not counted ({len(left_out)})</h2><p class='muted'>Not in the knowledge base or the report; "
               f"each says why.</p>{by_topic(left_out, _not_counted_reason)}" if left_out else ""))


def node_facts(memory: dict, kind, key, report_topics: Optional[List[str]] = None) -> Optional[tuple[str, str]]:
    """(title, body HTML) for a dot clicked in the app's graph (#197): a topic's
    facts by field, or a source's by topic. None unless `kind` and `key` name a
    topic or a source of this memory: they come from the browser."""
    if not isinstance(key, str):
        return None
    names = _source_names(memory)
    if kind == "topic" and key in {e["topic"] for e in memory["evidence"]}:
        return _topic_label(key), topic_facts_html(key, memory, names, report_topics is None or key in report_topics)
    if kind == "source" and key in names:
        return names[key], _source_facts_html(key, memory)
    return None


def _topic_page(topic: str, memory: dict, links: Dict[str, str], names: Dict[str, str], in_report: bool,
                report_page: Optional[int] = None) -> str:
    """topics/<topic>.html (#186): one topic's facts, each linking to its passage,
    and to its chapter in report.pdf when it starts on `report_page` (#202)."""
    label = _topic_label(topic)
    return _page(label, f"<h1>{html.escape(label)}</h1>"
                 + topic_facts_html(topic, memory, names, in_report, links, report_page))


def _provenance_page(memory: dict, links: Dict[str, str], has_report: bool,
                     report_topics: Optional[List[str]] = None, topic_links: Optional[Dict[str, str]] = None) -> str:
    """provenance.html (#59, #104): sources -> topics -> the report, offline.

    Drawn by code (no chart library, nothing fetched): an Obsidian-style graph
    with the report in the middle, then the same links as a flow (sources, then
    sections, then the report, thicker with more facts). Below them every section
    opens into its sources and their facts, collapsed by default, so the page also
    works without JavaScript. `report_topics`: the sections the report includes;
    None counts every section as in it."""
    species = memory["build_log"].get("species_name") or memory["build_log"]["universal_id"]
    p = provenance(memory)
    rows, sources = p["rows"], [s for s in p["sources"] if s["facts"]]
    topic_links = topic_links or {}
    head = f"<h1>Provenance · <em>{html.escape(species)}</em></h1>"
    if not rows:
        return _page(f"Provenance · {species}", head + "<p class='muted'>No facts in any section yet.</p>")
    meta = {s["source_id"]: s for s in memory["sources"]}
    names = _source_names(memory)
    kind = {sid: s["source_type"] for sid, s in meta.items()}
    in_report = set(report_topics) if report_topics is not None else {r["topic"] for r in rows}
    mark = {"database": "◆ ", "literature": "¶ "}
    # Sources on the left flow into the sections they support, and those into the report.
    src_w, sec_x, sec_w, rep_x, width, box_h = 330, 470, 260, 860, 1000, 26
    height = max(len(rows), len(sources)) * 34 + 10

    def y(i: int, n: int) -> float:
        return round(5 + (i + 0.5) * (height - 10) / n, 1)

    edges, nodes = [], []
    mid, rep_mid, rep_y = (src_w + sec_x) / 2, (sec_x + sec_w + rep_x) / 2, height / 2
    for i, r in enumerate(rows):
        label = _topic_label(r["topic"])
        for j, s in enumerate(sources):
            n = r["counts"].get(s["source_id"])
            if n:
                ys, yt = y(j, len(sources)), y(i, len(rows))
                edges.append(
                    f'<path class="edge" data-a="t{i}" data-b="s{j}" stroke-width="{1 + 1.6 * math.log2(1 + n):.1f}" '
                    f'marker-end="url(#arrow)" d="M{src_w},{ys} C{mid},{ys} {mid},{yt} {sec_x - 6},{yt}"><title>'
                    f'{html.escape(s["label"])} → {html.escape(label)}: {_count(n, "fact")}</title></path>')
        if r["topic"] in in_report:
            yt = y(i, len(rows))
            edges.append(
                f'<path class="edge to-report" data-a="t{i}" data-b="r" stroke-width="2.5" marker-end="url(#arrow)" '
                f'd="M{sec_x + sec_w},{yt} C{rep_mid},{yt} {rep_mid},{rep_y} {rep_x - 6},{rep_y}"><title>'
                f'{html.escape(label)} → the report</title></path>')
        out = "" if r["topic"] in in_report else " (not in this report)"
        nodes.append(
            f'<g class="node sec" data-node="t{i}" tabindex="0"><title>{html.escape(label)}: {_count(r["total"], "fact")} '
            f'from {_count(r["n_sources"], "source")}{out}</title><rect x="{sec_x}" y="{y(i, len(rows)) - box_h / 2}" '
            f'width="{sec_w}" height="{box_h}" rx="6"/><text x="{sec_x + 10}" y="{y(i, len(rows))}">'
            f'{html.escape(_short(label, 30))} · {r["total"]}</text></g>')
    for j, s in enumerate(sources):
        text = mark.get(kind.get(s["source_id"]), "") + names[s["source_id"]]
        nodes.append(
            f'<g class="node" data-node="s{j}" tabindex="0"><title>{html.escape(s["label"])}: '
            f'{_count(s["facts"], "fact")}</title><rect x="0" y="{y(j, len(sources)) - box_h / 2}" width="{src_w}" '
            f'height="{box_h}" rx="6"/><text x="10" y="{y(j, len(sources))}">{html.escape(_short(text, 40))} · '
            f'{s["facts"]}</text></g>')
    nodes.append(
        f'<g class="node rep" data-node="r" tabindex="0"><title>The report</title><rect x="{rep_x}" '
        f'y="{rep_y - 20}" width="{width - rep_x}" height="40" rx="8"/><text x="{rep_x + 14}" y="{rep_y}">'
        f'Report</text></g>')
    arrow = ('<defs><marker id="arrow" viewBox="0 0 8 8" refX="1" refY="4" markerWidth="8" markerHeight="8" '
             'markerUnits="userSpaceOnUse" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#6A828F"/></marker></defs>')
    svg = (f'<svg class="prov" viewBox="0 0 {width} {height}" role="img" aria-label="Sources feed the report sections, '
           f'which feed the report">{arrow}{"".join(edges)}{"".join(nodes)}</svg>')

    by_pair = defaultdict(list)
    for e in facts(memory):
        by_pair[(e["topic"], e["source_id"])].append(e)
    sections = []
    for i, r in enumerate(rows):
        inner = "".join(
            f"<details><summary>{html.escape(mark.get(kind.get(s['source_id']), '') + s['label'])} · "
            f"{_count(len(by_pair[(r['topic'], s['source_id'])]), 'fact')}</summary><ul>"
            + "".join(f'<li><a href="{html.escape(_fact_target(e, links))}">{html.escape(e["fact_id"])}</a> '
                      f'{html.escape(e["field"] or "")}: {html.escape(_short(_value_text(e["value"]), 200))}</li>'
                      for e in by_pair[(r["topic"], s["source_id"])])
            + "</ul></details>"
            for s in sources if by_pair[(r["topic"], s["source_id"])])
        page = (f' · <a href="{html.escape(topic_links[r["topic"]])}">topic page</a>'
                if r["topic"] in topic_links else "")
        sections.append(f'<details id="t{i}"><summary><strong>{html.escape(_topic_label(r["topic"]))}</strong> · '
                        f'{_count(r["total"], "fact")} from {_count(r["n_sources"], "source")}{page}</summary>{inner}</details>')
    left_out = [s for s in p["sources"] if s["not_reaching"]]
    note = ("<p class='muted'>Listed in the package but not counted (removed by the verifier or dropped): "
            + html.escape("; ".join(f"{s['label']} {s['not_reaching']}" for s in left_out)) + ".</p>"
            if left_out else "")
    body = (head + "<h2>Graph</h2><p>The report sits in the middle. Each topic it covers points into it, and every "
            "paper and database points into the topics it feeds; each sits beside the topic it feeds most. "
            "Ctrl+scroll (or pinch) to zoom, drag to move around. Point at a paper to follow its arrows through the topics to the report; click a paper to "
            "read its highlighted passages, a topic to open its page, or the report to open it.</p>"
            f"{provenance_graph_html(memory, links, report_topics, has_report, topic_links)}"
            "<h2>Flow into the report</h2><p>The same links in rows: sources (left) feed the topics they support "
            "(middle), which make up the report (right). A thicker line means more facts. ◆ marks a database, ¶ a "
            "paper. Point at a box to see only its lines; click a topic to open its facts below.</p>"
            f"{svg}<h2>Facts behind each section</h2><p class='muted'>Every fact id opens the highlighted passage "
            f"or the database reply.</p>{''.join(sections)}{note}"
            f"<script>{_GRAPH_JS}</script>")
    return _page(f"Provenance · {species}", body, extra_css=_GRAPH_CSS)


_HOW_TO_USE = """<h2>How to use this package</h2>
<ol>
<li><strong>Read the report:</strong> {report_step}</li>
<li><strong>Check a statement:</strong> open its topic from <em>Topics</em> in the bar at the top of every page:
every fact behind it is listed with its source, and each opens the passage highlighted in the paper, or the
database reply exactly as GIAS received it. <a href="provenance.html">provenance.html</a> shows the same links
as a graph.</li>
<li><strong>Work with the data:</strong> open <code>data/facts.csv</code> in a spreadsheet and filter
<code>in_knowledge_base</code> = True: those are the facts the knowledge base and the report count.
<code>data/README.txt</code> explains every column.</li>
<li><strong>Share it:</strong> keep the folder together. Links between files are relative, so they work
anywhere once unzipped, without a network. In report.pdf, the &#9656; links open the highlighted passage when the
PDF is opened from this folder.</li>
<li><strong>Explore it in Obsidian</strong> (optional): open this folder as a vault and start at
<code>notes/Report.md</code>. Its graph view shows the papers and databases feeding the topics, and the topics
feeding the report; every fact links to its highlighted passage.</li>
</ol>"""

_HOW_TO_READ = """<h2>How to read this package</h2>
<ul>
<li><strong>A fact</strong> is one database record or one passage from a paper, with a stable id (F-…).</li>
<li><strong>Status.</strong> <em>kept</em>: passed GIAS's checks. A kept paper passage counts only if the user
merged that paper and left the passage ticked. <em>removed</em>: a paper passage the verifier rejected.
<em>dropped</em>: a database record that is empty, a duplicate or a code default. Removed and dropped facts are
listed so nothing is hidden; <code>in_knowledge_base</code> in data/facts.csv says which facts count.</li>
<li><strong>Highlights.</strong> Each passage is coloured by its topic, striped when several topics share it;
its topic's tag sits in the left margin and opens the topic's page (the colours are per paper, see its legend). Faded: not used (unticked, or its paper was never merged). Faded and struck
through in red: removed by the verifier. Code places them from stored character positions; it never searches the
text again.</li>
<li><strong>Licences.</strong> GIAS does not yet know the licence of a paper, so {licence}</li>
</ul>
<table>{folders}</table>"""

# (path in the package, what it holds): the folder guide lists those present.
_FOLDER_GUIDE = [
    ("report.pdf", '<a href="report.pdf">report.pdf</a>', "the report this package was built with"),
    ("provenance.html", '<a href="provenance.html">provenance.html</a>',
     "which sources each report section rests on, as a diagram, down to every fact"),
    (_TOPICS, f"{_TOPICS}/", "one page per topic: the sources that feed it and its facts, each linked to its passage"),
    (_PAPERS, f"{_PAPERS}/", "each paper, its extracted passages highlighted (.html), and as markdown (.md)"),
    (_DATABASES, f"{_DATABASES}/", "the database replies as received, with their timestamps"),
    (_UPLOADS, f"{_UPLOADS}/", "the PDFs the user uploaded"),
    (_DATA, f"{_DATA}/", "the same facts for software: CSV, JSON lines and one SQLite database (see data/README.txt)"),
    (_NOTES, f"{_NOTES}/", "linked notes for Obsidian: the report, each topic and each database (start at notes/Report.md)"),
]


def _start_here(memory: dict, links: Dict[str, str], files: set, full_text: bool,
                topic_links: Optional[Dict[str, str]] = None) -> str:
    """`files`: every path already in the package, from the package folder;
    `topic_links`: each topic's page (#186)."""
    topic_links = topic_links or {}

    def topic_cell(topic: str) -> str:
        name = html.escape(topic)
        return f'<a href="{html.escape(topic_links[topic])}">{name}</a>' if topic in topic_links else name

    has_report = "report.pdf" in files
    folders = "".join(f"<tr><td>{label}</td><td>{what}</td></tr>" for path, label, what in _FOLDER_GUIDE
                      if any(f == path or f.startswith(path + "/") for f in files))
    numbers = key_numbers(memory)
    species = memory["build_log"].get("species_name") or memory["build_log"]["universal_id"]
    labels = source_labels(memory)
    rows = []
    for e in memory["evidence"]:
        if e["field_kind"] not in FACT_KINDS:
            continue
        target = _fact_target(e, links)
        rows.append(
            f'<tr id="{html.escape(e["fact_id"])}"><td><a href="{html.escape(target)}">{html.escape(e["fact_id"])}</a></td>'
            f"<td>{'◆ database' if e['source_type'] == 'database' else '¶ paper'}</td>"
            f"<td>{html.escape(labels.get(e['source_id'], e['source_id']))}</td>"
            f"<td>{topic_cell(e['topic'])}{' + ' + html.escape(', '.join(e['tags'])) if e['tags'] else ''}</td>"
            f"<td>{html.escape(e['status'])}</td><td>{html.escape(_value_text(e['value'])[:300])}</td></tr>")
    sources = "".join(
        f"<li><a href='{html.escape(links.get(s['source_id'], ''))}'>{html.escape(labels[s['source_id']])}</a>"
        f" <span class='muted'>{html.escape(s['source_id'])} · {_count(s.get('n_facts', 0), 'fact')}</span></li>"
        for s in memory["sources"])
    report = (('<a class="report" href="report.pdf">Open the report (PDF)</a> ' if has_report else "")
              + '<a class="report" href="provenance.html">Open the provenance diagram</a>')
    report_step = ('<a href="report.pdf">report.pdf</a>; every statement in it comes from the facts listed here.'
                   if has_report else "no report in this package; the facts below are what one would rest on.")
    licence = ("this package holds the full text of every paper, by the user's choice, for their own use."
               if full_text else "the full text is included only for papers the user uploaded; for the others "
               "the package holds the citation, DOI, page and the extracted passages.")
    body = (f"<h1>Evidence package · <em>{html.escape(species)}</em></h1>"
            f"<p class='muted'>Built by GIAS on {html.escape(memory['build_log'].get('built_at', '')[:10])}. "
            f"Every fact behind the report, with the source it came from.</p>{report}"
            f"<p>{numbers['facts']} facts: {numbers['database_facts']} from {numbers['databases']} databases and "
            f"{numbers['paper_facts']} from {numbers['papers']} papers. Also listed, marked: "
            f"{numbers['passages_removed']} paper passages removed by the verifier and {numbers['not_facts']} "
            f"database records that are metadata or empty.</p>"
            + _HOW_TO_USE.format(report_step=report_step)
            + _HOW_TO_READ.format(licence=licence, folders=folders)
            + (f"<h2>Topics</h2><ul>" + "".join(
                f'<li><a href="{html.escape(path)}">{html.escape(_topic_label(t))}</a></li>'
                for t, path in sorted(topic_links.items(), key=lambda kv: _topic_label(kv[0]))) + "</ul>"
               if topic_links else "")
            + f"<h2>Which sources each report section rests on</h2>{_provenance_table(memory)}"
            f"<h2>Sources</h2><ul>{sources}</ul><h2>Facts</h2>"
            f"<div class='wide'><table><tr><th>Fact</th><th>Type</th><th>Source</th><th>Topic</th><th>Status</th>"
            f"<th>Value</th></tr>{''.join(rows)}</table></div>")
    return _page(f"Evidence package · {species}", body)


_README = """GIAS evidence package: {species}

Unzip first (links only work between unzipped files), then open START_HERE.html.
"""

_DATA_README = """GIAS evidence package: the data layer
=====================================

The facts behind START_HERE.html, for spreadsheets and software.
Start with facts.csv: one row per fact.

QUICK START
  Open facts.csv in a spreadsheet. Filter in_knowledge_base = True: those are
  the facts the knowledge base and the report count. Sort by topic to read
  them section by section. Each row's source column says where it came from;
  START_HERE.html links every fact_id to its passage or database reply.

FILES
  facts.csv           one row per database record or paper passage (open this first)
  facts.jsonl         the same rows, one JSON object per line
  observations.csv    typed rows built from facts by code (where, when, how,
                      what impact), each pointing back to the facts it came from
  observations.jsonl  the same, one JSON object per line
  sources.json        every source: citation, DOI or URL, retrieval time, and its
                      file in the package ("file", relative to the package folder)
  evidence.sqlite     all of the above in one database, linked by ids
  build_log.json      when the fact memory was built, and from which inputs
  run_log.jsonl       per database and name searched: data found, no data, or error

FACTS.CSV COLUMNS
  (In the CSV a list of names reads "a; b"; records are JSON. The .jsonl files keep real JSON.)
  fact_id           stable id (F-...); START_HERE.html and the paper pages use it as an anchor
  topic              the report section the fact counts under
  field              what the value describes, e.g. present_in_countries, impact_on_sectors
  value              the value as the source gave it (lists and records as JSON)
  source             the source's readable name
  source_type        database, or literature (a paper)
  status             kept: passed GIAS's checks
                     removed: a paper passage the verifier rejected
                     dropped: a database record that is empty, a duplicate or a code default
  in_knowledge_base  True when the knowledge base and the report count this fact. A kept
                     paper passage counts only once the user merged the paper and left it ticked.
  drop_reason        why a row was removed or dropped
  quote              papers: the exact passage, copied from the paper by code
  page               papers: the page the passage is on
  locator            where in the source: "page 2, chars 11422-11817" in a paper,
                     "GBIF/<name>.json#/<path>" in a database reply
  tags               other report sections the fact also appears in
  entity_tags        what the fact names, e.g. water_system (a sea, river or lake)
  field_kind         content or listing: a fact. housekeeping, record_metadata,
                     raw_duplicate, derived, code_default, map_layer: not a fact
  found_by_names     databases: the species name(s) that found the record (accepted name or synonym)
  method             direct_mapping: a database field read by code
                     tool_call_extraction: found in a paper by the AI, checked by the verifier
                     figure_reader: read from a figure, approved by the user
  reasoning          papers: the extraction's note on why the passage answers the field
  db                 databases: the database's name
  source_id          the source's id; joins sources.json and the sqlite sources table
  char_start         papers: where the quote starts in the paper text (used for highlights)
  char_end           papers: where it ends

OBSERVATIONS.CSV COLUMNS
  obs_id             stable id
  kind               occurrence, introduction_event, pathway, impact, listing,
                     habitat, threat or measure
  source_type, source_id, method   as in facts.csv
  fact_ids           the facts this row was built from
  slots              the typed values, as JSON; e.g. an introduction_event has
                     origin, to_country, to_place, to_sea, year_from, year_to

EVIDENCE.SQLITE
  Tables, linked by ids: sources -> raw_replies (the database reply JSON),
  facts -> sources, observations -> observation_facts -> facts. Open it in
  DB Browser for SQLite, R, Python or DuckDB. Every introduction with its source:
    SELECT o.slots, s.label, f.locator FROM observations o
    JOIN observation_facts l USING (obs_id) JOIN facts f USING (fact_id)
    JOIN sources s ON s.source_id = f.source_id
    WHERE o.kind = 'introduction_event';
"""


_SCHEMA = """
CREATE TABLE sources (
    source_id    TEXT PRIMARY KEY,
    source_type  TEXT NOT NULL,      -- database | literature
    label        TEXT,
    db           TEXT,
    url          TEXT,
    doi          TEXT,
    year         INTEGER,
    retrieved_at TEXT,
    file         TEXT,               -- path inside the package
    n_facts      INTEGER,
    data         TEXT NOT NULL       -- the full source record (JSON)
);
CREATE TABLE raw_replies (           -- one per database source: the API reply as received
    source_id TEXT PRIMARY KEY REFERENCES sources (source_id),
    file      TEXT NOT NULL,
    body      TEXT NOT NULL          -- JSON; query it with json_extract
);
CREATE TABLE facts (
    fact_id     TEXT PRIMARY KEY,
    source_id   TEXT NOT NULL REFERENCES sources (source_id),
    {fact_columns}
);
CREATE TABLE observations (
    obs_id      TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    source_id   TEXT REFERENCES sources (source_id),
    source_type TEXT,
    method      TEXT,
    slots       TEXT                 -- JSON
);
CREATE TABLE observation_facts (
    obs_id  TEXT NOT NULL REFERENCES observations (obs_id),
    fact_id TEXT NOT NULL REFERENCES facts (fact_id),
    PRIMARY KEY (obs_id, fact_id)
);
CREATE INDEX facts_source ON facts (source_id);
CREATE INDEX observation_facts_fact ON observation_facts (fact_id);
"""


def _cell(value):
    """SQLite value: lists and dicts as JSON text, everything else as is."""
    return json.dumps(value, ensure_ascii=False, default=str) if isinstance(value, (dict, list)) else value


def _sqlite_bytes(memory: dict, fact_rows: List[dict], sources: List[dict], raw_bodies: Dict[str, tuple]) -> bytes:
    """evidence.sqlite (#95): the package's sources, raw replies, facts and observations,
    linked by their ids. `fact_rows` are the exported facts (_export_facts); `sources`
    carry package paths; raw_bodies maps a database source_id to (package path, reply text)."""
    fact_columns = [c for c in _FACT_COLUMNS if c not in ("fact_id", "source_id")]
    con = sqlite3.connect(":memory:")
    try:
        con.executescript(_SCHEMA.replace("{fact_columns}", ",\n    ".join(fact_columns)))
        con.executemany(
            "INSERT INTO sources VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(s["source_id"], s["source_type"], s.get("label"), s.get("db"), s.get("url"), s.get("doi"),
              s.get("year"), s.get("retrieved_at"), s.get("file"), s.get("n_facts"), _cell(s)) for s in sources])
        con.executemany("INSERT INTO raw_replies VALUES (?,?,?)",
                        [(sid, path, body) for sid, (path, body) in raw_bodies.items()])
        con.executemany(
            f"INSERT INTO facts VALUES ({','.join('?' * (len(fact_columns) + 2))})",
            [(e["fact_id"], e["source_id"], *(_cell(e.get(c)) for c in fact_columns)) for e in fact_rows])
        con.executemany("INSERT INTO observations VALUES (?,?,?,?,?,?)",
                        [(o["obs_id"], o["kind"], o.get("source_id"), o.get("source_type"), o.get("method"),
                          _cell(o.get("slots"))) for o in memory["observations"]])
        con.executemany("INSERT OR IGNORE INTO observation_facts VALUES (?,?)",
                        [(o["obs_id"], fid) for o in memory["observations"] for fid in o.get("fact_ids") or []])
        con.commit()
        return con.serialize()
    finally:
        con.close()


def build_package(workspace: Path, universal_id: str, out_path: Path, report_pdf: Optional[Path] = None,
                  full_text: bool = False, report_topics: Optional[List[str]] = None,
                  report_pages: Optional[Dict[str, int]] = None) -> Path:
    """Write the evidence package zip to out_path and return it. Everything sits
    in one folder named after the zip (out_path.stem). `report_topics`: the
    sections the report includes, so the graph points only those at the report.
    `report_pages`: {topic: page its chapter starts on}, so each topic page links
    to its chapter in report.pdf (#202)."""
    workspace = Path(workspace)
    memory = load_memory(workspace, universal_id)
    markdown = paper_markdown(workspace, universal_id)
    links = source_files(memory)  # source_id -> its file, relative to the package folder
    raw_bodies: Dict[str, tuple] = {}
    pages = paper_pages(memory)
    root = out_path.stem
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # A unique temp file: two tabs building the same package never write one file.
    fd, tmp = tempfile.mkstemp(dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".tmp")
    os.close(fd)
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        def put(path: str, data) -> None:
            z.writestr(f"{root}/{path}", data)

        has_report = bool(report_pdf) and Path(report_pdf).is_file()
        topic_links = {t: f"{path}.html" for t, path in topic_pages(memory).items()}
        names = _source_names(memory)
        menus = (sorted(((_topic_label(t), path) for t, path in topic_links.items())),
                 sorted((names.get(sid, sid), f"{path}.html") for sid, path in pages.items()))

        def put_page(path: str, page_html: str) -> None:
            """An HTML page, with the link bar at its top (#186)."""
            bar = _nav("../" * path.count("/"), has_report, *menus)
            put(path, page_html.replace("<body>", "<body>" + bar, 1))

        raw_dir = workspace / "raw_api_data" / universal_id
        paper_md: Dict[str, str] = {}  # written once the notes know which topics each paper feeds
        for src in memory["sources"]:
            if src["source_type"] == "database":
                rel = src["file"].split(f"{universal_id}/", 1)[1]
                if (raw_dir / rel).is_file():
                    z.write(raw_dir / rel, f"{root}/{_DATABASES}/{rel}")
                    raw_bodies[src["source_id"]] = (f"{_DATABASES}/{rel}",
                                                    (raw_dir / rel).read_text(encoding="utf-8"))
                continue
            # Named after the paper's title (#105 gives uploads their real one).
            page = pages[src["source_id"]]
            passages = [e for e in memory["evidence"] if e["source_id"] == src["source_id"]]
            page_html, paper_md[src["source_id"]] = _paper_files(src, passages, markdown.get(src["local_id"]),
                                                                 full_text, topic_links)
            put_page(f"{page}.html", page_html)
            pdf = workspace / "research_pdfs" / f"{src['local_id']}.pdf"
            if src.get("user_upload") and pdf.is_file():
                z.write(pdf, f"{root}/{_UPLOADS}/{_slug(src.get('upload_name') or src['local_id'])}")
        if has_report:
            z.write(report_pdf, f"{root}/report.pdf")
        notes, feeds = _obsidian_notes(memory, links, report_topics, has_report)
        for path, text in notes.items():
            put(path, text)
        for sid, text in paper_md.items():
            title, rest = text.split("\n", 1)
            put(f"{pages[sid]}.md", f"{title}\n\n{feeds.get(sid, '')}\n{rest}")
        put_page("provenance.html", _provenance_page(memory, links, has_report, report_topics, topic_links))
        for topic, path in topic_links.items():
            put_page(path, _topic_page(topic, memory, links, names,
                                       report_topics is None or topic in report_topics,
                                       (report_pages or {}).get(topic) if has_report else None))
        species = memory["build_log"].get("species_name") or universal_id
        put("README.txt", _README.format(species=species))
        put(f"{_DATA}/README.txt", _DATA_README)
        fact_rows = _export_facts(memory)
        put(f"{_DATA}/facts.jsonl", "".join(json.dumps(e, ensure_ascii=False, default=str) + "\n"
                                           for e in fact_rows))
        put(f"{_DATA}/facts.csv", _csv(fact_rows, _FACT_COLUMNS))
        put(f"{_DATA}/observations.jsonl", "".join(json.dumps(o, ensure_ascii=False) + "\n"
                                                  for o in memory["observations"]))
        put(f"{_DATA}/observations.csv", _csv(memory["observations"], _OBS_COLUMNS))
        # In the package a source's file is where it sits in the zip, not in the workspace.
        sources = [{**s, "file": links.get(s["source_id"])} for s in memory["sources"]]
        put(f"{_DATA}/sources.json", json.dumps(sources, indent=2, ensure_ascii=False))
        put(f"{_DATA}/evidence.sqlite", _sqlite_bytes(memory, fact_rows, sources, raw_bodies))
        put(f"{_DATA}/build_log.json", json.dumps(memory["build_log"], indent=2, ensure_ascii=False))
        if memory["runlog"]:
            put(f"{_DATA}/run_log.jsonl", "".join(json.dumps(r) + "\n" for r in memory["runlog"]))
        # Last, so its folder guide lists only what the package holds.
        files = {n.removeprefix(f"{root}/") for n in z.namelist()}
        put_page("START_HERE.html", _start_here(memory, links, files, full_text, topic_links))
    os.chmod(tmp, 0o644)
    os.replace(tmp, out_path)
    return out_path

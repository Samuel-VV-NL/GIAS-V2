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
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from core.fact_memory.field_kinds import FACT_KINDS
from core.fact_memory.store import load_memory, paper_markdown
from core.fact_memory.views import facts, key_numbers, provenance, source_labels
from core.registries.topic_registry import StandardTopicRegistry

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")

_PAPERS, _DATABASES, _UPLOADS, _DATA = "sources/papers", "sources/databases", "sources/uploads", "data"


def _slug(source_id: str) -> str:
    return _SAFE.sub("_", source_id).strip("._")[:80] or "source"


def _unique(name: str, used: set) -> str:
    """`name`, or name_2, name_3… when two papers share a title."""
    candidate, n = name, 2
    while candidate in used:
        candidate, n = f"{name}_{n}", n + 1
    used.add(candidate)
    return candidate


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


def highlight_html(text: str, spans: List[dict]) -> str:
    """The text, escaped, with <mark> segments for the spans (start, end, fact_id, status).

    Each fact gets an anchor at its start so `#F-...` links land on it.
    """
    bounds = sorted({0, len(text)} | {s["start"] for s in spans} | {s["end"] for s in spans})
    starts: Dict[int, List[str]] = {}
    for s in spans:
        starts.setdefault(s["start"], []).append(s["fact_id"])
    out = []
    for a, b in zip(bounds, bounds[1:]):
        out.extend(f'<span id="{html.escape(fid)}"></span>' for fid in starts.get(a, []))
        segment = html.escape(text[a:b])
        covering = [s for s in spans if s["start"] <= a and s["end"] >= b]
        if covering:
            ids = " ".join(s["fact_id"] for s in covering)
            removed = all(s["status"] != "kept" for s in covering)
            cls = ' class="removed"' if removed else ""
            out.append(f'<mark{cls} title="{html.escape(ids)}" data-facts="{html.escape(ids)}">{segment}</mark>')
        else:
            out.append(segment)
    return "".join(out)


_PAGE_CSS = """body{font-family:system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;color:#102A38}
pre{white-space:pre-wrap;font-family:inherit;line-height:1.5}mark{background:#CFEAF0}
mark.removed{background:#F6DEDB}table{border-collapse:collapse;width:100%;font-size:.85rem}
td,th{border:1px solid #DBE6EA;padding:.3rem .4rem;vertical-align:top;text-align:left}
.muted{color:#6A828F}.wide{overflow-x:auto}.num{text-align:right}
.report{display:inline-block;margin:.5rem 0 1rem;padding:.5rem 1rem;border-radius:6px;background:#102A38;color:#fff;
text-decoration:none}"""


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


def _paper_files(src: dict, passages: List[dict], markdown: Optional[str], full_text: bool):
    """(html, md) for one paper: full text with highlights when allowed, else passages only."""
    include_full = bool(markdown) and (full_text or src.get("user_upload"))
    head = (f"<h1>{html.escape(src.get('label') or src['source_id'])}</h1>"
            f"<p class='muted'>{html.escape(_citation(src))}</p>")
    if src.get("user_upload"):
        head += "<p class='muted'>Provided by the user (upload).</p>"
    md_lines = [f"# {src.get('label') or src['source_id']}", "", _citation(src), ""]
    if include_full:
        spans = [{"start": p["char_start"], "end": p["char_end"], "fact_id": p["fact_id"], "status": p["status"]}
                 for p in passages if p.get("char_start") is not None]
        body = head + f"<pre>{highlight_html(markdown, spans)}</pre>"
        md_lines += [markdown, ""]
    else:
        body = head + ("<p class='muted'>Full text not included (licence unknown). "
                       "Extracted passages, with page:</p>")
    unplaced = [p for p in passages if not include_full or p.get("char_start") is None]
    for p in unplaced:
        cls = "" if p["status"] == "kept" else ' class="removed"'
        body += (f'<p id="{html.escape(p["fact_id"])}"><mark{cls}>{html.escape(_passage_text(p))}</mark>'
                 f' <span class="muted">— page {p.get("page")}, {p["topic"]}, {p["status"]}</span></p>')
    md_lines += ["## Highlights", ""]
    for p in passages:
        quote = _passage_text(p).replace("\n", " ")
        md_lines += [f"> {quote}", f"> — page {p.get('page')}, {p['topic']}, {p['status']} ^{p['fact_id']}", ""]
    return _page(src.get("label") or src["source_id"], body), "\n".join(md_lines)


def _provenance_table(memory: dict) -> str:
    """The section x source table (#59) as plain HTML. The Shiny page draws the
    same view (insights.provenance_ui); core cannot import Shiny code."""
    p = provenance(memory)
    if not p["rows"]:
        return "<p class='muted'>No facts in any section yet.</p>"
    sources = [s for s in p["sources"] if s["facts"]]
    head = "".join(f"<th>{html.escape(s['label'])}</th>" for s in sources)
    rows = "".join(
        f"<tr><th>{html.escape(_topic_label(r['topic']))}</th>"
        + "".join(f"<td class='num'>{r['counts'].get(s['source_id'], '')}</td>" for s in sources)
        + f"<td class='num'><strong>{r['total']}</strong></td></tr>"
        for r in p["rows"])
    note = (f"<p class='muted'>Sections resting on one source: "
            f"{html.escape(', '.join(_topic_label(t) for t in p['single_source_sections']))}.</p>"
            if p["single_source_sections"] else "")
    return (f"<div class='wide'><table><tr><th>Section</th>{head}<th>Total</th></tr>{rows}</table></div>{note}")


_GRAPH_CSS = """svg{width:100%;height:auto;font:13px system-ui,sans-serif}
.node{cursor:pointer;outline:none}.node rect{fill:#F4F8F9;stroke:#93A7B1}.node.sec rect{fill:#E6F1F4;stroke:#102A38}
.node text{fill:#102A38;dominant-baseline:middle}.edge{fill:none;stroke:#6A828F;stroke-opacity:.45}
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


_NET_CSS = """svg.net{border:1px solid #DBE6EA;border-radius:8px;background:#FBFDFD;touch-action:none;cursor:grab;user-select:none;-webkit-user-select:none}
.gnode{cursor:pointer;outline:none}.gnode circle{stroke:#fff;stroke-width:1.5}.gnode text{font-size:11px;
fill:#3C5867;text-anchor:middle;pointer-events:none}.g-topic circle{fill:#102A38}.g-topic text{font-weight:600;
fill:#102A38}.g-literature circle{fill:#C2703D}.g-database circle{fill:#0E7C86}
.link{stroke:#93A7B1;stroke-opacity:.55}svg.net.focus .link{stroke-opacity:.08}svg.net.focus .link.on{stroke-opacity:.9;
stroke:#102A38}svg.net.focus .gnode{opacity:.25}svg.net.focus .gnode.on{opacity:1}
.legend span{display:inline-block;width:.7rem;height:.7rem;border-radius:50%;margin:0 .3rem 0 .9rem;vertical-align:-1px}"""

# An Obsidian-style graph: dots pushed apart, lines pulling linked dots together,
# settling in a second or two. Drag a dot, scroll to zoom, drag the background to
# pan; hover lights a dot's neighbours; click opens a paper or a section's facts.
# Positions start from the layout code wrote, so the page reads without JS too.
# Reads ids from data attributes only, never writes HTML.
_NET_JS = """(()=>{const svg=document.querySelector('svg.net');if(!svg)return;
const vb=svg.viewBox.baseVal,W=vb.width,H=vb.height;
const nodes=[...svg.querySelectorAll('.gnode')].map(g=>({g,id:g.dataset.id,x:+g.dataset.x,y:+g.dataset.y,r:+g.dataset.r,vx:0,vy:0}));
const by=Object.fromEntries(nodes.map(n=>[n.id,n]));
const links=[...svg.querySelectorAll('.link')].map(l=>({l,a:by[l.dataset.a],b:by[l.dataset.b]}));
let heat=1,running=false,drag=null,moved=false,pan=null;
function draw(){nodes.forEach(n=>n.g.setAttribute('transform','translate('+n.x.toFixed(1)+','+n.y.toFixed(1)+')'));
 links.forEach(k=>{k.l.setAttribute('x1',k.a.x);k.l.setAttribute('y1',k.a.y);k.l.setAttribute('x2',k.b.x);k.l.setAttribute('y2',k.b.y);});}
function tick(){nodes.forEach(a=>nodes.forEach(b=>{if(a===b)return;const dx=a.x-b.x,dy=a.y-b.y,d=Math.hypot(dx,dy)||.1,
  gap=a.r+b.r+34,f=7000/(d*d)+(d<gap?(gap-d)*.25:0);a.vx+=dx/d*f;a.vy+=dy/d*f;}));
 links.forEach(k=>{const dx=k.b.x-k.a.x,dy=k.b.y-k.a.y,d=Math.hypot(dx,dy)||.1,f=(d-200)*.012;
  k.a.vx+=dx/d*f;k.a.vy+=dy/d*f;k.b.vx-=dx/d*f;k.b.vy-=dy/d*f;});
 nodes.forEach(n=>{n.vx+=(W/2-n.x)*.002;n.vy+=(H/2-n.y)*.002;if(n!==drag){n.x+=n.vx*heat;n.y+=n.vy*heat;}n.vx*=.55;n.vy*=.55;});
 draw();heat*=.98;if(heat>.02)requestAnimationFrame(tick);else running=false;}
function warm(h){heat=Math.max(heat,h);if(!running){running=true;requestAnimationFrame(tick);}}
function pt(e){const p=svg.createSVGPoint();p.x=e.clientX;p.y=e.clientY;return p.matrixTransform(svg.getScreenCTM().inverse());}
function clear(){svg.classList.remove('focus');svg.querySelectorAll('.on').forEach(x=>x.classList.remove('on'));}
function show(n){clear();svg.classList.add('focus');n.g.classList.add('on');
 links.forEach(k=>{if(k.a===n||k.b===n){k.l.classList.add('on');k.a.g.classList.add('on');k.b.g.classList.add('on');}});}
function open(n){const h=n.g.dataset.href;if(!h)return;if(h[0]==='#'){const d=document.getElementById(h.slice(1));
 if(d){d.open=true;d.scrollIntoView({behavior:'smooth'});}}else window.location.href=h;}
nodes.forEach(n=>{n.g.addEventListener('pointerdown',e=>{e.stopPropagation();e.preventDefault();drag=n;moved=false;svg.setPointerCapture(e.pointerId);});
 n.g.addEventListener('mouseenter',()=>{if(!drag)show(n);});n.g.addEventListener('mouseleave',()=>{if(!drag)clear();});
 n.g.addEventListener('focus',()=>show(n));n.g.addEventListener('blur',clear);
 n.g.addEventListener('keydown',e=>{if(e.key==='Enter')open(n);});});
svg.addEventListener('pointerdown',e=>{e.preventDefault();pan={x:e.clientX,y:e.clientY,vx:vb.x,vy:vb.y};svg.setPointerCapture(e.pointerId);});
svg.addEventListener('pointermove',e=>{if(drag){const p=pt(e);drag.x=p.x;drag.y=p.y;moved=true;warm(.3);}
 else if(pan){const s=vb.width/svg.clientWidth;vb.x=pan.vx-(e.clientX-pan.x)*s;vb.y=pan.vy-(e.clientY-pan.y)*s;}});
svg.addEventListener('pointerup',()=>{if(drag&&!moved)open(drag);drag=null;pan=null;});
svg.addEventListener('wheel',e=>{e.preventDefault();const p=pt(e),k=e.deltaY>0?1.12:1/1.12;
 vb.x=p.x-(p.x-vb.x)*k;vb.y=p.y-(p.y-vb.y)*k;vb.width*=k;vb.height*=k;},{passive:false});
warm(1);})();"""


def _network_svg(rows: List[dict], sources: List[dict], kind: Dict[str, str], links: Dict[str, str]) -> str:
    """The graph's SVG: one dot per section and per source (bigger with more facts),
    one line per source-section pair. Sections start on an inner ring and sources
    on an outer one; the page's script then lets the layout settle."""
    width, height = 900, 640
    cx, cy = width / 2, height / 2

    def ring(i: int, n: int, radius: float) -> tuple:
        angle = 2 * math.pi * i / max(n, 1) - math.pi / 2
        return round(cx + radius * math.cos(angle), 1), round(cy + radius * math.sin(angle), 1)

    dots, lines, pos = [], [], {}
    for i, r in enumerate(rows):
        pos[f"t{i}"] = ring(i, len(rows), 120)
    for j, _ in enumerate(sources):
        pos[f"s{j}"] = ring(j, len(sources), 270)
    for i, r in enumerate(rows):
        for j, s in enumerate(sources):
            n = r["counts"].get(s["source_id"])
            if n:
                (x1, y1), (x2, y2) = pos[f"s{j}"], pos[f"t{i}"]
                lines.append(f'<line class="link" data-a="s{j}" data-b="t{i}" x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" '
                             f'stroke-width="{1 + math.log2(1 + n):.1f}"><title>{html.escape(s["label"])} → '
                             f'{html.escape(_topic_label(r["topic"]))}: {_count(n, "fact")}</title></line>')

    def dot(node_id: str, cls: str, label: str, n_facts: int, href: str) -> str:
        x, y = pos[node_id]
        radius = round(5 + 2.2 * math.sqrt(n_facts), 1)
        return (f'<g class="gnode {cls}" data-id="{node_id}" data-x="{x}" data-y="{y}" data-r="{radius}" '
                f'data-href="{html.escape(href)}" '
                f'tabindex="0" transform="translate({x},{y})"><title>{html.escape(label)}: {_count(n_facts, "fact")}'
                f'</title><circle r="{radius}"/><text y="{radius + 12}">{html.escape(_short(label, 28))}</text></g>')

    for i, r in enumerate(rows):
        dots.append(dot(f"t{i}", "g-topic", _topic_label(r["topic"]), r["total"], f"#t{i}"))
    for j, s in enumerate(sources):
        dots.append(dot(f"s{j}", f"g-{kind.get(s['source_id'], 'database')}", s["label"], s["facts"],
                        links.get(s["source_id"], "")))
    return (f'<svg class="net" viewBox="0 0 {width} {height}" role="img" aria-label="Graph of sources and report '
            f'sections">{"".join(lines)}{"".join(dots)}</svg>')


def _count(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _short(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def _fact_target(e: dict, links: Dict[str, str]) -> str:
    """Where a fact id links: its highlighted passage, or the database reply it came from."""
    link = links.get(e["source_id"], "")
    return f"{link}#{e['fact_id']}" if e["source_type"] == "literature" else link


def _provenance_page(memory: dict, links: Dict[str, str], has_report: bool) -> str:
    """provenance.html (#59, #104): sources -> report sections -> facts, offline.

    Drawn by code (no chart library, nothing fetched): an Obsidian-style graph of
    sources and sections, then the same links as a flow (sources left, sections
    right, thicker with more facts). Below them every section opens into its
    sources and their facts, collapsed by default, so the page also works
    without JavaScript."""
    species = memory["build_log"].get("species_name") or memory["build_log"]["universal_id"]
    p = provenance(memory)
    rows, sources = p["rows"], [s for s in p["sources"] if s["facts"]]
    head = (f"<h1>Provenance · <em>{html.escape(species)}</em></h1>"
            "<p><a href='START_HERE.html'>← START_HERE</a>"
            f"{' · <a href=\"report.pdf\">report (PDF)</a>' if has_report else ''}</p>")
    if not rows:
        return _page(f"Provenance · {species}", head + "<p class='muted'>No facts in any section yet.</p>")
    kind = {s["source_id"]: s["source_type"] for s in memory["sources"]}
    mark = {"database": "◆ ", "literature": "¶ "}
    # Sources on the left flow into the sections they support, on the right.
    src_w, sec_x, width, box_h = 360, 660, 960, 26
    height = max(len(rows), len(sources)) * 34 + 10

    def y(i: int, n: int) -> float:
        return round(5 + (i + 0.5) * (height - 10) / n, 1)

    edges, nodes = [], []
    mid = (src_w + sec_x) / 2
    for i, r in enumerate(rows):
        for j, s in enumerate(sources):
            n = r["counts"].get(s["source_id"])
            if n:
                ys, yt = y(j, len(sources)), y(i, len(rows))
                edges.append(
                    f'<path class="edge" data-a="t{i}" data-b="s{j}" stroke-width="{1 + 1.6 * math.log2(1 + n):.1f}" '
                    f'marker-end="url(#arrow)" d="M{src_w},{ys} C{mid},{ys} {mid},{yt} {sec_x - 6},{yt}"><title>'
                    f'{html.escape(s["label"])} → {html.escape(_topic_label(r["topic"]))}: {_count(n, "fact")}</title></path>')
        label = _topic_label(r["topic"])
        nodes.append(
            f'<g class="node sec" data-node="t{i}" tabindex="0"><title>{html.escape(label)}: {_count(r["total"], "fact")} '
            f'from {_count(r["n_sources"], "source")}</title><rect x="{sec_x}" y="{y(i, len(rows)) - box_h / 2}" '
            f'width="{width - sec_x}" height="{box_h}" rx="6"/><text x="{sec_x + 10}" y="{y(i, len(rows))}">'
            f'{html.escape(_short(label, 32))} · {r["total"]}</text></g>')
    for j, s in enumerate(sources):
        text = mark.get(kind.get(s["source_id"]), "") + s["label"]
        nodes.append(
            f'<g class="node" data-node="s{j}" tabindex="0"><title>{html.escape(text)}: {_count(s["facts"], "fact")}</title>'
            f'<rect x="0" y="{y(j, len(sources)) - box_h / 2}" width="{src_w}" height="{box_h}" rx="6"/>'
            f'<text x="10" y="{y(j, len(sources))}">{html.escape(_short(text, 44))} · {s["facts"]}</text></g>')
    arrow = ('<defs><marker id="arrow" viewBox="0 0 8 8" refX="1" refY="4" markerWidth="8" markerHeight="8" '
             'markerUnits="userSpaceOnUse" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#6A828F"/></marker></defs>')
    svg = (f'<svg class="prov" viewBox="0 0 {width} {height}" role="img" aria-label="Sources and the report sections '
           f'they support">{arrow}{"".join(edges)}{"".join(nodes)}</svg>')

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
        sections.append(f'<details id="t{i}"><summary><strong>{html.escape(_topic_label(r["topic"]))}</strong> · '
                        f'{_count(r["total"], "fact")} from {_count(r["n_sources"], "source")}</summary>{inner}</details>')
    left_out = [s for s in p["sources"] if s["not_reaching"]]
    note = ("<p class='muted'>Listed in the package but not counted (removed by the verifier or dropped): "
            + html.escape("; ".join(f"{s['label']} {s['not_reaching']}" for s in left_out)) + ".</p>"
            if left_out else "")
    legend = ("<p class='legend muted'><span style='background:#C2703D'></span>paper"
              "<span style='background:#0E7C86'></span>database<span style='background:#102A38'></span>report section"
              " · a bigger dot holds more facts</p>")
    body = (head + "<h2>Graph</h2><p>Every paper, database and report section as a dot; a line joins a source to "
            "each section it feeds. Drag a dot, scroll to zoom, drag the background to move around. Point at a dot "
            "to light up its neighbours; click a paper to read its highlighted passages, or a section to list its "
            f"facts below.</p>{legend}{_network_svg(rows, sources, kind, links)}"
            "<h2>Flow into each section</h2><p>The same links in rows. Each line runs from a source (left) to a "
            "section it supports (right); a thicker line means more facts. ◆ marks a database, ¶ a paper. Point at "
            "a box to see only its lines; click a section to open its facts below.</p>"
            f"{svg}<h2>Facts behind each section</h2><p class='muted'>Every fact id opens the highlighted passage "
            f"or the database reply.</p>{''.join(sections)}{note}"
            f"<script>{_GRAPH_JS}</script><script>{_NET_JS}</script>")
    return _page(f"Provenance · {species}", body, extra_css=_GRAPH_CSS + _NET_CSS)


_HOW_TO_USE = """<h2>How to use this package</h2>
<ol>
<li><strong>Read the report:</strong> {report_step}</li>
<li><strong>Check a statement:</strong> open <a href="provenance.html">provenance.html</a>, find the report
section, and open it: every fact behind it is listed with its source. A fact id opens the passage highlighted in
the paper, or the database reply exactly as GIAS received it.</li>
<li><strong>Work with the data:</strong> open <code>data/facts.csv</code> in a spreadsheet and filter
<code>in_knowledge_base</code> = True: those are the facts the knowledge base and the report count.
<code>data/README.txt</code> explains every column.</li>
<li><strong>Share it:</strong> keep the folder together. Links between files are relative, so they work
anywhere once unzipped, without a network.</li>
</ol>"""

_HOW_TO_READ = """<h2>How to read this package</h2>
<ul>
<li><strong>A fact</strong> is one database record or one passage from a paper, with a stable id (F-…).</li>
<li><strong>Status.</strong> <em>kept</em>: passed GIAS's checks. A kept paper passage counts only if the user
merged that paper and left the passage ticked. <em>removed</em>: a paper passage the verifier rejected.
<em>dropped</em>: a database record that is empty, a duplicate or a code default. Removed and dropped facts are
listed so nothing is hidden; <code>in_knowledge_base</code> in data/facts.csv says which facts count.</li>
<li><strong>Highlights.</strong> Blue marks a kept passage, red a removed one. Code places them from stored
character positions; it never searches the text again.</li>
<li><strong>Licences.</strong> GIAS does not yet know the licence of a paper, so {licence}</li>
</ul>
<table>{folders}</table>"""

# (path in the package, what it holds): the folder guide lists those present.
_FOLDER_GUIDE = [
    ("report.pdf", '<a href="report.pdf">report.pdf</a>', "the report this package was built with"),
    ("provenance.html", '<a href="provenance.html">provenance.html</a>',
     "which sources each report section rests on, as a diagram, down to every fact"),
    (_PAPERS, f"{_PAPERS}/", "each paper, its extracted passages highlighted (.html), and as markdown (.md)"),
    (_DATABASES, f"{_DATABASES}/", "the database replies as received, with their timestamps"),
    (_UPLOADS, f"{_UPLOADS}/", "the PDFs the user uploaded"),
    (_DATA, f"{_DATA}/", "the same facts for software: CSV, JSON lines and one SQLite database (see data/README.txt)"),
]


def _start_here(memory: dict, links: Dict[str, str], files: set, full_text: bool) -> str:
    """`files`: every path already in the package, from the package folder."""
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
            f"<td>{html.escape(e['topic'])}{' + ' + html.escape(', '.join(e['tags'])) if e['tags'] else ''}</td>"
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


def build_package(workspace: Path, universal_id: str, out_path: Path,
                  report_pdf: Optional[Path] = None, full_text: bool = False) -> Path:
    """Write the evidence package zip to out_path and return it. Everything sits
    in one folder named after the zip (out_path.stem)."""
    workspace = Path(workspace)
    memory = load_memory(workspace, universal_id)
    markdown = paper_markdown(workspace)
    links: Dict[str, str] = {}  # source_id -> its file, relative to the package folder
    raw_bodies: Dict[str, tuple] = {}
    used: set = set()
    root = out_path.stem
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # A unique temp file: two tabs building the same package never write one file.
    fd, tmp = tempfile.mkstemp(dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".tmp")
    os.close(fd)
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        def put(path: str, data) -> None:
            z.writestr(f"{root}/{path}", data)

        raw_dir = workspace / "raw_api_data" / universal_id
        for src in memory["sources"]:
            if src["source_type"] == "database":
                rel = src["file"].split(f"{universal_id}/", 1)[1]
                links[src["source_id"]] = f"{_DATABASES}/{rel}"
                if (raw_dir / rel).is_file():
                    z.write(raw_dir / rel, f"{root}/{_DATABASES}/{rel}")
                    raw_bodies[src["source_id"]] = (f"{_DATABASES}/{rel}",
                                                    (raw_dir / rel).read_text(encoding="utf-8"))
                continue
            # Named after the paper's title (#105 gives uploads their real one).
            name = _unique(_slug(src.get("label") or src["source_id"]), used)
            passages = [e for e in memory["evidence"] if e["source_id"] == src["source_id"]]
            page_html, page_md = _paper_files(src, passages, markdown.get(src["local_id"]), full_text)
            put(f"{_PAPERS}/{name}.html", page_html)
            put(f"{_PAPERS}/{name}.md", page_md)
            links[src["source_id"]] = f"{_PAPERS}/{name}.html"
            pdf = workspace / "research_pdfs" / f"{src['local_id']}.pdf"
            if src.get("user_upload") and pdf.is_file():
                z.write(pdf, f"{root}/{_UPLOADS}/{_slug(src.get('upload_name') or src['local_id'])}")
        has_report = bool(report_pdf) and Path(report_pdf).is_file()
        if has_report:
            z.write(report_pdf, f"{root}/report.pdf")
        put("provenance.html", _provenance_page(memory, links, has_report))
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
        put("START_HERE.html", _start_here(memory, links, files, full_text))
    os.chmod(tmp, 0o644)
    os.replace(tmp, out_path)
    return out_path

# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Evidence package (#57): one zip with every fact, its source and the passage.

Layout (links work after unzipping; open index.html):

    README.txt            what is inside, licence policy, how to open it
    index.html            sources and facts, each fact linking to its highlight
    evidence.sqlite       the same, as one linked database (#95): sources,
                          raw_replies, facts, observations, observation_facts
    facts.csv / .jsonl    evidence layer of the fact memory (#53)
    observations.csv / .jsonl
    sources.json, build_log.json, run_log.jsonl (when the search logged one);
                          a source's "file" is its path inside the package
    raw/<DB>/<name>.json  the API replies as received, with their timestamps
    sources/<id>.html     a paper with every extracted passage highlighted
    sources/<id>.md       the same as markdown, highlights as Obsidian ^block ids
    pdfs/                 user uploads only (see licence policy)
    report.pdf            when a report was built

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
import re
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

from core.fact_memory.field_kinds import FACT_KINDS
from core.fact_memory.store import load_memory, paper_markdown
from core.fact_memory.views import key_numbers, source_labels

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _slug(source_id: str) -> str:
    return _SAFE.sub("_", source_id).strip("._")[:80] or "source"


def _value_text(value) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return "" if value is None else str(value)


def _csv(rows: List[dict], columns: List[str]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({c: (_value_text(row.get(c)) if not isinstance(row.get(c), str) else row[c])
                         for c in columns})
    return buf.getvalue()


_FACT_COLUMNS = ["fact_id", "source_id", "source_type", "db", "topic", "tags", "entity_tags", "status", "drop_reason",
                 "field_kind", "field", "found_by_names", "locator", "page", "char_start", "char_end",
                 "in_knowledge_base", "method", "reasoning", "value", "quote"]
_OBS_COLUMNS = ["obs_id", "kind", "source_type", "source_id", "method", "fact_ids", "slots"]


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
.muted{color:#6A828F}"""


def _page(title: str, body: str) -> str:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f"<style>{_PAGE_CSS}</style></head><body>{body}</body></html>")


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


def _index(memory: dict, links: Dict[str, str], has_report: bool) -> str:
    numbers = key_numbers(memory)
    species = memory["build_log"].get("species_name") or memory["build_log"]["universal_id"]
    labels = source_labels(memory)
    rows = []
    for e in memory["evidence"]:
        if e["field_kind"] not in FACT_KINDS:
            continue
        link = links.get(e["source_id"], "")
        target = f"{link}#{e['fact_id']}" if e["source_type"] == "literature" else link
        rows.append(
            f'<tr id="{html.escape(e["fact_id"])}"><td><a href="{html.escape(target)}">{html.escape(e["fact_id"])}</a></td>'
            f"<td>{'◆ database' if e['source_type'] == 'database' else '¶ paper'}</td>"
            f"<td>{html.escape(labels.get(e['source_id'], e['source_id']))}</td>"
            f"<td>{html.escape(e['topic'])}{' + ' + html.escape(', '.join(e['tags'])) if e['tags'] else ''}</td>"
            f"<td>{html.escape(e['status'])}</td><td>{html.escape(_value_text(e['value'])[:300])}</td></tr>")
    sources = "".join(
        f"<li><a href='{html.escape(links.get(s['source_id'], ''))}'>{html.escape(labels[s['source_id']])}</a>"
        f" <span class='muted'>{html.escape(s['source_id'])} · {s.get('n_facts', 0)} facts</span></li>"
        for s in memory["sources"])
    body = (f"<h1>Evidence package · <em>{html.escape(species)}</em></h1>"
            f"<p>{numbers['facts']} facts ({numbers['database_facts']} from databases, "
            f"{numbers['paper_facts']} from papers); {numbers['passages_removed']} paper passages removed by "
            f"the verifier and {numbers['not_facts']} database records that are metadata or empty are listed "
            f"too, marked. {'<a href=\"report.pdf\">Report (PDF)</a>' if has_report else ''}</p>"
            f"<h2>Sources</h2><ul>{sources}</ul><h2>Facts</h2>"
            f"<table><tr><th>Fact</th><th>Type</th><th>Source</th><th>Topic</th><th>Status</th><th>Value</th></tr>"
            f"{''.join(rows)}</table>")
    return _page(f"Evidence package · {species}", body)


_README = """GIAS evidence package
=====================

Unzip first: links only work between unzipped files. Then open index.html.

- index.html: sources and facts. Every fact links to its source: a paper's
  highlighted passage (sources/*.html) or the database reply it came from (raw/).
- facts.csv / facts.jsonl: one row per database record or paper passage, kept,
  removed by the verifier, or dropped (empty, duplicate, code default).
- observations.csv / .jsonl: typed rows (occurrence, introduction_event,
  pathway, impact, listing) pointing back to their facts.
- evidence.sqlite: all of the above as one database, linked by ids:
  sources -> raw_replies (the database reply JSON), facts -> sources,
  observations -> observation_facts -> facts. Open it in DB Browser for
  SQLite, R, Python or DuckDB. Example, every introduction with its source:
    SELECT o.slots, s.label, f.locator FROM observations o
    JOIN observation_facts l USING (obs_id) JOIN facts f USING (fact_id)
    JOIN sources s ON s.source_id = f.source_id
    WHERE o.kind = 'introduction_event';
- sources/*.md: the same as markdown; highlights carry ^fact-id block ids
  for Obsidian.

Highlights are placed by code from stored character positions.

Licences: GIAS does not yet know the licence of a paper. The full text is
included only for papers the user uploaded{full_text_note}; for the others
the package holds the citation, DOI, page and the extracted passages.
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


def _sqlite_bytes(memory: dict, sources: List[dict], raw_bodies: Dict[str, tuple]) -> bytes:
    """evidence.sqlite (#95): the package's sources, raw replies, facts and observations,
    linked by their ids. `sources` carry package paths; raw_bodies maps a database
    source_id to (package path, reply text)."""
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
            [(e["fact_id"], e["source_id"], *(_cell(e.get(c)) for c in fact_columns)) for e in memory["evidence"]])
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
    """Write the evidence package zip to out_path and return it."""
    workspace = Path(workspace)
    memory = load_memory(workspace, universal_id)
    markdown = paper_markdown(workspace)
    links: Dict[str, str] = {}
    raw_bodies: Dict[str, tuple] = {}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # A unique temp file: two tabs building the same package never write one file.
    fd, tmp = tempfile.mkstemp(dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".tmp")
    os.close(fd)
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        raw_dir = workspace / "raw_api_data" / universal_id
        for src in memory["sources"]:
            if src["source_type"] == "database":
                rel = src["file"].split(f"{universal_id}/", 1)[1]
                links[src["source_id"]] = f"raw/{rel}"
                if (raw_dir / rel).is_file():
                    z.write(raw_dir / rel, f"raw/{rel}")
                    raw_bodies[src["source_id"]] = (f"raw/{rel}", (raw_dir / rel).read_text(encoding="utf-8"))
                continue
            slug = _slug(src["source_id"])
            passages = [e for e in memory["evidence"] if e["source_id"] == src["source_id"]]
            page_html, page_md = _paper_files(src, passages, markdown.get(src["local_id"]), full_text)
            z.writestr(f"sources/{slug}.html", page_html)
            z.writestr(f"sources/{slug}.md", page_md)
            links[src["source_id"]] = f"sources/{slug}.html"
            pdf = workspace / "research_pdfs" / f"{src['local_id']}.pdf"
            if src.get("user_upload") and pdf.is_file():
                z.write(pdf, f"pdfs/{_slug(src.get('upload_name') or src['local_id'])}")
        z.writestr("index.html", _index(memory, links, bool(report_pdf)))
        z.writestr("facts.jsonl", "".join(json.dumps(e, ensure_ascii=False, default=str) + "\n"
                                          for e in memory["evidence"]))
        z.writestr("facts.csv", _csv(memory["evidence"], _FACT_COLUMNS))
        z.writestr("observations.jsonl", "".join(json.dumps(o, ensure_ascii=False) + "\n"
                                                 for o in memory["observations"]))
        z.writestr("observations.csv", _csv(memory["observations"], _OBS_COLUMNS))
        # In the package a source's file is where it sits in the zip, not in the workspace.
        sources = [{**s, "file": links.get(s["source_id"])} for s in memory["sources"]]
        z.writestr("sources.json", json.dumps(sources, indent=2, ensure_ascii=False))
        z.writestr("evidence.sqlite", _sqlite_bytes(memory, sources, raw_bodies))
        z.writestr("build_log.json", json.dumps(memory["build_log"], indent=2, ensure_ascii=False))
        if memory["runlog"]:
            z.writestr("run_log.jsonl", "".join(json.dumps(r) + "\n" for r in memory["runlog"]))
        if report_pdf and Path(report_pdf).is_file():
            z.write(report_pdf, "report.pdf")
        z.writestr("README.txt", _README.format(
            full_text_note=" (this package: full text of every paper, by the user's choice)" if full_text else ""))
    os.chmod(tmp, 0o644)
    os.replace(tmp, out_path)
    return out_path

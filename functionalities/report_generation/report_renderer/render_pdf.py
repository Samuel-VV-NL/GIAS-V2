# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
render_pdf.py — GIAS report rendering (Jinja2 → HTML → WeasyPrint → PDF).

Replaces the old Pandoc + XeLaTeX step. `build_report_context()` (in
context_builder.py) shapes the pipeline's cleaned output into the `report`
object; this module renders that object to PDF bytes.

Install: pip install weasyprint jinja2 markdown
WeasyPrint needs Pango/Cairo system libs (already present on Linux desktop;
for other deploys: apt-get install libpango-1.0-0 libpangocairo-1.0-0
libgdk-pixbuf2.0-0 libffi-dev).
"""

from __future__ import annotations

import re
from pathlib import Path

import pydyf  # WeasyPrint's PDF writer, used by its finisher hook
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape
from weasyprint import HTML

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "jinja"]),
)


def _emphasis(text: str) -> Markup:
    """Escape, then turn *italic* markers (species names in quoted text) into <em>."""
    return Markup(re.sub(r"\*([^*\n]+)\*", r"<em>\1</em>", str(escape(text))))


_env.filters["emphasis"] = _emphasis

# Links into the evidence package (#104): the report sits at the package's top
# level, wherever it is unzipped, so these must stay relative. WeasyPrint makes
# every relative link absolute against base_url (the templates folder), so the
# template marks package links with this prefix and the finisher strips it.
_PACKAGE_LINK = "gias-package:"
_env.filters["package_link"] = lambda path: f"{_PACKAGE_LINK}{path}"


def _relative_package_links(document, pdf) -> None:
    """WeasyPrint finisher: `gias-package:sources/...` link targets become `sources/...`."""
    for obj in pdf.objects:
        action = obj.get("A") if isinstance(obj, pydyf.Dictionary) else None
        uri = action.get("URI") if isinstance(action, pydyf.Dictionary) else None
        if isinstance(uri, pydyf.String) and str(uri.string).startswith(_PACKAGE_LINK):
            action["URI"] = pydyf.String(str(uri.string)[len(_PACKAGE_LINK):])


def render_report_pdf(context: dict) -> tuple:
    """Render the report context to (PDF bytes, {topic: page its chapter starts
    on}). No file is written. The pages let the evidence package link each topic
    to its chapter (report.pdf#page=N, #202); they come from the laid-out
    document, so they match the PDF exactly."""
    template = _env.get_template("report.html.jinja")
    # `assets` resolves {{ assets }}/guardias-logo.png to the bundled logo.
    html_str = template.render(report=context, assets=str(TEMPLATES_DIR))
    document = HTML(string=html_str, base_url=str(TEMPLATES_DIR)).render(
        stylesheets=[str(TEMPLATES_DIR / "report.css")])
    first_page = {}
    for number, page in enumerate(document.pages, start=1):
        for anchor in page.anchors:
            first_page.setdefault(anchor, number)
    # The template anchors chapter i (1-based) as "sec-i".
    chapter_pages = {sec["topic"]: first_page[f"sec-{i}"]
                     for i, sec in enumerate(context.get("sections", []), start=1)
                     if sec.get("topic") and f"sec-{i}" in first_page}
    return document.write_pdf(finisher=_relative_package_links), chapter_pages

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
from urllib.parse import unquote, urlparse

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

# The PDF links only inside itself or to the web: PDF viewers drop links into local
# files (Zen/Firefox pdf.js, Chrome; #202). The report context's evidence links are
# routes inside index.html (#fact/..., #topic/..., #source/...), used only there.


def render_report_pdf(context: dict) -> bytes:
    """Render the report context to PDF bytes. No file is written."""
    template = _env.get_template("report.html.jinja")
    # `assets` resolves {{ assets }}/guardias-logo.png to the bundled logo.
    html_str = template.render(report=context, assets=str(TEMPLATES_DIR))
    return HTML(string=html_str, base_url=str(TEMPLATES_DIR)).write_pdf(stylesheets=[str(TEMPLATES_DIR / "report.css")])


# ---------------------------------------------------------------------------
# index.html (#209, #212): the same template, for the screen, as the navigator of
# the folder package; its styles, fonts, script and images go in assets/ beside it.
# ---------------------------------------------------------------------------
_FONT_URL = re.compile(r"url\('fonts/([^']+)'\)")
# Local images the template points at: the logo (a path), cover photo, silhouette,
# charts and maps (file:// URIs in the run's assets folder). Web links are left alone.
_LOCAL_SRC = re.compile(r'src="(file://[^"]+|/[^"]+)"')


def _local_images(html_str: str) -> tuple:
    """(html, {assets/img/<name>: bytes}): every local image copied into assets/img
    and pointed at there. One that is gone stays as it was (and shows as missing),
    never an error that loses the whole report."""
    images: dict = {}
    by_path: dict = {}

    def put(m) -> str:
        ref = m.group(1)
        path = Path(unquote(urlparse(ref).path)) if ref.startswith("file://") else Path(ref)
        if not path.is_file():
            return m.group(0)
        if path not in by_path:
            name, n = path.name, 2
            while f"assets/img/{name}" in images:
                name, n = f"{path.stem}-{n}{path.suffix}", n + 1
            images[f"assets/img/{name}"] = path.read_bytes()
            by_path[path] = f"assets/img/{name}"
        return f'src="{by_path[path]}"'
    return _LOCAL_SRC.sub(put, html_str), images


def render_report_html(context: dict) -> dict:
    """The report as index.html, the navigator of the folder package (#209, #212):
    {path: bytes} for index.html and the files it loads from assets/ (gias.css =
    report.css + export.css with the bundled fonts, gias.js, the images). The
    facts it shows come from data/index.js, which the package writes beside it."""
    from core.fact_memory.evidence_package import TAG_STACK_JS

    css = (TEMPLATES_DIR / "report.css").read_text(encoding="utf-8") + (TEMPLATES_DIR / "export.css").read_text(encoding="utf-8")
    files = {f"assets/fonts/{name}": (TEMPLATES_DIR / "fonts" / name).read_bytes()
             for name in sorted(set(_FONT_URL.findall(css)))}
    files["assets/gias.css"] = css.encode("utf-8")
    # the paper view's margin tags stack as in the app (#184, #210)
    files["assets/gias.js"] = (TAG_STACK_JS + (TEMPLATES_DIR / "export.js").read_text(encoding="utf-8")).encode("utf-8")
    html_str, images = _local_images(
        _env.get_template("export.html.jinja").render(report=context, assets=str(TEMPLATES_DIR), interactive=True))
    files.update(images)
    files["index.html"] = html_str.encode("utf-8")
    return files

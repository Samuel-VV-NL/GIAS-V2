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

import base64
import json
import mimetypes
import re
from pathlib import Path
from urllib.parse import unquote, urlparse

import pydyf  # WeasyPrint's PDF writer, used by its finisher hook
from jinja2 import Environment, FileSystemLoader, pass_context, select_autoescape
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


@pass_context
def _package_link(ctx, path: str) -> str:
    """A link into the evidence package. In the PDF, the package path (see above);
    in the interactive file (#209), where it opens inside the file: a fact
    (path#F-...) at #fact/F-..., any other path through `package_routes`. A path
    with no route raises, so a link the file cannot open never ships silently."""
    routes = ctx.get("package_routes")
    if routes is None:
        return f"{_PACKAGE_LINK}{path}"
    base, _, fragment = path.partition("#")
    return f"#fact/{fragment}" if fragment.startswith("F-") else routes[base]


_env.filters["package_link"] = _package_link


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


# ---------------------------------------------------------------------------
# The interactive file (#209): the same template, for the screen, in one file.
# ---------------------------------------------------------------------------
_FONT_URL = re.compile(r"url\('fonts/([^']+)'\)")
# Local images the template points at: the logo (a path), cover photo, silhouette,
# charts and maps (file:// URIs in the run's assets folder). Web links are left alone.
_LOCAL_SRC = re.compile(r'src="(file://[^"]+|/[^"]+)"')


def _data_uri(path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode()}"


def _inline_fonts(css: str) -> str:
    """The bundled fonts (SIL OFL) as data URIs, so the file needs no fonts folder."""
    return _FONT_URL.sub(lambda m: f"url('{_data_uri(TEMPLATES_DIR / 'fonts' / m.group(1))}')", css)


def _inline_images(html_str: str) -> str:
    """Every local image as a data URI; one that is gone stays as it was (and shows
    as missing), never an error that loses the whole file."""
    def put(m) -> str:
        ref = m.group(1)
        path = Path(unquote(urlparse(ref).path)) if ref.startswith("file://") else Path(ref)
        return f'src="{_data_uri(path)}"' if path.is_file() else m.group(0)
    return _LOCAL_SRC.sub(put, html_str)


def _script_json(value) -> Markup:
    """JSON safe inside <script>: no "</" can close the tag early."""
    return Markup(json.dumps(value, ensure_ascii=False).replace("</", "<\\/"))


def render_report_html(context: dict, pdf_bytes: bytes, pdf_filename: str) -> str:
    """The report as one self-contained HTML file (#209): the PDF's template for
    the screen, with its fonts, images, the facts it cites and the PDF itself
    inside, so it opens anywhere with no other files and no network. Package
    links open inside the file (see _package_link); `context["export"]` comes
    from build_report_context."""
    export = context["export"]
    css = _inline_fonts((TEMPLATES_DIR / "report.css").read_text(encoding="utf-8")
                        + (TEMPLATES_DIR / "export.css").read_text(encoding="utf-8"))
    html_str = _env.get_template("export.html.jinja").render(
        report=context, assets=str(TEMPLATES_DIR), interactive=True, package_routes=export["routes"],
        inline_css=Markup(css), data_json=_script_json(export["index"]),
        pdf_b64=base64.b64encode(pdf_bytes).decode(), pdf_filename=pdf_filename,
        script=Markup((TEMPLATES_DIR / "export.js").read_text(encoding="utf-8")))
    return _inline_images(html_str)

#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Figure Reader (#36)

Reads each figure OCR cropped out of a paper with a vision model, given the image, its
caption and the target species. Returns per figure: what kind of image it is, whether it
shows data about the target, a short description, and the values the figure itself
prints (labels, numbers, place names).

What it returns is written by a model, not copied from the paper, so it never enters the
data as a fact on its own (No Value Unless Copied): it is a suggestion a user approves
next to the image. Values estimated from bar heights or axis positions are refused in the
prompt: measured on the test papers, those were wrong about half the time.

The image read is cut from the PDF at high resolution (crop_figure), not OCR's own crop:
OCR renders some PDFs at 87 dpi, and small printed digits were then misread (Trasimeno
Fig. 3: 3 of 21 values right from the OCR crop, 24 of 24 from a 4x crop).
"""

import base64
import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from core.monitoring.llm import LlmCall, ms_since, record_llm_call
from core.utils.config_loader import get_api_key
from core.utils.generator_factory import get_agent_config
from core.utils.http_client import http_post

_CHAT_URL = "https://api.mistral.ai/v1/chat/completions"
_TIMEOUT_S = 120
_WORKERS = 4

_MAX_SIDE_PX = 1540  # vision models downscale anything larger (Mistral docs)
_MAX_ZOOM = 4.0      # 4x of 72 dpi = 288 dpi

FIGURE_TYPES = ("chart", "map", "table_image", "photo", "diagram", "logo", "other")

_PROMPT = """You read one figure from a scientific paper for a database about the invasive species {species}.
Caption of the figure (from the paper text; may be empty):
\"\"\"{caption}\"\"\"

Return JSON only:
{{"figure_type": one of {types},
  "about_target": "yes" | "partly" | "no"   (does the figure show data about {species} itself?),
  "species_shown": "species the figure shows data for, from its legend, labels or caption",
  "description": "what the figure shows, 1-2 sentences, from what is visible",
  "printed_values": ["each value, place name or label PRINTED in the figure that says something about {species}, with what it refers to and its unit, e.g. 'D = 0.29 (EU vs Asia niche overlap)'"]}}

Rules for printed_values:
- Only data printed in the image: a number with what it measures (count, %, size, temperature, statistic, date range),
  or a named place on a map where {species} is shown. Each entry names the value, what it refers to and its unit.
- Not data, leave out: axis titles, legend entries, colour keys, panel letters, scale bars, sample or haplotype IDs
  (MI03, HT01, Bio1), site numbers without a value.
- Never estimate a value from a bar height, line, axis or colour scale. If a chart prints no values, give [].
- Do not repeat the caption: it is already in the paper text.
- Nothing from your own knowledge."""


def _ask(image_b64: str, caption: str, species: str, model: str, temperature: float) -> Dict[str, Any]:
    started = time.perf_counter()
    body = {"model": model, "temperature": temperature, "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": _PROMPT.format(species=species, caption=caption or "",
                                                        types=" | ".join(FIGURE_TYPES))},
                {"type": "image_url", "image_url": image_b64}]}]}
    try:
        response = http_post(_CHAT_URL, json=body, timeout=_TIMEOUT_S,
                             headers={"Authorization": f"Bearer {get_api_key('MISTRAL_API_KEY')}"})
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        record_llm_call(LlmCall("figure_reader", model, ms_since(started), error=type(exc).__name__))
        return {"error": f"{type(exc).__name__}: {exc}"}
    usage = data.get("usage") or {}
    choice = (data.get("choices") or [{}])[0]
    record_llm_call(LlmCall("figure_reader", model, ms_since(started), model_served=data.get("model"),
                            input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                            finish_reason=choice.get("finish_reason")))
    try:
        reading = json.loads((choice.get("message") or {}).get("content") or "")
    except json.JSONDecodeError:
        return {"error": "reply was not JSON"}
    if reading.get("figure_type") not in FIGURE_TYPES:
        reading["figure_type"] = "other"
    reading["printed_values"] = [str(v) for v in reading.get("printed_values") or [] if str(v).strip()]
    return reading


def crop_figure(pdf_bytes: bytes, figure: Dict[str, Any]) -> Optional[str]:
    """The figure cut from the PDF page at up to 288 dpi, as a PNG data URI; None when
    the figure has no bbox/dpi or the PDF can't be read (the OCR crop is used instead)."""
    bbox, dpi = figure.get("bbox"), figure.get("page_dpi")
    if not bbox or not dpi or None in bbox:
        return None
    try:
        import fitz  # PyMuPDF
        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            scale = 72 / dpi
            clip = fitz.Rect(*(v * scale for v in bbox))
            zoom = min(_MAX_ZOOM, _MAX_SIDE_PX / max(clip.width, clip.height, 1))
            pix = doc[figure["page"] - 1].get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=clip)
            return "data:image/png;base64," + base64.b64encode(pix.tobytes("png")).decode()
    except Exception:
        return None


def read_figures(figures: List[Dict[str, Any]], species_name: str,
                 pdf_bytes: Optional[bytes] = None) -> List[Dict[str, Any]]:
    """One reading per figure that has image data, in the figures' order.

    figures: as PDFToMarkdownConverter returns them ({page, id, bbox, caption, page_dpi,
    image_base64}). With pdf_bytes, each figure is re-cut sharp from the PDF first.
    Each result: {page, id, caption, figure_type, about_target, species_shown, description,
    printed_values, read_by: "<model> (figure reader)"} or {page, id, error}.
    """
    cfg = get_agent_config("figure_reader")
    model, temperature = cfg["model"], cfg.get("temperature", 0.0)
    todo = [f for f in figures if f.get("image_base64")]
    with ThreadPoolExecutor(_WORKERS) as pool:
        readings = list(pool.map(lambda f: _ask((pdf_bytes and crop_figure(pdf_bytes, f)) or f["image_base64"],
                                                f.get("caption", ""), species_name, model, temperature), todo))
    return [{"page": f["page"], "id": f["id"], "caption": f.get("caption", ""), **r,
             "read_by": f"{model} (figure reader)"} for f, r in zip(todo, readings)]

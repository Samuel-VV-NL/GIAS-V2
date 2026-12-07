#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
PDF to Markdown Converter Component

Converts PDF bytes to markdown with Mistral OCR, which also handles scanned
pages, keeps reading order and returns tables as markdown. Output is one
"## Page N" section per page, the structure the paragraph resolver uses.

There is no text-layer fallback (#90): it scored far lower on the quality
fixtures (#83: must-find facts 36% vs 46%), so an OCR failure is reported as a
clear error instead of silently producing worse text.
"""

import base64
import hashlib
import re
import time
from typing import Dict, Any, List, Optional, Tuple
from haystack import component

from core.monitoring.llm import LlmCall, ms_since, record_llm_call
from core.utils.bounded_cache import BoundedCache
from core.utils.config_loader import get_api_key
from core.utils.http_client import http_post

_OCR_URL = "https://api.mistral.ai/v1/ocr"
_OCR_MODEL = "mistral-ocr-latest"
_OCR_TIMEOUT_S = 300
_IMAGE_REF = re.compile(r"!\[[^\]]*\]\([^)]*\)")  # OCR image placeholders: ![img-0.jpeg](img-0.jpeg)
_CAPTION_START = re.compile(r"^[*_\s]*(fig\.?|figure|plate|map)\s*\d", re.I)


# Recent OCR results, so re-preparing the same PDF (e.g. a later extraction run on
# the same upload) does not pay for OCR again.
_OCR_CACHE = BoundedCache(max_items=32)  # key: sha256 of the PDF bytes


def _ocr_pages(pdf_bytes: bytes) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Markdown per page and the figures from Mistral OCR, cached per PDF."""
    key = hashlib.sha256(pdf_bytes).hexdigest()
    result = _OCR_CACHE.get(key)
    if result is None:
        result = _request_ocr(pdf_bytes)
        _OCR_CACHE.put(key, result)
    return result


def _request_ocr(pdf_bytes: bytes) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Markdown per page from Mistral OCR, in page order (API pages are 0-based),
    plus the figures it cropped out of the pages.

    Image placeholders are removed from the text, so the text the pipelines see
    is the same with or without figures; the figures are kept separately for a
    document viewer (#98). Each: {page (1-based), id, bbox [x0, y0, x1, y1] in
    page pixels, image_base64 (data URI)}.
    """
    body = {
        "model": _OCR_MODEL,
        "document": {
            "type": "document_url",
            "document_url": "data:application/pdf;base64," + base64.b64encode(pdf_bytes).decode(),
        },
        "include_image_base64": True,
        # Running headers/footers (journal name, page number, DOI) come back separately
        # instead of between paragraphs; tables come back as their own clean objects
        # (no LaTeX in the cells) and are put back in place below (#126).
        "extract_header": True,
        "extract_footer": True,
        "table_format": "markdown",
    }
    started = time.perf_counter()
    try:
        response = http_post(_OCR_URL, json=body, timeout=_OCR_TIMEOUT_S,
                             headers={"Authorization": f"Bearer {get_api_key('MISTRAL_API_KEY')}"})
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        record_llm_call(LlmCall("ocr", _OCR_MODEL, ms_since(started), error=type(exc).__name__))
        raise
    # OCR is billed per page and reports no tokens (#75).
    record_llm_call(LlmCall("ocr", _OCR_MODEL, ms_since(started), model_served=data.get("model"),
                            pages=(data.get("usage_info") or {}).get("pages_processed")))
    pages = sorted(data.get("pages", []), key=lambda p: p.get("index", 0))
    texts = [_IMAGE_REF.sub("", _with_tables(p)).strip() for p in pages]
    figures = [
        {"page": page_num, "id": img.get("id"),
         "bbox": [img.get("top_left_x"), img.get("top_left_y"),
                  img.get("bottom_right_x"), img.get("bottom_right_y")],
         "image_base64": img["image_base64"],
         "caption": _caption(p.get("markdown", ""), img.get("id", "")),
         # bbox is in OCR page pixels at this dpi; the figure reader needs it to cut a
         # sharp crop from the PDF (OCR's own crops can be as coarse as 87 dpi, #36).
         "page_dpi": (p.get("dimensions") or {}).get("dpi")}
        for page_num, p in enumerate(pages, start=1)
        for img in p.get("images") or []
        if img.get("image_base64")
    ]
    return texts, figures


def _caption(markdown: str, image_id: str) -> str:
    """The caption printed with a figure: the first paragraph starting "Fig…"/"Figure…"
    among the two after its placeholder, else the one just before it. "" when none (#36).
    Several crops of one multi-panel figure share its caption."""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", markdown) if b.strip()]
    at = next((i for i, b in enumerate(blocks) if f"]({image_id})" in b), None)
    if at is None:
        return ""
    for i in (at + 1, at + 2, at - 1):
        if 0 <= i < len(blocks):
            text = _IMAGE_REF.sub("", blocks[i]).strip()
            if _CAPTION_START.match(text):
                return text
    return ""


def _with_tables(page: Dict[str, Any]) -> str:
    """The page markdown with each table placeholder ([tbl-0.md](tbl-0.md)) replaced by
    the table OCR returned separately, so tables stay where they were on the page."""
    markdown = page.get("markdown", "")
    for table in page.get("tables") or []:
        markdown = markdown.replace(f"[{table['id']}]({table['id']})", table.get("content", ""))
    return markdown


@component
class PDFToMarkdownConverter:
    """
    Haystack component that converts PDF bytes to markdown text.

    This component extracts text from PDF files and structures it in markdown format
    to make it easier for AI models to process and understand the document structure.
    """

    def __init__(self):
        """Initialize the PDF to Markdown converter."""
        # Optional callback(label) — set externally before pipeline.run().
        self.progress_callback = None

    @component.output_types(
        markdown_text=str,
        extraction_status=str,
        error_message=Optional[str],
        page_count=int,
        character_count=int,
        figures=List[Dict[str, Any]]
    )
    def run(
        self,
        pdf_bytes: bytes,
        source_metadata: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Convert PDF bytes to markdown text.

        Args:
            pdf_bytes: Binary PDF content (from file upload or download)
            source_metadata: Optional metadata dict with URL, title, domain

        Returns:
            Dict containing:
                - markdown_text: Extracted text formatted as markdown
                - extraction_status: "success" or "failed"
                - error_message: Error description if failed, None otherwise
                - page_count: Number of pages processed
                - character_count: Total characters extracted
        """
        if self.progress_callback:
            self.progress_callback("Converting PDF")
        try:
            try:
                pages, figures = _ocr_pages(pdf_bytes)
            except Exception as e:
                print(f"[PDFConverter] OCR failed: {e}")
                # A 4xx other than auth or rate limit: OCR refused this file, so
                # "try again later" would send the user round in circles.
                status = getattr(getattr(e, "response", None), "status_code", None)
                bad_file = status is not None and 400 <= status < 500 and status not in (401, 403, 429)
                message = ("The file could not be read as a PDF (it may be damaged or protected)" if bad_file
                           else "Text recognition (OCR) is unavailable, please try again later")
                return {
                    "markdown_text": "",
                    "extraction_status": "failed",
                    "error_message": f"{message} ({e})",
                    "page_count": 0,
                    "character_count": 0,
                    "figures": []
                }

            page_count = len(pages)

            if page_count == 0:
                return {
                    "markdown_text": "",
                    "extraction_status": "failed",
                    "error_message": "PDF contains no pages",
                    "page_count": 0,
                    "character_count": 0,
                    "figures": []
                }

            # Build markdown document
            markdown_parts = []

            # Add title if available from metadata
            if source_metadata and source_metadata.get('title'):
                markdown_parts.append(f"# {source_metadata['title']}\n")
                if source_metadata.get('url'):
                    markdown_parts.append(f"**Source:** {source_metadata['url']}\n")
                markdown_parts.append("\n---\n\n")

            for page_num, page_text in enumerate(pages, start=1):
                if page_text.strip():
                    markdown_parts.append(f"## Page {page_num}\n\n{page_text}\n\n")

            # Combine all parts
            markdown_text = "".join(markdown_parts)
            character_count = len(markdown_text)

            # Check if we actually extracted any content
            if character_count < 50:  # Arbitrary minimum
                return {
                    "markdown_text": markdown_text,
                    "extraction_status": "failed",
                    "error_message": "OCR found almost no text in this PDF - it may be empty or corrupted",
                    "page_count": page_count,
                    "character_count": character_count,
                    "figures": []
                }

            return {
                "markdown_text": markdown_text,
                "extraction_status": "success",
                "error_message": None,
                "page_count": page_count,
                "character_count": character_count,
                "figures": figures
            }

        except Exception as e:
            return {
                "markdown_text": "",
                "extraction_status": "failed",
                "error_message": f"PDF extraction error: {str(e)}",
                "page_count": 0,
                "character_count": 0,
                "figures": []
            }

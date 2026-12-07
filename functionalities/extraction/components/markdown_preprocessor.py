#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
MarkdownPreprocessor Component

Deterministic pre-extraction glue as a single Haystack component: citation
backfill, language detection/translation, boilerplate noise stripping and text
cleaning (LaTeX, emphasis).
Runs between PDF conversion and extraction.
"""

from typing import Dict, Any, Optional

from haystack import component

from functionalities.extraction.agents.citation_extractor import extract_citation_from_markdown
from functionalities.extraction.utils.paragraph_resolver import strip_noise_sections
from functionalities.extraction.utils.text_cleaner import clean as clean_text
from core.utils.language_utils import detect_language, translate_to_english


@component
class MarkdownPreprocessor:
    """Backfill citation metadata, translate non-English text, strip noise sections.

    Runs after PDF conversion and before extraction. Shared by the topic and
    context extraction pipelines.
    """

    def __init__(self):
        # Optional callback(label) — set externally before pipeline.run().
        self.progress_callback = None

    @component.output_types(
        markdown_text=str,
        source_metadata=Dict[str, Any],
        original_markdown_text=str,
    )
    def run(
        self,
        markdown_text: str,
        source_metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        source_metadata = dict(source_metadata or {})
        # The text as it came from the source, kept only when it gets translated,
        # so a fact can be traced back past the translation (#125).
        original_markdown_text = ""

        # Fill missing citation metadata from PDF text (only for manually uploaded
        # sources where API fields like authors/year may be absent).
        if not (source_metadata.get("authors") and source_metadata.get("publication_year")):
            source_metadata = extract_citation_from_markdown(markdown_text, source_metadata)

        # Detect language — translate to English if needed. Detection looks at the
        # text without its reference list (foreign titles skew it, #84); the full
        # text is still what gets translated, since the noise stripper only knows
        # English section headers and runs again after translation below.
        lang_result = detect_language(strip_noise_sections(markdown_text))
        if not lang_result["is_english"] and not lang_result["detection_failed"]:
            lang_name = lang_result["language_name"]
            lang_code = lang_result["language_code"]
            print(f"[Language] Detected {lang_name} (confidence: {lang_result['confidence']:.0%}). Translating...")
            original_markdown_text = markdown_text
            trans_result = translate_to_english(markdown_text, lang_code)
            source_metadata = {
                **source_metadata,
                "translated_from": lang_name,
                "translation_failed": not trans_result["success"],
                "translation_note": trans_result["translation_note"],
            }
            markdown_text = trans_result["translated_text"]
            print(f"[Language] {trans_result['translation_note']}")

        if self.progress_callback:
            self.progress_callback("Detecting language")

        # Strip boilerplate noise sections (Acknowledgments, Funding, References, …)
        # so both the extraction prompt and the ParagraphResolver see content only.
        markdown_text = strip_noise_sections(markdown_text)
        # LaTeX math to plain Unicode, emphasis and affiliation markers removed, by code so no
        # number can change (#126). The cleaned text is the canonical document: extraction
        # reads it, quotes are copied from it, the viewer highlights in it.
        markdown_text = clean_text(markdown_text)

        return {"markdown_text": markdown_text, "source_metadata": source_metadata,
                "original_markdown_text": original_markdown_text}

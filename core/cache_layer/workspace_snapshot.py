# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Workspace snapshot format (Streamlit-free), shared by the Streamlit and Shiny apps.

cache/<workspace>/workspace_snapshot.json holds {"routing": {...}, "research_state": {...}}.
PDF bytes and OCR figure images are offloaded to research_pdfs/ next to it, and each
source's prepared text to documents/ (#125), all referenced by file name. Moved from
frontend/pages/research/research_state_store.py so a non-Streamlit UI can read and
write the same files.
"""

import base64
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.utils.json_io import write_text_atomic

STATE_FILENAME = "workspace_snapshot.json"
PDF_SUBDIR = "research_pdfs"
DOC_SUBDIR = "documents"

# A document's texts and where each is stored: (key in memory, key holding the
# file name, file suffix). <id>.md is the canonical text extraction reads and fact
# offsets point into; <id>.original.md is the pre-translation text, when translated.
_DOC_TEXTS = (
    ("markdown_text", "_markdown_file", ".md"),
    ("original_markdown_text", "_original_markdown_file", ".original.md"),
)

# Session keys (besides research_state) needed to restore the user's location.
ROUTING_KEYS = (
    "selected_species",
    "standardized_species_name",
    "raw_species_input",
    "universal_id",
    "synonyms_searched",
    "show_dashboard",
    "current_mode",
)

# Per-render / in-flight source keys that must NOT be persisted: regenerable
# byte caches, and background-op status flags whose worker thread does not
# survive a reload (restoring them as 'running' would strand the card).
TRANSIENT_SOURCE_KEYS = (
    "_pdf_annotated_bytes",
    "_pdf_annotated_key",
    "_pdf_fetch_status",
    "_pdf_fetch_error",
    "_analysis_status",
    "_extraction_status",
)


# ---------------------------------------------------------------------------
# Framework-agnostic core
# ---------------------------------------------------------------------------

def serialize_research_state(research_state: Dict[str, Any], pdf_dir: Path) -> Dict[str, Any]:
    """Return a JSON-serializable copy of research_state, offloading PDF bytes.

    Each source's raw `uploaded_pdf` bytes are written to pdf_dir/<id>.pdf and
    replaced by an `_uploaded_pdf_file` reference; transient keys are dropped.
    The original research_state is not mutated.
    """
    out = dict(research_state)
    sources_out: Dict[str, Any] = {}

    for source_key, source in research_state.get("all_sources", {}).items():
        clean = {k: v for k, v in source.items() if k not in TRANSIENT_SOURCE_KEYS}

        pdf = source.get("uploaded_pdf")
        if isinstance(pdf, (bytes, bytearray)):
            fname = f"{source.get('id', source_key)}.pdf"
            pdf_path = pdf_dir / fname
            # Content for a given source id is immutable once set — write once.
            if not pdf_path.exists():
                pdf_dir.mkdir(parents=True, exist_ok=True)
                pdf_path.write_bytes(pdf)
            clean["uploaded_pdf"] = None
            clean["_uploaded_pdf_file"] = fname

        document = source.get("document")
        if isinstance(document, dict):
            source_id = source.get('id', source_key)
            if document.get("figures"):
                document = {**document, "figures": _offload_figures(
                    document["figures"], pdf_dir / f"{source_id}_figures")}
            clean["document"] = _offload_texts(document, pdf_dir.parent / DOC_SUBDIR, source_id)

        sources_out[source_key] = clean

    out["all_sources"] = sources_out
    return out


def _offload_figures(figures: List[Dict[str, Any]], fig_dir: Path) -> List[Dict[str, Any]]:
    """Write OCR figure images to fig_dir and return the figures with a `file`
    name instead of `image_base64`, so the snapshot JSON stays small (#98).

    Figures stay as files after a reload (not read back into memory): a viewer
    reads `image_base64` when present, else fig_dir/`file`.
    """
    out = []
    for fig in figures:
        data_uri = fig.get("image_base64")
        if not data_uri:
            out.append(fig)
            continue
        fname = f"p{fig.get('page')}_{fig.get('id')}"
        fig_path = fig_dir / fname
        image = base64.b64decode(data_uri.split(",", 1)[-1])
        # Replaced when different: after Clear PDF a new paper on the same source
        # reuses names like p2_img-0.jpeg and must not show the old paper's image.
        if not (fig_path.is_file() and fig_path.read_bytes() == image):
            fig_dir.mkdir(parents=True, exist_ok=True)
            fig_path.write_bytes(image)
        out.append({k: v for k, v in fig.items() if k != "image_base64"} | {"file": fname})
    return out


def _offload_texts(document: Dict[str, Any], doc_dir: Path, source_id: str) -> Dict[str, Any]:
    """Write the document's texts to doc_dir/<id>.md (and <id>.original.md) and keep
    only the file names, so the snapshot JSON stays small (#125).

    The file holds exactly the text, no header, so character offsets into
    markdown_text point into the file. Rewritten only when the text changed
    (a cleared and re-fetched PDF gives a new text under the same id).
    """
    out = dict(document)
    for key, ref, suffix in _DOC_TEXTS:
        text = out.get(key)
        if not text:
            continue
        path = doc_dir / f"{source_id}{suffix}"
        if not (path.is_file() and path.read_text(encoding="utf-8") == text):
            doc_dir.mkdir(parents=True, exist_ok=True)
            write_text_atomic(path, text)
        del out[key]
        out[ref] = path.name
    return out


def load_document(document: Optional[Dict[str, Any]], doc_dir: Path) -> Optional[Dict[str, Any]]:
    """The source's document with its texts read back from doc_dir, as prepare_document
    returned it. None when there is no document or its text file is gone, so the
    caller prepares the source again. Documents saved before #125 hold the text
    inline and are returned as they are.
    """
    if not isinstance(document, dict):
        return None
    out = dict(document)
    for key, ref, _ in _DOC_TEXTS:
        fname = out.pop(ref, None)
        if not fname:
            continue
        path = doc_dir / fname
        if path.is_file():
            out[key] = path.read_text(encoding="utf-8")
        elif key == "markdown_text":
            return None
    return out


def remove_document_files(document: Optional[Dict[str, Any]], doc_dir: Path) -> None:
    """Delete the document's text files (Clear PDF)."""
    if not isinstance(document, dict):
        return
    for _, ref, _ in _DOC_TEXTS:
        if document.get(ref):
            (doc_dir / document[ref]).unlink(missing_ok=True)


def deserialize_research_state(data: Dict[str, Any], pdf_dir: Path) -> Dict[str, Any]:
    """Rehydrate a serialized research_state, loading offloaded PDF bytes and document
    texts back into memory so every existing consumer sees the same contract."""
    doc_dir = pdf_dir.parent / DOC_SUBDIR
    for source in data.get("all_sources", {}).values():
        fname = source.pop("_uploaded_pdf_file", None)
        if fname:
            pdf_path = pdf_dir / fname
            if pdf_path.exists():
                source["uploaded_pdf"] = pdf_path.read_bytes()
        if "document" in source:
            document = load_document(source["document"], doc_dir)
            if document is None:
                source.pop("document")
            else:
                source["document"] = document
    return data

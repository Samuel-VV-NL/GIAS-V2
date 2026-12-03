# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Workspace snapshot format (Streamlit-free), shared by the Streamlit and Shiny apps.

cache/<workspace>/workspace_snapshot.json holds {"routing": {...}, "research_state": {...}}.
PDF bytes and OCR figure images are offloaded to research_pdfs/ next to it and
referenced by file name. Moved from frontend/pages/research/research_state_store.py
so a non-Streamlit UI can read and write the same files.
"""

import base64
from pathlib import Path
from typing import Any, Dict, List

STATE_FILENAME = "workspace_snapshot.json"
PDF_SUBDIR = "research_pdfs"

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
        if isinstance(document, dict) and document.get("figures"):
            clean["document"] = {**document, "figures": _offload_figures(
                document["figures"], pdf_dir / f"{source.get('id', source_key)}_figures")}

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
        if not fig_path.exists():
            fig_dir.mkdir(parents=True, exist_ok=True)
            fig_path.write_bytes(base64.b64decode(data_uri.split(",", 1)[-1]))
        out.append({k: v for k, v in fig.items() if k != "image_base64"} | {"file": fname})
    return out


def deserialize_research_state(data: Dict[str, Any], pdf_dir: Path) -> Dict[str, Any]:
    """Rehydrate a serialized research_state, loading offloaded PDF bytes back
    into memory as raw bytes so every existing consumer sees the same contract."""
    for source in data.get("all_sources", {}).values():
        fname = source.pop("_uploaded_pdf_file", None)
        if fname:
            pdf_path = pdf_dir / fname
            if pdf_path.exists():
                source["uploaded_pdf"] = pdf_path.read_bytes()
    return data

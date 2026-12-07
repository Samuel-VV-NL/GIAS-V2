#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
PDF Fetcher Utility
Downloads the PDF for a source so the user does not have to upload it.

Candidates, tried in order until one returns a PDF (#121):
  1. pdf_url (direct PDF link from the search API)
  2. every direct PDF link OpenAlex knows for the source's DOI
  3. url (the webpage), which sometimes serves the PDF itself

Uses the shared HTTP client (core/utils/http_client.py), so each request is
recorded for the admin view, and identifies as GuardIAS like the other API
clients. Safe to call from background threads — no Streamlit or session state access.
"""

import logging
from typing import Optional
from urllib.parse import urlparse

from core.utils.config_loader import get_contact_email
from core.utils.http_client import http_get
from functionalities.source_finding.api.openalex_search import openalex_pdf_urls

logger = logging.getLogger(__name__)

_PDF_MAGIC = b"%PDF"
_PDF_MIME = "application/pdf"
_HEADERS = {
    "User-Agent": f"GuardIAS/1.0 (contact: {get_contact_email()})",
    "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.8",
}


def fetch_pdf_from_url(
    url: str,
    timeout: int = 15,
) -> tuple[Optional[bytes], str, Optional[str]]:
    """
    Attempt to fetch a PDF from a URL.

    Args:
        url:     URL to fetch — either a direct PDF link or a webpage URL.
        timeout: Request timeout in seconds.

    Returns:
        (pdf_bytes, 'done', None)       — valid PDF fetched
        (None, 'blocked', error_msg)    — HTTP error status or non-PDF content
        (None, 'error', error_msg)      — network/unexpected failure
    """
    host = urlparse(url).netloc or url
    try:
        # One try only: the next candidate link is the fallback, and retrying a
        # slow server would hold the fetch job up to 4 × timeout per link.
        response = http_get(url, headers=_HEADERS, timeout=timeout, retry=False)
    except Exception as e:
        return None, "error", f"Fetch failed ({type(e).__name__}) from {host}"

    if response.status_code >= 400:
        return None, "blocked", f"HTTP {response.status_code} from {host}"

    content: bytes = response.content
    if not content:
        return None, "blocked", f"Empty response from {host}"

    # Check MIME type first (most reliable)
    if _PDF_MIME in response.headers.get("content-type", ""):
        logger.debug("Fetched PDF via content-type from %s (%d bytes)", url, len(content))
        return content, "done", None

    # Fall back to magic bytes check (e.g. S3 serves PDFs as binary/octet-stream)
    if content.startswith(_PDF_MAGIC):
        logger.debug("Fetched PDF via magic bytes from %s (%d bytes)", url, len(content))
        return content, "done", None

    return None, "blocked", f"Webpage instead of a PDF from {host}"


def _doi_from(doi: Optional[str], url: Optional[str]) -> Optional[str]:
    """The source's DOI, or the one in a doi.org link (Semantic Scholar and Europe PMC
    sometimes give only the link)."""
    if doi:
        return doi
    if url and "doi.org/" in url:
        return url.split("doi.org/", 1)[1] or None
    return None


def fetch_pdf_for_source(
    pdf_url: Optional[str],
    url: Optional[str],
    doi: Optional[str] = None,
    timeout: int = 15,
) -> tuple[Optional[bytes], str, Optional[str]]:
    """
    Try pdf_url, then OpenAlex's PDF links for the DOI, then url; first PDF wins.

    The OpenAlex lookup runs only when pdf_url fails or is absent, so sources
    that already have a working link cost no extra request.

    Returns the same 3-tuple as fetch_pdf_from_url. On failure the message lists
    each attempt ("HTTP 403 from a.org; Webpage instead of a PDF from b.org"),
    and the status is 'blocked' if any link answered, else 'error'.
    """
    tried: list[str] = []
    failures: list[tuple[str, str]] = []

    def attempt(candidates) -> Optional[bytes]:
        for link in candidates:
            if not link or link in tried:
                continue
            tried.append(link)
            data, status, error = fetch_pdf_from_url(link, timeout=timeout)
            if status == "done":
                return data
            failures.append((status, error))
        return None

    data = attempt([pdf_url])
    if data is None:
        found_doi = _doi_from(doi, url)
        data = attempt((openalex_pdf_urls(found_doi) if found_doi else []) + [url])
    if data is not None:
        return data, "done", None

    if not failures:
        return None, "error", "No URL available to fetch PDF from."
    status = "blocked" if any(s == "blocked" for s, _ in failures) else "error"
    return None, status, "; ".join(error for _, error in failures)

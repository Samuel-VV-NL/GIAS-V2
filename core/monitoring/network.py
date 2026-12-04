# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Network records (#66): one http_calls row per external HTTP request.

    response = timed_request(session.request, "GET", url, params=..., timeout=15)

wraps any requests-style `send(method, url, **kwargs)`: it times the call,
records it and returns the response (or re-raises). core/utils/http_client.py
goes through it, so every API that uses http_get/http_post is tracked; the few
call sites that use requests directly (Tavily, PhyloPic, species photo,
Mistral embeddings) call timed_request themselves. PDF downloads through
Haystack's fetcher are recorded with record_http_call, one row per PDF.

Stored: source, host, URL path, status, latency, bytes received, retries,
paid credits. Never the query string or headers: they carry search terms and,
for some APIs, keys. Mistral chat calls go through the OpenAI client and are
counted in llm_calls only.
"""

import time
from typing import Callable, Optional
from urllib.parse import urlsplit

from core.monitoring import store
from core.monitoring.context import current_run_id, utc_now
from core.utils.session_context import get_session_id

# Host (or a parent domain of it) -> source name shown in the admin view.
_SOURCES = {
    "gbif.org": "GBIF",
    "marinespecies.org": "WRiMS",
    "iucnredlist.org": "IUCN",
    "easin.jrc.ec.europa.eu": "EASIN",
    "aquanisresearch.com": "AquaNIS",
    "cabi.org": "CABI",
    "semanticscholar.org": "Semantic Scholar",
    "ebi.ac.uk": "Europe PMC",
    "europepmc.org": "Europe PMC",
    "pmc-oa-opendata.s3.amazonaws.com": "PMC open data",
    "doi.org": "DOI links",
    "api.openalex.org": "OpenAlex",
    "doaj.org": "DOAJ",
    "serpapi.com": "SerpAPI",
    "api.tavily.com": "Tavily",
    "api.mistral.ai": "Mistral",
    "phylopic.org": "PhyloPic",
    "wikimedia.org": "Wikimedia",
    "wikipedia.org": "Wikipedia",
    "inaturalist.org": "iNaturalist",
}
# Providers that bill a fixed number of credits per successful request.
_CREDITS_PER_CALL = {"SerpAPI": 1}


def source_of(host: str) -> str:
    host = host.lower()
    for domain, name in _SOURCES.items():
        if host == domain or host.endswith("." + domain):
            return name
    return "other"


def record_http_call(method: str, url: str, status_code: Optional[int], latency_ms: int, *,
                     bytes_in: Optional[int] = None, retries: Optional[int] = None,
                     credits: Optional[float] = None, error: Optional[str] = None) -> None:
    parts = urlsplit(url)
    host = parts.hostname or ""
    source = source_of(host)
    if credits is None and status_code == 200:
        credits = _CREDITS_PER_CALL.get(source)
    store.execute(
        "INSERT INTO http_calls (run_id, session_id, ts, source, host, method, endpoint_path,"
        " status_code, latency_ms, bytes_in, retries, credits, error)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (current_run_id(), get_session_id(), utc_now(), source, host, method.upper(), parts.path or "/",
         status_code, latency_ms, bytes_in, retries, credits, error),
    )


def timed_request(send: Callable, method: str, url: str, *,
                  credits: Optional[Callable] = None, **kwargs):
    """send(method, url, **kwargs), recorded. `credits(response)` gives the paid
    credits a provider reports in its reply (Tavily); errors in it are ignored."""
    started = time.perf_counter()
    try:
        response = send(method, url, **kwargs)
    except Exception as exc:
        record_http_call(method, url, None, _ms_since(started), error=type(exc).__name__)
        raise
    used = None
    if credits is not None:
        try:
            used = credits(response)
        except Exception:
            pass
    record_http_call(method, url, response.status_code, _ms_since(started),
                     bytes_in=_bytes_in(response, kwargs.get("stream", False)),
                     retries=_retries(response), credits=used)
    return response


def _bytes_in(response, stream: bool) -> Optional[int]:
    length = response.headers.get("Content-Length")
    if length and length.isdigit():
        return int(length)
    # A non-streamed body is read by the caller anyway; a streamed one is not forced.
    return None if stream else len(response.content)


def _retries(response) -> Optional[int]:
    retry = getattr(getattr(response, "raw", None), "retries", None)
    history = getattr(retry, "history", None)
    return None if history is None else len(history)


def _ms_since(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)

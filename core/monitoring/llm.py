# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
LLM usage records (#75): one row per Mistral call.

Each row carries the run id (when inside a job) and the workspace id (always),
so every token can be summed per run, per workspace and, through the
workspaces an account owns (#76), per account. No prompt or reply text is stored.
"""

import time
from dataclasses import dataclass
from typing import Any, Optional

from core.monitoring import store
from core.monitoring.context import current_run_id, utc_now
from core.utils.session_context import get_session_id


@dataclass
class LlmCall:
    agent: str
    model_requested: Optional[str]
    latency_ms: int
    model_served: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None
    pages: Optional[int] = None
    finish_reason: Optional[str] = None
    error: Optional[str] = None


def record_llm_call(call: LlmCall) -> None:
    store.execute(
        "INSERT INTO llm_calls (run_id, session_id, ts, agent, model_requested, model_served,"
        " input_tokens, output_tokens, cached_tokens, pages, latency_ms, finish_reason, error)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (current_run_id(), get_session_id(), utc_now(), call.agent, call.model_requested, call.model_served,
         call.input_tokens, call.output_tokens, call.cached_tokens, call.pages, call.latency_ms,
         call.finish_reason, call.error),
    )


def chat_call(agent: str, model_requested: str, latency_ms: int, reply_meta: dict[str, Any]) -> LlmCall:
    """LlmCall from a Haystack chat reply's meta: {model, finish_reason, usage{...}}.
    All replies of one completion share the same usage, so the first reply is enough."""
    usage = reply_meta.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    return LlmCall(
        agent=agent, model_requested=model_requested, latency_ms=latency_ms,
        model_served=reply_meta.get("model"),
        input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
        cached_tokens=details.get("cached_tokens"), finish_reason=reply_meta.get("finish_reason"),
    )


def ms_since(started: float) -> int:
    """Milliseconds since a time.perf_counter() value."""
    return round((time.perf_counter() - started) * 1000)

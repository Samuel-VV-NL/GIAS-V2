#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Collect failed sub-requests of multi-endpoint API clients (#52).

Clients like GBIF fire ~10 endpoint calls per name and swallow each network
error into an empty result, so "no data" and "endpoint down" look identical to
the caller. Clients call record_failure(name) in their except branch; the
caller wraps the client call in collect() to read the names afterwards. Return
values of the clients stay unchanged.

A ContextVar scopes the list to one call, so concurrent names/databases never
mix. Worker threads don't inherit the context, hence submit_in_context().
"""

import contextvars
from contextlib import contextmanager
from typing import List

_failures: contextvars.ContextVar = contextvars.ContextVar("subrequest_failures", default=None)


@contextmanager
def collect():
    """Yield a list that fills with the failed sub-request names recorded inside the block."""
    failed: List[str] = []
    token = _failures.set(failed)
    try:
        yield failed
    finally:
        _failures.reset(token)


def record_failure(name: str) -> None:
    """Note a swallowed sub-request failure. No-op outside collect()."""
    failed = _failures.get()
    if failed is not None:
        failed.append(name)  # list.append is atomic, safe from worker threads


def submit_in_context(executor, fn, *args):
    """executor.submit() that carries the current collect() scope into the worker thread."""
    return executor.submit(contextvars.copy_context().run, fn, *args)

# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Model prices (#75): core/config/model_prices.json, edited by hand.

The store keeps tokens and pages, never money. Cost is computed here when
someone asks, from the price in force on the call's date, so fixing or adding
a price corrects every past call too.

File layout: {"currency": "USD", "models": {name: [entry, ...]}}, each entry
{"effective_from": "YYYY-MM-DD", "input_per_1m", "cached_input_per_1m",
"output_per_1m", "per_1k_pages"} (only the fields that model is billed by). A
price change adds an entry.
"""

import json
from collections.abc import Mapping
from typing import Any, Optional

from core.utils.config_loader import get_project_root


def load_prices() -> dict[str, Any]:
    """The price file, read fresh on every call so edits apply at once."""
    with open(get_project_root() / "core" / "config" / "model_prices.json", encoding="utf-8") as f:
        return json.load(f)


def call_cost(call: Mapping, prices: dict[str, Any]) -> Optional[float]:
    """Cost of one llm_calls row in the file's currency; None when its model or a
    needed price is missing, so a gap shows as unknown instead of as free."""
    input_tokens, output_tokens, pages = call["input_tokens"], call["output_tokens"], call["pages"]
    if not (input_tokens or output_tokens or pages):
        return 0.0  # nothing billed (e.g. a failed call)
    entry = _entry(prices, call["model_served"], call["model_requested"], call["ts"][:10])
    if entry is None:
        return None
    # Cached input tokens are part of input_tokens. With a cached price they are
    # billed at it; without one, at the normal input price (an upper bound).
    cached = (call["cached_tokens"] or 0) if entry.get("cached_input_per_1m") is not None else 0
    cost = cached * entry.get("cached_input_per_1m", 0) / 1e6
    for amount, field, per in (((input_tokens or 0) - cached, "input_per_1m", 1e6),
                               (output_tokens, "output_per_1m", 1e6), (pages, "per_1k_pages", 1e3)):
        if amount:
            if entry.get(field) is None:
                return None
            cost += amount * entry[field] / per
    return cost


def _entry(prices: dict[str, Any], served: Optional[str], requested: Optional[str], day: str) -> Optional[dict]:
    """The entry in force on `day` for the served model, else the configured alias.
    Before the first known entry, the first entry applies."""
    models = prices.get("models", {})
    entries = models.get(served) or models.get(requested)
    if not entries:
        return None
    entries = sorted(entries, key=lambda e: e["effective_from"])
    in_force = [e for e in entries if e["effective_from"] <= day]
    return in_force[-1] if in_force else entries[0]

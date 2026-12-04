# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Summaries of the metrics store (#68) for the admin view (#30).

Every function takes a UTC date range [since, until) as 'YYYY-MM-DD' strings
and returns a pandas DataFrame, so a view only picks the range and draws.
Cost is computed here from core/config/model_prices.json (never stored), so a
price fix changes past runs on the next query. A call whose price is unknown
counts in `unpriced_calls` and adds nothing to cost: cost is then a lower bound.
"""

from datetime import datetime, timedelta, timezone

import pandas as pd

from core.monitoring import store
from core.monitoring.prices import call_cost, load_prices


def currency() -> str:
    return load_prices().get("currency", "USD")


def default_range(days: int = 7) -> tuple[str, str]:
    """[today - days + 1, tomorrow) in UTC dates."""
    today = datetime.now(timezone.utc).date()
    return (today - timedelta(days=days - 1)).isoformat(), (today + timedelta(days=1)).isoformat()


def llm_calls(since: str, until: str) -> pd.DataFrame:
    """One row per LLM call, with its cost (NaN when the price is unknown)."""
    rows = store.read_rows("SELECT * FROM llm_calls WHERE ts >= ? AND ts < ?", (since, until))
    prices = load_prices()
    for row in rows:
        row["cost"] = call_cost(row, prices)
    return pd.DataFrame(rows, columns=[
        "id", "run_id", "session_id", "ts", "agent", "model_requested", "model_served", "input_tokens",
        "output_tokens", "cached_tokens", "pages", "latency_ms", "finish_reason", "error", "cost"])


def run_summaries(since: str, until: str) -> pd.DataFrame:
    """One row per run started in the range, with its totals.

    `overlapping` = other runs on the same app process host that ran at the same
    time: process CPU and memory are exact for the run only when it is 0.
    `wall_s` is empty for a run without an end: still running, or cut off by an
    app restart (its status then stays 'running')."""
    runs = pd.DataFrame(store.read_rows(
        """
        SELECT r.run_id, r.session_id, r.kind, r.species, r.started_at, r.ended_at, r.status,
               (julianday(r.ended_at) - julianday(r.started_at)) * 86400.0 AS wall_s,
               r.process_cpu_s, r.process_rss_peak_mb,
               (SELECT COUNT(*) FROM runs o WHERE o.run_id != r.run_id AND o.host IS r.host
                   AND o.started_at < COALESCE(r.ended_at, '9999') AND COALESCE(o.ended_at, '9999') > r.started_at)
                   AS overlapping,
               (SELECT COUNT(*) FROM http_calls h WHERE h.run_id = r.run_id) AS http_calls,
               (SELECT COUNT(*) FROM http_calls h WHERE h.run_id = r.run_id
                   AND (h.status_code IS NULL OR h.status_code >= 400)) AS http_failures,
               (SELECT COALESCE(SUM(h.bytes_in), 0) FROM http_calls h WHERE h.run_id = r.run_id) / 1e6 AS mb_in,
               (SELECT COALESCE(SUM(h.credits), 0) FROM http_calls h WHERE h.run_id = r.run_id) AS credits
        FROM runs r WHERE r.started_at >= ? AND r.started_at < ? ORDER BY r.started_at DESC
        """, (since, until)), columns=[
        "run_id", "session_id", "kind", "species", "started_at", "ended_at", "status", "wall_s", "process_cpu_s",
        "process_rss_peak_mb", "overlapping", "http_calls", "http_failures", "mb_in", "credits"])
    llm = _llm_by_run(runs["run_id"].tolist())
    out = runs.merge(llm, on="run_id", how="left")
    for column in ("llm_calls", "input_tokens", "output_tokens", "ocr_pages", "unpriced_calls"):
        out[column] = out[column].fillna(0).astype(int)
    out["llm_cost"] = out["llm_cost"].fillna(0.0)
    return out


def _llm_by_run(run_ids: list[str]) -> pd.DataFrame:
    columns = ["run_id", "llm_calls", "input_tokens", "output_tokens", "ocr_pages", "llm_cost", "unpriced_calls"]
    if not run_ids:
        return pd.DataFrame(columns=columns)
    marks = ",".join("?" * len(run_ids))
    rows = store.read_rows(f"SELECT * FROM llm_calls WHERE run_id IN ({marks})", tuple(run_ids))
    prices = load_prices()
    totals: dict[str, dict] = {}
    for row in rows:
        t = totals.setdefault(row["run_id"], dict.fromkeys(columns[1:], 0))
        cost = call_cost(row, prices)
        t["llm_calls"] += 1
        t["input_tokens"] += row["input_tokens"] or 0
        t["output_tokens"] += row["output_tokens"] or 0
        t["ocr_pages"] += row["pages"] or 0
        t["llm_cost"] += cost or 0.0
        t["unpriced_calls"] += cost is None
    return pd.DataFrame([{"run_id": k, **v} for k, v in totals.items()], columns=columns)


def daily_totals(since: str, until: str) -> pd.DataFrame:
    """Per UTC day: runs, workspaces, LLM cost and tokens, network calls, MB and credits."""
    runs = store.read_rows(
        "SELECT substr(started_at, 1, 10) AS day, COUNT(*) AS runs, COUNT(DISTINCT session_id) AS workspaces"
        " FROM runs WHERE started_at >= ? AND started_at < ? GROUP BY day", (since, until))
    http = store.read_rows(
        "SELECT substr(ts, 1, 10) AS day, COUNT(*) AS http_calls, COALESCE(SUM(bytes_in), 0) / 1e6 AS mb_in,"
        " COALESCE(SUM(credits), 0) AS credits FROM http_calls WHERE ts >= ? AND ts < ? GROUP BY day", (since, until))
    calls = llm_calls(since, until)
    calls["day"] = calls["ts"].str[:10]
    llm = calls.groupby("day").agg(
        llm_cost=("cost", lambda c: c.fillna(0).sum()), unpriced_calls=("cost", lambda c: int(c.isna().sum())),
        input_tokens=("input_tokens", "sum"), output_tokens=("output_tokens", "sum")).reset_index()
    out = pd.DataFrame({"day": pd.date_range(since, until, inclusive="left").strftime("%Y-%m-%d")})
    for part in (pd.DataFrame(runs, columns=["day", "runs", "workspaces"]),
                 pd.DataFrame(http, columns=["day", "http_calls", "mb_in", "credits"]), llm):
        out = out.merge(part, on="day", how="left")
    return out.set_index("day").apply(pd.to_numeric).fillna(0).reset_index()


def llm_by_model(since: str, until: str) -> pd.DataFrame:
    calls = llm_calls(since, until)
    calls["model"] = calls["model_served"].fillna(calls["model_requested"])
    return (calls.groupby("model", dropna=False)
            .agg(calls=("id", "count"), input_tokens=("input_tokens", "sum"), output_tokens=("output_tokens", "sum"),
                 ocr_pages=("pages", "sum"), cost=("cost", lambda c: c.fillna(0).sum()),
                 unpriced_calls=("cost", lambda c: int(c.isna().sum())), errors=("error", "count"))
            .reset_index().sort_values("cost", ascending=False))


def network_by_source(since: str, until: str) -> pd.DataFrame:
    """Per external source: calls, failures, latency, MB received, retries, credits."""
    rows = pd.DataFrame(store.read_rows(
        "SELECT source, status_code, latency_ms, bytes_in, retries, credits FROM http_calls WHERE ts >= ? AND ts < ?",
        (since, until)), columns=["source", "status_code", "latency_ms", "bytes_in", "retries", "credits"])
    rows["failed"] = rows["status_code"].isna() | (rows["status_code"] >= 400)
    out = (rows.groupby("source")
           .agg(calls=("source", "count"), failures=("failed", "sum"), median_ms=("latency_ms", "median"),
                p90_ms=("latency_ms", lambda s: s.quantile(0.9)), mb_in=("bytes_in", lambda b: b.sum() / 1e6),
                retries=("retries", "sum"), credits=("credits", "sum"))
           .reset_index())
    out["failure_rate"] = out["failures"] / out["calls"]
    return out.sort_values("calls", ascending=False)


def kind_durations(since: str, until: str) -> pd.DataFrame:
    """Per run kind (search, research, extract, report, ...): how long and how heavy."""
    runs = run_summaries(since, until)
    runs = runs[runs["status"] == "done"]
    return (runs.groupby("kind")
            .agg(runs=("run_id", "count"), median_s=("wall_s", "median"), p90_s=("wall_s", lambda s: s.quantile(0.9)),
                 median_cpu_s=("process_cpu_s", "median"), max_rss_mb=("process_rss_peak_mb", "max"),
                 median_cost=("llm_cost", "median"))
            .reset_index().sort_values("median_s", ascending=False))


def process_series(since: str, until: str) -> pd.DataFrame:
    """Per-minute process samples, with CPU % (one core = 100) between samples."""
    df = pd.DataFrame(store.read_rows(
        "SELECT ts, host, pid, rss_mb, cpu_s, threads, active_runs FROM process_samples"
        " WHERE ts >= ? AND ts < ? ORDER BY ts", (since, until)),
        columns=["ts", "host", "pid", "rss_mb", "cpu_s", "threads", "active_runs"])
    df["time"] = pd.to_datetime(df["ts"], utc=True, format="ISO8601")
    per_process = df.groupby(["host", "pid"])
    seconds = per_process["time"].diff().dt.total_seconds()
    df["cpu_percent"] = (per_process["cpu_s"].diff() / seconds * 100).clip(lower=0)
    return df


def top_species(since: str, until: str, limit: int = 10) -> pd.DataFrame:
    return pd.DataFrame(store.read_rows(
        "SELECT species, COUNT(*) AS runs, COUNT(DISTINCT session_id) AS workspaces FROM runs"
        " WHERE started_at >= ? AND started_at < ? AND species IS NOT NULL"
        " GROUP BY species ORDER BY runs DESC LIMIT ?", (since, until, limit)),
        columns=["species", "runs", "workspaces"])


def run_detail(run_id: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """One run's LLM calls per agent and network calls per source."""
    calls = pd.DataFrame(store.read_rows("SELECT * FROM llm_calls WHERE run_id = ?", (run_id,)))
    if calls.empty:
        llm = pd.DataFrame(columns=["agent", "calls", "input_tokens", "output_tokens", "cost", "unpriced_calls", "errors"])
    else:
        prices = load_prices()
        calls["cost"] = [call_cost(row, prices) for row in calls.to_dict("records")]
        llm = (calls.groupby("agent")
               .agg(calls=("id", "count"), input_tokens=("input_tokens", "sum"), output_tokens=("output_tokens", "sum"),
                    cost=("cost", lambda c: c.fillna(0).sum()), unpriced_calls=("cost", lambda c: int(c.isna().sum())),
                    errors=("error", "count"))
               .reset_index().sort_values("cost", ascending=False))
    http = pd.DataFrame(store.read_rows(
        "SELECT source, COUNT(*) AS calls,"
        " SUM(status_code IS NULL OR status_code >= 400) AS failures,"
        " COALESCE(SUM(bytes_in), 0) / 1e6 AS mb_in, COALESCE(SUM(credits), 0) AS credits,"
        " CAST(AVG(latency_ms) AS INTEGER) AS mean_ms"
        " FROM http_calls WHERE run_id = ? GROUP BY source ORDER BY calls DESC", (run_id,)),
        columns=["source", "calls", "failures", "mb_in", "credits", "mean_ms"])
    return llm, http


def unpriced_models(since: str, until: str) -> list[str]:
    """Models with calls in the range whose cost is unknown: fill their price in
    core/config/model_prices.json."""
    calls = llm_calls(since, until)
    missing = calls[calls["cost"].isna()]
    return sorted(set(missing["model_served"].fillna(missing["model_requested"]).dropna()))

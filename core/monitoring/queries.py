# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Summaries of the metrics store (#68) for the admin view (#30).

Every function takes a UTC date range [since, until) as 'YYYY-MM-DD' strings
and returns a pandas DataFrame, so a view only picks the range and draws.
Cost is computed here from core/config/model_prices.json (never stored), so a
price fix changes past runs on the next query. A call whose price is unknown
counts in `unpriced_calls` and adds nothing to cost: cost is then a lower bound.

A session is a workspace (session_id = the gias_cid token): one person's
browser, across all its searches, until accounts (#28) group workspaces.
"""

from datetime import datetime, timedelta, timezone

import pandas as pd

from core.monitoring import store
from core.monitoring.prices import call_cost, load_prices

_LLM_COLUMNS = ["id", "run_id", "session_id", "ts", "agent", "model_requested", "model_served", "input_tokens",
                "output_tokens", "cached_tokens", "pages", "latency_ms", "finish_reason", "error", "cost"]
_LLM_TOTALS = ["calls", "input_tokens", "output_tokens", "ocr_pages", "cost", "unpriced_calls", "errors"]
_HTTP_COLUMNS = ["run_id", "session_id", "source", "status_code", "latency_ms", "bytes_in", "retries", "credits"]
_HTTP_TOTALS = ["calls", "failures", "failure_rate", "median_ms", "p90_ms", "mb_in", "retries", "credits"]
# Mistral calls made outside agents.json (no chat generator).
_NON_CHAT_AGENTS = {"ocr": "Reads uploaded and fetched PDFs (Mistral OCR, billed per page)",
                    "embeddings": "Finds the paper passage behind each extracted fact (Mistral embeddings)"}


def currency() -> str:
    return load_prices().get("currency", "USD")


def default_range(days: int = 7) -> tuple[str, str]:
    """[today - days + 1, tomorrow) in UTC dates."""
    today = datetime.now(timezone.utc).date()
    return (today - timedelta(days=days - 1)).isoformat(), (today + timedelta(days=1)).isoformat()


# --- building blocks -----------------------------------------------------------

def _priced(rows: list[dict]) -> pd.DataFrame:
    """llm_calls rows with their cost (NaN when the price is unknown)."""
    prices = load_prices()
    for row in rows:
        row["cost"] = call_cost(row, prices)
    return pd.DataFrame(rows, columns=_LLM_COLUMNS)


def _llm_totals(calls: pd.DataFrame, by: str) -> pd.DataFrame:
    """LLM calls summed per `by` (agent, model, run_id, session_id)."""
    if calls.empty:
        return pd.DataFrame(columns=[by, *_LLM_TOTALS])
    return (calls.groupby(by, dropna=False)
            .agg(calls=("id", "count"), input_tokens=("input_tokens", "sum"), output_tokens=("output_tokens", "sum"),
                 ocr_pages=("pages", "sum"), cost=("cost", lambda c: c.fillna(0).sum()),
                 unpriced_calls=("cost", lambda c: int(c.isna().sum())), errors=("error", "count"))
            .reset_index().sort_values("cost", ascending=False))


def _http_rows(where: str, params: tuple) -> pd.DataFrame:
    rows = pd.DataFrame(store.read_rows(f"SELECT {', '.join(_HTTP_COLUMNS)} FROM http_calls WHERE {where}", params),
                        columns=_HTTP_COLUMNS)
    rows["failed"] = rows["status_code"].isna() | (rows["status_code"] >= 400)
    return rows


def _http_totals(rows: pd.DataFrame, by: str) -> pd.DataFrame:
    """Network calls summed per `by` (source, run_id, session_id). A failure is no
    response or a status >= 400 (a 404 'not found' counts too)."""
    if rows.empty:
        return pd.DataFrame(columns=[by, *_HTTP_TOTALS])
    out = (rows.groupby(by)
           .agg(calls=(by, "count"), failures=("failed", "sum"), median_ms=("latency_ms", "median"),
                p90_ms=("latency_ms", lambda s: s.quantile(0.9)), mb_in=("bytes_in", lambda b: b.sum() / 1e6),
                retries=("retries", "sum"), credits=("credits", "sum"))
           .reset_index())
    out["failure_rate"] = out["failures"] / out["calls"]
    return out.sort_values("calls", ascending=False)


def _with_zeros(df: pd.DataFrame, columns: list[str], cost: str | None = None) -> pd.DataFrame:
    """Missing totals after a left merge are 0 (nothing happened), not unknown."""
    for column in columns:
        df[column] = df[column].fillna(0).astype(int)
    if cost:
        df[cost] = df[cost].fillna(0.0)
    return df


# --- per call / per range ------------------------------------------------------

def llm_calls(since: str, until: str) -> pd.DataFrame:
    """One row per LLM call, with its cost (NaN when the price is unknown)."""
    return _priced(store.read_rows("SELECT * FROM llm_calls WHERE ts >= ? AND ts < ?", (since, until)))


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
    llm = _llm_totals(calls, "day").rename(columns={"cost": "llm_cost"})[
        ["day", "llm_cost", "unpriced_calls", "input_tokens", "output_tokens"]]
    out = pd.DataFrame({"day": pd.date_range(since, until, inclusive="left").strftime("%Y-%m-%d")})
    for part in (pd.DataFrame(runs, columns=["day", "runs", "workspaces"]),
                 pd.DataFrame(http, columns=["day", "http_calls", "mb_in", "credits"]), llm):
        out = out.merge(part, on="day", how="left")
    return out.set_index("day").apply(pd.to_numeric).fillna(0).reset_index()


def llm_by_model(since: str, until: str) -> pd.DataFrame:
    calls = llm_calls(since, until)
    calls["model"] = calls["model_served"].fillna(calls["model_requested"])
    return _llm_totals(calls, "model")


def llm_by_agent(since: str, until: str) -> pd.DataFrame:
    """Every agent GIAS has (agents.json, plus OCR and embeddings), also those
    not called in the range (0 calls), with what it does."""
    from core.utils.generator_factory import _load_all_configs
    known = {name: cfg.get("description", "") for name, cfg in _load_all_configs().items()} | _NON_CHAT_AGENTS
    totals = _llm_totals(llm_calls(since, until), "agent")
    agents = pd.DataFrame({"agent": sorted(set(known) | set(totals["agent"]))})
    agents["description"] = agents["agent"].map(known).fillna("")
    out = _with_zeros(agents.merge(totals, on="agent", how="left"),
                      ["calls", "input_tokens", "output_tokens", "ocr_pages", "unpriced_calls", "errors"], "cost")
    return out.sort_values(["cost", "calls", "agent"], ascending=[False, False, True])


def network_by_source(since: str, until: str) -> pd.DataFrame:
    """Per external source: calls, failures, latency, MB received, retries, credits."""
    return _http_totals(_http_rows("ts >= ? AND ts < ?", (since, until)), "source")


# --- per run / per session -----------------------------------------------------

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
                   AS overlapping
        FROM runs r WHERE r.started_at >= ? AND r.started_at < ? ORDER BY r.started_at DESC
        """, (since, until)), columns=[
        "run_id", "session_id", "kind", "species", "started_at", "ended_at", "status", "wall_s", "process_cpu_s",
        "process_rss_peak_mb", "overlapping"])
    ids = tuple(runs["run_id"])
    marks = ",".join("?" * len(ids)) or "NULL"
    llm = _llm_totals(_priced(store.read_rows(f"SELECT * FROM llm_calls WHERE run_id IN ({marks})", ids)), "run_id")
    http = _http_totals(_http_rows(f"run_id IN ({marks})", ids), "run_id")
    out = (runs.merge(llm.rename(columns={"calls": "llm_calls", "cost": "llm_cost"}).drop(columns="errors"),
                      on="run_id", how="left")
           .merge(http[["run_id", "calls", "failures", "mb_in", "credits"]]
                  .rename(columns={"calls": "http_calls", "failures": "http_failures"}), on="run_id", how="left"))
    out = _with_zeros(out, ["llm_calls", "input_tokens", "output_tokens", "ocr_pages", "unpriced_calls",
                            "http_calls", "http_failures"], "llm_cost")
    out[["mb_in", "credits"]] = out[["mb_in", "credits"]].astype(float).fillna(0.0)
    return out


def session_summaries(since: str, until: str) -> pd.DataFrame:
    """One row per workspace active in the range: what it cost in AI, compute and
    network. Counts every call of the workspace, also those made outside a run."""
    runs = run_summaries(since, until)
    run_totals = (runs.groupby("session_id")
                  .agg(species=("species", lambda s: ", ".join(sorted(set(s.dropna())))), runs=("run_id", "count"),
                       first_run=("started_at", "min"), last_run=("started_at", "max"),
                       run_s=("wall_s", "sum"), cpu_s=("process_cpu_s", lambda c: pd.to_numeric(c).sum()),
                       peak_mb=("process_rss_peak_mb", lambda c: pd.to_numeric(c).max()))
                  .reset_index())
    llm = _llm_totals(llm_calls(since, until), "session_id").rename(columns={"calls": "llm_calls", "cost": "llm_cost"})
    http = _http_totals(_http_rows("ts >= ? AND ts < ?", (since, until)), "session_id").rename(
        columns={"calls": "http_calls", "failures": "http_failures"})
    sessions = pd.DataFrame({"session_id": sorted(set(run_totals["session_id"]) | set(llm["session_id"])
                                                  | set(http["session_id"]))})
    out = (sessions.merge(run_totals, on="session_id", how="left")
           .merge(llm[["session_id", "llm_calls", "input_tokens", "output_tokens", "ocr_pages", "llm_cost",
                       "unpriced_calls"]], on="session_id", how="left")
           .merge(http[["session_id", "http_calls", "http_failures", "mb_in", "credits"]], on="session_id", how="left"))
    out = _with_zeros(out, ["runs", "llm_calls", "input_tokens", "output_tokens", "ocr_pages", "unpriced_calls",
                            "http_calls", "http_failures"], "llm_cost")
    out[["mb_in", "credits"]] = out[["mb_in", "credits"]].astype(float).fillna(0.0)
    out["species"] = out["species"].fillna("")
    return out.sort_values("llm_cost", ascending=False)


def breakdown(column: str, value: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """One run's (column='run_id') or one workspace's (column='session_id') LLM
    calls per agent and network calls per source."""
    if column not in ("run_id", "session_id"):
        raise ValueError(column)
    calls = _priced(store.read_rows(f"SELECT * FROM llm_calls WHERE {column} = ?", (value,)))
    return _llm_totals(calls, "agent"), _http_totals(_http_rows(f"{column} = ?", (value,)), "source")


# --- compute and species -------------------------------------------------------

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


def unpriced_models(since: str, until: str) -> list[str]:
    """Models with calls in the range whose cost is unknown: fill their price in
    core/config/model_prices.json."""
    calls = llm_calls(since, until)
    missing = calls[calls["cost"].isna()]
    return sorted(set(missing["model_served"].fillna(missing["model_requested"]).dropna()))

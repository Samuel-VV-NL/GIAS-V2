# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Admin view (#30): what GIAS runs cost in AI, paid credits, network and the
computer it runs on. A separate small app, never served publicly: there are no
accounts yet (#28), so it is protected by listening on localhost only.

    PYTHONPATH=. shiny run shiny_app/admin.py --port 8001

All numbers come from core/monitoring/queries.py; this file only picks a date
range and draws. It reads the same metrics database as the app
($GIAS_METRICS_DB, else metrics/gias_metrics.sqlite).
"""

from pathlib import Path

import pandas as pd
import plotly
import plotly.graph_objects as go
from shiny import App, reactive, render, ui

from core.monitoring import queries
from shiny_app import shell

_ROOT = Path(__file__).resolve().parent.parent
REFRESH_S = 60
RANGES = {"1": "Last 24 hours", "7": "Last 7 days", "30": "Last 30 days", "365": "Last year"}
# Single-series charts: one brand hue, no legend; the card title names the series.
SERIES = "#136BAE"
INK, GRID = "#3C5867", "#DBE6EA"


app_ui = ui.page_fluid(
    ui.head_content(
        ui.tags.title("GIAS · Admin"),
        ui.tags.link(rel="stylesheet", href="www/gias.css"),
        ui.tags.script(src="plotly/plotly.min.js"),
    ),
    ui.div(
        shell.page_header(
            "Usage and resources",
            "What GIAS runs cost: AI calls, paid search credits, data downloaded and the computer's memory "
            "and CPU. Times are UTC. This page is only reachable from this computer.",
            actions=(
                ui.input_select("range", None, RANGES, selected="7", width="auto"),
                ui.input_action_button("refresh", "Refresh", icon=shell.icon("refresh"), class_="btn-sm gias-btn-quiet"),
            ),
        ),
        ui.output_ui("price_warning"),
        ui.output_ui("headline"),
        ui.navset_underline(
            ui.nav_panel(
                "Costs",
                ui.layout_columns(
                    ui.card(ui.card_header(ui.output_text("cost_title", inline=True)), ui.output_ui("cost_chart")),
                    ui.card(ui.card_header("Runs per day"), ui.output_ui("runs_chart")),
                    col_widths={"sm": 12, "lg": 6}, class_="mt-3",
                ),
                ui.card(ui.card_header(shell.with_help(
                    "AI cost per agent",
                    "Every agent GIAS has, also those not used in this range (0 calls). Verification only runs "
                    "on Extract, the narrative and regulatory agents only on a report build, the custom agents "
                    "only for custom topics.")), ui.output_data_frame("agents_table"), class_="mt-3"),
                ui.card(ui.card_header("AI cost per model"), ui.output_data_frame("models_table"), class_="mt-3"),
            ),
            ui.nav_panel(
                "Sessions",
                ui.card(
                    ui.card_header(shell.with_help(
                        "Every session (workspace)",
                        "A session is one workspace link (gias_cid): one person's browser, across all its searches. "
                        "Counts every call of the workspace, also those made outside a run. CPU is summed over its "
                        "runs; peak memory is the app process's. Click a row for its agents, sources and runs.")),
                    ui.output_data_frame("sessions_table"), class_="mt-3",
                ),
                ui.output_ui("session_detail"),
            ),
            ui.nav_panel(
                "Runs",
                ui.card(
                    ui.card_header(shell.with_help(
                        "Every run (one background job)",
                        "CPU and memory are for the whole app process, so they are exact for a run only when "
                        "'Overlapping' is 0. Click a row for its AI calls and network calls.")),
                    ui.output_data_frame("runs_table"), class_="mt-3",
                ),
                ui.output_ui("run_detail"),
            ),
            ui.nav_panel(
                "Network",
                ui.card(
                    ui.card_header(shell.with_help(
                        "External sources",
                        "One row per website or API GIAS called. The biodiversity databases are free; paid "
                        "credits are Tavily and SerpAPI (Google Scholar). AI chat calls are counted under Costs.")),
                    ui.output_data_frame("network_table"), class_="mt-3",
                ),
            ),
            ui.nav_panel(
                "Computer",
                ui.layout_columns(
                    ui.card(ui.card_header("App memory (MB)"), ui.output_ui("memory_chart")),
                    ui.card(ui.card_header("App CPU (% of one core)"), ui.output_ui("cpu_chart")),
                    col_widths={"sm": 12, "lg": 6}, class_="mt-3",
                ),
                ui.card(ui.card_header("Run time per kind of run"), ui.output_data_frame("kinds_table"), class_="mt-3"),
            ),
            ui.nav_panel(
                "Species",
                ui.card(ui.card_header("Most searched species"), ui.output_data_frame("species_table"), class_="mt-3"),
            ),
            id="tab",
        ),
        class_="container-xl py-4",
    ),
)


def _money(value: float) -> str:
    return f"{value:,.4f}" if value < 1 else f"{value:,.2f}"


def _tile(label: str, value: str, note: str | None = None):
    return ui.div(ui.div(label, class_="gias-admin-label"), ui.div(value, class_="gias-admin-value"),
                  ui.div(note, class_="gias-admin-note") if note else None, class_="gias-admin-tile")


def _chart(fig: go.Figure, empty: str):
    if not fig.data:
        return ui.div(ui.p(empty, class_="mb-0"), class_="gias-empty")
    fig.update_layout(
        height=260, margin=dict(l=8, r=8, t=8, b=8), showlegend=False, plot_bgcolor="white", paper_bgcolor="white",
        font=dict(color=INK, size=12), hoverlabel=dict(bgcolor="white"),
    )
    fig.update_xaxes(showgrid=False, linecolor=GRID)
    fig.update_yaxes(gridcolor=GRID, zeroline=False, rangemode="tozero")
    return ui.HTML(fig.to_html(full_html=False, include_plotlyjs=False,
                               config={"displayModeBar": False, "responsive": True}))


def _bars(x, y, hover: str) -> go.Figure:
    fig = go.Figure()
    if len(x) and any(y):
        fig.add_bar(x=x, y=y, marker=dict(color=SERIES, cornerradius=4), hovertemplate=hover + "<extra></extra>")
        # One label per day, the same on every daily chart.
        fig.update_xaxes(type="date", tickformat="%d %b", dtick=86_400_000)
    return fig


def _line(x, y, hover: str) -> go.Figure:
    fig = go.Figure()
    if len(x):
        fig.add_scatter(x=x, y=y, mode="lines", line=dict(color=SERIES, width=2), hovertemplate=hover + "<extra></extra>")
        fig.update_layout(hovermode="x")
    return fig


def _prepared(df: pd.DataFrame, columns: dict[str, str], rounding: dict[str, int] | None) -> pd.DataFrame:
    """`columns` (source name -> header) of df, rounded, with readable headers."""
    out = df[list(columns)].copy()
    for column, digits in (rounding or {}).items():
        out[column] = pd.to_numeric(out[column], errors="coerce").round(digits)
    return out.rename(columns=columns)


def _table(df: pd.DataFrame, columns: dict[str, str], rounding: dict[str, int] | None = None, **kwargs):
    return render.DataGrid(_prepared(df, columns, rounding), width="100%", **kwargs)


def server(input, output, session):
    currency = queries.currency()

    @reactive.calc
    def date_range() -> tuple[str, str]:
        input.refresh()
        reactive.invalidate_later(REFRESH_S)
        return queries.default_range(int(input.range()))

    @reactive.calc
    def runs() -> pd.DataFrame:
        return queries.run_summaries(*date_range())

    @reactive.calc
    def days() -> pd.DataFrame:
        return queries.daily_totals(*date_range())

    @reactive.calc
    def samples() -> pd.DataFrame:
        return queries.process_series(*date_range())

    @render.ui
    def price_warning():
        missing = queries.unpriced_models(*date_range())
        if not missing:
            return None
        return ui.div(
            ui.strong("Cost is a lower bound. "),
            f"No price for {', '.join(missing)}: those calls count as unknown, not as free. "
            "Add the price in core/config/model_prices.json; past runs update at once.",
            class_="alert alert-warning",
        )

    @render.ui
    def headline():
        r, d, s = runs(), days(), samples()
        unpriced = int(d["unpriced_calls"].sum())
        memory_now = f"{s['rss_mb'].iloc[-1]:,.0f} MB" if not s.empty and pd.notna(s["rss_mb"].iloc[-1]) else "–"
        memory_peak = f"peak {s['rss_mb'].max():,.0f} MB" if not s.empty and s["rss_mb"].notna().any() else None
        failures = int(r["http_failures"].sum())
        return ui.div(
            _tile("Runs", f"{len(r):,}", f"{r['session_id'].nunique():,} workspaces"),
            _tile(f"AI cost ({currency})", _money(float(d["llm_cost"].sum())),
                  f"+ {unpriced} calls without a price" if unpriced else "all calls priced"),
            _tile("Paid search credits", f"{d['credits'].sum():,.0f}", "Tavily + SerpAPI"),
            _tile("Data downloaded", f"{d['mb_in'].sum():,.1f} MB",
                  f"{int(d['http_calls'].sum()):,} requests" + (f", {failures} failed" if failures else "")),
            _tile("App memory now", memory_now, memory_peak),
            class_="gias-admin-tiles",
        )

    @render.text
    def cost_title():
        return f"AI cost per day ({currency})"

    @render.ui
    def cost_chart():
        d = days()
        return _chart(_bars(d["day"], d["llm_cost"], "%{x}: %{y:.4f} " + currency), "No AI calls in this range.")

    @render.ui
    def runs_chart():
        d = days()
        return _chart(_bars(d["day"], d["runs"], "%{x}: %{y} runs"), "No runs in this range.")

    @render.data_frame
    def models_table():
        return _table(queries.llm_by_model(*date_range()), {
            "model": "Model", "calls": "Calls", "input_tokens": "Input tokens", "output_tokens": "Output tokens",
            "ocr_pages": "OCR pages", "cost": f"Cost ({currency})", "unpriced_calls": "Without price",
            "errors": "Errors"}, {"cost": 4})

    @render.data_frame
    def agents_table():
        return _table(queries.llm_by_agent(*date_range()), {
            "agent": "Agent", "description": "What it does", "calls": "Calls", "input_tokens": "Input tokens",
            "output_tokens": "Output tokens", "ocr_pages": "OCR pages", "cost": f"Cost ({currency})",
            "unpriced_calls": "Without price", "errors": "Errors"}, {"cost": 4})

    @reactive.calc
    def sessions() -> pd.DataFrame:
        return queries.session_summaries(*date_range())

    @render.data_frame
    def sessions_table():
        s = sessions().copy()
        s["workspace"] = s["session_id"].map(_workspace_label)
        s["last"] = s["last_run"].fillna("").str[:16].str.replace("T", " ")
        return _table(s, {
            "workspace": "Workspace", "species": "Species", "last": "Last run (UTC)", "runs": "Runs",
            "run_s": "Run seconds", "llm_cost": f"AI cost ({currency})", "llm_calls": "AI calls",
            "unpriced_calls": "Without price", "input_tokens": "Input tokens", "output_tokens": "Output tokens",
            "cpu_s": "CPU s", "peak_mb": "Peak MB", "http_calls": "Requests", "http_failures": "Failed",
            "mb_in": "MB in", "credits": "Credits"},
            {"run_s": 0, "llm_cost": 4, "cpu_s": 1, "peak_mb": 0, "mb_in": 2},
            selection_mode="row", filters=True)

    @render.ui
    def session_detail():
        rows = sessions_table.cell_selection()["rows"]
        if not rows:
            return None
        session_id = sessions().iloc[rows[0]]["session_id"]
        its_runs = runs()[runs()["session_id"] == session_id].copy()
        its_runs["started"] = its_runs["started_at"].str[:16].str.replace("T", " ")
        return _detail_card(f"Workspace {_workspace_label(session_id)}", "session_id", session_id, currency, extra=ui.div(
            ui.h3("Runs", class_="gias-step-title"), _static_table(its_runs, {
                "started": "Started (UTC)", "kind": "Kind", "status": "Status", "wall_s": "Seconds",
                "llm_cost": f"AI cost ({currency})", "http_calls": "Requests", "process_cpu_s": "CPU s"},
                {"wall_s": 1, "llm_cost": 4, "process_cpu_s": 1}), class_="mt-3"))

    @render.data_frame
    def runs_table():
        r = runs().copy()
        r["started"] = r["started_at"].str[:16].str.replace("T", " ")
        return _table(r, {
            "started": "Started (UTC)", "kind": "Kind", "species": "Species", "status": "Status",
            "wall_s": "Seconds", "llm_cost": f"AI cost ({currency})", "llm_calls": "AI calls",
            "unpriced_calls": "Without price", "http_calls": "Requests", "mb_in": "MB in", "credits": "Credits",
            "process_cpu_s": "CPU s", "process_rss_peak_mb": "Peak MB", "overlapping": "Overlapping"},
            {"wall_s": 1, "llm_cost": 4, "mb_in": 2, "process_cpu_s": 1, "process_rss_peak_mb": 0},
            selection_mode="row", filters=True)

    @render.ui
    def run_detail():
        rows = runs_table.cell_selection()["rows"]
        if not rows:
            return None
        run = runs().iloc[rows[0]]
        title = f"{run['kind']} · {run['species'] or 'no species'} · {run['started_at'][:16].replace('T', ' ')}"
        return _detail_card(title, "run_id", run["run_id"], currency)

    @render.data_frame
    def network_table():
        return _table(queries.network_by_source(*date_range()), {
            "source": "Source", "calls": "Requests", "failures": "Failed", "failure_rate": "Failure rate",
            "median_ms": "Median ms", "p90_ms": "p90 ms", "mb_in": "MB in", "retries": "Retries",
            "credits": "Paid credits"}, {"failure_rate": 3, "median_ms": 0, "p90_ms": 0, "mb_in": 2})

    @render.ui
    def memory_chart():
        s = samples()
        return _chart(_line(s["time"], s["rss_mb"], "%{x|%d %b %H:%M}: %{y:,.0f} MB"),
                      "No samples yet: the app records memory once a minute while it runs.")

    @render.ui
    def cpu_chart():
        s = samples().dropna(subset=["cpu_percent"])
        return _chart(_line(s["time"], s["cpu_percent"], "%{x|%d %b %H:%M}: %{y:.0f} %"),
                      "No samples yet: CPU needs two samples a minute apart.")

    @render.data_frame
    def kinds_table():
        return _table(queries.kind_durations(*date_range()), {
            "kind": "Kind", "runs": "Runs done", "median_s": "Median s", "p90_s": "p90 s",
            "median_cpu_s": "Median CPU s", "max_rss_mb": "Max memory MB", "median_cost": f"Median AI cost ({currency})"},
            {"median_s": 1, "p90_s": 1, "median_cpu_s": 1, "max_rss_mb": 0, "median_cost": 4})

    @render.data_frame
    def species_table():
        return _table(queries.top_species(*date_range()), {"species": "Species", "runs": "Runs", "workspaces": "Workspaces"})


def _workspace_label(session_id: str) -> str:
    """Short workspace id; 'default' = calls made outside any workspace (app start-up)."""
    return "outside a workspace" if session_id == "default" else session_id[:8]


def _detail_card(title: str, column: str, value: str, currency: str, extra=None):
    """One run's or one workspace's AI calls per agent and network calls per source."""
    llm, http = queries.breakdown(column, value)
    return ui.card(
        ui.card_header(title),
        ui.layout_columns(
            ui.div(ui.h3("AI calls per agent", class_="gias-step-title"), _static_table(llm, {
                "agent": "Agent", "calls": "Calls", "input_tokens": "In tokens", "output_tokens": "Out tokens",
                "cost": f"Cost ({currency})", "unpriced_calls": "No price", "errors": "Errors"}, {"cost": 4})),
            ui.div(ui.h3("Network calls per source", class_="gias-step-title"), _static_table(http, {
                "source": "Source", "calls": "Calls", "failures": "Failed", "mb_in": "MB in",
                "credits": "Credits", "median_ms": "Median ms"}, {"mb_in": 2, "median_ms": 0})),
            col_widths={"sm": 12, "lg": 6},
        ),
        extra,
        class_="mt-3",
    )


def _static_table(df: pd.DataFrame, columns: dict[str, str], rounding: dict[str, int]):
    if df.empty:
        return ui.p("None.", class_="gias-muted small")
    return ui.HTML(_prepared(df, columns, rounding).to_html(index=False, classes="table table-sm", border=0, na_rep="–"))


app = App(
    app_ui,
    server,
    static_assets={
        "/www": _ROOT / "shiny_app" / "www",
        "/plotly": Path(plotly.__file__).parent / "package_data",
    },
)

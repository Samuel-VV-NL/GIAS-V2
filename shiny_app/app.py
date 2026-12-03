# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
GIAS — Shiny for Python spike (#105, epic #77).

Workspace model: every piece of state belongs to a workspace id, never to
Shiny's per-connection session.id, so accounts (#76) can later map one user to
many workspaces. The id is the same URL token (`gias_cid`) the Streamlit app
uses, so a Streamlit workspace link opens the same cache folder here.

Run from the repo root:  PYTHONPATH=. shiny run shiny_app/app.py
"""

import re
import uuid
from urllib.parse import parse_qs

from shiny import App, reactive, render, req, ui

VIEWS = ["Search", "Knowledge base", "Deep research", "Report"]

# The token becomes a cache folder name, so only accept what uuid4().hex makes;
# anything else (e.g. "../") gets a fresh workspace instead of a path traversal.
_TOKEN_RE = re.compile(r"[0-9a-f]{32}")

app_ui = ui.page_navbar(
    ui.nav_panel("Home", ui.output_text("workspace_label")),
    *[ui.nav_panel(view, ui.p("Not ported yet.")) for view in VIEWS],
    id="view",
    title="GIAS",
)


def server(input, output, session):
    # A network blip rejoins this live session instead of "Disconnected".
    session.allow_reconnect(True)
    workspace_id = reactive.value(None)

    @reactive.effect
    async def _resolve_workspace():
        query = parse_qs(session.clientdata.url_search().lstrip("?"))
        token = query.get("gias_cid", [""])[0]
        if not _TOKEN_RE.fullmatch(token):
            token = uuid.uuid4().hex
            await session.bookmark.update_query_string(f"?gias_cid={token}")
        workspace_id.set(token)

    @render.text
    def workspace_label():
        req(workspace_id())
        return f"Workspace {workspace_id()}"


app = App(app_ui, server)

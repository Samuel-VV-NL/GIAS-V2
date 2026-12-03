# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Research State Management
State initialization and migration for the research interface.
"""

import streamlit as st

from core.research_state import (  # noqa: F401 — re-exported for the Streamlit pages
    ANCHOR_TOPICS,
    DATABASE_INFO_MAP,
    FETCHER_MAP,
    TOPIC_DESCRIPTIONS,
    TOPIC_TO_DASHBOARD_CARD,
    initialize_research_state_with_dcp_sources as _initialize,
)


# A research round runs inside the Streamlit script, so any widget click reruns
# the script and cuts the round off (#102). A click queues the round here and
# reruns; that run draws the topic and filter controls disabled, then runs it.
# Kept outside research_state so the workspace snapshot never restores it.
ROUND_REQUEST_KEY = "research_round_request"


def round_running() -> bool:
    """True while a queued research round is running in this script run."""
    return ROUND_REQUEST_KEY in st.session_state


def initialize_research_state_with_dcp_sources(species_name, universal_id):
    """Streamlit wrapper: the name variants come from the session."""
    return _initialize(species_name, universal_id, st.session_state.get('synonyms_searched'))

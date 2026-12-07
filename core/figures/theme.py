# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""GIAS colours and chart styling for Altair (#142).

One place for the colours every figure uses, so the dashboard and the report
draw a source in the same colour. Values follow the design tokens in
`report_renderer/assets/tokens.css` and `shiny_app/www/gias.css`.
"""

# Design tokens (tokens.css).
INK = "#102A38"
INK_2 = "#3C5867"
SLATE = "#6A828F"
LINE = "#DBE6EA"
PAPER = "#F2F7F8"
CORAL = "#D9544A"
CORAL_SOFT = "#F6DEDB"
KELP = "#2E9E8B"
KELP_SOFT = "#DCEFE9"
EMPTY = "#EEF3F5"  # an unfilled cell: lighter than any data colour

# One colour per source, as on the source chips (.src.is-<db>).
SOURCE_COLOURS = {
    "AquaNIS": "#0E5589",  # --ocean-700
    "EASIN": "#7E86C8",    # --lav
    "GBIF": "#136BAE",     # --ocean
    "WRiMS": "#2E9DB5",    # --cyan-600
    "IUCN": "#2E9E8B",     # --kelp
    "CABI": "#DDA033",     # --gold
}
# Databases vs papers, as in the Insights bars (.gias-bar-db / .gias-bar-lit).
ORIGIN_COLOURS = {"Databases": "#136BAE", "Papers": "#DDA033"}
# Red only for harm (figure catalogue rule); green for benefit.
HARM, BENEFIT = CORAL, KELP

FONT = "Hanken Grotesk, system-ui, sans-serif"

# Applied per chart with `chart.configure(**CONFIG)`: no global Altair theme, so
# nothing else that uses Altair in the same process changes look.
CONFIG = {
    "font": FONT,
    "background": "transparent",
    "view": {"stroke": None},
    "axis": {"labelColor": INK_2, "titleColor": SLATE, "titleFontWeight": "normal", "labelFontSize": 12,
             "titleFontSize": 12, "gridColor": LINE, "domain": False, "ticks": False, "labelPadding": 6,
             "labelLimit": 260},
    "legend": {"orient": "top", "title": None, "labelColor": INK_2, "labelFontSize": 12, "symbolSize": 90},
    "title": {"color": INK_2, "fontWeight": "normal", "fontSize": 12, "anchor": "start"},
}


def source_colour(name: str) -> str:
    return SOURCE_COLOURS.get(name, SLATE)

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
    # One clearly different colour per source, the same in charts, app chips and
    # report chips (#255; gias.css and report.css `.src.is-*` use these hexes, a unit
    # test checks they match). Checked with the dataviz palette validator: AquaNIS,
    # EASIN and Papers (the charts that show sources by colour alone) pass every
    # pair; all six pass side by side. Red stays for harm only.
    "AquaNIS": "#2a78d6",  # blue
    "EASIN": "#eb6834",    # orange
    "Papers": "#7a3fa0",   # purple
    "GBIF": "#1baf7a",     # teal
    "WRiMS": "#eda100",    # yellow
    "IUCN": "#008300",     # green
    "CABI": "#6A828F",     # slate: links only, never in a chart
}
# Databases vs papers, as in the Insights bars (.gias-bar-db / .gias-bar-lit).
# One-hue ramp for counts, light to dark (the dataviz reference blue ramp, steps 100-600):
# the "What GIAS holds" matrix shades its cells with it (#264). Text turns white from SEQUENTIAL_DARK.
SEQUENTIAL = ["#cde2fb", "#b7d3f6", "#9ec5f4", "#86b6ef", "#6da7ec", "#5598e7", "#3987e5", "#2a78d6",
              "#256abf", "#1c5cab", "#184f95"]
SEQUENTIAL_DARK = 6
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

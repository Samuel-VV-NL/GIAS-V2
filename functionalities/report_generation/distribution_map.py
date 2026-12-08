# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Distribution map drawing: status colours and labels, the caption, and the
Plotly choropleth that the Knowledge base and the PDF report both show
(as a static PNG, map_renderer.py).

Country statuses come from the fact memory (`views.country_statuses`): one
answer for the map, the Knowledge base and Insights (#111). This module only
draws them:
  1. a fill of countries by status (NATIVE / INTRODUCED / UNCERTAIN / CONFLICT);
  2. point markers for GBIF occurrence records with coordinates;
  3. a dashed outline of countries reported only in approved papers.

Plotly with built-in Natural Earth geometry: no basemap tiles, so no
tile-provider licensing constraints.
"""

import json
from functools import lru_cache
from pathlib import Path

import pandas as pd
from typing import Dict, Any, Optional
from core.utils.country_codes import ISO2_TO_ISO3

# Shipped ISO-3 world-country polygons (used for country-name → ISO-3 resolution)
_GEOJSON_PATH = Path(__file__).resolve().parents[2] / "core" / "assets" / "world_countries.geojson"

# ---------------------------------------------------------------------------
# Status constants
# ---------------------------------------------------------------------------

COLOR_MAP: Dict[str, str] = {
    "NATIVE":     "#2ecc71",
    "INTRODUCED": "#dc2626",
    "UNCERTAIN":  "#f39c12",
    # Dark brown — magenta read as introduced red (#99).
    "CONFLICT":   "#6b3f1d",
}

LEGEND_LABELS: Dict[str, str] = {
    "NATIVE":     "Native range",
    "INTRODUCED": "Introduced / Established",
    "UNCERTAIN":  "Observed (status unknown)",
    "CONFLICT":   "Conflicting source data",
}

# Compact one-word status labels for per-source provenance detail (hover + table).
SHORT_LABELS: Dict[str, str] = {
    "NATIVE":     "Native",
    "INTRODUCED": "Introduced",
    "UNCERTAIN":  "Uncertain",
}

# Occurrence point markers — a distinct layer from the status fill (a single non-palette
# colour avoids implying a status, since GBIF rarely reports establishmentMeans).
POINT_COLOR: str = "#2563eb"

# Literature-reported countries — drawn as a distinct outline OVER the status fill, so
# provenance (extracted from papers) is unmistakable and overlaps with API data stay visible.
LITERATURE_COLOR: str = "#7c3aed"

# EU-27 member states (ISO-2): the Knowledge base's EU presence list.
EU_COUNTRIES_ISO2: frozenset = frozenset({
    "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI",
    "FR", "GR", "HR", "HU", "IE", "IT", "LT", "LU", "LV", "MT",
    "NL", "PL", "PT", "RO", "SE", "SI", "SK",
})

# ---------------------------------------------------------------------------
# Country name → ISO-2 lookup (covers realistic AquaNIS / marine invasion names)
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# ISO-2 ↔ ISO-3 conversion (ISO-3 required by Plotly / the GeoJSON feature ids)
# ---------------------------------------------------------------------------
# Tables live in core/utils/country_codes.py (shared with the geo normalizer).


def iso2_to_iso3(iso2_code: str) -> Optional[str]:
    """
    Convert ISO 3166-1 alpha-2 (2-letter) country code to ISO 3166-1 alpha-3 (3-letter).
    Required because Plotly / the GeoJSON feature ids use ISO-3.
    """
    if not iso2_code or len(iso2_code.strip()) != 2:
        return None
    return ISO2_TO_ISO3.get(iso2_code.upper().strip())


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Per-source extractors — each returns Dict[str, str] mapping iso2 → status
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Merge + DataFrame builder
# ---------------------------------------------------------------------------


def build_distribution_dataframe(
    statuses: Dict[str, str],
    details: Optional[Dict[str, str]] = None,
) -> Optional[pd.DataFrame]:
    """
    Convert {iso2 → status} to a DataFrame with ISO-3 codes for Plotly.
    Columns: ISO3, iso2, status, status_label, sources_detail
    `details` maps iso2 → per-source provenance string (for hover); missing → ''.
    Returns None if no valid ISO-3 codes are produced.
    """
    details = details or {}
    rows = []
    for iso2, status in statuses.items():
        iso3 = iso2_to_iso3(iso2) if len(iso2) == 2 else (iso2 if len(iso2) == 3 else None)
        if iso3:
            rows.append({
                'ISO3': iso3,
                'iso2': iso2,
                'status': status,
                'status_label': LEGEND_LABELS[status],
                'sources_detail': details.get(iso2, ''),
            })
    if not rows:
        return None
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Choropleth figure builder (shared by the dashboard map and the PDF report)
# ---------------------------------------------------------------------------

def _build_choropleth(df, color_map, legend_labels, points=None, literature_iso3=None, extent="world", bg="white"):
    """
    Build a distribution choropleth figure for the dashboard and report maps.

    Drawn from Plotly's built-in Natural Earth geometry — no basemap tiles, so it has
    no tile-provider licensing constraints. Exported as a static PNG (kaleido) for
    both the Knowledge base and the PDF report.

    - extent="world"  → full global view; extent="europe" → lat [30,72], lon [-25,60]
    - CartoDB-light palette: pale grey land, grey-blue ocean, soft white borders,
      translucent status fills
    - bg: background colour for geo/plot/paper. Default 'white' (required for PDF
      kaleido export). Pass the app paper colour (e.g. '#F2F7F8') for dashboard use
      so the map blends with the page background instead of showing a white square.
    - horizontal legend below the map: status fills, plus self-documenting entries
      for the GBIF occurrence dots, the literature outline, and the grey "No data" land
    - optional occurrence points overlaid as a scattergeo trace
    """
    import plotly.express as px
    import plotly.graph_objects as go

    color_discrete_map = {
        legend_labels["NATIVE"]:     color_map["NATIVE"],
        legend_labels["INTRODUCED"]: color_map["INTRODUCED"],
        legend_labels["UNCERTAIN"]:  color_map["UNCERTAIN"],
        legend_labels["CONFLICT"]:   color_map["CONFLICT"],
    }
    category_orders = {
        "status_label": [
            legend_labels["NATIVE"],
            legend_labels["INTRODUCED"],
            legend_labels["UNCERTAIN"],
            legend_labels["CONFLICT"],
        ]
    }

    fig = px.choropleth(
        df,
        locations='ISO3',
        color='status_label',
        locationmode='ISO-3',
        color_discrete_map=color_discrete_map,
        category_orders=category_orders,
        custom_data=['iso2', 'status_label', 'sources_detail'],
        projection='natural earth',
    )

    # Hover shows the resolved status plus the per-source breakdown when present, so a
    # CONFLICT (or any multi-source) country reveals exactly who said what.
    fig.update_traces(
        hovertemplate=(
            '<b>%{customdata[0]}</b><br>%{customdata[1]}'
            '<br><span style="font-size:11px">%{customdata[2]}</span><extra></extra>'
        ),
        marker_line_color='white',
        marker_line_width=0.6,
        marker_opacity=0.6,  # translucent fills so overlapping regions stay legible
    )

    # Overlay precise occurrence points. Single distinct colour (POINT_COLOR) —
    # occurrence markers are their own layer, not a status, since GBIF rarely
    # reports establishmentMeans.
    if points:
        fig.add_trace(go.Scattergeo(
            lat=[p['lat'] for p in points],
            lon=[p['lon'] for p in points],
            mode='markers',
            name='GBIF occurrence record',
            marker=dict(
                size=6,
                color=POINT_COLOR,
                line=dict(width=0.8, color='white'),
            ),
            hoverinfo='skip',
            showlegend=True,
        ))

    # Echo of the literature layer: a transparent-fill choropleth trace that just draws
    # a distinct border on paper-reported countries. Plotly can't do per-feature dashed
    # outlines, so this is a coarse solid border, not an exact match.
    if literature_iso3:
        fig.add_trace(go.Choropleth(
            locations=literature_iso3,
            locationmode='ISO-3',
            z=[1] * len(literature_iso3),
            colorscale=[[0, 'rgba(0,0,0,0)'], [1, 'rgba(0,0,0,0)']],
            showscale=False,
            marker_line_color=LITERATURE_COLOR,
            marker_line_width=1.8,
            hoverinfo='skip',
            showlegend=False,
        ))
        # Legend-only swatch for the literature outline: the real trace is a border-only
        # choropleth that can't carry a clean legend marker, so draw an off-map square
        # with a purple border to stand in for it.
        fig.add_trace(go.Scattergeo(
            lat=[None], lon=[None],
            mode='markers',
            name='Reported in literature',
            marker=dict(
                size=12, symbol='square',
                color='rgba(0,0,0,0)',
                line=dict(color=LITERATURE_COLOR, width=1.8),
            ),
            hoverinfo='skip',
            showlegend=True,
        ))

    # Legend-only swatch for the base land colour: countries with no data we found keep the
    # grey land fill, so state that grey = no data. Off-map point; always shown.
    fig.add_trace(go.Scattergeo(
        lat=[None], lon=[None],
        mode='markers',
        name='No data',
        marker=dict(
            size=12, symbol='square',
            color='#ececec',
            line=dict(color='#c2cbd1', width=0.5),
        ),
        hoverinfo='skip',
        showlegend=True,
    ))

    # Light CartoDB-style palette keeps the basemap subdued; Europe extent clamps the view.
    geo = dict(
        showframe=False,
        showcoastlines=True,
        coastlinecolor='#c2cbd1',
        coastlinewidth=0.5,
        showocean=True,
        oceancolor='#cdd6db',
        showlakes=True,
        lakecolor='#cdd6db',
        showrivers=False,
        showland=True,
        landcolor='#ececec',
        showcountries=True,
        countrycolor='#ffffff',
        countrywidth=0.6,
        projection_type='natural earth',
        bgcolor=bg,
    )
    if extent == "europe":
        # Europe-focused scope: covers Atlantic coast → Caspian, Mediterranean → Arctic
        geo['lataxis_range'] = [30, 72]
        geo['lonaxis_range'] = [-25, 60]

    fig.update_layout(
        geo=geo,
        plot_bgcolor=bg,
        paper_bgcolor=bg,
        margin=dict(l=0, r=0, t=10, b=50),
        height=480,
        coloraxis_showscale=False,
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=-0.12,
            xanchor="center",
            x=0.5,
            title_text="",
            font=dict(size=12),
        ),
    )

    return fig


# ---------------------------------------------------------------------------
# Country name → ISO-3 index (feeds an extractor's name resolution)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _load_world_geojson() -> Dict[str, Any]:
    """Load the shipped ISO-3 world-country polygons (feature.id == ISO-3)."""
    with open(_GEOJSON_PATH, 'r', encoding='utf-8') as f:
        return json.load(f)


@lru_cache(maxsize=1)
def _country_name_to_iso3_index() -> Dict[str, str]:
    """Build a {lower-cased country name → ISO-3} index from the shipped GeoJSON."""
    return {
        feature['properties']['name'].lower().strip(): feature['id']
        for feature in _load_world_geojson().get('features', [])
        if feature.get('id') and feature.get('properties', {}).get('name')
    }


# ---------------------------------------------------------------------------
# Caption
# ---------------------------------------------------------------------------

def _build_map_caption(
    statuses: Dict[str, str],
    is_part_native: bool,
    unmapped_count: int = 0,
) -> str:
    """Build a summary caption showing country counts per status category."""
    counts = {"NATIVE": 0, "INTRODUCED": 0, "UNCERTAIN": 0, "CONFLICT": 0}
    for status in statuses.values():
        counts[status] = counts.get(status, 0) + 1

    parts = []
    if counts["NATIVE"]:
        parts.append(f"{counts['NATIVE']} native range {'country' if counts['NATIVE'] == 1 else 'countries'}")
    if counts["INTRODUCED"]:
        parts.append(f"{counts['INTRODUCED']} introduced {'country' if counts['INTRODUCED'] == 1 else 'countries'}")
    if counts["UNCERTAIN"]:
        parts.append(f"{counts['UNCERTAIN']} {'country' if counts['UNCERTAIN'] == 1 else 'countries'} with uncertain status")
    if counts["CONFLICT"]:
        parts.append(f"{counts['CONFLICT']} {'country' if counts['CONFLICT'] == 1 else 'countries'} with conflicting source data")

    caption = " · ".join(parts) if parts else "No country data available"

    if unmapped_count:
        caption += (
            f" · {unmapped_count} marine/unmapped "
            f"{'locality' if unmapped_count == 1 else 'localities'} not shown on the country map"
        )

    if is_part_native:
        caption += " · EASIN classifies this species as partially native to the European region"

    return caption


def _iso2_to_name(iso2: str) -> str:
    """Best-effort ISO-2 → display country name via the shipped GeoJSON index."""
    iso3 = iso2_to_iso3(iso2)
    if iso3:
        for name, code in _country_name_to_iso3_index().items():
            if code == iso3:
                return name.title()
    return iso2


# ---------------------------------------------------------------------------
# EU presence panel
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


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
  2. GBIF's own map of every georeferenced occurrence record (Maps API
     density image, #175), a separate layer from the stated statuses;
  3. a dashed outline of countries reported only in approved papers.

Plotly's built-in Natural Earth geometry is the base: no basemap tiles, so no
tile-provider licensing constraints. The GBIF layer is an image of records
only. The map is plate carrée so that image lines up with the countries.
"""

import base64
import json
import math
import re
from functools import lru_cache
from pathlib import Path

import pandas as pd
from typing import Dict, Any, Optional
from core.utils.country_codes import EU_COUNTRIES_ISO2, ISO2_TO_ISO3, ISO3_TO_ISO2  # noqa: F401  (EU list re-exported)

# Shipped country outlines (feature.id == ISO-3), for a country's close-up box (#237).
_GEOJSON_PATH = Path(__file__).resolve().parents[2] / "core" / "assets" / "world_countries.geojson"
# Natural Earth 1:10m countries ({ISO-3: MultiPolygon}) and larger lakes, for the Inspector's
# close-up only (#252): Plotly's own 1:50m map loses small coasts (Zeeland, the Wadden islands).
_OUTLINES_PATH = Path(__file__).resolve().parents[2] / "core" / "assets" / "countries_10m.json"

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

# GBIF occurrence records: a layer apart from the status fill, in blue (GBIF's
# `blueHeat` style) so it implies no status; GBIF rarely reports establishmentMeans.
POINT_COLOR: str = "#2563eb"

# Map extents: lon/lat box and the GBIF tile zoom that draws it sharply (#175).
EXTENTS: Dict[str, tuple] = {
    "world": ((-180, 180), (-90, 90), 0),
    "europe": ((-25, 60), (30, 72), 2),
}
MAP_WIDTH, MAP_HEIGHT = 900, 500
# Below the map: the legend (up to 3 rows when every layer is drawn), then the GBIF sources line.
_MARGIN = dict(l=0, r=0, t=10, b=95)
_PLOT_H = MAP_HEIGHT - _MARGIN["t"] - _MARGIN["b"]

# Literature-reported countries — drawn as a distinct outline OVER the status fill, so
# provenance (extracted from papers) is unmistakable and overlaps with API data stay visible.
LITERATURE_COLOR: str = "#7c3aed"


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

def _map_box(lon: tuple, lat: tuple) -> tuple:
    """(x0, x1, y0, y1) in paper fractions: the plot area at the extent's aspect,
    centred. The map fills exactly this box, so the GBIF image is placed on it."""
    plot_w = MAP_WIDTH - _MARGIN["l"] - _MARGIN["r"]
    aspect = (lon[1] - lon[0]) / (lat[1] - lat[0])  # plate carrée: a degree is a degree
    w, h = min(1.0, _PLOT_H * aspect / plot_w), min(1.0, plot_w / aspect / _PLOT_H)
    return (1 - w) / 2, (1 + w) / 2, (1 - h) / 2, (1 + h) / 2


def _short_title(title: Optional[str], limit: int = 40) -> str:
    """A dataset title up to its first ",", " - " or " (", at most `limit` characters:
    "Observation.org, Nature data from around the World" -> "Observation.org"."""
    short = re.split(r",| - | \(", title or "?")[0].strip()
    return short if len(short) <= limit else short[:limit - 1].rstrip() + "…"


def gbif_legend(records: Dict[str, Any], top: int = 3) -> tuple:
    """(legend entry, line under the map) for the GBIF layer:
    ("GBIF occurrence records (all 94,083)",
     "Most GBIF records come from: Observation.org 23%, iNaturalist Research-grade Observations 20%, …").

    The datasets holding most records, by name: they show how much is citizen
    science without GIAS labelling it.
    """
    total = records.get("records") or 0
    shares = [f"{_short_title(d.get('title'))} {round(100 * d['records'] / total)}%"
              for d in (records.get("top_datasets") or [])[:top] if total]
    note = f"Most GBIF records come from: {', '.join(shares)}" if shares else ""
    return f"GBIF occurrence records (all {total:,})", note


def _build_choropleth(df, color_map, legend_labels, gbif_layer=None, literature_iso3=None, extent=EXTENTS["world"],
                      bg="white", interactive=False):
    """
    Build a distribution choropleth figure for the dashboard and report maps.

    Drawn from Plotly's built-in Natural Earth geometry — no basemap tiles, so it has
    no tile-provider licensing constraints. The PDF report exports it as a static
    PNG (kaleido); the Knowledge base draws it live (`interactive=True`, #106).

    - extent: (lon range, lat range, GBIF tile zoom), plate carrée: a value of
      EXTENTS, or a country's close-up box (`country_extent`, #237)
    - CartoDB-light palette: pale grey land, grey-blue ocean, soft white borders,
      translucent status fills
    - bg: background colour for geo/plot/paper. Default 'white' (required for PDF
      kaleido export). Pass the app paper colour (e.g. '#F2F7F8') for dashboard use
      so the map blends with the page background instead of showing a white square.
    - horizontal legend below the map: status fills, plus self-documenting entries
      for the GBIF occurrence records, the literature outline, and the grey "No data" land
    - gbif_layer {"png": bytes, "label": str, "note": str}: GBIF's image of every
      occurrence record for this extent (gbif.get_density_image), laid on the
      map's box; `note` names the datasets behind most records, under the legend
    - interactive: the live map. The map fills the whole figure (no margins, no
      Plotly legend), so at any width the GBIF image stays on the countries as long
      as the page keeps the extent's aspect ratio; no pan or zoom, which would slide
      the image off them. The legend and the GBIF note go to `layout.meta` for the
      page to draw in HTML.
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
        projection='equirectangular',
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

    # GBIF's own map of every occurrence record: an image GBIF drew for exactly this
    # extent, laid on the map's box (plate carrée, so it lines up), with a legend swatch.
    lon, lat, _zoom = extent
    x0, x1, y0, y1 = (0, 1, 0, 1) if interactive else _map_box(lon, lat)
    if gbif_layer:
        fig.add_layout_image(
            source="data:image/png;base64," + base64.b64encode(gbif_layer["png"]).decode(),
            xref="paper", yref="paper", x=x0, y=y1, sizex=x1 - x0, sizey=y1 - y0,
            xanchor="left", yanchor="top", sizing="stretch", layer="above",
        )
        fig.add_trace(go.Scattergeo(
            lat=[None], lon=[None],
            mode='markers',
            name=gbif_layer["label"],
            marker=dict(size=8, color=POINT_COLOR),
            hoverinfo='skip',
            showlegend=True,
        ))
        if gbif_layer.get("note") and not interactive:  # the figure's last line, below however many legend rows
            fig.add_annotation(text=gbif_layer["note"], showarrow=False, xref="paper", yref="paper",
                               x=0.5, y=-(_MARGIN["b"] - 2) / _PLOT_H, xanchor="center", yanchor="bottom",
                               font=dict(size=11, color="#4b5563"))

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
        projection_type='equirectangular',
        lonaxis_range=list(lon),
        lataxis_range=list(lat),
        domain=dict(x=[x0, x1], y=[y0, y1]),
        bgcolor=bg,
    )

    fig.update_layout(
        geo=geo,
        plot_bgcolor=bg,
        paper_bgcolor=bg,
        margin=_MARGIN,
        width=MAP_WIDTH,
        height=MAP_HEIGHT,
        coloraxis_showscale=False,
        legend=dict(
            orientation="h",
            yanchor="top",  # hangs below the map: extra rows grow down, not over it
            y=y0 - 6 / _PLOT_H,
            xanchor="center",
            x=0.5,
            title_text="",
            font=dict(size=12),
        ),
    )
    if interactive:
        # Countries with no statement answer a hover and a click too ("No data"), so a
        # click on grey land says so instead of doing nothing. Transparent: the land shows.
        blank = sorted(set(ISO2_TO_ISO3.values()) - set(df["ISO3"]))
        fig.add_trace(go.Choropleth(
            locations=blank, locationmode='ISO-3', z=[0] * len(blank), customdata=[[ISO3_TO_ISO2[i]] for i in blank],
            colorscale=[[0, 'rgba(0,0,0,0)'], [1, 'rgba(0,0,0,0)']], showscale=False, marker_line_width=0,
            hovertemplate='<b>%{customdata[0]}</b><br>No data<extra></extra>', showlegend=False,
        ))
        drawn = set(df["status"])
        legend = [{"label": legend_labels[s], "color": color_map[s], "kind": "fill"}
                  for s in ("NATIVE", "INTRODUCED", "UNCERTAIN", "CONFLICT") if s in drawn]
        if gbif_layer:
            legend.append({"label": gbif_layer["label"], "color": POINT_COLOR, "kind": "dot"})
        if literature_iso3:
            legend.append({"label": "Reported in literature", "color": LITERATURE_COLOR, "kind": "outline"})
        legend.append({"label": "No data", "color": "#ececec", "kind": "fill"})
        fig.update_layout(width=None, height=None, autosize=True, margin=dict(l=0, r=0, t=0, b=0),
                          showlegend=False, dragmode=False,
                          meta={"legend": legend, "note": (gbif_layer or {}).get("note", "")})

    return fig


# ---------------------------------------------------------------------------
# A country's close-up (#237)
# ---------------------------------------------------------------------------

_CLOSE_UP_ASPECT = 1.5  # every close-up box is 3:2, so the panel keeps one height


@lru_cache(maxsize=1)
def _country_rings() -> Dict[str, list]:
    """{ISO-2: outer ring of each of the country's polygons} from the shipped outline."""
    with open(_GEOJSON_PATH, encoding="utf-8") as f:
        features = json.load(f)["features"]
    rings = {}
    for feat in features:
        iso2, geom = ISO3_TO_ISO2.get(feat.get("id")), feat.get("geometry") or {}
        polygons = {"Polygon": [geom.get("coordinates")], "MultiPolygon": geom.get("coordinates")}.get(geom.get("type"))
        if iso2 and polygons:
            rings[iso2] = [p[0] for p in polygons if p]
    return rings


def _ring_area(ring: list) -> float:
    return abs(sum(x0 * y1 - x1 * y0 for (x0, y0, *_), (x1, y1, *_) in zip(ring, ring[1:]))) / 2


def country_extent(iso2: str) -> Optional[tuple]:
    """(lon range, lat range, GBIF tile zoom) around a country's largest piece of
    land, for its close-up in the Knowledge base panel (#237): France without
    French Guiana, the USA without Alaska. Padded to a 3:2 box; the zoom draws
    it about as sharply as the Europe map. None for a code the outline lacks."""
    rings = _country_rings().get(iso2)
    if not rings:
        return None
    ring = max(rings, key=_ring_area)
    lons, lats = [p[0] for p in ring], [p[1] for p in ring]
    cx, cy = (min(lons) + max(lons)) / 2, (min(lats) + max(lats)) / 2
    height = max(max(lats) - min(lats), (max(lons) - min(lons)) / _CLOSE_UP_ASPECT, 2) * 1.2  # some land around it
    width = height * _CLOSE_UP_ASPECT
    west = min(max(cx - width / 2, -180), 180 - width)
    south = min(max(cy - height / 2, -90), 90 - height)
    zoom = max(0, min(10, math.floor(math.log2(360 / width))))  # about two GBIF tiles across
    return (west, west + width), (south, south + height), zoom


@lru_cache(maxsize=1)
def _fine_shapes() -> Dict[str, Any]:
    with open(_OUTLINES_PATH, encoding="utf-8") as f:
        return json.load(f)


def fine_close_up(fig, extent: tuple, iso2: str) -> None:
    """Redraws a country's close-up (#252) from Natural Earth 1:10m instead of Plotly's own
    map: grey land, the status fills and the larger lakes in the same shapes, so fills and
    lines meet at the coast, then the country's own outline on top. Plotly's base layers are
    turned off (no 1:50m download). Only the polygons whose box meets the close-up are sent."""
    import plotly.graph_objects as go

    (west, east), (south, north), _zoom = extent

    def inside(polygon):
        xs, ys = [p[0] for p in polygon[0]], [p[1] for p in polygon[0]]
        return min(xs) <= east and max(xs) >= west and min(ys) <= north and max(ys) >= south

    data, geo = _fine_shapes(), fig.layout.geo
    shapes = {code: {"type": "MultiPolygon", "coordinates": parts} for code, geometry in data["countries"].items()
              if (parts := [p for p in geometry["coordinates"] if inside(p)])}

    def layer(codes, fill, **style):
        codes = [c for c in codes if c in shapes]
        return go.Choropleth(
            geojson={"type": "FeatureCollection",
                     "features": [{"type": "Feature", "id": c, "geometry": shapes[c]} for c in codes]},
            locations=codes, locationmode="geojson-id", featureidkey="id", z=[0] * len(codes), showscale=False,
            colorscale=[[0, fill], [1, fill]], hoverinfo="skip", **style)

    for trace in fig.data:  # status fills, literature outline, the clicked-for "No data": same arrays, finer shapes
        if trace.type == "choropleth" and trace.locationmode == "ISO-3":
            trace.update(geojson={"type": "FeatureCollection", "features": [
                {"type": "Feature", "id": c, "geometry": shapes[c]} for c in trace.locations if c in shapes]},
                locationmode="geojson-id", featureidkey="id")
    n = len(fig.data)
    fig.add_trace(layer(shapes, geo.landcolor, marker_line_color="white", marker_line_width=0.6))  # land: moved under all
    lakes = [p for p in data["lakes"] if inside(p)]
    if lakes:  # over the fills, under the outlines
        fig.add_trace(go.Choropleth(
            geojson={"type": "FeatureCollection", "features": [
                {"type": "Feature", "id": "lakes", "geometry": {"type": "MultiPolygon", "coordinates": lakes}}]},
            locations=["lakes"], locationmode="geojson-id", featureidkey="id", z=[0], showscale=False,
            colorscale=[[0, geo.lakecolor], [1, geo.lakecolor]], marker_line_width=0, hoverinfo="skip"))
    fig.add_trace(layer([ISO2_TO_ISO3.get(iso2)], "rgba(0,0,0,0)", marker_line_color="#0b3b4f", marker_line_width=2.5))
    fig.data = (fig.data[n],) + fig.data[:n] + fig.data[n + 1:]
    fig.update_geos(showland=False, showocean=False, showlakes=False, showcoastlines=False, showcountries=False,
                    bgcolor=geo.oceancolor)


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


# ---------------------------------------------------------------------------
# EU presence panel
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


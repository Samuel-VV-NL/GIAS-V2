#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Distribution Map Renderer
==========================

Generates a static Europe-focused choropleth PNG for embedding in PDF reports.

Country statuses come from the fact memory (`views.country_statuses`, #108,
#111), the same answer the Knowledge base and Insights show. The drawing code
(choropleth, labels, colours) is in distribution_map.py.

Requires kaleido for Plotly static image export:
    pip install kaleido
Gracefully degrades if kaleido is not installed.
"""

from pathlib import Path
from typing import Any, Dict, List, Tuple


def map_figures(cs: dict, interactive: bool = False, extents: Dict[str, tuple] | None = None,
                cells: bool = False) -> Dict[str, Any]:
    """{extent: Plotly figure} for `views.country_statuses` output, one per extent
    (world, europe; or the `extents` given, such as a country's close-up, #237):
    status fill, GBIF's image of every occurrence record (#175) and the outline of
    countries approved papers name. The report exports them as PNGs; the
    Knowledge base draws them live (`interactive`, #106). {} without countries."""
    from core.fact_memory.views import status_details
    from functionalities.data_aggregation.api.gbif import get_density_image
    from functionalities.report_generation.distribution_map import (
        COLOR_MAP, EXTENTS, LEGEND_LABELS, SHORT_LABELS, _build_choropleth, build_distribution_dataframe,
        gbif_legend, iso2_to_iso3)

    df = build_distribution_dataframe(cs["statuses"], status_details(cs["per_country"], SHORT_LABELS))
    if df is None:
        return {}
    gbif = cs["gbif_records"]
    literature_iso3 = [iso for iso in (iso2_to_iso3(c) for c in cs["literature"]) if iso]
    label, note = gbif_legend(gbif)
    figures = {}
    for extent, (lon, lat, zoom) in (extents or EXTENTS).items():
        png = (get_density_image(gbif["taxon_key"], lon, lat, zoom, cells=True) if cells
               else get_density_image(gbif["taxon_key"], lon, lat, zoom)) if gbif.get("taxon_key") else None
        layer = {"png": png, "label": label, "note": note} if png else None
        figures[extent] = _build_choropleth(df, COLOR_MAP, LEGEND_LABELS, layer, literature_iso3, (lon, lat, zoom),
                                            interactive=interactive)
    return figures


def render_distribution_map_png(
    universal_id: str, assets_dir: Path
) -> Tuple[Dict[str, Path], List[Dict[str, str]], List[Dict[str, str]]]:
    """
    Build worldwide + Europe-focused distribution choropleths and export as PNGs.

    Reads the species' fact memory once, takes the country statuses
    (`views.country_statuses`, native↔introduced conflicts kept visible), then
    renders one static PNG per extent (world, europe).

    Args:
        universal_id: Species universal ID (its fact memory in the current workspace)
        assets_dir:   Directory to write the PNGs into (distribution_map_<extent>.png)

    Returns:
        (written, conflicts, unmapped) where written maps extent ("world"/"europe") →
        PNG Path, conflicts is a list of {"country", "sources"} dicts for countries whose
        sources disagree, and unmapped is a list of {"locality", "status", "source"} dicts
        for marine/open-ocean records with no resolvable country. All empty on skip/failure.
    """
    try:
        from core.fact_memory import load_memory
        from core.fact_memory.views import country_statuses
        from core.services.gazetteer import country_name
        from core.utils.session_context import get_session_cache_base
        from functionalities.report_generation.distribution_map import (
            MAP_HEIGHT,
            MAP_WIDTH,
            SHORT_LABELS,
        )

        cs = country_statuses(load_memory(get_session_cache_base(create=False), universal_id, for_sharing=True))
        statuses = cs["statuses"]
        if not statuses:
            print(f"INFO map_renderer: No country data found for '{universal_id}' — skipping map")
            return {}, [], []

        # Per-source pairs (not a joined string) so the report can render each
        # source as a citation link beside its status.
        conflicts = [
            {
                "country": country_name(iso2),
                "pairs": [
                    {"source": label, "status": SHORT_LABELS.get(status, status)}
                    for label, status in sorted(cs["per_country"][iso2].items())
                ],
            }
            for iso2 in sorted(statuses, key=country_name)
            if statuses[iso2] == "CONFLICT"
        ]

        # Seas, rivers and other places with no single country — surfaced, not dropped.
        unmapped = [{"locality": u["locality"], "status": SHORT_LABELS.get(u["status"], u["status"]),
                     "source": u["source"]} for u in cs["unmapped"]]

        figures = map_figures(cs)
        if not figures:
            print(f"INFO map_renderer: No valid ISO-3 codes — skipping map")
            return {}, [], []

        # --- Render one PNG per extent (world, europe) from the same merged data ---
        written: Dict[str, Path] = {}
        for extent, fig in figures.items():
            dest = assets_dir / f"distribution_map_{extent}.png"
            try:
                fig.write_image(str(dest), format='png', width=MAP_WIDTH, height=MAP_HEIGHT, scale=2)
                print(f"INFO map_renderer: {extent} map exported to {dest}")
                written[extent] = dest
            except Exception as kaleido_err:
                if 'kaleido' in str(kaleido_err).lower() or 'No module' in str(kaleido_err):
                    print(
                        f"WARNING map_renderer: kaleido not installed — no distribution map in PDF. "
                        f"Install with: pip install kaleido"
                    )
                else:
                    print(f"WARNING map_renderer: write_image failed ({extent}): {kaleido_err}")
                break  # kaleido failure is global — no point retrying the next extent
        return written, conflicts, unmapped

    except Exception as e:
        print(f"WARNING map_renderer: Unexpected error — {e}")
        import traceback
        traceback.print_exc()
        return {}, [], []

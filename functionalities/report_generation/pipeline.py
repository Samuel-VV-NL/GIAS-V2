#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Report Generation Pipeline (RGP)
=================================

Generates the species report PDF from the fact memory, as plain calls in order:
    JSONLoaderComponent
      -> CategoryFilterComponent
      -> DataCleanerComponent
      -> DistributionTableExtractor
      -> RegulatoryStatusExtractor
      -> NarrativeGeneratorComponent

The components emit structured data; build_report_context() shapes it into the
report object and render_report_pdf() renders it (Jinja2 -> HTML -> WeasyPrint).
"""

import tempfile
from datetime import datetime
from typing import Dict, List, Any, Optional

from functionalities.report_generation.json_loader import JSONLoaderComponent
from functionalities.report_generation.category_filter import CategoryFilterComponent
from functionalities.report_generation.data_cleaner import DataCleanerComponent
from functionalities.report_generation.narrative_generator import NarrativeGeneratorComponent
from functionalities.report_generation.distribution_extractor import DistributionTableExtractor
from functionalities.report_generation.regulatory_status_extractor import RegulatoryStatusExtractor
from functionalities.report_generation.report_renderer.context_builder import build_report_context
from functionalities.report_generation.report_renderer.render_pdf import render_report_html, render_report_pdf


def _build_citation_map(universal_id: str) -> Dict[str, str]:
    """
    Build {source_name: "Author, Year"} map from sources_metadata.json.

    Gives the author-date citations (APA, Harvard) and the short label a
    paper's source chip shows in every reference style.

    Database sources get a fixed year (current year) since they are
    continuously updated. Research papers use metadata from extraction.
    """
    from datetime import datetime as _dt
    year_now = _dt.now().year

    db_keys = {
        'GBIF': f'GBIF, {year_now}',
        'WRiMS': f'WRiMS, {year_now}',
        'WoRMS': f'WoRMS, {year_now}',
        'IUCN': f'IUCN, {year_now}',
        'EASIN': f'EASIN, {year_now}',
        'AquaNIS': f'AquaNIS, {year_now}',
    }

    try:
        from core.utils.cache_manager import get_extracted_data_dir
        import json as _json
        extracted_dir = get_extracted_data_dir()
        meta_path = extracted_dir / universal_id / "sources_metadata.json"
        if not meta_path.exists():
            return db_keys

        with open(meta_path, encoding='utf-8') as f:
            store = _json.load(f)

        for entry in store.values():
            title = (entry.get('title') or '').strip()
            if not title:
                continue
            authors = entry.get('authors') or []
            year = entry.get('publication_year')
            year_str = str(year) if year else 'n.d.'
            if authors:
                first = authors[0].split(',')[0].strip()
                key = f'{first} et al., {year_str}' if len(authors) > 1 else f'{first}, {year_str}'
            else:
                key = f'{title[:30]}..., {year_str}' if len(title) > 30 else f'{title}, {year_str}'
            db_keys[title] = key

    except Exception as e:
        print(f"WARNING pipeline: Could not build citation map: {e}")

    return db_keys


_VALID_REFERENCE_STYLES = ("numbered", "apa", "harvard", "vancouver_superscript")

_DEFAULT_INCLUDE = {
    "provenance": True,
    "conflicts": True,
    "map": True,
    "phylopic": True,
}


def run_report_generation_pipeline(
    species_name: str,
    universal_id: str,
    selected_categories: List[str],
    reference_style: str = "numbered",
    include: Optional[Dict[str, Any]] = None,
    progress_callback=None,
    full_text: bool = False,
) -> Dict[str, Any]:
    """
    Run the Report Generation Pipeline (RGP).

    Args:
        species_name: Scientific name of the species
        universal_id: Universal species identifier
        selected_categories: List of category names to include in report
        reference_style: "numbered", "apa", "harvard", or "vancouver_superscript"
        include: Optional dict controlling which report sections render.
            Keys: "provenance", "conflicts", "map", "phylopic" — all default True.
        full_text: show every paper's full text, highlighted, in the interactive
            file (the user's own use; #57). Off: only the user's uploads.

    Returns:
        Dict with:
            - success: bool
            - pdf_bytes: bytes (if successful)
            - report_filename: str (if successful)
            - categories_included: List[str] (if successful)
            - chapter_pages: {topic: first page of its chapter} (if successful)
            - error: str (if failed)
    """
    # Merge caller's include flags over the defaults (None → all on).
    effective_include = {**_DEFAULT_INCLUDE, **(include or {})}

    print("\n" + "=" * 80)
    print("REPORT GENERATION PIPELINE (RGP)")
    print("=" * 80)
    print(f"Species: {species_name}")
    print(f"Universal ID: {universal_id}")
    print(f"Selected categories: {len(selected_categories)}")
    print(f"Reference style: {reference_style}")
    print(f"Include: {effective_include}")
    print("=" * 80 + "\n")

    try:
        # ====================================================================
        # VALIDATE INPUTS
        # ====================================================================
        if not selected_categories:
            return {
                'success': False,
                'error': 'No categories selected for report. Please load categories in the dashboard first.'
            }

        if not species_name or not universal_id:
            return {
                'success': False,
                'error': 'Species name and universal ID are required'
            }

        if reference_style not in _VALID_REFERENCE_STYLES:
            return {
                'success': False,
                'error': (
                    f'Invalid reference_style: {reference_style!r}. '
                    f'Must be one of: {", ".join(_VALID_REFERENCE_STYLES)}.'
                )
            }

        # {source_name: "Author, Year"}: author-date citations (APA, Harvard) and the
        # short label a paper's chip shows in every style.
        citation_map = _build_citation_map(universal_id)

        # ====================================================================
        # LOAD -> FILTER -> CLEAN -> PULL OUT TABLES -> NARRATIVE (plain calls, in order)
        # ====================================================================
        # The steps emit STRUCTURED data; build_report_context() shapes it into
        # the report object and render_report_pdf() renders the PDF.
        if progress_callback:
            progress_callback(0.02, "Loading and cleaning species data...")

        loaded = JSONLoaderComponent().run(species_name=species_name, universal_id=universal_id)
        filtered = CategoryFilterComponent().run(
            categorized_data=loaded['categorized_data'], selected_categories=selected_categories)
        categories_included = filtered.get('categories_included', selected_categories)
        cleaner_out = DataCleanerComponent().run(filtered_data=filtered['filtered_data'])
        cleaned_data = cleaner_out.get('cleaned_data', {})
        all_sources = cleaner_out.get('all_sources', [])
        stats = cleaner_out.get('stats', {})
        if stats:
            print(f"\nData cleaning stats: {stats}")

        distribution = DistributionTableExtractor().run(cleaned_data=cleaned_data)
        distribution_records = distribution.get('distribution_records', [])
        regulatory = RegulatoryStatusExtractor().run(cleaned_data=distribution['remaining_data'])
        regulatory_status = regulatory.get('regulatory_status', [])
        remaining_data = regulatory.get('remaining_data', {})

        narrative_component = NarrativeGeneratorComponent()
        if progress_callback:
            narrative_component.progress_callback = progress_callback
        summaries = narrative_component.run(cleaned_data=remaining_data, species_name=species_name)["sections"]

        if not summaries and not cleaned_data:
            return {
                'success': False,
                'error': 'Pipeline produced no content for the selected categories.'
            }

        # ====================================================================
        # BUILD CONTEXT -> RENDER PDF (Jinja2 + WeasyPrint)
        # ====================================================================
        if progress_callback:
            progress_callback(0.85, "Generating PDF...")

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_name = species_name.replace(' ', '_').replace('/', '_')
        pdf_filename = f"{safe_name}_dashboard_report_{timestamp}.pdf"

        with tempfile.TemporaryDirectory() as assets_dir:
            context = build_report_context(
                species_name=species_name,
                universal_id=universal_id,
                cleaned_data=cleaned_data,
                remaining_data=remaining_data,
                regulatory_status=regulatory_status,
                summaries=summaries,
                distribution_records=distribution_records,
                all_sources=all_sources,
                selected_categories=selected_categories,
                reference_style=reference_style,
                citation_map=citation_map,
                include=effective_include,
                assets_dir=assets_dir,
                full_text=full_text,
            )
            pdf_bytes, chapter_pages = render_report_pdf(context)
            # The interactive file (#209), inside the same assets folder (its images
            # are inlined from there). Its failure never costs the PDF.
            html_error = None
            try:
                html_str = render_report_html(context, pdf_bytes, pdf_filename)
            except Exception as e:
                html_error = f"{type(e).__name__}: {e}"
                print(f"\nERROR RGP: interactive report failed: {html_error}")
                import traceback
                traceback.print_exc()
                html_str = None

        # ====================================================================
        # RETURN SUCCESS
        # ====================================================================
        return {
            'success': True,
            'pdf_bytes': pdf_bytes,
            'report_filename': pdf_filename,
            # the interactive file (#209), or None when it failed (the PDF still stands);
            # html_error says why, so the Report page can show it
            'html_bytes': html_str.encode("utf-8") if html_str else None,
            'html_filename': pdf_filename.removesuffix(".pdf") + ".html",
            'html_error': html_error,
            'categories_included': categories_included,
            # {topic: page its chapter starts on}: the evidence package links to it (#202)
            'chapter_pages': chapter_pages,
        }

    except Exception as e:
        print(f"\nERROR RGP: Pipeline execution failed: {e}")
        import traceback
        traceback.print_exc()

        print("\n" + "=" * 80)
        print("RGP FAILED")
        print("=" * 80 + "\n")

        return {
            'success': False,
            'error': f'Unexpected error during report generation: {str(e)}'
        }

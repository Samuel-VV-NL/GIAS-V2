# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Vernacular Name Utilities
Deduplication and processing functions for vernacular names.
"""

from typing import Dict, List, Set
from core.utils.flags import get_language_flag


UNCLASSIFIED_LANGUAGE = "Unclassified language"


def group_common_names(tax_data: Dict, tax_identity_raw: Dict) -> List[tuple]:
    """
    All vernacular names grouped by canonical language, deduplicated
    case-insensitively, as (language, flag, names) rows sorted by language with
    the unclassified group last.

    Args:
        tax_data: get_taxonomic_data() result ('vernacular_names': {language: [names]})
        tax_identity_raw: categorized taxonomic_identity fields ('common_names' entries)
    """
    from core.utils.flags import normalize_language_name

    raw_buckets = {lang: list(names) for lang, names in tax_data.get('vernacular_names', {}).items()}
    for entry in tax_identity_raw.get('common_names', []):
        value = entry.get('value')
        if isinstance(value, list):
            for name_dict in value:
                if isinstance(name_dict, dict) and 'Name' in name_dict:
                    raw_buckets.setdefault('', []).append(name_dict['Name'])

    buckets: Dict[str, List[str]] = {}
    seen: Dict[str, Set[str]] = {}
    for language, names in raw_buckets.items():
        canonical = normalize_language_name(language) or UNCLASSIFIED_LANGUAGE
        bucket, bucket_seen = buckets.setdefault(canonical, []), seen.setdefault(canonical, set())
        for name in names:
            if name and name.strip().lower() not in bucket_seen:
                bucket_seen.add(name.strip().lower())
                bucket.append(name)
    return [
        (language, "🌐" if language == UNCLASSIFIED_LANGUAGE else get_language_flag(language), buckets[language])
        for language in sorted(buckets, key=lambda l: (l == UNCLASSIFIED_LANGUAGE, l))
        if buckets[language]
    ]

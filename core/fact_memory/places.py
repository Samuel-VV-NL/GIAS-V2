# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Place name -> ISO-2, by code only (#53). The gazetteer issue (#54) extends this."""

from typing import Optional

from core.services.geo_normalizer import _country_names
from core.utils.country_codes import ISO2_TO_ISO3


def country_iso2(name: Optional[str]) -> Optional[str]:
    """ISO-2 for a country name or an ISO-2 code, else None (never guessed)."""
    if not name or not isinstance(name, str):
        return None
    name = name.strip()
    if len(name) == 2 and name.upper() in ISO2_TO_ISO3:
        return name.upper()
    return _country_names().get(name)

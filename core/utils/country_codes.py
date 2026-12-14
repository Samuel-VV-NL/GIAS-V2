# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
ISO 3166 country codes shared by the backend and the distribution map.

ISO-3 is what Plotly and the world GeoJSON (core/assets/world_countries.geojson)
use; the LLM country lookup returns ISO-2. Moved here from
frontend/ui_components/distribution_map.py so backend code (the geo normalizer)
can use it too (#87, #55).
"""

from typing import Dict

ISO2_TO_ISO3: Dict[str, str] = {
        'AT': 'AUT', 'BE': 'BEL', 'CH': 'CHE', 'CZ': 'CZE', 'DE': 'DEU',
        'ES': 'ESP', 'FR': 'FRA', 'HU': 'HUN', 'IE': 'IRL', 'IL': 'ISR',
        'IM': 'IMN', 'IT': 'ITA', 'JE': 'JEY', 'LU': 'LUX', 'NL': 'NLD',
        'NO': 'NOR', 'PL': 'POL', 'PT': 'PRT', 'SE': 'SWE', 'GB': 'GBR',
        'DK': 'DNK', 'FI': 'FIN', 'GR': 'GRC', 'IS': 'ISL', 'LI': 'LIE',
        'MT': 'MLT', 'MC': 'MCO', 'SM': 'SMR', 'VA': 'VAT', 'AD': 'AND',
        'AL': 'ALB', 'BA': 'BIH', 'BG': 'BGR', 'HR': 'HRV', 'CY': 'CYP',
        'EE': 'EST', 'FO': 'FRO', 'GI': 'GIB', 'GL': 'GRL', 'GG': 'GGY',
        'RS': 'SRB', 'ME': 'MNE', 'MK': 'MKD', 'RO': 'ROU', 'SI': 'SVN',
        'SK': 'SVK', 'TR': 'TUR', 'UA': 'UKR', 'BY': 'BLR', 'MD': 'MDA',
        'LT': 'LTU', 'LV': 'LVA',
        'US': 'USA', 'CA': 'CAN', 'MX': 'MEX', 'BR': 'BRA', 'AR': 'ARG',
        'CL': 'CHL', 'CO': 'COL', 'PE': 'PER', 'VE': 'VEN', 'AU': 'AUS',
        'NZ': 'NZL', 'ZA': 'ZAF', 'EG': 'EGY', 'MA': 'MAR', 'DZ': 'DZA',
        'TN': 'TUN', 'LY': 'LBY', 'JP': 'JPN', 'CN': 'CHN', 'IN': 'IND',
        'KR': 'KOR', 'TH': 'THA', 'VN': 'VNM', 'ID': 'IDN', 'MY': 'MYS',
        'PH': 'PHL', 'SG': 'SGP', 'BD': 'BGD', 'PK': 'PAK', 'IR': 'IRN',
        'IQ': 'IRQ', 'SA': 'SAU', 'AE': 'ARE', 'OM': 'OMN', 'YE': 'YEM',
        'KW': 'KWT', 'QA': 'QAT', 'BH': 'BHR', 'JO': 'JOR', 'LB': 'LBN',
        'SY': 'SYR', 'PS': 'PSE', 'RU': 'RUS', 'KZ': 'KAZ', 'UZ': 'UZB',
        'TM': 'TKM', 'TJ': 'TJK', 'KG': 'KGZ', 'AF': 'AFG', 'MN': 'MNG',
        'KP': 'PRK', 'TW': 'TWN', 'HK': 'HKG', 'MO': 'MAC', 'MM': 'MMR',
        'LA': 'LAO', 'KH': 'KHM', 'BN': 'BRN', 'TL': 'TLS', 'FJ': 'FJI',
        'PG': 'PNG', 'NC': 'NCL', 'PF': 'PYF', 'WS': 'WSM', 'TO': 'TON',
        'VU': 'VUT', 'SB': 'SLB', 'KI': 'KIR', 'TV': 'TUV', 'NR': 'NRU',
        'PW': 'PLW', 'FM': 'FSM', 'MH': 'MHL', 'CK': 'COK', 'NU': 'NIU',
        'TK': 'TKL', 'WF': 'WLF', 'AS': 'ASM', 'GU': 'GUM', 'MP': 'MNP',
        'PR': 'PRI', 'VI': 'VIR', 'VG': 'VGB', 'KY': 'CYM', 'BM': 'BMU',
        'TC': 'TCA', 'MS': 'MSR', 'AI': 'AIA', 'AG': 'ATG', 'AW': 'ABW',
        'BS': 'BHS', 'BB': 'BRB', 'BZ': 'BLZ', 'CW': 'CUW', 'DM': 'DMA',
        'DO': 'DOM', 'GD': 'GRD', 'GP': 'GLP', 'HT': 'HTI', 'JM': 'JAM',
        'MQ': 'MTQ', 'KN': 'KNA', 'LC': 'LCA', 'MF': 'MAF', 'PM': 'SPM',
        'VC': 'VCT', 'SX': 'SXM', 'TT': 'TTO', 'AO': 'AGO', 'BJ': 'BEN',
        'BW': 'BWA', 'BF': 'BFA', 'BI': 'BDI', 'CV': 'CPV', 'CM': 'CMR',
        'CF': 'CAF', 'TD': 'TCD', 'KM': 'COM', 'CG': 'COG', 'CD': 'COD',
        'CI': 'CIV', 'DJ': 'DJI', 'GQ': 'GNQ', 'ER': 'ERI', 'SZ': 'SWZ',
        'ET': 'ETH', 'GA': 'GAB', 'GM': 'GMB', 'GH': 'GHA', 'GN': 'GIN',
        'GW': 'GNB', 'KE': 'KEN', 'LS': 'LSO', 'LR': 'LBR', 'MG': 'MDG',
        'MW': 'MWI', 'ML': 'MLI', 'MR': 'MRT', 'MU': 'MUS', 'YT': 'MYT',
        'MZ': 'MOZ', 'NA': 'NAM', 'NE': 'NER', 'NG': 'NGA', 'RE': 'REU',
        'RW': 'RWA', 'SH': 'SHN', 'ST': 'STP', 'SN': 'SEN', 'SC': 'SYC',
        'SL': 'SLE', 'SO': 'SOM', 'SS': 'SSD', 'SD': 'SDN', 'TZ': 'TZA',
        'TG': 'TGO', 'UG': 'UGA', 'EH': 'ESH', 'ZM': 'ZMB', 'ZW': 'ZWE',
        'BT': 'BTN', 'MV': 'MDV', 'NP': 'NPL', 'LK': 'LKA', 'GE': 'GEO',
}

# Countries on the map that were missing above, so a native range in e.g.
# Ecuador, Panama or Uruguay could never be drawn (#87).
ISO2_TO_ISO3.update({
    'AM': 'ARM', 'AZ': 'AZE', 'BO': 'BOL', 'CR': 'CRI', 'CU': 'CUB',
    'EC': 'ECU', 'FK': 'FLK', 'GF': 'GUF', 'GT': 'GTM', 'GY': 'GUY',
    'HN': 'HND', 'NI': 'NIC', 'PA': 'PAN', 'PY': 'PRY', 'SR': 'SUR',
    'SV': 'SLV', 'UY': 'URY', 'XK': 'CS-KM',
})

ISO3_TO_ISO2: Dict[str, str] = {v: k for k, v in ISO2_TO_ISO3.items()}

# EU-27 Member States (ISO-2): the Knowledge base's EU presence list, the report's
# EU presence tile (#249) and the Member State table (#250).
EU_COUNTRIES_ISO2: frozenset = frozenset({
    "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI",
    "FR", "GR", "HR", "HU", "IE", "IT", "LT", "LU", "LV", "MT",
    "NL", "PL", "PT", "RO", "SE", "SI", "SK",
})

# Other European countries for the Member State table (#250): the rest of
# geographic Europe and the Council of Europe area (Türkiye, the Caucasus),
# which EASIN also lists. Not North Africa or the Middle East.
EUROPE_NON_EU_ISO2: frozenset = frozenset({
    "AD", "AL", "AM", "AZ", "BA", "BY", "CH", "FO", "GB", "GE", "GG", "GI", "IM",
    "IS", "JE", "LI", "MC", "MD", "ME", "MK", "NO", "RS", "RU", "SM", "TR", "UA",
    "VA", "XK",
})

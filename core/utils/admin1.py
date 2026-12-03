# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Subnational regions (admin-1) by country, with ISO 3166-2 codes (#47, #54).

Hand-kept for the countries whose regions papers on aquatic invasive species
name most often (US states came up in #47). A full admin-1 table (Natural Earth,
public domain) can replace this when more countries are needed.
"""

ADMIN1 = {
    "US": {
        "Alabama": "US-AL", "Alaska": "US-AK", "Arizona": "US-AZ", "Arkansas": "US-AR",
        "California": "US-CA", "Colorado": "US-CO", "Connecticut": "US-CT", "Delaware": "US-DE",
        "Florida": "US-FL", "Georgia": "US-GA", "Hawaii": "US-HI", "Idaho": "US-ID",
        "Illinois": "US-IL", "Indiana": "US-IN", "Iowa": "US-IA", "Kansas": "US-KS",
        "Kentucky": "US-KY", "Louisiana": "US-LA", "Maine": "US-ME", "Maryland": "US-MD",
        "Massachusetts": "US-MA", "Michigan": "US-MI", "Minnesota": "US-MN",
        "Mississippi": "US-MS", "Missouri": "US-MO", "Montana": "US-MT", "Nebraska": "US-NE",
        "Nevada": "US-NV", "New Hampshire": "US-NH", "New Jersey": "US-NJ",
        "New Mexico": "US-NM", "New York": "US-NY", "North Carolina": "US-NC",
        "North Dakota": "US-ND", "Ohio": "US-OH", "Oklahoma": "US-OK", "Oregon": "US-OR",
        "Pennsylvania": "US-PA", "Rhode Island": "US-RI", "South Carolina": "US-SC",
        "South Dakota": "US-SD", "Tennessee": "US-TN", "Texas": "US-TX", "Utah": "US-UT",
        "Vermont": "US-VT", "Virginia": "US-VA", "Washington": "US-WA",
        "West Virginia": "US-WV", "Wisconsin": "US-WI", "Wyoming": "US-WY",
    },
    "CA": {
        "Alberta": "CA-AB", "British Columbia": "CA-BC", "Manitoba": "CA-MB",
        "New Brunswick": "CA-NB", "Newfoundland and Labrador": "CA-NL", "Nova Scotia": "CA-NS",
        "Ontario": "CA-ON", "Prince Edward Island": "CA-PE", "Quebec": "CA-QC",
        "Saskatchewan": "CA-SK", "Northwest Territories": "CA-NT", "Nunavut": "CA-NU",
        "Yukon": "CA-YT",
    },
    "AU": {
        "New South Wales": "AU-NSW", "Queensland": "AU-QLD", "South Australia": "AU-SA",
        "Tasmania": "AU-TAS", "Victoria": "AU-VIC", "Western Australia": "AU-WA",
        "Northern Territory": "AU-NT", "Australian Capital Territory": "AU-ACT",
    },
}

US_STATES = tuple(ADMIN1["US"])

# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Database input -> evidence records + typed observations (#53).

Reads the raw API files `raw_api_data/{uid}/{DB}/{name}.json` directly, one file
per name searched, so the name that found each record is known without the
synonym merge (#48). Counting rule: a list field gives one evidence record per
item, any other field one record. Identical items found under several names
become one record that lists every name.

Observations are built only from fields whose meaning is fixed by the database
(country codes, years, sector levels): code reads the value, nothing is guessed.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.fact_memory.field_kinds import FACT_KINDS, field_kind, is_empty
from core.fact_memory.ids import database_source_id, fact_id, observation_id
from core.fact_memory.vocab import lookup
from core.services.gazetteer import country_iso2, find_places

MAPPING_FILE = (Path(__file__).resolve().parents[2] / "functionalities" / "data_aggregation"
                 / "tools" / "database_field_mapping.json")

# Native record id per database: the key that identifies the taxon record.
_NATIVE_ID = {
    "GBIF": lambda d: (d.get("metadata") or {}).get("gbif_key"),
    "EASIN": lambda d: d.get("easin_id"),
    "WRiMS": lambda d: (d.get("metadata") or {}).get("aphia_id"),
    "AquaNIS": lambda d: (d.get("metadata") or {}).get("aphia_id"),
    "IUCN": lambda d: (d.get("metadata") or {}).get("iucn_taxon_id"),
    "CABI": lambda d: d.get("cabi_url"),
}
_NATIVE_URL = {
    "GBIF": lambda d: (d.get("metadata") or {}).get("gbif_url"),
    "EASIN": lambda d: d.get("easin_url"),
    "WRiMS": lambda d: (d.get("metadata") or {}).get("worms_url"),
    "AquaNIS": lambda d: (d.get("metadata") or {}).get("aquanis_url"),
    "IUCN": lambda d: (d.get("metadata") or {}).get("iucn_url"),
    "CABI": lambda d: d.get("cabi_url"),
}

# Fields the direct-mapping table leaves to the AI categoriser: their topic
# here is fixed by code so the memory never depends on an LLM label.
_EXTRA_TOPICS = {
    ("AquaNIS", "introduction_records"): "introduction_pathways",
    ("IUCN", "countries"): "distribution_and_status",
    ("IUCN", "habitats_list"): "habitat_ecology",
    ("WRiMS", "attributes"): "biological_traits",
    ("IUCN", "common_names"): "taxonomic_identity",
    ("GBIF", "type_specimens"): "taxonomic_identity",
    **{("WRiMS", f): "taxonomic_identity" for f in (
        "kingdom", "phylum", "class", "order", "family", "genus",
        "taxonomic_status", "taxonomic_rank", "children_taxa")},
}
_DEFAULT_TOPIC = "needs_review"


def _load_mapping() -> dict:
    with open(MAPPING_FILE, encoding="utf-8") as f:
        return json.load(f)["databases"]


def topic_for(mapping: dict, db: str, field: str, item: Any = None) -> str:
    """Primary topic from the direct-mapping table, typed arrays by discriminator.

    Metadata never needs a topic review: it describes the record, not the species.
    """
    if field_kind(field) not in FACT_KINDS:
        return "data_metadata"
    conf = mapping.get(db) or {}
    typed = (conf.get("typed_arrays") or {}).get(f"data.{field}")
    if typed and isinstance(item, dict):
        target = typed["mappings"].get(str(item.get(typed["discriminator"], "")))
        if target:
            return target[0] if isinstance(target, list) else target
    direct = (conf.get("direct_mappings") or {}).get(f"data.{field}")
    if direct:
        return direct
    return _EXTRA_TOPICS.get((db, field), _DEFAULT_TOPIC)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _ordered_files(db_dir: Path, accepted_name: Optional[str]) -> List[Path]:
    """Accepted-name file first, then the rest by name: deterministic (#48)."""
    accepted_stem = (accepted_name or "").replace(" ", "_")
    return sorted(db_dir.glob("*.json"), key=lambda p: (p.stem != accepted_stem, p.stem))


def _name_from_file(path: Path, data: dict) -> str:
    return data.get("species_name") or path.stem.replace("_", " ")


def database_evidence(raw_dir: Path, accepted_name: Optional[str]) -> Tuple[list, list]:
    """All database evidence records and their source records for one species."""
    mapping = _load_mapping()
    evidence: Dict[str, dict] = {}
    by_content: Dict[Tuple[str, str, str], str] = {}
    sources: Dict[str, dict] = {}

    for db_dir in sorted(p for p in raw_dir.iterdir() if p.is_dir()):
        db = db_dir.name
        for path in _ordered_files(db_dir, accepted_name):
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
            data = payload.get("data") or {}
            name = _name_from_file(path, data)
            native = _NATIVE_ID.get(db, lambda d: None)(data)
            source_id = database_source_id(db, native if native is not None else path.stem)
            src = sources.setdefault(source_id, {
                "source_id": source_id, "source_type": "database", "label": db, "db": db,
                "url": _NATIVE_URL.get(db, lambda d: None)(data),
                "found_by_names": [], "retrieved_at": (payload.get("metadata") or {}).get("timestamp"),
                "file": f"raw_api_data/{raw_dir.name}/{db}/{path.name}",
            })
            if name not in src["found_by_names"]:
                src["found_by_names"].append(name)

            for field, value in data.items():
                items = list(enumerate(value)) if isinstance(value, list) and value else [(None, value)]
                for index, item in items:
                    pointer = f"/{field}" + (f"/{index}" if index is not None else "")
                    key = (db, field, _canonical(item))
                    if key in by_content:  # same record found under another name
                        rec = evidence[by_content[key]]
                        if name not in rec["found_by_names"]:
                            rec["found_by_names"].append(name)
                        if source_id not in rec["also_in_sources"] and source_id != rec["source_id"]:
                            rec["also_in_sources"].append(source_id)
                        continue
                    kind = field_kind(field)
                    status, reason = "kept", None
                    if kind in ("raw_duplicate", "code_default", "derived"):
                        status, reason = "dropped", kind
                    elif is_empty(item):
                        status, reason = "dropped", "empty"
                    locator = f"{db}/{path.name}#{pointer}"
                    fid = fact_id("database", source_id, locator)
                    by_content[key] = fid
                    evidence[fid] = {
                        "fact_id": fid, "source_id": source_id, "source_type": "database",
                        "db": db, "found_by_names": [name], "also_in_sources": [],
                        "locator": locator, "field": field, "field_kind": kind,
                        "method": "direct_mapping", "topic": topic_for(mapping, db, field, item),
                        "tags": [], "value": item, "status": status, "drop_reason": reason,
                    }
    return list(evidence.values()), list(sources.values())


# ── Observations ────────────────────────────────────────────────────────────

_YEAR = re.compile(r"^\s*(1[5-9]\d\d|20\d\d)\s*$")


def _year(value) -> Optional[int]:
    """A year only when the field holds exactly a plausible year (never repaired)."""
    m = _YEAR.match(str(value)) if value not in (None, "") else None
    return int(m.group(1)) if m else None


def _obs(rec: dict, kind: str, slots: dict) -> dict:
    slots = {k: v for k, v in slots.items() if v not in (None, "", [])}
    return {"obs_id": observation_id([rec["fact_id"]], kind, slots), "kind": kind,
            "fact_ids": [rec["fact_id"]], "source_id": rec["source_id"],
            "source_type": rec["source_type"], "slots": slots}


def _status(**words) -> dict:
    """Standard origin / establishment / invasiveness slots from database words.

    Three separate axes (vocab/status.json): "INTRODUCED" says where it comes
    from, "reported" how settled it is, "of_concern" how harmful. A word the
    table lacks goes into `unmapped_terms`, never guessed.
    """
    slots, unmapped = {}, []
    for axis, word in words.items():
        value, miss = lookup("status", axis, word)
        if value:
            slots[axis] = value
        if miss:
            unmapped.append(f"{axis}: {miss}")
    if unmapped:
        slots["unmapped_terms"] = unmapped
    return slots


def _aquanis_intro(rec, v):
    out = [_obs(rec, "introduction_event", {
        "to_country": country_iso2(v.get("RecipientCountry")),
        "to_place": v.get("RecipientRegionFull"), "to_sea": v.get("RecipientSEA"),
        "year_from": _year(v.get("DateFrom")), "year_to": _year(v.get("DateTo")),
        **_status(origin=v.get("Status")),
    })]
    for p in v.get("PathwaysVectorsEASIN") or []:
        for sub in p.get("Subcategory") or [None]:
            out.append(_obs(rec, "pathway", {"category": p.get("Category"), "subcategory": sub,
                                             "to_country": country_iso2(v.get("RecipientCountry"))}))
    for habitat in v.get("HabitatType") or []:
        out.extend(_habitat(rec, "AquaNIS", "aquanis", habitat,
                            to_country=country_iso2(v.get("RecipientCountry"))))
    return out


def _habitat(rec, scheme: str, section: str, term, **extra) -> List[dict]:
    """A habitat observation on the water_body / salinity axes (vocab/habitat.json).

    A term the table lacks still gives an observation, marked `unmapped_terms`,
    so it is counted and visible; an empty term gives none.
    """
    value, miss = lookup("habitat", section, term)
    if value is None and miss is None:
        return []
    slots = {"scheme": scheme, **(value or {}), **extra}
    if miss:
        slots["unmapped_terms"] = [miss]
    return [_obs(rec, "habitat", slots)]


def _salinity_words(rec, scheme: str, text) -> List[dict]:
    """GBIF / WRiMS `habitat` ("Brackish, Freshwater"): one observation per word."""
    return [o for word in str(text).split(",") for o in _habitat(rec, scheme, "salinity_word", word)]


_SCHEME_CODE = re.compile(r"\s*\([^)]*\)\s*$")

# GBIF descriptions by their `type`; a type not listed gives no observation.
_GBIF_DESCRIPTIONS = {
    # "Lentic benthic (C12 level 3)": the table is keyed on the name without the code.
    "eunis habitat": lambda r, v: _habitat(r, "EUNIS", "eunis",
                                           _SCHEME_CODE.sub("", str(v.get("description") or ""))),
}


def _easin_cbd(rec, v):
    category, _, sub = str(v.get("Name", "")).partition(":")
    return [_obs(rec, "pathway", {"category": category.strip().capitalize() or None,
                                  "subcategory": sub.strip() or None,
                                  "uncertainty": v.get("Uncertainty")})]


def _occurrence(rec, country, place, status: dict, **extra):
    """An occurrence; a free-text locality without a country goes through the gazetteer (#54).

    `status` holds the standard origin / establishment / invasiveness slots (`_status`).
    """
    slots = {"country": country, "place": place, **status, **extra}
    if not country and place:
        found = find_places(place)
        countries = {p["iso2"] for p in found if p["iso2"]}
        if any(p["ambiguous"] for p in found):
            # A bare "Georgia" (country or US state?) is left for the judge, not mapped.
            slots["unmapped"] = "ambiguous name"
        elif len(countries) == 1:
            slots["country"] = countries.pop()
            slots["admin1"] = next((p["admin1"] for p in found if p["admin1"]), None)
            slots["mapped_by"] = "gazetteer"
        else:
            slots["unmapped"] = ("several countries" if countries else
                                 found[0]["type"].replace("_", " ") if found else "no place found")
    return [_obs(rec, "occurrence", slots)]


_ITEM_MAPPERS = {
    ("GBIF", "descriptions"): lambda r, v: _GBIF_DESCRIPTIONS.get(v.get("type"), lambda *_: [])(r, v),
    ("IUCN", "habitats_list"): lambda r, v: _habitat(
        r, "IUCN", "iucn", v.get("code"), suitability=v.get("suitability"),
        major_importance=v.get("majorImportance")),
    ("GBIF", "habitat"): lambda r, v: _salinity_words(r, "GBIF", v),
    ("WRiMS", "habitat"): lambda r, v: _salinity_words(r, "WRiMS", v),
    ("AquaNIS", "introduction_records"): _aquanis_intro,
    ("EASIN", "first_introductions_in_eu"): lambda r, v: [_obs(r, "introduction_event", {
        "to_country": country_iso2(v.get("Country")), "year_from": _year(v.get("Year")),
        "reference": v.get("Ref")})],
    ("EASIN", "present_in_countries"): lambda r, v: _occurrence(
        r, country_iso2(v.get("Country")), None, _status(establishment="present")),
    ("EASIN", "cbd_pathways"): _easin_cbd,
    ("EASIN", "impact_on_sectors"): lambda r, v: [_obs(r, "impact", {
        "sector": v.get("SectorName"), "negative": v.get("Negative"), "positive": v.get("Positive")})],
    ("WRiMS", "distribution_records"): lambda r, v: _occurrence(
        r, country_iso2(v.get("higher_geography")), v.get("locality"),
        _status(origin=v.get("establishment_means"), establishment=v.get("establishment_status"),
                invasiveness=v.get("invasiveness")),
        mrgid=v.get("location_id")),
    ("GBIF", "distribution_records"): lambda r, v: _occurrence(
        r, country_iso2(v.get("countryCode")) or country_iso2(v.get("country")), v.get("locality"),
        _status(origin=v.get("establishment_means"), establishment=v.get("establishment_status"))),
    ("IUCN", "countries"): lambda r, v: _occurrence(
        r, country_iso2(v.get("code") or v.get("country") if isinstance(v, dict) else v), None,
        _status(origin=v.get("origin") if isinstance(v, dict) else None)),
}

_STRING_FIELDS = {("IUCN", "countries"), ("GBIF", "habitat"), ("WRiMS", "habitat")}

# Listing flags: the database's own list name, value as sent. All EASIN flags are
# regulatory lists (EU Reg. 1143/2014, Member State lists); IUCN is conservation
# status. The type decides the chapter (#136): regulatory -> management,
# conservation -> distribution, each also shown in the other's view.
_LISTING_NAMES = {
    "is_eu_concern": "EU list of Union concern (Reg. 1143/2014)",
    "is_ms_concern": "Member State concern",
    "is_outermost_concern": "EU outermost regions concern",
    "is_horizon_scanning": "EU horizon scanning",
    "concerned_outermost_regions": "EU outermost regions concerned",
    "concerned_member_states": "Member States concerned",
}


def database_observations(evidence: List[dict]) -> List[dict]:
    observations = []
    for rec in evidence:
        if rec["status"] != "kept":
            continue
        db, field, value = rec["db"], rec["field"], rec["value"]
        mapper = _ITEM_MAPPERS.get((db, field))
        if mapper:
            # These fields hold plain strings; every other mapper reads a dict.
            if isinstance(value, dict) or (db, field) in _STRING_FIELDS:
                observations.extend(mapper(rec, value))
        elif field == "conservation_status" and isinstance(value, dict):
            observations.append(_obs(rec, "listing", {"list": "IUCN Red List", "list_type": "conservation",
                                                      "value": value.get("iucn_category"),
                                                      "year": _year(value.get("assessment_date"))}))
        elif rec["field_kind"] == "listing":
            observations.append(_obs(rec, "listing", {"list": _LISTING_NAMES.get(field, field),
                                                      "list_type": "regulatory", "value": value}))
    return observations

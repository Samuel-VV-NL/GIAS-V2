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

import langcodes
from langcodes.tag_parser import LanguageTagError

from core.fact_memory.field_kinds import FACT_KINDS, field_kind, is_empty
from core.fact_memory.ids import database_source_id, fact_id, observation_id
from core.registries.vocab import lookup
from core.services.gazetteer import country_iso2, find_places, place_code, water_type
from core.services.place_judge import judgement_key
from core.services.topic_judge import item_key
from core.utils.language_utils import detect_language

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

# Fields the direct-mapping table does not list: their topic is fixed here by
# code, so the memory never depends on an LLM label.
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

# List items a database gives its own id: the locator (and so the fact id) uses it
# instead of the item's position, so a record added upstream does not shift the
# ids of the others (#239).
_ITEM_KEYS = {("AquaNIS", "introduction_records"): "AquaNISID"}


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
                item_key = _ITEM_KEYS.get((db, field))
                for index, item in items:
                    if item_key and isinstance(item, dict) and item.get(item_key) not in (None, ""):
                        pointer = f"/{field}/{item_key}={item[item_key]}"
                    else:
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
    records = list(evidence.values())
    _merge_same_text(records)
    _merge_wrims_via_gbif(records)
    _mark_text_language(records)
    return records, list(sources.values())


# ── Observations ────────────────────────────────────────────────────────────

_YEAR = re.compile(r"^\s*(1[5-9]\d\d|20\d\d)\s*$")


def _year(value) -> Optional[int]:
    """A year only when the field holds exactly a plausible year (never repaired)."""
    m = _YEAR.match(str(value)) if value not in (None, "") else None
    return int(m.group(1)) if m else None


def _obs(rec: dict, kind: str, slots: dict) -> dict:
    slots = {k: v for k, v in slots.items() if v not in (None, "", [])}
    fid = rec.get("same_as") or rec["fact_id"]  # a same_text copy points to the kept fact
    return {"obs_id": observation_id([fid], kind, slots), "kind": kind,
            "fact_ids": [fid], "source_id": rec["source_id"],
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


# A SourceRegion entry's parts, in the order AquaNIS gives them (#239).
_SOURCE_REGION_PARTS = ("Country", "LME", "Sea", "Ocean", "Ocean region")


def _aquanis_pathway(p: dict) -> Optional[str]:
    """AquaNIS's own pathway and vectors as one line: "Vessels: Ballast water"."""
    vectors = ", ".join(v for v in p.get("Vectors") or [] if v)
    return f"{p.get('Pathway')}: {vectors}" if p.get("Pathway") and vectors else p.get("Pathway") or vectors or None


def _aquanis_intro(rec, v):
    to_country = country_iso2(v.get("RecipientCountry"))
    out = [_obs(rec, "introduction_event", {
        "to_country": to_country,
        "to_place": v.get("RecipientRegionFull"), "to_sea": v.get("RecipientSEA"),
        "year_from": _year(v.get("DateFrom")), "year_to": _year(v.get("DateTo")),
        **_status(origin=v.get("Status")),
        # The record's own page and the references AquaNIS lists for it, as listed:
        # never matched to papers by code (#239).
        "link": v.get("Link"), "references": [r for r in v.get("References") or [] if r and str(r).strip()],
    })]
    easin, own = v.get("PathwaysVectorsEASIN") or [], v.get("PathwaysVectorsAquaNIS") or []
    # AquaNIS maps each of its pathways to one EASIN pathway, in the same order
    # (same count in 130 of 130 records checked, #239). A record whose counts
    # differ gets no AquaNIS pathway on its rows: it stays in the record only.
    paired = len(own) == len(easin)
    for i, p in enumerate(easin):
        aquanis_pathway = _aquanis_pathway(own[i]) if paired and isinstance(own[i], dict) else None
        for sub in p.get("Subcategory") or [None]:
            out.append(_obs(rec, "pathway", {"category": p.get("Category"), "subcategory": sub,
                                             "to_country": to_country, "aquanis_pathway": aquanis_pathway}))
    # Where this introduction came from: the source of this introduction, never a
    # native range (the Dutch P. clarkii record names Kenya). No `to_*` place slots,
    # so the maps never draw it as a place the species lives in.
    for src in v.get("SourceRegion") or []:
        if isinstance(src, dict):
            region = " / ".join(str(src[k]).strip() for k in _SOURCE_REGION_PARTS if src.get(k))
            out.append(_obs(rec, "source_region", {"from_country": country_iso2(src.get("Country")),
                                                   "from_region": region}))
    for habitat in v.get("HabitatType") or []:
        out.extend(_habitat(rec, "AquaNIS", "aquanis", habitat, to_country=to_country))
    return out


def _habitat(rec, scheme: str, section: str, term, **extra) -> List[dict]:
    """A habitat observation on the water_body / salinity axes (vocab/habitat.json).

    A term the table lacks still gives an observation, marked `unmapped_terms`,
    so it is counted and visible; an empty term gives none.
    """
    value, miss = lookup("habitat", section, term)
    if value is None and miss is None:
        return []
    # `term` keeps the database's word: "Estuary" and "Lagoon" share a standard value.
    slots = {"scheme": scheme, "term": str(term).strip(), **(value or {}), **extra}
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
    "native range": lambda r, v: _occurrence(r, None, v.get("description"), _status(origin="native")),
    "Introduced species abundance": lambda r, v: _prefixed_occurrence(r, v),
    "Introduced species remark": lambda r, v: _prefixed_occurrence(r, v),
    "Introduced species impact": lambda r, v: _prefixed_impact(r, v),
    # The date the species entered the EU list of Union concern ("2016-08-03").
    "entry into force": lambda r, v: [_obs(r, "listing", {
        "list": v.get("source"), "list_type": "regulatory",
        "year": _year(str(v.get("description") or "")[:4])})],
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
    if place and not extra.get("mapped_by"):  # a code table already placed it
        resolved = _resolve_place(place)
        # A country the database gave wins; the locality can still name a water body
        # ("Belgian part of the North Sea" with higher_geography Belgium).
        slots.update(resolved if not country else
                     {k: v for k, v in resolved.items() if k in ("water_system", "water_type")})
    if slots.get("unmapped") and slots.get("mrgid"):
        # WRiMS gave a Marine Regions id for this locality ("Polish Exclusive Economic
        # Zone", "Elbe"): it is a known marine region even where the gazetteer is not.
        slots.pop("unmapped")
        slots.update(water_system=place, water_type=water_type(place), mapped_by="mrgid")
    return [_obs(rec, "occurrence", slots)]


def _easin_place(rec, code, status: dict) -> List[dict]:
    """An EASIN country or sea code as an occurrence; an unknown code stays visible as unmapped."""
    iso2 = country_iso2(code)
    if iso2:
        return _occurrence(rec, iso2, None, status)
    coded = place_code("easin", code)
    if coded:
        return _occurrence(rec, None, coded["name"], status, water_system=coded["name"],
                           water_type=coded["type"], mrgid=coded.get("mrgid"), place_code=code,
                           mapped_by="place_codes")
    return _occurrence(rec, None, None, status, place_code=code, unmapped="unknown place code")


def _resolve_place(place: str) -> dict:
    """Country and water-body slots for a free-text place, by the gazetteer; never guessed (#54).

    A named water body is a placement in its own right ("Belgian part of the
    North Sea" -> water_system North Sea, type sea), with the country too when
    the text names one.
    """
    realm, _ = lookup("place_codes", "realm", place)
    if realm:  # "Nearctic", "Ponto-Caspian", "Global": a region, not a country
        return {"region": realm["name"], "region_type": realm["type"], "mapped_by": "place_codes"}
    found = find_places(place)
    water = next((p for p in found if p["type"] == "water_body"), None)
    slots = {"water_system": water["name"], "water_type": water["water_type"]} if water else {}
    countries = {p["iso2"] for p in found if p["iso2"]}
    if any(p["ambiguous"] for p in found):
        # A bare "Georgia" (country or US state?) is left for the judge, not mapped.
        return {**slots, "unmapped": "ambiguous name"}
    if len(countries) == 1:
        return {**slots, "country": countries.pop(),
                "admin1": next((p["admin1"] for p in found if p["admin1"]), None), "mapped_by": "gazetteer"}
    if water and not countries:
        return {**slots, "mapped_by": "gazetteer"}
    regions = [p["name"] for p in found if p["type"] == "region"]
    if regions and not countries:  # "North America", "Africa": a placement at region level
        return {**slots, "region": regions[0], "region_type": "continental_region", "mapped_by": "gazetteer"}
    return {**slots, "unmapped": ("several countries" if countries else
                                  found[0]["type"].replace("_", " ") if found else "no place found")}


_MRGID = re.compile(r"mrgid/(\d+)")


def _mrgid(location_id) -> Optional[int]:
    """Marine Regions id from a WRiMS location_id URL ("http://marineregions.org/mrgid/26567")."""
    m = _MRGID.search(str(location_id or ""))
    return int(m.group(1)) if m else None


# GBIF checklist texts start with the region they apply to:
# "in Germany (Nation) : Populations of red swamp crayfish in Europe are ...".
_IN_PLACE = re.compile(r"^\s*in\s+(?P<place>[^:]+?)\s*:\s*(?P<text>.+)$", re.I | re.S)


def _place_and_text(description) -> Tuple[Optional[str], str]:
    """(region without its "(Nation)"-style label, text) or (None, description)."""
    m = _IN_PLACE.match(str(description or ""))
    if not m:
        return None, str(description or "")
    return _SCHEME_CODE.sub("", m.group("place")), m.group("text").strip()


def _prefixed_occurrence(rec, v) -> List[dict]:
    """"Introduced species ..." checklist entries: the species is introduced in the region named."""
    place, _ = _place_and_text(v.get("description"))
    return _occurrence(rec, None, place, _status(origin="introduced")) if place else []


def _prefixed_impact(rec, v) -> List[dict]:
    place, effect = _place_and_text(v.get("description"))
    slots = {"effect": effect, "place": place, **(_resolve_place(place) if place else {})}
    return [_obs(rec, "impact", slots)]


def _merge_same_text(evidence: List[dict]) -> None:
    """One fact per unique GBIF checklist text (#135).

    GBIF sends the same text once per region ("in Germany : Populations ...",
    "in Austria : Populations ..."). The first stays the fact; the copies are
    dropped as `same_text` with `same_as`, and still give their region.
    """
    first: Dict[Tuple[str, str], str] = {}
    for rec in evidence:
        if (rec["db"], rec["field"], rec["status"]) != ("GBIF", "descriptions", "kept") \
                or not isinstance(rec["value"], dict):
            continue
        place, text = _place_and_text(rec["value"].get("description"))
        if place is None:
            continue
        key = (rec["value"].get("type"), text)
        if key in first:
            rec.update(status="dropped", drop_reason="same_text", same_as=first[key])
        else:
            first[key] = rec["fact_id"]


# GBIF's checklist layer passes WoRMS distributions on under these dataset names (#249).
WORMS_DATASETS = {"WRiMS", "World Register of Marine Species"}
VIA_WRIMS = "via_wrims"


def _merge_wrims_via_gbif(evidence: List[dict]) -> None:
    """A WRiMS record GBIF passes on counts once (#249, Sam: "WRiMS via GBIF").

    GBIF holds WoRMS distributions twice (two dataset names) and WRiMS sends them
    itself: one source, counted up to three times. A GBIF copy of a locality WRiMS
    itself lists, or a second GBIF copy, is dropped as `via_wrims` with `same_as`;
    a locality only GBIF passes on stays once, marked `via: "WRiMS"`, so the map
    names it "WRiMS via GBIF" and counts it with WRiMS, not as a GBIF checklist.
    """
    def locality(value: dict) -> str:
        return str(value.get("locality") or "").strip().lower()

    first = {locality(r["value"]): r["fact_id"] for r in evidence
             if (r["db"], r["field"], r["status"]) == ("WRiMS", "distribution_records", "kept")
             and isinstance(r["value"], dict)}
    for rec in evidence:
        value = rec["value"]
        if (rec["db"], rec["field"], rec["status"]) != ("GBIF", "distribution_records", "kept") \
                or not isinstance(value, dict) or value.get("source") not in WORMS_DATASETS:
            continue
        key = locality(value)
        if key in first:
            rec.update(status="dropped", drop_reason=VIA_WRIMS, same_as=first[key])
        else:
            first[key] = rec["fact_id"]
            rec["via"] = "WRiMS"


def _text_language(item: dict) -> Optional[str]:
    """ISO 639-1 code of a GBIF description: GBIF's own, else detected; None when unknown.

    GBIF leaves `language` empty on most texts (81 of 92 for Leucaena). The
    detector is seeded code, so the rebuild stays free and the same every time;
    a text too short to detect ("Árbol") with no GBIF code stays unknown. So
    does a list of terms ("Amazonia | Andina | Caribe"): it is not prose, and
    the detector reads such lists as Italian or Romanian.
    """
    declared = str(item.get("language") or "").strip()
    if declared:
        try:
            return langcodes.standardize_tag(declared)
        except LanguageTagError:
            pass
    text = str(item.get("description") or "")
    if "|" in text:
        return None
    found = detect_language(text)
    return None if found["detection_failed"] else found["language_code"]


def _mark_text_language(evidence: List[dict]) -> None:
    """`text_language` on each GBIF description, so views can flag text that is
    not English instead of showing it silently (#130)."""
    for rec in evidence:
        if (rec["db"], rec["field"]) == ("GBIF", "descriptions") and isinstance(rec["value"], dict):
            rec["text_language"] = _text_language(rec["value"])


_ITEM_MAPPERS = {
    ("GBIF", "descriptions"): lambda r, v: _GBIF_DESCRIPTIONS.get(v.get("type"), lambda *_: [])(r, v),
    ("IUCN", "habitats_list"): lambda r, v: _habitat(
        r, "IUCN", "iucn", v.get("code"), suitability=v.get("suitability"),
        major_importance=v.get("majorImportance")),
    ("GBIF", "habitat"): lambda r, v: _salinity_words(r, "GBIF", v),
    # IUCN threats to the species (classification codes as sent), and the stresses they cause it.
    ("IUCN", "threats"): lambda r, v: [_obs(r, "threat", {
        "type": "threat", "code": v.get("code"), "label": (v.get("description") or {}).get("en"),
        "scope": v.get("scope"), "severity": v.get("severity"), "timing": v.get("timing")})],
    ("IUCN", "stresses"): lambda r, v: [_obs(r, "threat", {
        "type": "stress", "code": v.get("code"), "label": (v.get("description") or {}).get("en")})],
    ("WRiMS", "habitat"): lambda r, v: _salinity_words(r, "WRiMS", v),
    ("AquaNIS", "introduction_records"): _aquanis_intro,
    ("EASIN", "first_introductions_in_eu"): lambda r, v: [_obs(r, "introduction_event", {
        "to_country": country_iso2(v.get("Country")), "year_from": _year(v.get("Year")),
        "reference": v.get("Ref")})],
    ("EASIN", "present_in_countries"): lambda r, v: _occurrence(
        r, country_iso2(v.get("Country")), None, _status(establishment="present")),
    ("EASIN", "cbd_pathways"): _easin_cbd,
    # Native range: ISO codes, plus EASIN sea codes ("8B" = Black Sea) from vocab/place_codes.json.
    ("EASIN", "native_range"): lambda r, v: _easin_place(r, v.get("Country"), _status(origin="native")),
    ("EASIN", "impact_on_sectors"): lambda r, v: [_obs(r, "impact", {
        "sector": v.get("SectorName"), "negative": v.get("Negative"), "positive": v.get("Positive")})],
    ("WRiMS", "distribution_records"): lambda r, v: _occurrence(
        r, country_iso2(v.get("higher_geography")), v.get("locality"),
        _status(origin=v.get("establishment_means"), establishment=v.get("establishment_status"),
                invasiveness=v.get("invasiveness")),
        mrgid=_mrgid(v.get("location_id"))),
    ("GBIF", "distribution_records"): lambda r, v: _occurrence(
        r, country_iso2(v.get("countryCode")) or country_iso2(v.get("country")), v.get("locality"),
        _status(origin=v.get("establishment_means"), establishment=v.get("establishment_status")),
        via=r.get("via")),  # a WRiMS record GBIF passes on (#249)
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
        if rec["status"] != "kept" and rec.get("drop_reason") != "same_text":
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


def apply_topic_judgements(evidence: List[dict], judgements: Dict[str, dict]) -> int:
    """Topic for database facts the mapping table does not know: the AI fallback (#148).

    Only accepted answers are used (a topic from the closed list, checked by
    code). The table always wins: only facts it left at needs_review take the
    AI's topic, with `method: ai_fallback`, the AI's reasoning and its tags,
    so every AI-made placement is visible. Returns how many.
    """
    n = 0
    for rec in evidence:
        if rec["source_type"] != "database" or rec["topic"] != _DEFAULT_TOPIC:
            continue
        answer = judgements.get(item_key(rec)) or {}
        if answer.get("verdict") != "accepted":
            continue
        rec["topic"], rec["method"], rec["reasoning"] = answer["topic"], "ai_fallback", answer.get("reasoning")
        rec["tags"] = list(answer.get("tags") or [])
        n += 1
    return n


def apply_place_judgements(observations: List[dict], judgements: Dict[str, dict]) -> int:
    """Place the occurrences code left unmapped, from the saved judge answers (#54).

    Only accepted answers are used (closed choices, checked by code); the
    occurrence keeps its place text and gets `mapped_by: ai_judge` plus the
    judged kind, so every AI-made placement is visible. Returns how many.
    """
    n = 0
    for obs in observations:
        slots = obs["slots"]
        if obs["kind"] != "occurrence" or not slots.get("unmapped") or not slots.get("place"):
            continue
        answer = judgements.get(judgement_key(obs)) or {}
        if answer.get("verdict") != "accepted" or answer["kind"] == "not_a_place":
            continue
        slots.pop("unmapped")
        if answer["country"]:
            slots["country"] = answer["country"]
        if answer["kind"] == "water_body":
            slots["water_system"] = slots["place"]
            if answer["water_type"]:
                slots["water_type"] = answer["water_type"]
        elif not answer["country"]:
            slots["region"], slots["region_type"] = slots["place"], answer["kind"]
        slots.update(mapped_by="ai_judge", judge_kind=answer["kind"])
        obs["obs_id"] = observation_id(obs["fact_ids"], obs["kind"], slots)
        n += 1
    return n

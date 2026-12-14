# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Water systems a species is in (#221): each named water body in the fact memory
matched to a shape, gazetteer first (the same idea as the places of #54).

- `entries(memory)`: one entry per water name the facts give (`water_system`,
  `to_water_system`, AquaNIS `to_sea`), with its sources and fact ids. Only rows
  the maps already show count: database rows and approved paper passages (#108).
  A row filed under a country's part of a sea ("Dutch part of the North Sea",
  GBIF "Belgium | North Sea", AquaNIS "Italy / Adriatic Sea") is a registry
  unit: kept as written and drawn in its own lighter style. For a marine species
  it is a sea record; for a freshwater one it mostly stands for the country.
  Each entry also keeps what its sources say about the species there (`says`:
  source, slot, word for origin / establishment / invasiveness), the years of
  introduction records (`years`: source, year) and the ISO-2 `countries` (#236).
- `place(entries, gazetteer)`: Marine Regions first. A row's MRGID decides by its
  place type (a nation or a town is not water); else the exact name, preferring
  IHO sea, sea, estuary, gulf, bay (database spellings go through
  vocab/water_aliases.json); freshwater names go to Natural Earth. Anything left
  is "not placed" with its reason: listed, never dropped.
- `MarineRegions`: the gazetteer client. Records, name lookups and simplified
  shapes are cached in the workspace (`marine_regions/`). Marine Regions asks
  users not to re-host its downloads, so no shapes ship with the code.
  `fetch=False` reads the cache only; GIAS_MARINE_REGIONS=off turns lookups off
  for the whole server (offline installs, test runs).

Marine Regions data: CC-BY 4.0 (https://www.marineregions.org/disclaimer.php).
"""

import hashlib
import json
import logging
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from core.fact_memory.views import row_source
from core.registries.vocab import table

logger = logging.getLogger(__name__)

API = "https://www.marineregions.org/rest"
ATTRIBUTION = "Sea areas: Flanders Marine Institute (VLIZ), MarineRegions.org, CC-BY 4.0"
NATURAL_EARTH_CREDIT = "Seas, rivers and lakes: Made with Natural Earth"
NATURAL_EARTH = Path(__file__).resolve().parents[1] / "assets" / "natural_earth_waters.json"

# Marine Regions place types GIAS draws as water, grouped for the list. A type
# not named here is "not a water body" for the map, and the list says which type
# it was, so a missing type shows up instead of disappearing.
WATER_GROUPS = {
    "sea": ("IHO Sea Area", "Sea", "Ocean", "General Sea Area", "Marine Region", "Marine Subregion",
            "MSFD Marine regions", "MSFD Marine subregions", "High Seas", "Large Marine Ecosystem",
            "Marine Ecoregion of the World (MEOW)", "Marine Province", "EEZ", "Territorial Sea",
            "Internal waters", "Archipelagic waters"),
    "coast": ("Estuary", "Gulf", "Bay", "Bight", "Cove", "Inlet", "Sound", "Strait", "Channel", "Firth",
              "Fjord", "Lagoon", "Harbour", "Arm", "Passage", "Delta", "Marine Protected Area (MPA)",
              "Marine Park"),
    "fresh": ("River", "Lake", "Canal", "Stream", "Creek", "Reservoir", "Pond", "Tributary", "River Outlet",
              "Land basin", "Freshwater Ecoregion of the World (FEOW)", "Wetland", "Marsh(es)",
              "Salt Marsh", "Swamp"),
}
GROUP_OF = {t: g for g, types in WATER_GROUPS.items() for t in types}
# A name that several records share: the first of these types wins, then any water type.
PREFERRED = ("IHO Sea Area", "Sea", "Estuary", "Gulf", "Bay")

SIMPLIFY_DEG = 0.02  # ~2 km: invisible at the map's zoom, keeps a sea in tens of KB
_ROUND = 3


def lookups_on() -> bool:
    """False when GIAS_MARINE_REGIONS=off: the server makes no lookups for the water map,
    neither Marine Regions nor GBIF's water-body records (offline installs, test runs)."""
    return os.environ.get("GIAS_MARINE_REGIONS", "on").strip().lower() != "off"


# ── Entries from the fact memory ────────────────────────────────────────────

def _registry_unit(place: Optional[str], water: str) -> bool:
    """'Dutch part of the North Sea', 'Belgium | North Sea', 'Italy / Adriatic Sea'."""
    if not place or place == water:
        return False
    return " part of the " in place or place.split(" | ")[-1] == water or place.split(" / ")[-1] == water


def entries(memory: dict) -> List[dict]:
    """One entry per water name the facts give, with every source and fact id behind it."""
    who = row_source(memory)
    out: Dict[str, dict] = {}
    for o in memory["observations"]:
        s = o["slots"]
        water = s.get("water_system") or s.get("to_water_system") or s.get("to_sea")
        if o["kind"] == "habitat" or not water:
            continue
        source = who(o)
        if source is None:
            continue  # a paper passage the user has not approved: not on any map (#108)
        place = s.get("place") or s.get("to_place")
        registry = _registry_unit(place, water)
        name = place if registry else water
        e = out.setdefault(name, {"name": name, "water": water, "registry_unit": registry,
                                  "water_type": s.get("water_type"), "mrgids": set(), "sources": set(),
                                  "fact_ids": set(), "rows": 0, "says": set(), "years": set(), "countries": set()})
        e["rows"] += 1
        e["sources"].add(source)
        e["fact_ids"].update(o.get("fact_ids") or [])
        if s.get("mrgid"):
            e["mrgids"].add(int(s["mrgid"]))
        e["water_type"] = e["water_type"] or s.get("water_type")
        # What the source says about the species there, in its own words (#236: the card is for managers).
        e["says"].update((source, k, s[k]) for k in ("origin", "establishment", "invasiveness") if s.get(k))
        e["years"].update((source, y) for y in (s.get("year_from"), s.get("year_to")) if isinstance(y, int))
        if s.get("country") or s.get("to_country"):
            e["countries"].add(s.get("country") or s.get("to_country"))
    for e in out.values():
        e["mrgids"], e["sources"], e["fact_ids"] = sorted(e["mrgids"]), sorted(e["sources"]), sorted(e["fact_ids"])
        e["says"], e["years"], e["countries"] = sorted(e["says"]), sorted(e["years"]), sorted(e["countries"])
    return sorted(out.values(), key=lambda e: e["name"].lower())


# ── Matching ────────────────────────────────────────────────────────────────

def _best(records: List[dict]) -> Optional[dict]:
    water = [r for r in records if r.get("status") != "deleted" and r.get("placeType") in GROUP_OF]
    if not water:
        return None
    rank = {t: i for i, t in enumerate(PREFERRED)}
    return min(water, key=lambda r: (rank.get(r["placeType"], len(rank)), r.get("status") != "standard"))


def _natural_earth_key(name: str) -> List[str]:
    """'Jones River' -> ['jones river', 'jones']: Natural Earth names rivers without the word."""
    low = name.strip().lower()
    bare = re.sub(r"\b(?:river|rio|lake)\b", "", low).strip(" -")
    return [low] + ([bare] if bare and bare != low else [])


def _placed(how: str, mrgid=None, name=None, place_type=None, note=None) -> dict:
    return {"status": "placed", "how": how, "mrgid": mrgid, "matched_name": name, "place_type": place_type,
            "group": GROUP_OF.get(place_type, "fresh" if how == "natural_earth" else "sea"), "note": note}


def match(entry: dict, gazetteer: "MarineRegions", natural_earth: Optional[dict] = None) -> dict:
    """How one entry becomes a shape: placed (with how), pending (not looked up yet) or not placed (why)."""
    why, pending = [], False
    for mrgid in entry["mrgids"]:  # 1. the database's own Marine Regions ID
        rec = gazetteer.record(mrgid)
        if rec is None:
            pending = True
        elif rec.get("placeType") in GROUP_OF:
            return _placed("mrgid", mrgid, rec.get("preferredGazetteerName"), rec["placeType"])
        else:
            why.append(f"MRGID {mrgid} is a {rec.get('placeType', 'place of unknown type')}, not a water body")
    aliases = table("water_aliases")["name"]
    names = [entry["name"]] + ([entry["water"]] if entry["water"] != entry["name"] else [])
    for name in names:  # 2. the name as written (a registry unit's own name first)
        lookup = aliases.get(name.strip().lower(), name)
        if "/" in lookup:  # the name search cuts at a "/" and answers for the first part only
            why.append(f"'{lookup}' holds a '/', which the Marine Regions name search cannot take")
            continue
        records = gazetteer.by_name(lookup)
        if records is None:
            pending = True
            continue
        best = _best(records)
        if best:
            note = None
            if lookup != name:
                note = f"database spelling '{name}' read as '{lookup}'"
            if entry["registry_unit"] and name == entry["water"]:
                note = f"no shape of its own: drawn as the whole {best.get('preferredGazetteerName')}"
            return _placed("alias" if lookup != name else "name", best["MRGID"],
                           best.get("preferredGazetteerName"), best["placeType"], note)
        types = sorted({r.get("placeType", "?") for r in records if r.get("status") != "deleted"})
        why.append(f"'{lookup}' in Marine Regions is a {' / '.join(types)}, not a water body" if types
                   else f"no Marine Regions record for '{lookup}'")
    water = aliases.get(entry["water"].strip().lower(), entry["water"])
    for key in _natural_earth_key(water):  # 3. freshwater names
        hit = (natural_earth or {}).get(key)
        if hit and hit.get("ambiguous"):  # two different rivers share the name: not guessed
            why.append(f"Natural Earth has {hit['ambiguous']} different {hit['kind']}s named '{hit['name']}'")
            break
        if hit:
            note = f"database spelling '{entry['water']}' read as '{water}'" if water != entry["water"] else None
            return _placed("natural_earth", name=hit["name"], place_type=hit["kind"].title(), note=note)
    if entry["water_type"] not in ("sea", "estuary_lagoon") and not any("Natural Earth" in w for w in why):
        why.append("Natural Earth river and lake names are not installed" if natural_earth is None
                   else "no Natural Earth river or lake by this name")
    if pending and not why:
        return {"status": "pending", "reason": "not looked up in Marine Regions yet"}
    return {"status": "pending" if pending else "not_placed", "reason": "; ".join(why)}


def place(found: List[dict], gazetteer: "MarineRegions", natural_earth: Optional[dict] = None) -> List[dict]:
    """Every entry with its `match`; none is left out."""
    return [{**e, "match": match(e, gazetteer, natural_earth)} for e in found]


def natural_earth() -> Optional[dict]:
    """{lower-case name: {name, kind, geometry}} from the Natural Earth asset, or None if not installed.

    The asset (core/assets/natural_earth_waters.json, derived from Natural Earth's
    public-domain 10m rivers and lakes) holds `items` and a `names` index: every
    spelling (name, English name, alternative names) points at one item. A name that
    several separate rivers or lakes share holds {name, kind, ambiguous: n} instead of
    a shape (precision over recall: a wrong river is worse than none)."""
    if not NATURAL_EARTH.is_file():
        return None
    with open(NATURAL_EARTH, encoding="utf-8") as f:
        data = json.load(f)
    return {key: data["items"][i] for key, i in data["names"].items()}


# ── Shapes ──────────────────────────────────────────────────────────────────

def _rings(text: str) -> List[List[tuple]]:
    return [[tuple(map(float, p.split()[:2])) for p in ring.split(",") if p.strip()]
            for ring in re.split(r"\)\s*,\s*\(", text.strip().strip("()"))]


def parse_wkt(wkt: str) -> List[List[List[tuple]]]:
    """POLYGON / MULTIPOLYGON -> [polygon [ring [(lon, lat)]]]; any other geometry -> [].

    Marine Regions writes the CRS first ("<…/CRS84> POLYGON ((lon lat, …))"): lon/lat order."""
    head, _, body = re.sub(r"^\s*<[^>]*>\s*", "", wkt).partition("(")
    kind = head.strip().upper()
    if kind == "POLYGON":
        return [_rings(body[:-1])]
    if kind == "MULTIPOLYGON":
        return [_rings(p) for p in re.split(r"\)\)\s*,\s*\(\(", body.strip()[:-1].strip("()"))]
    return []


def _douglas_peucker(points: List[tuple], tol: float) -> List[tuple]:
    if len(points) < 5:
        return points
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack, tol2 = [(0, len(points) - 1)], tol * tol
    while stack:
        a, b = stack.pop()
        (ax, ay), (bx, by) = points[a], points[b]
        dx, dy = bx - ax, by - ay
        length2 = dx * dx + dy * dy
        far, far_d = 0, tol2
        for i in range(a + 1, b):
            px, py = points[i]
            t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
            qx, qy = ax + t * dx - px, ay + t * dy - py
            d = qx * qx + qy * qy
            if d > far_d:
                far, far_d = i, d
        if far:
            keep[far] = True
            stack += [(a, far), (far, b)]
    return [p for p, k in zip(points, keep) if k]


def _signed_area(ring: List[tuple]) -> float:
    return sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(ring, ring[1:])) / 2


def simplify(polygons: List[List[List[tuple]]], tol: float = SIMPLIFY_DEG) -> dict:
    """A light GeoJSON MultiPolygon: snapped, Douglas-Peucker'd, rings smaller than
    the tolerance left out (map detail, not data), exterior rings clockwise and holes
    counter-clockwise as Plotly's map drawing (d3-geo) expects.

    The tolerance grows with the area (1/500 of its bounding-box diagonal): an ocean
    keeps the same detail relative to its size as an estuary, so it stays light."""
    xs = [p[0] for polygon in polygons for p in polygon[0]] if polygons else [0]
    ys = [p[1] for polygon in polygons for p in polygon[0]] if polygons else [0]
    tol = max(tol, ((max(xs) - min(xs)) ** 2 + (max(ys) - min(ys)) ** 2) ** 0.5 / 500)
    out = []
    for polygon in polygons:
        rings = []
        for i, ring in enumerate(polygon):
            snapped = []
            for x, y in ring:
                p = (round(x / tol * 4) * tol / 4, round(y / tol * 4) * tol / 4)
                if not snapped or p != snapped[-1]:
                    snapped.append(p)
            thin = [(round(x, _ROUND), round(y, _ROUND)) for x, y in _douglas_peucker(snapped, tol)]
            xs, ys = [p[0] for p in thin], [p[1] for p in thin]
            if len(thin) < 4 or (max(xs) - min(xs) < tol and max(ys) - min(ys) < tol):
                if i == 0:
                    break  # outline too small to draw: its holes go with it
                continue
            if thin[0] != thin[-1]:
                thin.append(thin[0])
            clockwise = _signed_area(thin) < 0
            if clockwise != (i == 0):  # exterior clockwise, holes the other way
                thin.reverse()
            rings.append([list(p) for p in thin])
        if rings:
            out.append(rings)
    return {"type": "MultiPolygon", "coordinates": out}


def _is_area(wkt: str) -> bool:
    return re.sub(r"^\s*<[^>]*>\s*", "", wkt).lstrip().upper().startswith(("POLYGON", "MULTIPOLYGON"))


def _merged_shape(found) -> Optional[dict]:
    """One area from Marine Regions' geometries: an area can come in parts (the
    Atlantic Ocean is 17 IHO pieces), and a second source may hold another
    version of the same area. All parts from the first source, simplified; None
    when there is no polygon (a point or a line)."""
    found = found if isinstance(found, list) else [found] if found else []
    areas = [g for g in found if _is_area(g.get("gsp:asWKT", ""))]
    if not areas:
        return None
    source = lambda g: (re.search(r"[?&]source=([^&]+)", g.get("@id", "")) or [None, None])[1]
    first = source(areas[0])
    return simplify([poly for g in areas if source(g) == first for poly in parse_wkt(g["gsp:asWKT"])])


# ── Marine Regions client ───────────────────────────────────────────────────

class MarineRegions:
    """Gazetteer lookups and shapes, cached under `cache_dir`. Returns None for
    anything not in the cache when it may not fetch (or the call failed)."""

    def __init__(self, cache_dir: Path, fetch: bool = True):
        self.dir = Path(cache_dir)
        self.fetch = fetch and lookups_on()

    def _cached(self, kind: str, key: str, url: str, parse):
        path = self.dir / kind / f"{key}.json"
        if path.is_file():
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        if not self.fetch:
            return None
        from core.utils.http_client import http_get
        try:
            r = http_get(url, timeout=120)
            if r.status_code in (204, 404):
                value = parse(None)
            else:
                r.raise_for_status()
                value = parse(r)
        except Exception as exc:  # unreachable or odd answer: not cached, tried again next time
            logger.warning("Marine Regions lookup failed (%s): %s", url, exc)
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(value), encoding="utf-8")
        tmp.replace(path)
        return value

    def record(self, mrgid: int) -> Optional[dict]:
        keep = ("MRGID", "preferredGazetteerName", "placeType", "status")
        return self._cached("records", str(int(mrgid)), f"{API}/getGazetteerRecordByMRGID.json/{int(mrgid)}/",
                            lambda r: {k: v for k, v in (r.json() if r else {}).items() if k in keep})

    def by_name(self, name: str) -> Optional[List[dict]]:
        from urllib.parse import quote
        key = hashlib.sha1(name.strip().lower().encode()).hexdigest()[:16]
        keep = ("MRGID", "preferredGazetteerName", "placeType", "status")
        return self._cached("names", key,
                            f"{API}/getGazetteerRecordsByName.json/{quote(name.strip(), safe='')}/?like=false&fuzzy=false",
                            lambda r: [{k: v for k, v in rec.items() if k in keep} for rec in (r.json() if r else [])])

    def shape(self, mrgid: int) -> Optional[dict]:
        """{geometry (simplified MultiPolygon, or None for a point/line), bytes_full}."""
        def parse(r):
            if r is None:
                return {"geometry": None, "bytes_full": 0}
            return {"geometry": _merged_shape(r.json().get("mr:hasGeometry")), "bytes_full": len(r.content)}
        return self._cached("shapes", str(int(mrgid)), f"{API}/getGazetteerGeometries.jsonld/{int(mrgid)}/", parse)


# ── GBIF records that name their own water body (#242) ─────────────────────

GBIF_SEARCH = "https://api.gbif.org/v1/occurrence/search"
GBIF_KEEP = ("key", "waterBody", "decimalLatitude", "decimalLongitude", "year", "datasetName", "countryCode")
_GBIF_NAMES_PER_CALL = 40  # the search ORs repeated waterBody values; 40 names keep the URL short


def gbif_water_records(taxon_key: int, cache_dir: Path, fetch: bool = True) -> Optional[dict]:
    """Every GBIF record of the species whose Darwin Core `waterBody` names the water it
    was found in, from GBIF's public occurrence search (no account): {records, names,
    total}. `total` counts the records naming a water, `records` those with coordinates.
    The search has no "field is filled" filter, so: the names from one facet call, then
    the records name by name in batches. Cached per workspace (`gbif_water/`); None when
    not cached and not fetched (fetch=False, lookups off, or GBIF did not answer)."""
    path = Path(cache_dir) / f"{int(taxon_key)}.json"
    if path.is_file():
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    if not (fetch and lookups_on()):
        return None
    from core.utils.http_client import http_get
    try:
        facet = http_get(GBIF_SEARCH, params={"taxonKey": int(taxon_key), "limit": 0, "facet": "waterBody",
                                              "facetLimit": 10000, "facetMincount": 1}, timeout=60)
        facet.raise_for_status()
        counts = (facet.json().get("facets") or [{}])[0].get("counts", [])
        names, records = [c["name"] for c in counts], []
        for i in range(0, len(names), _GBIF_NAMES_PER_CALL):
            batch, offset = names[i:i + _GBIF_NAMES_PER_CALL], 0
            while True:
                r = http_get(GBIF_SEARCH, params=[("taxonKey", int(taxon_key)), ("hasCoordinate", "true"), ("limit", 300),
                                                  ("offset", offset)] + [("waterBody", n) for n in batch], timeout=60)
                r.raise_for_status()
                page = r.json()
                records += [{k: o.get(k) for k in GBIF_KEEP} for o in page.get("results", [])]
                offset += 300
                if page.get("endOfRecords", True) or offset >= page.get("count", 0):
                    break
    except Exception as exc:  # GBIF unreachable or an odd answer: not cached, tried again next time
        logger.warning("GBIF water-body records for %s failed: %s", taxon_key, exc)
        return None
    value = {"records": records, "names": len(names), "total": sum(c["count"] for c in counts)}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value), encoding="utf-8")
    tmp.replace(path)
    return value


# ── All of it for one species ───────────────────────────────────────────────

def water_places(memory: dict, cache_dir: Path, fetch: bool = True) -> dict:
    """Entries with their match, the shapes of the placed ones, and the shape bytes.

    `pending`: entries still waiting on a lookup (fetch=False, a failed call, or
    lookups off); the view says so instead of calling them not placed."""
    gazetteer = MarineRegions(Path(cache_dir) / "marine_regions", fetch)
    ne = natural_earth()
    placed = place(entries(memory), gazetteer, ne)
    shapes, sizes = {}, defaultdict(int)
    for e in placed:
        m = e["match"]
        if m["status"] != "placed":
            continue
        key = f"ne:{m['matched_name']}" if m["how"] == "natural_earth" else str(m["mrgid"])
        if key in shapes:
            continue
        if m["how"] == "natural_earth":
            geometry = ne[m["matched_name"].lower()]["geometry"]
        else:
            got = gazetteer.shape(m["mrgid"])
            if got is None:
                m["shape"] = "pending"
                continue
            geometry = got["geometry"]
        if geometry:
            shapes[key] = geometry
            sizes["shapes"] += len(json.dumps(geometry, separators=(",", ":")))
    for e in placed:  # entries sharing a shape point at it
        m = e["match"]
        if m["status"] == "placed":
            key = f"ne:{m['matched_name']}" if m["how"] == "natural_earth" else str(m["mrgid"])
            m["shape_key"] = key if key in shapes else None
    return {"entries": placed, "shapes": shapes, "shape_bytes": sizes["shapes"],
            "pending": sum(1 for e in placed if e["match"]["status"] == "pending" or e["match"].get("shape") == "pending"),
            "lookups_on": lookups_on()}

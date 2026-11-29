#!/usr/bin/env python3
"""
Build a California public restroom dataset.

Pipeline:
  1. Pull every amenity=toilets feature in California from OpenStreetMap (Overpass API).
  2. Normalize OSM tags into a common schema.
  3. Optionally merge local/official datasets (city, county, park, Caltrans rest areas)
     that you've downloaded as GeoJSON / GeoPackage / CSV.
  4. Conflate: official records within MATCH_DISTANCE_M of an OSM record are merged
     into it (official values win for status/hours); unmatched records are appended.
  5. Write GeoPackage, GeoJSON and CSV to ./data/

Requirements (Ubuntu 24.04):
    python3 -m venv .venv && source .venv/bin/activate
    pip install requests pandas geopandas pyogrio

Usage:
    python build_ca_restrooms.py               # uses cached OSM pull if present
    python build_ca_restrooms.py --refresh     # force a fresh Overpass pull
    python build_ca_restrooms.py --geocode 500 # also fill up to 500 missing addresses

Licensing note: OSM data is ODbL (share-alike). If you publish a database that
combines OSM with other data, the combined database must be released under ODbL,
with attribution "© OpenStreetMap contributors". Check each extra source's terms too.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import date
from pathlib import Path

import geopandas as gpd
import pandas as pd
import requests

# --------------------------------------------------------------------------- config

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
RAW_DIR = Path("raw")
OUT_DIR = Path("data")
OSM_CACHE = RAW_DIR / "osm_ca_toilets.json"

WGS84 = "EPSG:4326"
CA_ALBERS = "EPSG:3310"  # California Albers, meters — used for distance matching
MATCH_DISTANCE_M = 40

SCHEMA = [
    "rid", "name", "access", "fee", "wheelchair", "unisex", "changing_table",
    "opening_hours", "operator", "address", "city", "address_source", "status",
    "source", "source_id", "sources_merged", "last_verified",
]

# Reverse geocoding (fills missing addresses from coordinates via OSM Nominatim).
# Nominatim's usage policy: max 1 request/second and an identifying User-Agent.
# Results are cached in a committed file so each location is only looked up once.
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
GEOCODE_CACHE = Path("sources/geocode_cache.csv")
USER_AGENT = "ca-restrooms/0.2 (https://github.com/joolybugg/ca-restrooms)"

# Extra datasets you download yourself. Add one dict per file.
#   path:    local file (.geojson, .gpkg, .shp, or .csv with lat/lon columns)
#   source:  short label stored in the "source" column
#   columns: map of {schema_field: column_name_in_file}
#   lat/lon: column names, only needed for CSV
#   defaults: constant values for schema fields (e.g. access="yes")
EXTRA_SOURCES: list[dict] = [
    # Example — uncomment and edit after downloading:
    # {
    #     "path": "raw/sf_pit_stops.csv",
    #     "source": "sf_pit_stop",
    #     "lat": "latitude", "lon": "longitude",
    #     "columns": {"name": "name", "address": "address", "opening_hours": "hours"},
    #     "defaults": {"access": "yes", "fee": "no", "city": "San Francisco", "operator": "SF Public Works"},
    # },
    # {
    #     "path": "raw/caltrans_rest_areas.geojson",
    #     "source": "caltrans",
    #     "columns": {"name": "NAME", "city": "NEARCITY"},
    #     "defaults": {"access": "yes", "fee": "no", "opening_hours": "24/7", "operator": "Caltrans"},
    # },
]

# --------------------------------------------------------------------------- OSM

OVERPASS_QUERY = """
[out:json][timeout:600];
area["ISO3166-2"="US-CA"]->.ca;
nwr["amenity"="toilets"](area.ca);
out center tags;
"""


def fetch_osm(refresh: bool = False) -> dict:
    if OSM_CACHE.exists() and not refresh:
        print(f"Using cached OSM data: {OSM_CACHE}")
        return json.loads(OSM_CACHE.read_text())

    RAW_DIR.mkdir(exist_ok=True)
    for attempt in range(1, 4):
        print(f"Querying Overpass (attempt {attempt}) — statewide pulls can take a few minutes...")
        r = requests.post(OVERPASS_URL, data={"data": OVERPASS_QUERY}, timeout=900,
                          headers={"User-Agent": "ca-restroom-dataset/0.1"})
        if r.status_code == 200:
            OSM_CACHE.write_text(r.text)
            return r.json()
        print(f"  HTTP {r.status_code}; retrying in {30 * attempt}s")
        time.sleep(30 * attempt)
    r.raise_for_status()
    return {}


def _yes_no(v: str | None) -> str | None:
    if v is None:
        return None
    v = v.strip().lower()
    if v in {"yes", "no", "limited"}:
        return v
    return "yes" if v not in {"", "unknown"} else None


def normalize_osm(raw: dict) -> gpd.GeoDataFrame:
    rows = []
    for el in raw.get("elements", []):
        lat = el.get("lat") or el.get("center", {}).get("lat")
        lon = el.get("lon") or el.get("center", {}).get("lon")
        if lat is None or lon is None:
            continue
        t = el.get("tags", {})
        # Skip clearly non-public restrooms
        if t.get("access") in {"private", "no"}:
            continue
        street = " ".join(filter(None, [t.get("addr:housenumber"), t.get("addr:street")])) or None
        unisex = t.get("unisex") or (
            "yes" if t.get("gender_segregated") == "no" else None
        )
        rows.append({
            "name": t.get("name"),
            "access": t.get("access", "yes"),
            "fee": _yes_no(t.get("fee")),
            "wheelchair": _yes_no(t.get("wheelchair")),
            "unisex": _yes_no(unisex),
            "changing_table": _yes_no(t.get("changing_table")),
            "opening_hours": t.get("opening_hours"),
            "operator": t.get("operator"),
            "address": street,
            "city": t.get("addr:city"),
            "address_source": "osm" if street else None,
            "status": "disused" if "disused:amenity" in t else "open",
            "source": "osm",
            "source_id": f"{el['type']}/{el['id']}",
            "sources_merged": "osm",
            "last_verified": t.get("check_date") or t.get("survey:date"),
            "lat": lat, "lon": lon,
        })
    df = pd.DataFrame(rows)
    return gpd.GeoDataFrame(df, geometry=gpd.points_from_xy(df.lon, df.lat), crs=WGS84).drop(columns=["lat", "lon"])


# --------------------------------------------------------------------------- extra sources

def load_extra(cfg: dict) -> gpd.GeoDataFrame:
    path = Path(cfg["path"])
    if path.suffix.lower() == ".csv":
        df = pd.read_csv(path)
        df = df.dropna(subset=[cfg["lat"], cfg["lon"]])
        gdf = gpd.GeoDataFrame(df, geometry=gpd.points_from_xy(df[cfg["lon"]], df[cfg["lat"]]), crs=WGS84)
    else:
        gdf = gpd.read_file(path).to_crs(WGS84)
        # Polygons (e.g. rest area footprints) -> representative point
        gdf["geometry"] = gdf.geometry.representative_point()

    out = gpd.GeoDataFrame(geometry=gdf.geometry, crs=WGS84)
    for field in SCHEMA:
        col = cfg.get("columns", {}).get(field)
        out[field] = gdf[col].values if col and col in gdf else cfg.get("defaults", {}).get(field)
    out["source"] = cfg["source"]
    out["source_id"] = [f"{cfg['source']}/{i}" for i in range(len(out))]
    out["sources_merged"] = cfg["source"]
    out["status"] = out["status"].fillna("open")
    out["address_source"] = out["address"].map(lambda a: cfg["source"] if isinstance(a, str) and a.strip() else None)
    print(f"Loaded {len(out):,} records from {path}")
    return out


# --------------------------------------------------------------------------- conflation

# Fields where an official source should override OSM when it has a value
OFFICIAL_WINS = {"status", "opening_hours", "operator", "fee"}


def conflate(base: gpd.GeoDataFrame, extra: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    base_m = base.to_crs(CA_ALBERS).reset_index(drop=True)
    extra_m = extra.to_crs(CA_ALBERS).reset_index(drop=True)

    joined = gpd.sjoin_nearest(
        extra_m, base_m[["geometry"]], how="left",
        max_distance=MATCH_DISTANCE_M, distance_col="match_dist_m",
    )
    joined = joined[~joined.index.duplicated(keep="first")]  # ties -> keep one match

    matched = joined[joined["index_right"].notna()]
    unmatched = extra_m.loc[joined["index_right"].isna()]

    for _, row in matched.iterrows():
        i = int(row["index_right"])
        for f in SCHEMA:
            if f in {"rid", "source", "source_id", "sources_merged"}:
                continue
            new = row.get(f)
            if pd.isna(new) if not isinstance(new, str) else new == "":
                continue
            if f in OFFICIAL_WINS or pd.isna(base_m.at[i, f]):
                base_m.at[i, f] = new
        base_m.at[i, "sources_merged"] = f"{base_m.at[i, 'sources_merged']};{row['source']}"

    print(f"  merged {len(matched):,} into existing records, appended {len(unmatched):,} new")
    combined = pd.concat([base_m, unmatched[base_m.columns.intersection(unmatched.columns)]], ignore_index=True)
    return gpd.GeoDataFrame(combined, geometry="geometry", crs=CA_ALBERS).to_crs(WGS84)


# --------------------------------------------------------------------------- reverse geocoding

def _cache_key(lat: float, lon: float) -> str:
    return f"{lat:.5f},{lon:.5f}"  # ~1 m precision


def _load_cache() -> dict[str, dict]:
    if not GEOCODE_CACHE.exists():
        return {}
    df = pd.read_csv(GEOCODE_CACHE, dtype=str).fillna("")
    return {r["key"]: {"address": r["address"], "city": r["city"]} for _, r in df.iterrows()}


def _save_cache(cache: dict[str, dict]) -> None:
    GEOCODE_CACHE.parent.mkdir(exist_ok=True)
    rows = [{"key": k, **v} for k, v in sorted(cache.items())]
    pd.DataFrame(rows, columns=["key", "address", "city"]).to_csv(GEOCODE_CACHE, index=False)


def _reverse_geocode(lat: float, lon: float) -> dict:
    r = requests.get(NOMINATIM_URL, timeout=30, headers={"User-Agent": USER_AGENT}, params={
        "lat": lat, "lon": lon, "format": "jsonv2", "zoom": 18, "addressdetails": 1,
    })
    r.raise_for_status()
    a = r.json().get("address", {})
    street = " ".join(filter(None, [a.get("house_number"), a.get("road") or a.get("pedestrian") or a.get("footway")]))
    city = a.get("city") or a.get("town") or a.get("village") or a.get("hamlet") or a.get("county") or ""
    return {"address": street, "city": city}


def fill_addresses(gdf: gpd.GeoDataFrame, max_lookups: int) -> gpd.GeoDataFrame:
    """Fill blank address/city from coordinates. Uses the cache first; makes at most
    max_lookups new Nominatim requests (1/sec). Remaining gaps get filled on later runs."""
    cache = _load_cache()
    need = gdf.index[gdf["address"].isna() | gdf["city"].isna()]
    looked_up = from_cache = 0
    try:
        for i in need:
            pt = gdf.at[i, "geometry"]
            key = _cache_key(pt.y, pt.x)
            if key not in cache:
                if looked_up >= max_lookups:
                    continue
                try:
                    cache[key] = _reverse_geocode(pt.y, pt.x)
                except requests.RequestException as e:
                    print(f"  geocode failed for {key}: {e}")
                    time.sleep(5)
                    continue
                looked_up += 1
                time.sleep(1.1)
                if looked_up % 200 == 0:
                    print(f"  {looked_up:,} lookups...")
                    _save_cache(cache)
            else:
                from_cache += 1
            hit = cache[key]
            if pd.isna(gdf.at[i, "address"]) and hit["address"]:
                gdf.at[i, "address"] = hit["address"]
                gdf.at[i, "address_source"] = "reverse_geocoded"
            if pd.isna(gdf.at[i, "city"]) and hit["city"]:
                gdf.at[i, "city"] = hit["city"]
    finally:
        _save_cache(cache)
    remaining = sum(1 for i in need if _cache_key(gdf.at[i, "geometry"].y, gdf.at[i, "geometry"].x) not in cache)
    print(f"Geocoding: {looked_up:,} new lookups, {from_cache:,} from cache, {remaining:,} still pending")
    return gdf


# --------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="re-pull OSM data instead of using cache")
    ap.add_argument("--geocode", type=int, default=0, metavar="N",
                    help="fill missing addresses, making up to N new Nominatim lookups (~1/sec)")
    args = ap.parse_args()

    gdf = normalize_osm(fetch_osm(args.refresh))
    print(f"OSM: {len(gdf):,} public restrooms in California")

    for cfg in EXTRA_SOURCES:
        gdf = conflate(gdf, load_extra(cfg))

    gdf = gdf.reset_index(drop=True)
    if args.geocode or GEOCODE_CACHE.exists():
        gdf = fill_addresses(gdf, args.geocode)

    gdf["rid"] = [f"CA-{i:06d}" for i in range(1, len(gdf) + 1)]
    gdf["build_date"] = date.today().isoformat()
    gdf = gdf[SCHEMA + ["build_date", "geometry"]]

    OUT_DIR.mkdir(exist_ok=True)
    gdf.to_file(OUT_DIR / "ca_restrooms.gpkg", layer="restrooms", driver="GPKG")
    gdf.to_file(OUT_DIR / "ca_restrooms.geojson", driver="GeoJSON")
    csv = gdf.assign(lon=gdf.geometry.x, lat=gdf.geometry.y).drop(columns="geometry")
    csv.to_csv(OUT_DIR / "ca_restrooms.csv", index=False)

    print(f"\nWrote {len(gdf):,} records to {OUT_DIR}/")
    print("By source:\n" + gdf["sources_merged"].value_counts().head(10).to_string())
    print("Field completeness:\n" + (gdf[SCHEMA].notna().mean() * 100).round(1).astype(str).add("%").to_string())


if __name__ == "__main__":
    main()

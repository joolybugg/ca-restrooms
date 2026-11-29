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
    "opening_hours", "operator", "address", "city", "status",
    "source", "source_id", "sources_merged", "last_verified",
]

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


# --------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="re-pull OSM data instead of using cache")
    args = ap.parse_args()

    gdf = normalize_osm(fetch_osm(args.refresh))
    print(f"OSM: {len(gdf):,} public restrooms in California")

    for cfg in EXTRA_SOURCES:
        gdf = conflate(gdf, load_extra(cfg))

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

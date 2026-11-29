# California Public Restrooms

An open dataset and interactive map of public restrooms across California, built from OpenStreetMap and official open data sources.

**🗺️ Live map:** https://joolybugg.github.io/ca-restrooms/

The map supports filtering by wheelchair accessibility, unisex/gender-neutral, free access, and changing tables.

## Data files

| File | Format | Use it for |
|---|---|---|
| [`data/ca_restrooms.geojson`](data/ca_restrooms.geojson) | GeoJSON | Web maps, APIs, previewing on GitHub |
| [`data/ca_restrooms.gpkg`](data/ca_restrooms.gpkg) | GeoPackage | QGIS, ArcGIS Pro, spatial analysis |
| [`data/ca_restrooms.csv`](data/ca_restrooms.csv) | CSV (with `lat`/`lon`) | Spreadsheets, pandas, quick inspection |

All coordinates are WGS84 (EPSG:4326).

## Schema

| Field | Description |
|---|---|
| `rid` | Stable dataset ID (`CA-000001`) for this build |
| `name` | Facility or location name, if known |
| `access` | Who may use it: `yes` (public), `customers`, `permissive`, etc. |
| `fee` | `yes` / `no` — whether there's a charge |
| `wheelchair` | `yes` / `no` / `limited` |
| `unisex` | `yes` if gender-neutral / not gender-segregated |
| `changing_table` | `yes` / `no` — baby changing table |
| `opening_hours` | Hours in [OSM opening_hours](https://wiki.openstreetmap.org/wiki/Key:opening_hours) format, e.g. `24/7`, `Mo-Fr 08:00-18:00` |
| `operator` | Agency or business that runs it |
| `address`, `city` | Street address and city, when available |
| `status` | `open` or `disused` |
| `source` | Primary source of the record (`osm`, or an official dataset label) |
| `source_id` | ID in the original source (e.g. `node/123456` for OSM) |
| `sources_merged` | All sources that contributed to this record, `;`-separated |
| `last_verified` | Last known on-the-ground check date, from the source |
| `build_date` | Date this dataset was generated |

Blank values mean unknown, not "no."

## How it's built

[`build_ca_restrooms.py`](build_ca_restrooms.py) runs the pipeline:

1. **Pull** every `amenity=toilets` feature in California from OpenStreetMap through the Overpass API.
2. **Normalize** OSM tags into the schema above and drop restrooms tagged private.
3. **Merge** official datasets listed in `EXTRA_SOURCES`, such as city, county, state park or Caltrans rest area data.
4. **Conflate**: an official record within 40 m of an OSM record is merged into it. Official values take priority for status, hours, operator and fee. Unmatched official records are added as new entries.
5. **Export** to GeoPackage, GeoJSON, and CSV in `data/`.

### Run it yourself

Requires Python 3.10+.

```bash
git clone https://github.com/joolybugg/ca-restrooms.git
cd ca-restrooms
python3 -m venv .venv
.venv/bin/python -m pip install requests pandas geopandas pyogrio

.venv/bin/python build_ca_restrooms.py            # uses cached OSM pull if present
.venv/bin/python build_ca_restrooms.py --refresh  # force a fresh pull from OSM
```

The OSM download is cached in `raw/`, which is not committed. A statewide Overpass query can take several minutes.

### Adding an official data source

Download the dataset into `raw/`, then add an entry to `EXTRA_SOURCES` in the script:

```python
{
    "path": "raw/caltrans_rest_areas.geojson",
    "source": "caltrans",
    "columns": {"name": "NAME", "city": "NEARCITY"},   # schema field -> column in the file
    "defaults": {"access": "yes", "fee": "no", "operator": "Caltrans"},
},
```

CSV files also need `"lat"` and `"lon"` keys naming their coordinate columns.

### Preview the map locally

```bash
python3 -m http.server 8000
# open http://localhost:8000
```

## Limitations

- Coverage depends on OpenStreetMap contributors and varies by area. Urban areas are usually better mapped than rural ones.
- Hours and status can be out of date. Check `last_verified` and `build_date`.
- Distance-based matching can occasionally merge two separate restrooms that are close together, such as in a large park, or fail to merge one facility recorded at slightly different locations.

## Contributing

The best way to improve coverage is to **add or fix restrooms directly in [OpenStreetMap](https://www.openstreetmap.org)** using `amenity=toilets`. Changes appear here the next time the dataset is rebuilt, and every other app that uses OSM benefits too. Issues and pull requests that add official data sources are welcome.

## License

- **Data** (`data/`): [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/). It contains data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright). If you publish a modified version of this database, it must be released under ODbL with the same attribution.
- **Code** (`build_ca_restrooms.py`, `index.html`): MIT License.

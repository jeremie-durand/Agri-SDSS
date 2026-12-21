# CLAUDE.md — process-api

Service guide for `process-api`. It specializes the [root CLAUDE.md](../CLAUDE.md)
and wins wherever the two differ; everything the root file says still applies
unless overridden here.

## Service Overview

OGC API – Processes on pygeoapi (Flask), served by gunicorn on port 5000
(`expose:` only), with public prefix `/process-api`. Python 3.13 runtime; the
Dockerfile's `i18n` build stage compiles the catalogs.

| Process id | Processor | External source | Spec |
| --- | --- | --- | --- |
| `sentinel-fetch` | `eo_sentinel_fetch.py` | Copernicus openEO | [docs/SENTINEL_FETCH_PROCESS.md](docs/SENTINEL_FETCH_PROCESS.md) |
| `eodag-search` | `eodag_search.py` | EODAG (Planetary Computer, CDSE, Earth Search) | [docs/EODAG_SEARCH_SPECS.md](docs/EODAG_SEARCH_SPECS.md) |
| `vegetation-indices` | `vegetation_indices.py` | Planetary Computer (EODAG search + data API) | [docs/VEGETATION_INDICES_SPECS.md](docs/VEGETATION_INDICES_SPECS.md) |
| `lidar-fetch` | `quebec_lidar_fetch.py` | Quebec MRNF LiDAR tiles | [docs/LIDAR_QUERY_SPECS.md](docs/LIDAR_QUERY_SPECS.md) |
| `lidar-flowpath` | `lidar_flowpath.py` (subclasses `LidarFetchProcessor`) | Quebec MRNF LiDAR tiles | [docs/LIDAR_FLOWPATH_SPECS.md](docs/LIDAR_FLOWPATH_SPECS.md) |
| `weather-timeseries` | `weather_timeseries.py` | PAVICS THREDDS | [docs/CLIMATE_WEATHER_SPECS.md](docs/CLIMATE_WEATHER_SPECS.md) |
| `climate-timeseries` | `climate_timeseries.py` | PAVICS THREDDS (CMIP6) | same |
| `climate-indicators` | `climate_indicators.py` | PAVICS THREDDS | same |
| `pavics-indicators` | `pavics_indicators.py` | PAVICS Finch (WPS 1.0), experimental until a live run passes | [docs/PAVICS_INDICATORS_SPECS.md](docs/PAVICS_INDICATORS_SPECS.md) |
| `msc-observations` | `msc_observations.py` | MSC GeoMet | [docs/MSC_OBSERVATIONS_QUERY_SPECS.md](docs/MSC_OBSERVATIONS_QUERY_SPECS.md) |
| `som-predict-soil` | `som_predict_soil.py` | local Parquet + PostGIS | [docs/SOM_PREDICT_SOIL_SPECS.md](docs/SOM_PREDICT_SOIL_SPECS.md) |
| `water-distance` | `water_distance.py` | PostGIS (GRHQ) | [docs/WATER_DISTANCE_SPECS.md](docs/WATER_DISTANCE_SPECS.md) |
| `som-field-match` | `som_field_match.py` | PostGIS | [docs/SOM_FIELD_MATCH_SPECS.md](docs/SOM_FIELD_MATCH_SPECS.md) |
| `pedo-coverage` | `pedo_coverage.py` | PostGIS (IRDA 2026, 2022) | [docs/PEDO_COVERAGE_SPECS.md](docs/PEDO_COVERAGE_SPECS.md) |

- Usage and examples: [README.md](README.md). openEO token:
  [docs/OPENEO_SETUP.md](docs/OPENEO_SETUP.md).
- Callers: the home map, the chatbot's `/sdss/query` loop (through
  `PYGEOAPI_INTERNAL_URL`) and direct API users.

## Common Commands

Run from the repo root.

```bash
make test-process-api       # Rebuilds the image, runs process_api/test/
make test-i18n              # agri_i18n tests — they run in this image
make test-repo-consistency  # /cog route and Babel pin guards — run in this image with the repo mounted

# Single test — test/ is bind-mounted, so no rebuild needed for test edits
docker compose run --rm process-api pytest process_api/test/test_msc_observations.py -v

# Apply a change to processes/, config/*.yaml or requirements, then restart home
docker compose up -d --build process-api process-worker
docker compose restart home

# Async job worker: logs, replicas
docker compose logs -f process-worker
docker compose up -d --scale process-worker=2

# openEO refresh token (~30 days)
./process-api/scripts/get_openeo_token.sh
```

## Structure

`processes/` and `config/pygeoapi-config.yaml` are baked into the image; only
`test/` and `config/openeo-config/` are mounted.

`som_backend/research/` (notebook + README) is reference material, not
runtime code.

## Adding or Changing a Process

- Before adding a `processes/<process>.py` file or a `resources:` entry in
  `config/pygeoapi-config.yaml`, read
  [docs/ADDING_A_PROCESS.md](docs/ADDING_A_PROCESS.md#steps).

## Execution Model

- Before editing `processes/jobs/`, `worker.py`, `wsgi.py`,
  `response_format.py`, `scripts/start.sh`, or the `server:` block or a
  `${VAR}` in `config/pygeoapi-config.yaml`, read the rules in
  [docs/EXECUTION_MODEL.md](docs/EXECUTION_MODEL.md#rules).
- gunicorn runs **one sync worker** with a 600 s timeout, so a long *sync*
  execution blocks every other request; callers of the long processes should
  use async. Keep home nginx's `proxy_read_timeout 630s` above gunicorn's
  600 s ([gunicorn and timeouts](docs/EXECUTION_MODEL.md#gunicorn-and-timeouts)).
- Declare `async-execute` in `jobControlOptions` only for JSON outputs: async
  results are stored as `jsonb` in the job row
  ([async execution](docs/EXECUTION_MODEL.md#async-execution)).
- All job SQL lives in `processes/jobs/store.py`. Set `started` at
  submission: `/jobs` sorts on it
  ([job store](docs/EXECUTION_MODEL.md#job-store)).

## Configuration

- Read env only through the classes in `processes/config.py`. `start.sh`
  instantiates them at boot, so a missing `POSTGRES_PASS` stops the container
  rather than failing the first request.
- `FarmConfig` (`FARM_TABLE_NAME`, `FARM_GEOMETRY_COLUMN`, `FARM_ID_COLUMN`)
  drives `location_type=farm_id`. The table must exist. The `.env.example`
  value `public.my_farm_parcels` is a placeholder, and farm-id lookups fail
  until it names a real table.

## Outputs and Cross-Service Contracts

- `sentinel-fetch`, `lidar-fetch` and `lidar-flowpath` write COGs to
  `SENTINEL_OUTPUT_DIR` / `LIDAR_OUTPUT_DIR`, both `/data` (the shared
  `data/output/raster_cog`), which must stay raster-api's mount for the `/cog`
  and TiTiler hrefs to resolve. They publish STAC items to
  `sentinel2_eo_products` / `lidar_quebec` / `lidar_flowpath` at
  `ApiConfig.STAC_API_URL` ([internal STAC
  publishing](../.claude/rules/python.md#cross-service-contracts)). With
  `STAC_PUBLISH_ENABLED=false` they send nothing to the STAC API and write no
  publish marker; the results are unchanged.
- COG writers take a per-COG `flock` on `<cog>.tif.lock` through
  `processes/file_lock.py` (`_get_or_build_cog` for LiDAR, `_generate_assets`
  for Sentinel), so concurrent runs on one host build each COG once. Keep
  every write to the fixed `.partial` path, and its rename onto the COG,
  inside that lock. The code always leaves lock files in place.
- Build every public href with `asset_url_utils.py`. `COG_ROUTE` is one of the
  `/cog` copies guarded by `test/test_cog_route_consistency.py`, and
  `RASTER_API_DATA_DIR` is a [cross-service
  contract](../.claude/rules/python.md#cross-service-contracts).
- `som-predict-soil` reads `BareSoil_TOPCLI_*.parquet` from `DUCKDB_DATA_DIR`
  (ingested by gis-pipeline). It caches trained models keyed by a fingerprint
  of those files (`som_model_store.py`). `get_or_train()` holds an `flock` on
  `som_model_<scenario>.lock` beside the bundle, so concurrent web and worker
  processes on the same host train a scenario once. Keep every bundle read
  and write inside that lock.
  - Callers send `som_field_boundaries.gid` (the column `SOM_ID_COLUMN`
    names, `gid` by default), translated through `gee_field_id`
    ([`gid` is not `FIELD_ID`](../.claude/rules/python.md#cross-service-contracts)).
  - `som-field-match`, and `som-predict-soil` given a location, rank fields by
    `som_field_boundaries.has_gee_data`, which gis-pipeline stamps at the end
    of each run.
  - Known fields are served field-grouped cross-validated predictions, always
    instead of out-of-bag ones. Bump `BUNDLE_FORMAT_VERSION` whenever cached bundles
    become wrong to serve.

## Internationalization

- `wsgi.py` wraps pygeoapi in `LocaleWSGIMiddleware`, because pygeoapi keeps
  its negotiated locale away from `execute()`. `lang` and `Accept-Language`
  both work.
- `ProcessorExecuteError` messages and pydantic validator messages go through
  `_()`. Process titles and descriptions
  use the `{"en", "fr"}` metadata structs.

## Logging

- Follow the shared [logging rule](../.claude/rules/python.md#logging); about a
  dozen f-string log calls remain.
- pygeoapi's own logging is set to `DEBUG` into `/tmp/pygeoapi.log` inside the
  container (`pygeoapi-config.yaml`). It is not visible in
  `docker compose logs`.

## Testing

- openEO (`openeo.connect`), THREDDS, GeoMet, LiDAR downloads, `requests` and
  `psycopg` are always patched.
- Live-database tests: `test_jobs_*_integration.py` on `zz_it_jobs_*` tables
  (`SKIP LOCKED` claims and advisory-lock crash detection cannot be mocked),
  and `test_bdppad_parcels.py` on `bdppad_zz_it_*` tables (the BDPPAD overlap
  ratio is computed by PostGIS).
- Tests import `processes.<module>`. Inside `processes/`, prefer relative
  imports; `asset_url_utils.py` is the one module using
  `from processes.config import …`.
- Keep the pattern of one `test_<process>.py` per processor. Cover validation
  errors (translated, French by default), the backend-failure wrap, and a
  happy path with a mocked backend.
- `test_cog_route_consistency.py` and `test_babel_pin_consistency.py` need
  the whole repo. They skip themselves in
  `make test-process-api` and really run only through
  `make test-repo-consistency`.

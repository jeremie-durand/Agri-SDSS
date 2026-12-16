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

`processes/` and `config/pygeoapi-config.yaml` are baked into the image; only
`test/` and `config/openeo-config/` are mounted.

## Structure

```text
processes/
  wsgi.py                  gunicorn target: LocaleWSGIMiddleware(DefaultJsonFormatMiddleware(pygeoapi APP))
  response_format.py       JSON by default on process and job routes; HTML pages link them as HTML
  config.py                Every env var, as pydantic-settings classes
  <process>.py             BaseProcessor subclass: validate → resolve → backend → output
  <process>_metadata.py    PROCESS_METADATA (pygeoapi schema, {"en", "fr"} texts)
  location_utils.py        resolve_location(): farm_id | point | bbox | polygon
  backend_utils.py         LocationValidatorMixin, variable conversions
  cache_utils.py           TTLCache shared by the PAVICS/MSC/CMIP backends
  asset_url_utils.py       Public COG / preview / TileJSON hrefs (see Outputs)
  bdppad_parcels.py        ensure_bdppad_parcel(): outline → stored BDPPAD parcel,
                           for processes that send an outline outside Agri-SDSS
  vegetation_index_utils.py  Index expressions + Sentinel-2 L2A offset fix
                           (vegetation-indices and eodag-search NDVI tiles)
  jobs/                    schema (DDL), store (all job SQL), manager (pygeoapi), http (response rules)
  worker.py                process-worker entry: claim loop, one spawn child per job
  climate_backend/ weather_backend/ eo_backend/ eodag_backend/ lidar_backend/
  som_backend/
  vegetation_backend/      Planetary Computer index series for vegetation-indices
  finch_backend/           Finch WPS 1.0 client, chain and dataset registry for pavics-indicators
  hydro_backend/           Terrain hydrology (fill, MFD, slope, LS) for lidar-flowpath
config/
  pygeoapi-config.yaml     Server + process registry; ${HOST_*} filled by start.sh
  weather_datasets.yaml, climate_datasets.yaml   Dataset registries
  finch_datasets.yaml      pavics-indicators datasets (reuses the two above)
  openeo-config/           Mounted; openEO client config
scripts/start.sh           envsubst → generate OpenAPI → validate env → gunicorn
test/                      Bind-mounted at /app/process_api/test; job_api.py,
                           job_processors.py and job_store_fake.py are helpers
                           for the job tests
```

`som_backend/research/` (notebook + README) is reference material, not
runtime code.

## Adding or Changing a Process

Follow an existing small processor (`msc_observations.py`) end to end:

1. **Input model.** Write a pydantic model in the backend package. Location
   inputs use `LocationValidatorMixin` plus `location_type`, `farm_id`,
   `point`, `bbox` and `polygon`, and go through `resolve_location()`.
2. **Processor.** In `execute()`:
   - validate with the model, and turn `ValidationError` into
     `ProcessorExecuteError(_("Invalid inputs: {errors}"))`;
   - re-raise `ProcessorExecuteError` as is;
   - log any other exception in English, then raise the generic translated
     `_("An unexpected error occurred while running this process.")`.
3. **Metadata.** Put it in `<process>_metadata.py`. Titles and descriptions are
   `{"en": …, "fr": …}` structs, not gettext.
4. **Registration.** Add a `resources:` entry in `pygeoapi-config.yaml` whose
   `processor.name` is the dotted class path.
5. **Docs and tests.** Add a spec in `docs/`, a row in the README table and in
   the table above, and tests.

Backends that call slow external services cache results in a module-level
`TTLCache`. Reuse it rather than adding another cache.

## Execution Model

Detail and the full route lists: [docs/EXECUTION_MODEL.md](docs/EXECUTION_MODEL.md).

- Set the manager (`processes.jobs.manager.AgriJobManager`) under
  `server.manager` in `pygeoapi-config.yaml`, always instead of a top-level
  `manager:` block: pygeoapi ignores that block
  ([job manager](docs/EXECUTION_MODEL.md#job-manager)).
- **Sync** runs (no `Prefer: respond-async`, or no `async-execute`) behave as
  under pygeoapi's `Dummy` manager and write no job row, so they must keep
  working without the database unless the process itself reads PostGIS
  ([sync execution](docs/EXECUTION_MODEL.md#sync-execution)).
- **Async** runs queue an `accepted` row and answer `201` plus `Location`;
  `process-worker` runs them, so without a running worker they stay
  `accepted`. Declare `async-execute` in `jobControlOptions` only for JSON
  outputs: async results are stored as `jsonb` in the job row
  ([async execution](docs/EXECUTION_MODEL.md#async-execution),
  [process worker](docs/EXECUTION_MODEL.md#process-worker)).
- All job SQL lives in `processes/jobs/store.py`. Set `started` at
  submission: `/jobs` sorts on it
  ([job store](docs/EXECUTION_MODEL.md#job-store)).
- pygeoapi serves `jobControlOptions` from `manager.is_async` and adds
  `Location` to every answer; `processes/jobs/http.py` corrects both and
  hides job-list links. Keep it installed in `wsgi.py`, or every process
  advertises `async-execute` and sync answers link a job that has no
  record
  ([job control options](docs/EXECUTION_MODEL.md#job-control-options-and-location)).
- `processes/response_format.py` makes process and job routes default to
  JSON, and `install_html_link_rule` keeps HTML pages linking HTML. Keep both
  wrapped in `wsgi.py` and in `test/job_api.py`, or a browser gets HTML where
  clients expect JSON
  ([response format](docs/EXECUTION_MODEL.md#response-format)).
- home nginx answers `404` to the public job list and `405` to any non-read
  method on `/process-api/jobs/…`. Keep both: a job id is a capability link
  ([public job routes](docs/EXECUTION_MODEL.md#public-job-routes)).
- gunicorn runs **one sync worker** with a 600 s timeout, so a long *sync*
  execution blocks every other request; callers of the long processes should
  use async. Keep home nginx's `proxy_read_timeout 630s` above gunicorn's
  600 s ([gunicorn and timeouts](docs/EXECUTION_MODEL.md#gunicorn-and-timeouts)).
- `start.sh` only substitutes `${HOST_PROTOCOL}` and `${HOST_URL}`; any other
  `${VAR}` in `pygeoapi-config.yaml` stays literal until you add it to the
  `envsubst` list ([config substitution](docs/EXECUTION_MODEL.md#config-substitution)).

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
  four `/cog` copies guarded by `test/test_cog_route_consistency.py`, and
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
  `test_bdppad_parcels.py` on `bdppad_zz_it_*` tables (the BDPPAD overlap
  ratio is computed by PostGIS), and `test_water_distance_integration.py` on
  `zz_it_water_*` tables (the closest point is computed on the geography type).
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

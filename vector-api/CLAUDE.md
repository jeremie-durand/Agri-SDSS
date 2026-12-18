# CLAUDE.md — vector-api

Service guide for `vector-api`. It specializes the [root CLAUDE.md](../CLAUDE.md)
and wins wherever the two differ; everything the root file says still applies
unless overridden here.

## Service Overview

OGC API – Features over two backends, plus the `/pedo-properties` utility
endpoint, in one FastAPI app on port 8083 (`expose:` only). Public prefix:
`/vector-api`.

| Route | Backend | Code |
| --- | --- | --- |
| `/postgis/*` | PostGIS via TiPg (mounted sub-app) | `app.py` |
| `/parquet/*` | GeoParquet via DuckDB | `parquet_router.py`, `duckdb_manager.py` |
| `POST /pedo-properties` | PostGIS overlap + GeoParquet joins | `pedo_properties_router.py`, `db_pool.py` |
| `POST /parquet/collections/{id}/invalidate` | DuckDB cache | `parquet_router.py` |

The water-distance, pedo-coverage and som-field-match utilities are OGC
processes in process-api, not vector-api routes; see
[process-api/CLAUDE.md](../process-api/CLAUDE.md).

- Endpoint list, output formats, configuration:
  [README.md](README.md) and [docs/vector_endpoint.md](docs/vector_endpoint.md).
- Callers: the home map (`frontend/home`), the chatbot (`VECTOR_API_URL`), and
  gis-pipeline (the `/invalidate` notification).

## Common Commands

Run from the repo root.

```bash
make test-vector-api      # Rebuilds the image, runs mypy on src/, then the suite with --cov

# Single test — test/ is bind-mounted, so no rebuild needed for test edits
docker compose run --rm vector-api pytest vector_api/test/test_parquet_endpoints.py -v
# Same, without the entrypoint's 120 s database wait, for tests that need no database
docker compose run --rm --no-deps --entrypoint "" vector-api \
  pytest vector_api/test/test_parquet_endpoints.py -v

# Apply a src/ change to the running stack (src/ is baked into the image)
docker compose up -d --build vector-api
docker compose restart home   # home nginx caches the old container IP → 502s
```

## Structure

```text
src/                      Copied to /app/vector_api — import as the vector_api package
  app.py                  FastAPI app, lifespan (TiPg DB init with 5 retries,
                          background schema warm-up), MountRootPathMiddleware,
                          landing + Parquet OpenAPI routes
  config.py               Prefixes, CORS, APP_ROOT_PATH → EXTERNAL_ROOT,
                          external_base_url()
  parquet_router.py       /parquet OGC Features routes + /invalidate
  duckdb_manager.py       DuckDBManager singleton: discovery, schema cache,
                          materialized connections, queries
  materialize.py          RTree-indexed .duckdb build (copy — see Cross-Service)
  check_materialized.py   make check-materialized: large collections without
                          a usable .duckdb (exit 0/1/2)
  check_peak_memory.py    make check-parquet-memory: peak RSS of each known heavy
                          request, read from PID 1 (exit 0/1/2)
  db_pool.py              asyncpg pool for pedo_properties_router
  pedo_properties_router.py   /pedo-properties
test/                     Bind-mounted at /app/vector_api/test
scripts/entrypoint.sh     Waits for the database, then execs uvicorn
```

The image is `ghcr.io/developmentseed/tipg`, currently Python 3.14. Inside
`src/`, use relative imports (`from .config import …`); tests import
`vector_api.<module>`.

## URLs and Mounting

- Build every href with `external_base_url(request)` (`config.py`), instead of
  `request.base_url`: an href missing the public prefix is dead behind home.
- Keep TiPg mounted at `/postgis` through `MountRootPathMiddleware`, which sets
  `root_path` to the mount prefix, rewrites JSON and HTML bodies to insert
  `APP_ROOT_PATH` and points `scope["router"]` at TiPg's router. Widening
  `root_path` instead breaks TiPg routing (404), and the parent router sends
  TiPg's landing links to `/postgis/openapi.json` and `/postgis/docs` (404). The
  body rewrite needs uncompressed bodies (home's `Accept-Encoding ""`).
  [Details](docs/PARQUET_BACKEND.md#mounting-and-the-postgis-sub-app).
- A new HTML page may need a matching rule in
  `frontend/home/scripts/entrypoint.sh`: home nginx strips `/vector-api/`,
  `sub_filter`s the Swagger HTML and rewrites slash-redirect `Location`s.
- Generate `/parquet/openapi.json` from `parquet_router.routes`,
  instead of filtering `app.routes`: since FastAPI 0.141 an included router is one
  `_IncludedRouter` entry there and the spec came back empty. A route defined in
  `app.py` does not appear in it.
  [History](docs/PARQUET_BACKEND.md#parquet-openapi).
- Set TiPg options through `docker-compose.yml` env: the `TIPG_NAME` /
  `TIPG_ROOT_PATH` defaults in `config.py` have no effect, because `app.py`
  imports TiPg first. [Details](docs/PARQUET_BACKEND.md#tipg-settings).
- Keep `TIPG_DB_FUNCTIONS=[]`: without it every geometry-returning function in
  `public`, PostGIS's own included, joins the catalog and its items page answers
  422. Publish a project function by listing it as `schema.name`.
  [History](docs/PARQUET_BACKEND.md#tipg-settings).
- `TIPG_DB_EXCLUDE_TABLES` (compose default: `som_field_boundaries`,
  `som_soil_samples`, `som_soil_analysis`) hides private tables from both
  backends: they hold producers' personal data and private soil samples. Remove
  an entry only with the data owner's agreement, and serve `DUCKDB_DATA_DIR`
  only through this backend, since gis-pipeline still writes their Parquet
  files. [How each backend hides them](docs/PARQUET_BACKEND.md#private-tables).
- CORS belongs to the parent app alone (`VECTOR_API_CORS_ORIGINS`). Keep
  `app.py` removing TiPg's own `CORSMiddleware`: it reflects any origin on
  `/postgis/*` with `allow-credentials: true`.
  [Details](docs/PARQUET_BACKEND.md#cors).

## Parquet Backend

Each rule below protects against a measured OOM kill, deadlock or stall. Read
the linked section of [docs/PARQUET_BACKEND.md](docs/PARQUET_BACKEND.md) before
changing one.

- Turn an id into a path only through `get_parquet_path()`: it holds the
  `COLLECTION_ID_PATTERN` and resolve-inside-`data_dir` checks against path
  traversal, and the private-table exclusion. [Discovery and id
  columns](docs/PARQUET_BACKEND.md#collection-discovery).
- Leave binary columns (`BLOB`, non-served `GEOMETRY`) out of every response, in
  SQL through `_star_sql()`: JSON cannot encode their bytes (500). Keep
  `schema["columns"]` complete, or `_can_page_by_position()` misses a source
  column. [Details](docs/PARQUET_BACKEND.md#binary-columns).
- `open_materialized()` is the single probe of a usable `.duckdb`; change it
  there, instead of in one caller, or `make check-materialized` and the server
  disagree. [Details](docs/PARQUET_BACKEND.md#materialized-files).
- Keep `_warn_if_large_raw_parquet()` where `query_items()` and
  `get_item_by_id()` fall back, not in `_run_materialized()`: `query_items()`
  skips that call when the file is missing, so the warning would stay silent.
  [Details](docs/PARQUET_BACKEND.md#raw-parquet-fallback).
- Keep the `.duckdb` connection LRU capped (`VECTOR_API_MAX_OPEN_DUCKDB`,
  default 2), and raise the cap only together with the container memory: each
  connection is its own DuckDB instance with its own cache, and an unbounded
  cache got the container OOM-killed after about 40 collections.
  [Sizing](docs/PARQUET_BACKEND.md#connection-cache-sizing).
- The schema warm-up makes one `run_duckdb_request` call per collection, inside
  the gate, so a request arriving mid warm-up waits for one scan, not the whole
  catalog. It logs failures and carries on, so start-up and `/postgis` proceed.
  [Timings](docs/PARQUET_BACKEND.md#schema-warm-up).
- Keep the lock-free schema cache lookup a single `get()`: a membership test
  then a read raises `KeyError` when an `/invalidate` drop lands in between.
  Cache only schemas whose bbox scan succeeded, so that request serves the
  collection without an extent and the next one computes the schema again.
  [Details](docs/PARQUET_BACKEND.md#schema-cache).
- Run materialized queries only through `_run_materialized(collection_id,
  work)`, instead of the pair `_get_materialized_connection()` returns,
  because
  eviction or `/invalidate` can close it mid-query. Run count, sizing and select
  in one `work`. In-memory queries go through `_fetchone`/`_fetchall`.
  [Locking](docs/PARQUET_BACKEND.md#connection-locking).
- Lock rules, or the manager deadlocks
  ([details](docs/PARQUET_BACKEND.md#connection-locking)):
  - order: query slot, then connection lock;
  - release `_cache_lock` before waiting for a connection lock: pop under
    `_cache_lock`, release it, then close under the connection's own lock;
  - `_cache_lock` guards only the cache dicts (and `_run_materialized`'s
    identity check);
  - `self._lock` is separate and held for whole in-memory queries.
- Send every request-time DuckDB call through `await run_duckdb_request(func,
  *args)`. Calling the manager from an `async def` route blocks the event loop
  and stalls the whole app; a plain `def` route or `run_in_threadpool` skips the
  gate, so DuckDB work runs in parallel outside the memory envelope the limits
  were measured in. [Gate](docs/PARQUET_BACKEND.md#request-gate).
- Run one uvicorn worker. The gate, cache and `memory_limit` are per process, so
  a second worker doubles the DuckDB instances and the peak, and two heavy
  queries no longer fit in the 1 GiB container. Per-thread or pooled connections
  fail the same way. Either needs the container memory raised and `make
  check-parquet-memory` re-run first. `make test-repo-consistency` fails on any
  vector-api `WEB_CONCURRENCY` other than a compose `WEB_CONCURRENCY=1` (compose
  or Dockerfile) and on any `--workers`.
  [Evidence](docs/PARQUET_BACKEND.md#single-worker).
- Keep the `/parquet` read routes thin `async def` handlers that keep their
  signature, docstring and `response_model=dict[str, Any]` (they feed
  `/parquet/openapi.json`) and render in the worker through `_render` and
  `_encode_json`, or decimals and dates change shape.
  [Details](docs/PARQUET_BACKEND.md#response-rendering).
- Splice item geometry as `RawGeoJSON` text, instead of parsing and
  re-serializing it:
  that made one 54 MiB polygon peak at 1023 MB, at the edge of the 1 GiB
  container. [Evidence](docs/PARQUET_BACKEND.md#geometry-passthrough).
- Keep the page vertex budget (`VECTOR_API_MAX_PAGE_VERTICES`) and its sizing
  query over the same selection: `ST_AsGeoJSON` is the step that costs memory,
  and the budget was measured with the memory limits as one set. A first row
  above the budget raises `FeatureTooLargeError` (translated 413) on `items` and
  `items/{item_id}`; `next` uses `offset + numberReturned`.
  [Mechanics](docs/PARQUET_BACKEND.md#page-vertex-budget).
- Keep `/invalidate` in the default thread pool, outside the gate: gis-pipeline
  calls it with a 10 s timeout, which it misses if it queues behind other
  collections. [Details](docs/PARQUET_BACKEND.md#invalidate-route).
- Open every DuckDB connection with `config={"memory_limit": ...}` from
  `DUCKDB_MEMORY_LIMIT`: without the limit a heavy query gets the process
  OOM-killed instead of raising. The limit is per instance. Keep the
  `./data/duckdb` mount read-write: heavy queries spill to `<id>.duckdb.tmp`
  next to the data. [Details](docs/PARQUET_BACKEND.md#memory-limit).
- The memory defaults, the cap, the page budget and `memswap_limit` (equal to
  the memory limit, so the container always stays out of swap) are one measured
  set: change
  one only after re-running `make check-parquet-memory`. A lower
  `DUCKDB_MEMORY_LIMIT` makes the largest features answer 500.
  [Measurements](docs/PARQUET_BACKEND.md#memory-measurements), [known probe
  edge](docs/PARQUET_BACKEND.md#known-probe-edge-case),
  [swap](docs/PARQUET_BACKEND.md#swap-limit).
- Keep `/tmp` free of volume and `tmpfs` mounts: the `spatial` extension is baked
  into `/tmp/.duckdb/extensions`, so the manager would download it again or fail
  to start offline. [Details](docs/PARQUET_BACKEND.md#spatial-extension).
- SQL follows the [bound SQL
  parameters](../.claude/rules/python.md#cross-service-contracts) contract.
  `bbox` values are floats parsed and range-checked in the router before they
  reach SQL.

## The `/pedo-properties` Endpoint

- The polygon table comes from `PEDO_POLYGON_TABLE_NAME` (set in
  `docker-compose.yml`) and is interpolated into SQL. It is always operator
  config, kept apart from request input.
- The GeoJSON input and the `ST_Intersects` filter follow the
  [bound SQL parameters](../.claude/rules/python.md#cross-service-contracts)
  contract. Queries are read-only DML (app role).
- It is a mixed endpoint: PostGIS only computes which IRDA polygons the
  parcel overlaps and by how much; the component, hydrologic-group and
  bulk-density joins run in DuckDB on the GeoParquet tables named by the
  `PEDO_*_COLLECTION` variables, through
  `DuckDBManager.parquet_source()` / `query_rows()`. Missing tables return 503.
  Those joins run in `_load_soil_tables` through `run_duckdb_request`, the
  same gate as `/parquet`. The asyncpg overlap query stays on the event loop.
- IRDA `couverture_pps` lacks every `numero_composante = 1` row (the dominant
  soil), so `described_pct` is low and the dominant hydrologic group can be
  wrong until a re-import. Report the gap; keep `share_pct` unscaled.

## Cross-Service Coupling

The `materialize.py` copy and the `/invalidate` route are
[cross-service contracts](../.claude/rules/python.md#cross-service-contracts).

- `/invalidate` has no authentication, so home nginx answers 403 to it from
  outside (`make smoke-browser-pages` probes it). Callers use the internal URL
  `http://vector-api:8083`. It also clears the failed-`.duckdb` memory and
  re-arms the raw-Parquet warning, so a public loop could force reopens of
  the largest files. Keep everything behind it non-destructive.

## Internationalization

- `LocaleASGIMiddleware` wraps the whole app, TiPg included.
- Translate 4xx validation and not-found `detail`s with `_()`. The 500
  `"Internal server error"` detail is already translated; follow it.
- `DuckDBManager` raises plain English exceptions. The router maps them to
  translated `HTTPException`s, so always translate at the router, instead of in
  the manager.

## Logging

- Follow the shared [logging rule](../.claude/rules/python.md#logging).
- `app.py` calls `logging.basicConfig` at import; keep it the only call.

## Testing

| Marker | Where | What it needs |
| --- | --- | --- |
| `unit` / `mocked` | most files | nothing live; asyncpg pool and `requests` are patched |
| `integration` | the Parquet files [listed here](docs/PARQUET_BACKEND.md#integration-tests) | real DuckDB on fixture GeoParquet (`tmp_path`) |
| `integration` | `test_duckdb_extensions.py` | the vector-api image, with `spatial` installed at build; fails outside it |
| `integration` | `test_postgis_integration.py` | live PostgreSQL; skips itself if unavailable, and the tile test also skips when no collection serves a feature with a geometry |

- Concurrency tests hold a DuckDB call with `Blocker` from `test/concurrency.py`
  (no `test_` prefix, so it is not collected) and probe another route while it
  waits. [What each probes](docs/PARQUET_BACKEND.md#integration-tests).
- Build Parquet fixtures with the `sample_geoparquet` and `temp_parquet_dir`
  fixtures in `conftest.py`.
- Always leave the real singleton alone. Patch
  `vector_api.parquet_router.get_shared_manager` to return a
  `DuckDBManager(data_dir=tmp_path)`, as `conftest.py` does.
- Keep the autouse fixture that replaces `vector_api.app.warm_schema_cache` with
  a no-op session-scoped: otherwise the real warm-up holds the gate and stalls
  later tests. To test the warm-up itself, patch
  `vector_api.duckdb_manager.get_shared_manager`, as `test_schema_warmup.py`
  does. [Why](docs/PARQUET_BACKEND.md#integration-tests).
- `make test-vector-api` runs `mypy` (config `mypy.ini`, pinned in
  `requirements-vector-api-test.txt`) on `src/` before pytest and fails on any
  error. Fix a type error by narrowing (a `None` check, an annotation); add a `#
  type: ignore[<code>]` only for a wrong third-party stub. `test/` is not
  type-checked.
- Run a live `/parquet` response capture in its own container on
  `eoapi-network` (for example `python:3.13-slim`), instead of inside
  vector-api: it would share the service's 1 GiB cgroup and OOM-kill it.
- New utility endpoints need tests for the normal result, the empty result, a
  missing geometry (422) and a database error (500). Follow
  `test_pedo_properties_router.py`.

# Parquet backend: evidence and mechanics

The rules for the TiPg mount and the Parquet backend come first. Below them
are the measurements, issue history and step-by-step explanations behind those
rules and behind the ones in [vector-api/CLAUDE.md](../CLAUDE.md). Where this doc disagrees with the
code, trust the code and fix the doc.

## Rules

### TiPg mount and URLs

- Keep TiPg mounted at `/postgis` through `MountRootPathMiddleware`, which sets
  `root_path` to the mount prefix, rewrites JSON and HTML bodies to insert
  `APP_ROOT_PATH` and points `scope["router"]` at TiPg's router. Widening
  `root_path` instead breaks TiPg routing (404), and the parent router sends
  TiPg's landing links to `/postgis/openapi.json` and `/postgis/docs` (404). The
  body rewrite needs uncompressed bodies (home's `Accept-Encoding ""`).
  [Details](#mounting-and-the-postgis-sub-app).
- A new HTML page may need a matching rule in
  `frontend/home/scripts/entrypoint.sh`: home nginx strips `/vector-api/`,
  `sub_filter`s the Swagger HTML and rewrites slash-redirect `Location`s.
- Generate `/parquet/openapi.json` from `parquet_router.routes`,
  instead of filtering `app.routes`: since FastAPI 0.141 an included router is one
  `_IncludedRouter` entry there and the spec came back empty. A route defined in
  `app.py` does not appear in it.
  [History](#parquet-openapi).
- Set TiPg options through `docker-compose.yml` env: the `TIPG_NAME` /
  `TIPG_ROOT_PATH` defaults in `config.py` have no effect, because `app.py`
  imports TiPg first. [Details](#tipg-settings).
- Keep `TIPG_DB_FUNCTIONS=[]`: without it every geometry-returning function in
  `public`, PostGIS's own included, joins the catalog and its items page answers
  422. Publish a project function by listing it as `schema.name`.
  [History](#tipg-settings).

### DuckDB manager and routes

Each rule below protects against a measured OOM kill, deadlock or stall. Read
the linked section below before changing one.

- Turn an id into a path only through `get_parquet_path()`: it holds the
  `COLLECTION_ID_PATTERN` and resolve-inside-`data_dir` checks against path
  traversal, and the private-table exclusion. [Discovery and id
  columns](#collection-discovery).
- Leave binary columns (`BLOB`, non-served `GEOMETRY`) out of every response, in
  SQL through `_star_sql()`: JSON cannot encode their bytes (500). Keep
  `schema["columns"]` complete, or `_can_page_by_position()` misses a source
  column. [Details](#binary-columns).
- `open_materialized()` is the single probe of a usable `.duckdb`; change it
  there, instead of in one caller, or `make check-materialized` and the server
  disagree. [Details](#materialized-files).
- Keep `_warn_if_large_raw_parquet()` where `query_items()` and
  `get_item_by_id()` fall back, not in `_run_materialized()`: `query_items()`
  skips that call when the file is missing, so the warning would stay silent.
  [Details](#raw-parquet-fallback).
- Keep the `.duckdb` connection LRU capped (`VECTOR_API_MAX_OPEN_DUCKDB`,
  default 2), and raise the cap only together with the container memory: each
  connection is its own DuckDB instance with its own cache, and an unbounded
  cache got the container OOM-killed after about 40 collections.
  [Sizing](#connection-cache-sizing).
- The schema warm-up makes one `run_duckdb_request` call per collection, inside
  the gate, so a request arriving mid warm-up waits for one scan, not the whole
  catalog. It logs failures and carries on, so start-up and `/postgis` proceed.
  [Timings](#schema-warm-up).
- Keep the lock-free schema cache lookup a single `get()`: a membership test
  then a read raises `KeyError` when an `/invalidate` drop lands in between.
  Cache only schemas whose bbox scan succeeded, so that request serves the
  collection without an extent and the next one computes the schema again.
  [Details](#schema-cache).
- Run materialized queries only through `_run_materialized(collection_id,
  work)`, instead of the pair `_get_materialized_connection()` returns,
  because
  eviction or `/invalidate` can close it mid-query. Run count, sizing and select
  in one `work`. In-memory queries go through `_fetchone`/`_fetchall`.
  [Locking](#connection-locking).
- Lock rules, or the manager deadlocks
  ([details](#connection-locking)):
  - order: query slot, then connection lock;
  - release `_cache_lock` before waiting for a connection lock: pop under
    `_cache_lock`, release it, then close under the connection's own lock;
  - `_cache_lock` guards only the cache dicts (and `_run_materialized`'s
    identity check);
  - `self._lock` is separate and held for whole in-memory queries.
- Keep the `/parquet` read routes thin `async def` handlers that keep their
  signature, docstring and `response_model=dict[str, Any]` (they feed
  `/parquet/openapi.json`) and render in the worker through `_render` and
  `_encode_json`, or decimals and dates change shape.
  [Details](#response-rendering).
- Splice item geometry as `RawGeoJSON` text, instead of parsing and
  re-serializing it:
  that made one 54 MiB polygon peak at 1023 MB, at the edge of the 1 GiB
  container. [Evidence](#geometry-passthrough).
- Keep the page vertex budget (`VECTOR_API_MAX_PAGE_VERTICES`) and its sizing
  query over the same selection: `ST_AsGeoJSON` is the step that costs memory,
  and the budget was measured with the memory limits as one set. A first row
  above the budget raises `FeatureTooLargeError` (translated 413) on `items` and
  `items/{item_id}`; `next` uses `offset + numberReturned`.
  [Mechanics](#page-vertex-budget).
- Keep `/invalidate` in the default thread pool, outside the gate: gis-pipeline
  calls it with a 10 s timeout, which it misses if it queues behind other
  collections. [Details](#invalidate-route).
- Open every DuckDB connection with `config={"memory_limit": ...}` from
  `DUCKDB_MEMORY_LIMIT`: without the limit a heavy query gets the process
  OOM-killed instead of raising. The limit is per instance. Keep the
  `./data/duckdb` mount read-write: heavy queries spill to `<id>.duckdb.tmp`
  next to the data. [Details](#memory-limit).
- The memory defaults, the cap, the page budget and `memswap_limit` (equal to
  the memory limit, so the container always stays out of swap) are one measured
  set: change
  one only after re-running `make check-parquet-memory`. A lower
  `DUCKDB_MEMORY_LIMIT` makes the largest features answer 500.
  [Measurements](#memory-measurements), [known probe
  edge](#known-probe-edge-case),
  [swap](#swap-limit).
- Keep `/tmp` free of volume and `tmpfs` mounts: the `spatial` extension is baked
  into `/tmp/.duckdb/extensions`, so the manager would download it again or fail
  to start offline. [Details](#spatial-extension).
- SQL follows the [bound SQL
  parameters](../../.claude/rules/python.md#cross-service-contracts) contract.
  `bbox` values are floats parsed and range-checked in the router before they
  reach SQL.

## Mounting and the PostGIS sub-app

TiPg is mounted at `/postgis` through `MountRootPathMiddleware`. It sets
`root_path` to the mount prefix and rewrites JSON and HTML response bodies to
insert `APP_ROOT_PATH` (tiles and images pass through). The rewrite needs
uncompressed bodies, which home's `Accept-Encoding ""` guarantees. Widening
`root_path` instead breaks TiPg routing (404).

It also points `scope["router"]` at TiPg's router: TiPg's landing resolves
`request.url_for("openapi")` / `("swagger_ui_html")`, which on the parent
router become `/postgis/openapi.json` and `/postgis/docs` (404).

Home nginx strips `/vector-api/`, `sub_filter`s the Swagger HTML, and rewrites
Starlette's slash-redirect `Location` back under `/vector-api/`
(`proxy_redirect`).

## Parquet OpenAPI

`/parquet/openapi.json` is generated from `parquet_router.routes`, so a route
added to that router appears in `/parquet/api.html` automatically; a route
defined in `app.py` (the `/parquet` landing) does not. Since FastAPI 0.141 an
included router is a single `_IncludedRouter` entry in `app.routes`, so a spec
built by filtering `app.routes` came back empty (#276).

## TiPg settings

`config.py` sets `TIPG_NAME` / `TIPG_ROOT_PATH` defaults, but `app.py` imports
TiPg first, so they have no effect: the `/postgis` landing title is TiPg's
default. TiPg options are set through `docker-compose.yml` env instead (as
`TIPG_FALLBACK_KEY_NAMES`, `TIPG_DB_SPATIAL_EXTENT` and `TIPG_DB_FUNCTIONS`
are).

Without `TIPG_DB_FUNCTIONS=[]`, TiPg lists every geometry-returning function
in `public`, PostGIS's own included, and their items pages answer 422 (#277).

## Private tables

`TIPG_DB_EXCLUDE_TABLES` (compose default: `som_field_boundaries`,
`som_soil_samples`, `som_soil_analysis` in `public`) keeps private tables out
of `/postgis`; the Parquet backend hides the same names. They hold producers'
personal data and private soil samples. process-api reads
`som_field_boundaries` straight from PostGIS, so hiding it breaks no process,
and the home map no longer draws it: its vector tiles carried every column.

On the Parquet side, `excluded_parquet_collections()` reads the setting
through TiPg's own `DatabaseSettings`, so both parse it alike, and keeps the
table part of each `schema.table`. `list_parquet_files()` skips those ids and
`get_parquet_path()` returns `None` for them, so every route answers 404 as
for a missing collection and the warm-up never reads them. gis-pipeline still
writes their Parquet files.

## CORS

`app.py` removes TiPg's own `CORSMiddleware`, which would otherwise reflect
any origin on `/postgis/*` with `allow-credentials: true`. Home nginx adds no
CORS header on `/vector-api/`.

## Collection discovery

Collections are discovered on every request: each `*.parquet` in
`DUCKDB_DATA_DIR` is a collection whose id is the file stem.
`get_parquet_path()` enforces `COLLECTION_ID_PATTERN` and a
resolve-inside-`data_dir` check against path traversal.

ID column: first of `gid`, `id`, `fid`, `ogc_fid`, `objectid`. Geometry
column: first of `geometry`, `geom`, `the_geom`, `shape`, `wkb_geometry`.
Without an ID column, item ids are 1-based row numbers.

`items/{item_id}` matches the id by the ID column's type in the cached schema
(#496). On an integer column, a base-10 integer id (ASCII digits with an
optional leading `-`, at most 39 of them) inside the type's range is compared
as a number, so `0002` finds 2 and `2.0` answers 404. Any other id answers 404 without a
query: DuckDB raises on an int beyond 128 bits, and Python `int()` refuses
more than 4300 digits. On any other column type, the id is compared as the
exact string, so a text id such as `000091` keeps its leading zeros. The
single item's `id` is the stored value, as on the items page.

## Binary columns

Binary columns are left out of every response (#289): `BLOB` columns, and any
`GEOMETRY` column other than the served geometry. DuckDB returns their values
as bytes, which the JSON rendering cannot encode (500).
`_compute_parquet_schema()` lists them in `binary_columns`, the item queries
drop them in SQL through `_star_sql()`, and `property_columns()` feeds both
queryables outputs. `_can_page_by_position()` must see every source column
name, so `schema["columns"]` stays complete.

## Materialized files

A `<id>.duckdb` next to the Parquet file (built by gis-pipeline) is preferred
automatically. It is opened read-only, and a file that fails to open is
remembered and skipped. `invalidate_materialized()` clears both. What counts
as usable is decided by `open_materialized()`, which `make check-materialized`
calls too, so a probe changed in one caller only makes the check and the
server disagree.

## Raw Parquet fallback

Without its `.duckdb`, a collection is served from `read_parquet()`, about 50×
slower on large ones (#282). The first raw fallback of a geometry collection
larger than `VECTOR_API_RAW_PARQUET_WARN_MB` (default 50) logs
`Serving <id> from raw Parquet (<size> MB, no .duckdb)` once per process;
`/invalidate` re-arms it. `_warn_if_large_raw_parquet()` is called where
`query_items()` and `get_item_by_id()` fall back, not in
`_run_materialized()`: `query_items()` skips that call when the file is
missing. Collections without geometry can never be materialized and are never
reported.

## Connection cache sizing

Open `.duckdb` connections form an LRU capped by `VECTOR_API_MAX_OPEN_DUCKDB`
(default 2). Each one is a separate DuckDB instance that keeps its own block
cache, so an unbounded cache got the container OOM-killed after about 40
collections (#288). On the real data in 1 GiB, cap 4 at 819MB was still killed
and cap 2 walks all 253 collections.

The cap bounds the cache, not every open instance: a new connection opens
before the oldest is popped, and a popped one stays open until its running
query ends, so up to `max_open + max_queries + 1` instances can be live for a
moment. Openers stay one at a time: connections open under `_cache_lock`, and
the request gate admits one request.

## Schema warm-up

The lifespan starts `warm_schema_cache()` (`duckdb_manager.py`) as a
background task once TiPg is up, and cancels it on shutdown. It creates the
manager, then computes each collection's schema through `run_duckdb_request`,
one collection per gate acquisition. The gate wakes waiters in arrival order,
so a request that arrives mid warm-up waits for one scan, not the whole
catalog. Failures are logged and never raised, so start-up and `/postgis`
never depend on it.

On the 253 real collections (1 CPU) it takes 16–17 s, as long as the cold
first `/parquet/collections` did (16.9 s; now about 15 ms). Stopping the
container mid warm-up shuts down in about 0.1 s.

## Schema cache

The schema cache (`_schema_cache`) is kept until `/invalidate` drops it. The
drop runs under `_cache_lock`, not `self._lock`, so `/invalidate` never waits
behind an in-memory query. A lock-free membership test followed by a read
raises `KeyError` when the drop lands in between, hence the single `get()`.

A collection stays stale until a restart when gis-pipeline sends no
`/invalidate`: tables without geometry, a failed `.duckdb` build or
notification, `VECTOR_API_URL` unset, or a file replaced by hand. See
[docs/DEPLOYMENT.md](../../docs/DEPLOYMENT.md) (section 8, step 7).

A schema whose bbox scan raised (for example `OutOfMemoryException` under a
low `DUCKDB_MEMORY_LIMIT`) is not cached: that request serves the collection
without an extent, and the next one computes the schema again. This applies to
any DuckDB error, so a bbox scan that always fails (a `geometry` column that
is not a geometry type) is re-run and logged on every request for that
collection.

## Connection locking

DuckDB connections are not thread-safe. In-memory queries go through
`_fetchone`/`_fetchall`, which hold `self._lock`. Materialized queries go only
through `_run_materialized(collection_id, work)`: the pair
`_get_materialized_connection()` returns can be closed at any time by
eviction or `/invalidate`. `_run_materialized` takes a query slot
(`VECTOR_API_MAX_DUCKDB_QUERIES`, default 1), then the connection's lock, for
the whole of `work`. It reopens a connection closed between lookup and lock.
`query_items()` runs count and select in one `work`.

Lock rules that keep this deadlock-free:

- `_cache_lock` guards only the cache dicts, including the identity check
  `_run_materialized` makes while holding a connection lock.
- A connection is popped from the cache under `_cache_lock`, and then closed
  under its own lock with `_cache_lock` released.
- Order: query slot, then connection lock.
- `self._lock` is separate: it is held for whole in-memory queries.

## Request gate

`run_duckdb_request(func, *args)` (`duckdb_manager.py`) runs `func` in a
worker thread behind one process-wide `CapacityLimiter(1)`, so DuckDB never
blocks the event loop (#280) and one request at a time runs DuckDB work, on
the in-memory and the materialized connections alike. That keeps the memory
envelope the 819MB figure and the cache cap figures were measured with:
`/postgis` and `/` stay responsive, and Parquet requests still queue behind
each other. A waiting request holds no thread.

Calling the manager directly from an `async def` route stalls the whole app.
A plain `def` route or `run_in_threadpool` skips the gate, so response
rendering, feature building and in-memory vs materialized queries run in
parallel outside that envelope. The query slots alone still serialize
materialized queries: four parallel heavy queries were OOM-killed before they
existed.

## Single worker

vector-api runs one uvicorn worker, unlike stac-api and raster-api
(`WEB_CONCURRENCY=2`). The gate, the connection cache and every DuckDB
`memory_limit` are per process, so a second worker doubles the DuckDB
instances, the schema warm-up and the peak, and lets two heavy queries run in
the 1 GiB container (#348). Per-thread or pooled read-only connections are
rejected for the same reason: each connection is its own DuckDB instance with
its own `memory_limit`.

## Response rendering

The `/parquet` read routes are thin `async def` handlers. Each one keeps its
signature and docstring, which feed `/parquet/openapi.json`, and passes a
`_*_body` builder and a renderer to `_render`. Rendering happens in the
worker. Every value goes through `_encode_json`, the same Pydantic JSON-mode
serialization and `json.dumps` arguments FastAPI used, so decimals stay
strings and dates ISO. `response_model=dict[str, Any]` on the decorator keeps
the OpenAPI schema. `test_parquet_response_encoding.py` and the snapshot in
`test/data/parquet_openapi.json` pin both.

## Geometry passthrough

Items and single items are the exception for geometry (#292). The router asks
the manager for `raw_geometry=True`, so each geometry is a `RawGeoJSON`
holding DuckDB's `ST_AsGeoJSON` text. `_feature_collection_response` and
`_feature_response` splice that text into the body unparsed, encode every
other key through `_encode_json`, and join the parts once. Parsing it and
serializing it back made one 54 MiB polygon peak at 1023 MB in a 1 GiB
container (stage-by-stage replay). The JSON value is unchanged, but number
spelling inside `geometry` is DuckDB's (`0.00001` where Python writes
`1e-05`). Called directly, `query_items()` and `get_item_by_id()` still
return parsed dicts.

The item queries leave the served geometry out of `*` (`_columns_left_out`):
it is returned once, as GeoJSON text (the WKB fix).

## Page vertex budget

A page's geometry is bounded by `VECTOR_API_MAX_PAGE_VERTICES` (default
1500000, just above the largest real feature, `grhq_hr_06aa_udh`, 1 442 728
vertices) (#292). Before rendering, `query_items()` runs a sizing query over
the same page selection (same source, filter, order, `LIMIT` and `OFFSET`,
built beside both page shapes) that returns `ST_NPoints` per row, keeps the
longest leading run within the budget (`_rows_within_budget`), then runs the
page query with that `LIMIT`. Count, sizing and page run in one `work` on a
materialized collection. A first row above the budget raises
`FeatureTooLargeError`, which the router maps to a translated 413, on `items`
and `items/{item_id}` alike.

Vertices, not GeoJSON bytes, because the size is known only after
`ST_AsGeoJSON`, the step that costs memory. The `next` link's offset is
`offset + numberReturned`, so a shortened page continues where it stopped;
`prev` keeps `offset - limit`.

## Invalidate route

`/invalidate` runs in the default thread pool, outside the gate. It runs no
query, but it waits for a running query on the same collection, and
gis-pipeline calls it with a 10 s timeout, so it must not queue behind other
collections.

## Memory limit

Every DuckDB connection is opened with `config={"memory_limit": ...}` from
`DUCKDB_MEMORY_LIMIT` (default `819MB`). The limit is per DuckDB instance, not
per process: the in-memory connection and each materialized `.duckdb` are
separate instances with their own budget. A connection opened without it
defaults to 80% of the container memory, and a heavy query then gets the
process OOM-killed instead of raising (#279).

Heavy queries spill to `<id>.duckdb.tmp` next to the data, which needs the
read-write `./data/duckdb` mount.

## Memory measurements

819MB is sized for the largest single feature. `grhq_hr_06aa_udh` and
`grhq_hr_06ac_udh` are each one polygon of about 54 MiB of GeoJSON (1.44M
vertices). They answer 500 at 512MB and 200 at 819MB.

The default memory settings, the cap, the page vertex budget and the
container's `memswap_limit` were measured as a set (#292):
`make check-parquet-memory` (`check_peak_memory.py`, run inside the
container) gave peaks up to 833 MB on the known heavy requests, with no swap,
except the shortened 1.5M-vertex page below.

Before the WKB fix, multi-feature pages peaked at 818-920 MB on a live
container and 931 MB in a fresh process, so the probe threshold is 950 MB
until the GRHQ data is re-ingested with the split and the budget can be
lowered.

## Known probe edge case

After the WKB fix, `grhq_hr_04ac_s_udh/items?limit=10000` (a page shortened to
the 1.5M budget) still peaks at 774-960 MB depending on what DuckDB has cached
from earlier requests (`DUCKDB_MEMORY_LIMIT=640MB` does not help), so that one
request can fail the probe until the follow-up lowers the budget. A failure
there is that known edge, not a regression. Profiling put that excess in
DuckDB reading every candidate geometry, not in Python.

## Swap limit

`memswap_limit` equals the memory limit, so the container never swaps:
without it a request that does not fit answers 200 slowly on a host with swap
and is killed on one without. `make test-repo-consistency` checks that the
compose defaults match the `DEFAULT_*` constants and that `memswap_limit`
equals the memory limit.

## Spatial extension

The `spatial` extension is installed at image build into
`/tmp/.duckdb/extensions` (`HOME=/tmp`), owned by UID 1000, so a new container
loads it without network access (#281). The run-time `INSTALL spatial` calls
stay as a no-op fallback for running outside the image. A volume or `tmpfs`
over `/tmp` would hide the extension, and the manager would download it
again, or fail to start offline. `test_duckdb_extensions.py` fails if the
extension was not baked into the image.

## Integration tests

| Marker | Files | What it needs |
| --- | --- | --- |
| `integration` | `test_parquet_ogc_compliance.py`, `test_parquet_catalog_walk.py`, `test_parquet_response_encoding.py`, `test_event_loop_isolation.py`, `test_parquet_schema_cache.py`, `test_schema_warmup.py`, `test_parquet_timestamptz.py`, `test_parquet_binary_columns.py`, `test_parquet_geometry_passthrough.py`, `test_parquet_page_budget.py`, `test_parquet_request_errors.py`, `test_parquet_path_traversal.py`, `test_parquet_router_bodies.py`, `test_parquet_item_ids.py` | real DuckDB on fixture GeoParquet (`tmp_path`) |
| `integration` | `test_duckdb_extensions.py` | the vector-api image, with `spatial` installed at build; fails outside it |
| `integration` | `test_postgis_integration.py` | live PostgreSQL; skips itself if unavailable, and the tile test also skips when no collection serves a feature with a geometry |

Concurrency tests (#280, #348): `test_event_loop_isolation.py` probes `/` and
the `/postgis/` landing through `httpx.ASGITransport`, which runs no lifespan.
TiPg's catalog middleware refuses every request without a catalog, so the
landing probe sets an empty one on `tipg_app.state`.
`test_postgis_integration.py` probes a zoom-12 TiPg vector tile on the session
`TestClient`, whose lifespan opened the pool. Only that one runs against real
PostGIS, so it skips in CI when no table is published.

The session-scoped warm-up patch exists because the test container
bind-mounts the real data. A session-scoped `TestClient` enters the lifespan
before any function-scoped patch exists, and the real warm-up then holds the
gate and stalls later tests.

### Test fixtures

- Concurrency tests hold a DuckDB call with `Blocker` from `test/concurrency.py`
  (no `test_` prefix, so it is not collected) and probe another route while it
  waits. [What each probes](#integration-tests).
- Build Parquet fixtures with the `sample_geoparquet` and `temp_parquet_dir`
  fixtures in `conftest.py`.
- Always leave the real singleton alone. Patch
  `vector_api.parquet_router.get_shared_manager` to return a
  `DuckDBManager(data_dir=tmp_path)`, as `conftest.py` does.
- Keep the autouse fixture that replaces `vector_api.app.warm_schema_cache` with
  a no-op session-scoped: otherwise the real warm-up holds the gate and stalls
  later tests. To test the warm-up itself, patch
  `vector_api.duckdb_manager.get_shared_manager`, as `test_schema_warmup.py`
  does. [Why](#integration-tests).

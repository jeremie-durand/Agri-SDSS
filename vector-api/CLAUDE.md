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

The image is `ghcr.io/developmentseed/tipg`, currently Python 3.14. Inside
`src/`, use relative imports (`from .config import …`); tests import
`vector_api.<module>`.

`src/` is copied to `/app/vector_api` (rebuild after an edit); `test/` is
bind-mounted at `/app/vector_api/test`. The module map is in
[docs/vector_endpoint.md](docs/vector_endpoint.md#source-layout).

## URLs and Mounting

- Build every href with `external_base_url(request)` (`config.py`), instead of
  `request.base_url`: an href missing the public prefix is dead behind home.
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
- Before editing `duckdb_manager.py`, `parquet_router.py`, `materialize.py`,
  the router or TiPg mounting in `app.py`, an HTML page, or the TiPg or DuckDB
  settings in compose, read [the Parquet rules](docs/PARQUET_BACKEND.md#rules).

## Parquet Backend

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

## The `/pedo-properties` Endpoint

- Before editing `pedo_properties_router.py` or `db_pool.py`, read [the
  `/pedo-properties` rules](docs/vector_endpoint.md#the-pedo-properties-endpoint).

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

- Before writing a Parquet or concurrency test, read [the test fixture
  rules](docs/PARQUET_BACKEND.md#test-fixtures).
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

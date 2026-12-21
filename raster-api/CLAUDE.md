# CLAUDE.md — raster-api

Service guide for `raster-api`. It specializes the [root CLAUDE.md](../CLAUDE.md)
and wins wherever the two differ; everything the root file says still applies
unless overridden here.

## Service Overview

The stock TiTiler application (the `ghcr.io/developmentseed/titiler` base
image; its tag in `Dockerfile.raster-api` sets the TiTiler and Python versions)
plus a single custom route: `GET /collections`, which lists the COG files
on disk. It runs on port 8082 (`expose:` only), with public prefix
`/raster-api`.

- It renders COGs on demand: tiles, previews, info, statistics and point values
  under `/cog/*`. It also serves TiTiler's `/stac`, `/mosaicjson`, `/zarr`,
  `/tileMatrixSets`, `/colorMaps` and `/algorithms` groups. There is **no WMS
  or WCS** endpoint. The OpenAPI document at `/raster-api/api` is the full route
  list.
- It has no database and no state. It reads `.tif` files from
  `/data` (`./data/output/raster_cog`, mounted read-write).
- Usage, endpoints and configuration: [README.md](README.md) and
  [docs/raster_endpoint.md](docs/raster_endpoint.md); the live `/api` is the
  route reference.

## Common Commands

Run from the repo root.

```bash
make test-raster-api      # Rebuilds the image, runs the suite with coverage

# Single test — test/ is bind-mounted, so no rebuild needed for test edits
docker compose run --rm raster-api pytest raster_api/test/test_collections_endpoint.py -v

# Apply a src/ change (src/ is baked into the image), then restart home
docker compose up -d --build raster-api
docker compose restart home
```

## Structure

```text
src/                     Copied to /app/raster_api — import as the raster_api package
  main.py                Imports TiTiler's app singleton, adds collections_router and middleware
  url_guard.py           Admits only COG folder GeoTIFFs as `url`, rewritten to their path
  error_handlers.py      Generic 500s for rasterio failures and unmapped errors
  collections_router.py  GET /collections: *.tif / *.tiff in RASTER_COG_DIR
test/                    Bind-mounted at /app/raster_api/test
.coveragerc              Coverage scoped to raster_api, tests omitted
```

## How It Is Built

- `main.py` mutates `titiler.application.main.app` in place. It does not wrap
  or copy it, so TiTiler's routes, middleware and OpenAPI entries stay as they
  are. Extend the same way: add a router in `src/` and `include_router` it.
  Always reuse TiTiler's factories as they are.
- TiTiler behaviour, TiTiler settings and the TiTiler version come from the
  base image tag. `requirements-raster-api.txt` only pins `numpy`,
  `rasterio` and `certifi` (the base image's CA bundle can lag). A
  base-image bump can change routes. `test_raster_app_routes.py` guards the
  paths the frontend calls (`/cog/info`, `/cog/statistics`,
  `/cog/tiles`, `/collections`).
- uvicorn runs with `--root-path ${APP_ROOT_PATH}` (`/raster-api`), so
  TiTiler's self-links, TileJSON tile URLs and Swagger carry the public
  prefix. Keep `APP_ROOT_PATH` set in `docker-compose.yml`.
- Home nginx proxies `/raster-api/` to this service. The home map's offline
  service worker caches tiles only under `/raster-api/`.
- The container has no database credentials, no entrypoint script and no
  `depends_on`: it starts without waiting for the database. Keep the app
  database-free: gis-pipeline and process-api keep the COG metadata in
  PostGIS, and `/collections` reads the folder instead.

## The `url` Contract

Every render href published in STAC points here as
`/raster-api/cog/<endpoint>?url=/data/<file>.tif`. The `/data` part is this
container's mount path, `RASTER_API_DATA_DIR = "/data"`: an unguarded
[cross-service contract](../.claude/rules/python.md#cross-service-contracts)
that also covers `DEFAULT_COG_DIR` in `url_guard.py`, the `RASTER_COG_DIR`
default that `/collections` and the guard share.

- Which services write the files, and what else the folder holds:
  [docs/raster_endpoint.md](docs/raster_endpoint.md#cog-producers-and-file-layout).
- `bidx` and `rescale` are chosen by the publishers, not here. Rendering rules
  are in [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md#stac-asset-hrefs).
- `url` also accepts `file:///data/<file>` (the home map's SOM statistics) and
  the public `HOST_PROTOCOL://HOST_URL/cog/<file>` (stac-browser's fallback),
  which the guard maps onto `/data/<file>`. Anything else is a 400.
- `GET /collections` returns `{id, title}` from the file stem. It is read by
  `frontend/home/html/js/data-catalog.js`, so keep that shape.

## Security

- TiTiler hands `url` to GDAL, which can follow remote schemes (`/vsicurl/`,
  `http(s)://`, `s3://`). `url_guard.py` therefore admits only a file inside
  `RASTER_COG_DIR`, and rewrites `url` to its resolved path before any route
  runs. Only `.tif`/`.tiff` names pass: the folder also holds STAC publish
  markers, whose asset hrefs TiTiler's `/stac` reader would fetch. Keep every
  parameter that names a location behind the guard:
  `test_every_url_parameter_is_guarded_or_echoed` fails when a TiTiler bump
  adds one whose name holds `url`, `href` or `uri`.
- The guard is the innermost user middleware (appended to
  `app.user_middleware`), so TiTiler's CORS middleware still wraps its 400/404
  answers. Keep it there, and keep `LocaleASGIMiddleware` outermost.
- The container's only data mount is the COG folder. Keep it that way.

## Internationalization and Logging

- `main.py` adds `agri_i18n`'s `LocaleASGIMiddleware` outermost, and the image
  compiles the catalogs in an `i18n` build stage, as vector-api does. Messages
  written here go through `_()` with a literal msgid, French by default.
  TiTiler's own errors stay English.
- `error_handlers.py` replaces TiTiler's rasterio and catch-all `Exception`
  handlers, whose `detail` is `str(exc)` (a GDAL message carries the path).
  Rasterio failures are logged at `warning` with `exc_info`, because the GDAL
  cause is chained behind rasterio's "Read failed."; the catch-all logs
  nothing, since Starlette re-raises and the server logs the traceback. The
  catch-all runs outside every user middleware, so it negotiates the locale
  itself with `use_locale`. Follow the shared
  [logging rule](../.claude/rules/python.md#logging) for anything you add.

## Testing

| Marker | File | What it exercises |
| --- | --- | --- |
| `unit` | `test_collections_endpoint.py`, `test_raster_app_routes.py`, `test_locale_middleware.py`, `test_url_guard.py`, `test_error_handlers.py` | directory scan on `tmp_path`; route surface, URL parameters and middleware order of `raster_api.main.app`; accepted and refused `url` forms and the generic 500s through probe apps |
| `integration` | `test_collections_endpoint.py`, `test_raster_api_cog_integration.py` | the shipped app via `TestClient` on a generated GeoTIFF, guard and read-error handlers included |

- Nothing live is needed; "integration" here means real GDAL rendering in
  process.
- The `tmp_raster_valid_fixture` in `conftest.py` is a 10×10 uint8 EPSG:4326
  GeoTIFF. Pass it as `url=<path>.as_uri()`. The autouse `cog_dir_fixture`
  makes its folder the COG folder, so the guard admits it.
- Point `RASTER_COG_DIR` at `tmp_path` with `monkeypatch.setenv`, so tests
  always scan a temporary folder instead of the real `/data`.
- When adding a route, add it to the route-contract test so a base-image bump
  that drops it fails loudly.

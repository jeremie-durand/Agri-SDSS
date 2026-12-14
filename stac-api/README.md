# stac-api

STAC catalog API (stac-fastapi + pgSTAC); items and collections follow STAC 1.1.0. Search raster and vector datasets by spatial extent, time range, and metadata properties.

**Port**: 8081 | **Requires**: PostGIS with pgSTAC schema

Interactive API docs: `http://<host>/stac-api/api.html`

## Start

```bash
docker compose up -d stac-api
```

## Key endpoints

| Endpoint | Description |
| --- | --- |
| `GET /collections` | List all collections |
| `GET /collections/{id}` | Collection metadata |
| `GET /collections/{id}/items` | Items in a collection |
| `GET /collections/{id}/items/{itemId}` | Single item |
| `POST /search` | Spatial + temporal + CQL filter search |
| `GET /search` | Same as POST but with query parameters |

## Key behaviours

- **Spatial search** — `bbox` and GeoJSON geometry filters
- **Temporal search** — `datetime` parameter with open/closed intervals (e.g. `2023-01-01/2023-12-31`)
- **CQL2 filtering** — property filters such as `agri_sdss:product = 'dtm'` on `POST /search`
- **STAC extensions** — EO, Projection, Raster and Processing extensions published on items
- **OGC API Features** — `/collections/{id}/items` follows OGC API Features Part 1

## Quick search

The STAC API is reached through the single public origin at `https://<host>/stac-api/`.
Against a local deployment add `-k` (`curl -k https://localhost/...`) — the certificate is
self-signed.

```bash
# Spatial filter
curl "https://<host>/stac-api/search?bbox=-73,45,-71,46"

# Collection + CQL filter
curl -X POST https://<host>/stac-api/search \
  -H "Content-Type: application/json" \
  -d '{"collections":["lidar_quebec"],"bbox":[-73,45,-71,46],"filter":{"op":"=","args":[{"property":"agri_sdss:product"},"dtm"]}}'
```

## Configuration

| Variable | Description |
| --- | --- |
| `PGHOST` / `PGPORT` / `PGDATABASE` | pgSTAC database connection |
| `PGUSER` / `PGPASSWORD` | App role the API runs as (`DB_USER` / `DB_PASS`) |
| `PGSTAC_ADMIN_USER` / `PGSTAC_ADMIN_PASS` | Superuser, used only by the entrypoint to run `scripts/apply_pgstac_grants.sql` (and by the integration tests' cleanup and privilege checks) |
| `APP_ROOT_PATH` | Public path prefix (`/stac-api`), passed to uvicorn `--root-path`; self-links are built from it |
| `CORS_ORIGINS` | Allowed CORS origins (`*` by default in `.env`) |
| `ENABLE_TRANSACTIONS_EXTENSIONS` | Enables the write endpoints used by gis-pipeline and process-api |

`STAC_API_URL` is not read by stac-api itself: it is the internal URL other
services use to reach it (`http://stac-api:8081`).

Why `CREATE` stays revoked on `pgstac`, the grants restored dumps carry, and the
OpenAPI plan and conformance checks: [docs/SECURITY.md](docs/SECURITY.md).

## Requirements

- PostGIS database with the pgSTAC schema initialized

## Who uses it

- **Publishers** — `gis-pipeline` (`StacApiClient`, after each pipeline run) and `process-api` (Sentinel-2 and LiDAR processes) write items through the internal URL `http://stac-api:8081`
- **Readers** — STAC Browser, the chatbot and the home map

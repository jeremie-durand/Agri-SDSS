# CLAUDE.md — stac-api

Service guide for `stac-api`. It specializes the [root CLAUDE.md](../CLAUDE.md)
and wins wherever the two differ; everything the root file says still applies
unless overridden here.

## Service Overview

Stock `stac-fastapi.pgstac` (STAC API 1.0.0) served from the pgSTAC schema in
the shared PostgreSQL. It runs on Python 3.13, port 8081 (`expose:` only), with
public prefix `/stac-api`. The only custom code is `src/app.py`, which re-exports
the upstream `create_app` factory that uvicorn starts with `--factory`.

- Endpoints and search examples: [README.md](README.md); routes: the live OpenAPI.
- Publishers: gis-pipeline (`StacApiClient`) and process-api (Sentinel-2 and
  LiDAR processes) call `http://stac-api:8081` directly. Readers: STAC
  Browser, the chatbot, the home map.

## Common Commands

Run from the repo root.

```bash
make test-stac-api        # Rebuilds the image, runs the suite with coverage

# Single test — test/ is bind-mounted, so no rebuild needed for test edits
docker compose run --rm stac-api pytest stac_api/test/test_stac_app_routes.py -v

# Regenerate the OpenAPI plan (test/openapi/stac-api.openapi.json), then review its diff
docker compose run --rm --no-deps stac-api python -m stac_api.test.openapi_plan

# Apply a src/ or requirements change, then restart home
docker compose up -d --build stac-api
docker compose restart home
```

## Structure

```text
src/app.py               Re-exports the upstream create_app factory
                         (uvicorn stac_api.app:create_app --factory)
scripts/entrypoint.sh    Waits for the DB, runs apply_pgstac_grants.sql as admin,
                         then uvicorn with up to 5 restart attempts
scripts/apply_pgstac_grants.sql
                         App role -> pgstac_ingest, CREATE revoked, direct grants removed
test/                    Bind-mounted at /app/stac_api/test
  conftest.py            stac_integration_client + sample collection/item fixtures
  db_utils.py            Admin and app-role connections, admin cleanup of test collections
  support.py             skip_or_fail(): skip, or fail under REQUIRE_INTEGRATION=1
  openapi_plan.py        render() of create_app().openapi(); `python -m` writes the plan
  openapi/               stac-api.openapi.json, the committed OpenAPI plan
.coveragerc              Coverage scoped to stac_api
```

## How It Is Built

- **Behaviour comes from pinned packages**, not our code:
  `stac-fastapi.pgstac`, `.api`, `.types` and `.extensions` in
  `requirements-stac-api.txt`. Configuration is through that library's env
  vars (`PG*`, `CORS_*`, `ENABLE_TRANSACTIONS_EXTENSIONS`); there is no config
  module of ours.
- stac-fastapi 7 has no module-level `app`: each `create_app()` call builds
  a new app from the environment. `stac_api.app:create_app` is the one entry
  point for uvicorn, the tests and `make smoke-entrypoints`, so a future patch
  goes there, as a `create_app` that wraps the upstream one.
- uvicorn runs with `--root-path ${APP_ROOT_PATH}` (`/stac-api`), which is how
  self-links carry the public prefix. `STAC_API_URL` is set in compose but is
  **not read** by stac-fastapi. It is the URL other services use to reach this
  one.
- `CORS_ORIGINS` comes from `.env`, where the default is `*`. That is a
  deliberate public read API.

## Database Roles

- The API runs as the app role (`PGUSER` = `DB_USER`). It reaches pgSTAC only
  as a member of pgSTAC's `pgstac_ingest` role. pgSTAC grants its own objects
  to that role, migrations included, and keeps its configuration tables
  (`queryable_wrappers`, `queryable_index_template`) out of it.
- On every start, `entrypoint.sh` runs `scripts/apply_pgstac_grants.sql` as the
  superuser (`PGSTAC_ADMIN_USER`/`PGSTAC_ADMIN_PASS`), in one transaction. It
  grants `pgstac_ingest`, revokes `CREATE ON SCHEMA pgstac` from
  `pgstac_ingest`, and revokes every direct `pgstac` grant and default
  privilege of the app role
  ([history](docs/SECURITY.md#grants-restored-dumps-carry)). It is idempotent.
  A failure only prints a warning, so check the logs when the API cannot read
  pgstac.
- `CREATE` stays revoked: a role that can create in `pgstac` can shadow the
  PostGIS functions pgSTAC calls and run code with pgSTAC's rights
  ([why](docs/SECURITY.md#why-create-stays-revoked-on-pgstac)). A pgSTAC
  migration grants it back, so the revoke runs at every start.
  `scripts/create_app_role.sh` applies the same membership and revoke at first
  init.
- The app role can delete a populated collection, as publishers need. The
  integration tests still clean up through `db_utils.admin_delete_collection()`,
  so a failed test always leaves the database clean.

## Security

`ENABLE_TRANSACTIONS_EXTENSIONS=TRUE` enables the Transactions and bulk-items
endpoints:

- `POST /collections`
- `PUT`/`PATCH`/`DELETE /collections/{id}`
- `POST /collections/{id}/items` and `/bulk_items`
- `PUT`/`PATCH`/`DELETE` on items

gis-pipeline and process-api need them. The API itself has no auth; the
public path is made read-only in home nginx (`frontend/home/scripts/entrypoint.sh`):

- `location /stac-api/` allows only `GET`, `HEAD` and `OPTIONS`. Anything else
  returns 403.
- `location = /stac-api/search` also allows `POST`, because a CQL2 search is a
  read.

Keep it that way:

- Publishers must use the internal URL (`http://stac-api:8081`,
  [contract](../.claude/rules/python.md#cross-service-contracts)); a publisher
  pointed at the public origin gets 403.
- A new **read** route that needs `POST` needs its own exact-match `location`
  in home nginx, like `/search`. Keep the `/stac-api/` block read-only.
- Anything on the Docker network can still write, so keep the app role's
  rights in `apply_pgstac_grants.sql` and `entrypoint.sh` exactly as narrow as
  they are.
- `make smoke-browser-pages` guards this. It probes, through home, every write
  operation the live OpenAPI (`/stac-api/api`) lists, plus the slash and
  encoded variants (`/stac-api/collections/`, `/stac-api/%63ollections`,
  `/stac-api/search/`), and expects 403. It also checks that
  `POST /stac-api/search` still answers 200. A new write route that an
  upgrade adds is probed with no change to the script.

## Testing

| Marker | File | What it needs |
| --- | --- | --- |
| `unit` | `test_stac_app_routes.py`, `test_conftest_behaviour.py`, `test_support.py`, `test_openapi_plan.py`, `test_stac_conformance.py` (helpers) | nothing live |
| `integration` | `test_stac_integration.py`, `test_stac_conformance.py` | the **real** pgstac database |

- Integration tests run against the same database the stack serves. They
  create `test-integration-*-<suffix>` collections with items, then clean up
  through `db_utils.admin_delete_collection()` with the admin credentials.
  Always point the suite at a local or CI database: it writes real rows.
- The privilege tests run `apply_pgstac_grants.sql` through `psql` as the
  admin, as a start does. One of them grants `CREATE` back to `pgstac_ingest`
  first, to check that the file revokes it, and revokes it again in `finally`.
  Another seeds the direct grants a restored dump carries. They run the copy
  of the file baked into the image, so after editing it use
  `make test-stac-api` or `docker compose run --build`.
- A missing environment goes through `support.skip_or_fail()`: an
  unreachable database (`OSError` in `stac_integration_client`) or unset admin
  credentials skip locally, and fail under `REQUIRE_INTEGRATION=1`, which
  `make test-stac-api` sets so CI only passes when integration tests really ran.
  Any other startup failure fails the run on purpose.
- Use `unique_suffix` for every id a test creates, so every run stays separate.
- `test_openapi_plan.py` fails when `create_app().openapi()` differs from
  `test/openapi/stac-api.openapi.json`, and prints the regenerate command. Any
  bump in `requirements-stac-api.txt` regenerates the plan in the same PR, and
  the PR reviews its diff: a removed route or a renamed parameter breaks STAC
  Browser, the chatbot or the map
  ([details](docs/SECURITY.md#openapi-plan)).
- `test_stac_conformance.py` runs the pinned `stac-api-validator` once per
  conformance class the landing page advertises, on a seeded
  `test-conformance-<suffix>` collection
  ([how](docs/SECURITY.md#conformance-validator)). After an upgrade, a new
  validator error is fixed, or listed in `KNOWN_NONCONFORMANT` as a pattern
  with its reason, so every real regression stays visible. A listed pattern that
  no longer matches fails the test, so remove it. The classes clients rely on
  (`REQUIRED_URI_SUFFIXES`) must stay advertised, so an upgrade that drops one
  fails instead of skipping its checks.
- There is no i18n: stac-fastapi errors are English, and this service is not
  wired to `agri_i18n`.

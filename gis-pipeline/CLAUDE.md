# CLAUDE.md — gis-pipeline

Service guide for `gis-pipeline`. It specializes the [root CLAUDE.md](../CLAUDE.md)
and wins wherever the two differ; everything the root file says still applies
unless overridden here.

## Service Overview

Batch ETL CLI: discovers geodata under `data/input/`, validates and harmonizes
it, then writes vectors to PostGIS + GeoParquet and rasters to COGs + PostGIS
metadata + the STAC API. It has no HTTP server; the container idles
(`sleep infinity`) and the pipeline runs on demand.

- Diagrams, module map and extension examples:
  [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
- CLI arguments: [docs/ARGS.md](docs/ARGS.md) — generated; always regenerate it
  with `make generate-args`.
- PostGIS table layouts: [docs/data/postgis_schema.md](../docs/data/postgis_schema.md).

## Common Commands

Run from the repo root.

```bash
# Run the pipeline (defaults come from config.yaml)
docker compose exec gis-pipeline python3 -m gis_pipeline.main
docker compose exec gis-pipeline python3 -m gis_pipeline.main \
  --input /data/input --crs 4326 --collection my_collection

make test-gis-pipeline    # Whole suite (rebuilds the image)
make generate-args        # After any CLI argument change — CI diffs ARGS.md

# Single test (the suite lives at gis_pipeline/test/ inside the container)
docker compose run --rm gis-pipeline pytest \
  gis_pipeline/test/modules/processing/test_geoprocessing_vector.py::test_name -v
```

The Compose service builds the `test` target and bind-mounts `src/gis_pipeline`,
`test/`, `config.yaml` and `docs/`. Python changes are therefore live without a
rebuild. Rebuild only when you change requirements or the `Dockerfile`, which
also builds GDAL 3.11 from source and pins `numpy` in two places that must
match.

`scripts/prepare_som_data.py` and `scripts/build_field_id_map.py` are host-side
data prep; `scripts/gee_sentinel2_feature_extraction.js` runs in the GEE Code
Editor.

## Configuration

- `config.yaml` holds pipeline defaults: `GLOBAL_CRS`, `STAC_COLLECTION_ID`,
  input/COG/log paths.
- Environment variables are validated at import time by pydantic-settings in
  `core/config.py`. `POSTGRES_PASS` is required, so importing `Config` fails
  without it.
- Always read settings through `Config` instead of `os.getenv`. The only exception is
  `LOG_LEVEL` in `logging_setup.py`.
- **Public URLs**: STAC hrefs come only from `public_cog_url`,
  `public_preview_url` and `public_tilejson_url` in `core/config.py`, always
  instead of a URL built from a container path. `public_cog_url` is part of the `/cog`
  route contract guarded by `make test-repo-consistency`.
- `VECTOR_API_URL` unset means the materialize trigger is silently skipped.

## Pipeline Behaviour

- Before editing `modules/processing/`, `modules/db/`,
  `modules/io_tools/input_data.py`, `services/mapping.py`, `core/utils.py`
  (`harmonize_name()`), `core/exceptions.py`, `handle_error()` in
  `core/logging_setup.py` or the orchestration in `main.py`, read
  [the pipeline rules](docs/ARCHITECTURE.md#pipeline-rules).
- Tables are **replaced** each run, not upserted.
- The run always continues past one bad file or layer. `main.py` catches per-layer
  and per-file errors and counts them in the run report.

## Cross-Service Coupling

The `materialize.py` copy, `/invalidate` and internal STAC publishing are
[cross-service contracts](../.claude/rules/python.md#cross-service-contracts).

- After writing `<table>.parquet`, the trigger builds `<table>.duckdb.new`,
  renames it over `<table>.duckdb`, then POSTs `/invalidate`. Build-then-rename
  is required: DuckDB locks readers out while a write connection is open.

## Logging

This overrides the shared [logging rule](../.claude/rules/python.md#logging) on
log formatting.

- Use `structlog.get_logger()` at module level. `setup_logging()` is called
  **once**, in `main()`, which also binds `run_id`.
- For new and changed code, the event is a snake_case name and the context goes
  in kwargs, instead of f-strings or `%s`:

  ```python
  logger.warning("stac_publish_failed", item=item_id, error=str(exc))
  ```

- Bind per-item context with
  `structlog.contextvars.bound_contextvars(file=…)` inside loops, instead of
  repeating kwargs.
- Logs go to stdout and to a rotating `app.log` under `Config.LOG_DIR`. That
  file handler is silently skipped when the directory is not writable (CI).

## Testing

- DuckDB runs in-process against temp files.
- The one live-database test is `test/modules/db/test_pg_utils_integration.py`
  (`PostGISManager` writes on `zz_it_*` tables). It is what catches SQLAlchemy /
  GeoAlchemy2 / pandas / geopandas
  incompatibilities, which the mocked engine hides (SQLAlchemy 2.1 needs
  GeoAlchemy2 ≥ 0.20). Bump those libraries together and run it. Add a case
  there when a new write path reaches PostGIS.
- Mock with `unittest.mock.patch`/`MagicMock` and `monkeypatch`. Use in-memory
  GeoDataFrames and `tmp_path` rasters. `responses` is used only for STAC HTTP
  tests.
- Add shared fixtures to `test/conftest.py` rather than per-file copies.
- Edge cases for new rules: empty frame, null geometry, constant raster band.
- `test/test_main.py` and `test/test_orchestration.py` cover `main.py`. Update
  them when orchestration or the report counters change.

## Key Patterns

- **Deferred imports in `main.py` are intentional.** Keep the heavy stack
  (fiona, geopandas, the DB managers) out of module scope so `--help`,
  `generate_args_md` and `make smoke-entrypoints` stay light. This exception
  applies to `main.py` only; every other module imports at top level.
- Use the context managers for DB access: `with PostGISManager() as pg:` and
  `with DuckDBManager() as db:`.
- Run GDAL work through the existing command builders (`_build_gdalwarp_command`,
  `_build_gdaltranslate_cog_command`) and `_warp_raster`, so every
  subprocess call goes through them.
- The pipeline is English-only: it has no user-facing API, so messages stay in
  English and stay outside `agri_i18n`.

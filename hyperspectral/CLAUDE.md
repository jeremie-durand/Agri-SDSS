# CLAUDE.md — hyperspectral

Service guide for `hyperspectral`. It specializes the
[root CLAUDE.md](../CLAUDE.md) and wins wherever the two differ; everything
the root file says still applies unless overridden here.

## Service Overview

On-demand batch service for hyperspectral scenes (NASA EMIT L2A): scene
search and download, crop residue estimators, and per-parcel statistics for
BDPPAD parcels. Usage, configuration and data paths are in
[README.md](README.md).

## Common Commands

Run from the repo root.

```bash
make test-hyperspectral   # Rebuilds the image, runs the suite
docker compose run --rm --no-deps hyperspectral pytest test/test_settings.py -v
docker compose up -d --build hyperspectral   # after a requirements or Dockerfile change
```

`src/hyperspectral`, `test/`, `scripts/` and `notebooks/` are bind-mounted,
so Python edits are live without a rebuild.

## Rules

- **Run work only on demand.** The container idles on `sleep infinity`, and
  every job is an explicit `docker compose exec` or `run`, because a granule
  download is several GB and a run takes minutes.
- **Keep the service portless.** Compose gives it no `ports:` and no
  `expose:`, because it serves nothing; its results are GeoParquet files
  under `/data/output/hyperspectral`, and with `--publish` a
  `public.emit_residue_*` table that vector-api serves.
- **Keep the image separate from gis-pipeline.** earthaccess (through
  python-cmr) needs `python-dateutil<3`, while gis-pipeline pins
  `python-dateutil==4.0.0`, and the wheels here bundle GDAL instead of
  compiling it.
- **Keep the analysis modules pure.** Only the modules that reach NASA or the
  database import `settings`, so the numerical tests run with no environment,
  no network and no database.
- **Check credentials before any network call**, and keep their values out
  of logs and errors: an error names the missing variable, not its value.
- **Name outputs `emit_residue_*`**, outside the `bdppad` prefix, so a
  PostGIS publication can neither replace a platform table nor fall
  under process-api's rule that every `public.bdppad*` table is a parcel
  table.

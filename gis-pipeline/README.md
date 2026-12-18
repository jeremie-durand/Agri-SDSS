# gis-pipeline

Geospatial ETL service. Discovers multi-format geodata in `data/input/`, validates and harmonizes it, then writes to PostGIS, DuckDB/GeoParquet, COGs, and the STAC catalog.

Operators run it; vector-api, raster-api, stac-api and the home map read what it writes.

**Requires**: PostGIS and STAC API running

## Run

```bash
docker compose exec gis-pipeline python3 -m gis_pipeline.main
```

One folder into one STAC collection (paths are inside the container):

```bash
docker compose exec gis-pipeline python3 -m gis_pipeline.main \
  --input /data/input/my_dataset --collection my_dataset
```

## What it does

- Ingests `.shp`, `.geojson`, `.gpkg`, `.gdb`, `.csv`, `.tif` / `.tiff`
- Reprojects all data to EPSG:4326 (configurable)
- Vectors → PostGIS tables + GeoParquet files
- Rasters → Cloud-Optimized GeoTIFFs + STAC items

## Configuration

`config.yaml` — pipeline defaults; the [CLI arguments](docs/ARGS.md) override them for one run  
`STAC_API_URL` — where to publish STAC items, set in `.env` (see `.env.example`)

## Test

```bash
make test-gis-pipeline
```

## Docs

→ [Architecture](docs/ARCHITECTURE.md)  
→ [CLI arguments](docs/ARGS.md)

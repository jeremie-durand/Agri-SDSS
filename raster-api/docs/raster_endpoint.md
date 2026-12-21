# Raster API Endpoint Documentation

This document describes the Raster API endpoint implementation.

## Overview

The Raster API provides access to dynamic raster data through a RESTful interface. All raster data is stored and managed in a local folder.

## Getting Started

### Running the Services

- **Full container stack**: `docker compose up --build`
- **Raster API only**: `docker compose up raster-api --build`

Once running, the Raster API is reached through the deployment's public origin at
`https://<host>/raster-api/` — port 8082 is container-internal (`expose:`) and is not
published to the host. Against a local deployment add `-k` (`curl -k
https://localhost/...`) because the certificate is self-signed.

### Configuration

The Raster API is configured through environment variables set in the Dockerfile
and `docker-compose.yml`. It needs no database connection.

## Available COGs

`GET /raster-api/collections` lists every COG in the mounted data directory
(`data/output/raster_cog`, `/data` in the container). The files come from two
producers:

- **gis-pipeline**: ingested rasters, named `<name>_cog.tif`, such as the SIIGSOL
  soil-property layers (`corg_fr_siigsol_cog`, `ph_fr_siigsol_cog`, …)
- **process-api**: LiDAR (`lidar_dtm_…`, `lidar_slope_…`, `lidar_aspect_…`) and
  Sentinel-2 (`sentinel2_…_ndvi_…`) process outputs

## API Endpoints

### Query Overview

#### The `url` parameter

Every route that takes `url` accepts only a `.tif` or `.tiff` file in the COG
folder (`/data`):

| Form | Example |
| --- | --- |
| Container path | `url=/data/corg_fr_siigsol_cog.tif` |
| File URI | `url=file:///data/corg_fr_siigsol_cog.tif` |
| Public download URL | `url=<HOST_PROTOCOL>://<HOST_URL>/cog/corg_fr_siigsol_cog.tif` |

The public form is read from the folder, never fetched over the network.
raster-api answers before TiTiler runs:

- **400** when `url` is in any other form (another scheme or host, a GDAL
  `/vsi*` path, a path outside the folder, a file that is not a GeoTIFF such
  as a `*.stac.json` marker), empty, or repeated;
- **404** when the form is valid but the folder has no such file.

Both answers carry a fixed `detail`, French by default and English with
`Accept-Language: en`, and `Cache-Control: no-store`.

When an accepted file cannot be opened or read (a corrupt or truncated
GeoTIFF), the answer is a **500** whose `detail` is one fixed message in the
same two languages. It names neither the file nor GDAL's reason, which go to
the server log instead. Any other unexpected server error is also a 500 with
one fixed message, and its traceback goes to the log.

#### Get COG (Cloud-Optimized GeoTIFFs) metadata

```http
GET /cog/info?url={absolutePath}
```

Returns metadata of COG file

Example:

```bash
curl -k "https://localhost/raster-api/cog/info?url=file:///data/corg_fr_siigsol_cog.tif"
```

Response: Metadata of DEMO.tif COG file

#### Get COG demo viewer

```http
GET /cog/viewer?url={absolutePath}
```

Example:

```In Browser
https://localhost/raster-api/cog/viewer?url=file:///data/corg_fr_siigsol_cog.tif
```

Response: Web viewer of COG

#### Get dynamic tiles

```http
GET /cog/tiles/{tileMatrixSetId}/{z}/{x}/{y}[@{scale}x][.{format}]?url={absolutePath}
```

Example:

```XYZ Tiles
curl -k "https://localhost/raster-api/cog/tiles/WebMercatorQuad/{z}/{x}/{y}.png?url=file:///data/corg_fr_siigsol_cog.tif&bidx=1"
```

## Data Storage

raster-api reads the COG files straight from `/data` and keeps no state.
gis-pipeline writes the `cogs` metadata table, and gis-pipeline and process-api
publish the STAC items to pgSTAC. raster-api reads neither.

## COG producers and file layout

The files behind the `url=/data/<file>.tif` contract come from gis-pipeline
(`*_cog.tif`) and process-api (LiDAR and Sentinel-2 outputs). Both write to
`./data/output/raster_cog`, mounted at `/data` here. The same folder also
holds non-COG files (`*.stac.json`, `duckdb/`), which `/collections` ignores
by extension.

## Standards Compliance

OGC API - Tiles
This implementation follows the OGC API - Tiles specification, providing:

- RESTful API design for raster tile services
- Standard tile matrix sets (WebMercatorQuad, WorldCRS84Quad)
- Multiple output formats (PNG, JPEG, WebP)
- Dynamic tile generation from COG files
- Metadata endpoints for raster information

Coordinate Reference Systems

- Default Tile Matrix Set: WebMercatorQuad (EPSG:3857)

Cloud Optimized GeoTIFF (COG)

- All raster data must be in COG format for optimal performance
- Supports multi-band rasters with band selection via `bidx` parameter
- Internal overviews and tiling for efficient tile generation

## Development Notes

- Overviews are automatically generated during COG creation process
- Tiles are generated on-demand with internal caching
- Use appropriate compression (DEFLATE, LZW) for file size optimization

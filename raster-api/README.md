# raster-api

OGC raster service built on TiTiler. Serves Cloud-Optimized GeoTIFFs (COGs) as dynamic map tiles (XYZ, TileJSON, WMTS), previews, point values, and band statistics.

**Port**: 8082 | **Requires**: COG files in `data/output/raster_cog/`

**Used by**: the home map and data catalog (tiles, `/cog/info`,
`/cog/statistics`, `/collections`), STAC Browser previews, and the chatbot
backend through `RASTER_API_INTERNAL_URL`. gis-pipeline and process-api only
write the `/raster-api/cog/...` hrefs into STAC; they do not call the service.

Interactive API docs: `http://<host>/raster-api/api.html`

## Start

```bash
docker compose up -d raster-api
```

## Example

List the COGs, then read the metadata of one of them (local stack behind
Caddy; outputs trimmed):

```bash
curl -sk https://localhost/raster-api/collections
# {"collections":[{"id":"argile_fr_siigsol_cog","title":"Argile Fr Siigsol Cog"},
#  {"id":"cec_fr_siigsol_cog","title":"Cec Fr Siigsol Cog"},
#  {"id":"corg_fr_siigsol_cog","title":"Corg Fr Siigsol Cog"}, ...]}

curl -sk "https://localhost/raster-api/cog/info?url=/data/corg_fr_siigsol_cog.tif"
# {
#   "crs": "http://www.opengis.net/def/crs/EPSG/0/32198",
#   "dtype": "float32",
#   "count": 6,
#   "width": 16271,
#   "height": 11370,
#   ...
# }
```

## Key endpoints

| Endpoint | Description |
| --- | --- |
| `GET /cog/info` | COG metadata (bounds, bands, CRS) |
| `GET /cog/viewer` | In-browser COG viewer |
| `GET /cog/tiles/{tileMatrixSetId}/{z}/{x}/{y}` | Slippy map tiles (XYZ) |
| `GET /cog/preview` | Thumbnail image |
| `GET /cog/statistics` | Band statistics |
| `GET /cog/point/{lon},{lat}` | Pixel values at a point |
| `GET /cog/{tileMatrixSetId}/tilejson.json` | TileJSON for web maps |
| `GET /cog/WMTSCapabilities.xml` | OGC WMTS capabilities |
| `GET /collections` | COG files available in the mounted data directory (custom route) |

All `/cog/*` endpoints take a `url` parameter pointing to the COG file. Local
files are addressed by their container path, e.g. `url=/data/<file>.tif`.
There are no WMS or WCS endpoints; the full route list is at `/raster-api/api`.

## Key behaviours

- **On-demand tiling** — tiles are generated dynamically from COG internal overviews; no pre-tiling needed
- **Band selection** — use `bidx` to select one or more bands (e.g. `bidx=1`)
- **Cloud storage** — supports local paths and cloud URIs (`/vsicurl/`, `s3://`, `gs://`) via GDAL
- **Tile matrix sets** — WebMercatorQuad (EPSG:3857, default) and WorldCRS84Quad

## Configuration

| Variable | Description |
| --- | --- |
| `APP_ROOT_PATH` | Public path prefix (`/raster-api`), passed to uvicorn `--root-path` |
| `RASTER_COG_DIR` | Directory listed by `/collections` (default `/data`) |
| `GDAL_CACHEMAX` | GDAL block cache size in MB (`200`) |
| `WEB_CONCURRENCY` | Number of uvicorn workers (`2`) |

## COG requirements

- Must be in Cloud-Optimized GeoTIFF format (internal tiling + overviews)
- STAC metadata is managed separately by `gis-pipeline` and stored in PostGIS
- Recommended compression: DEFLATE or LZW

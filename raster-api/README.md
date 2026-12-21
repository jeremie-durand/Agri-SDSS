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

All `/cog/*` endpoints (and `/stac`, `/mosaicjson`, `/zarr`) take a `url`
parameter naming a file in the COG folder, in one of three forms:

- the container path, `url=/data/<file>.tif`;
- a file URI, `url=file:///data/<file>.tif`;
- the public download URL, `url=<HOST_PROTOCOL>://<HOST_URL>/cog/<file>.tif`, which is
  read from `/data/<file>.tif` without a network request.

`<file>` must end in `.tif` or `.tiff`. Any other value gets a 400, and an
accepted form that names no file in the folder gets a 404. `/stac`,
`/mosaicjson` and `/zarr` stay mounted, but no JSON or Zarr input passes this
rule, so they have nothing to open.
There are no WMS or WCS endpoints; the full route list is at `/raster-api/api`.

## Key behaviours

- **On-demand tiling** — tiles are generated dynamically from COG internal overviews; no pre-tiling needed
- **Band selection** — use `bidx` to select one or more bands (e.g. `bidx=1`)
- **Local GeoTIFFs only** — `url` must name a `.tif`/`.tiff` file in the COG folder; remote URLs and GDAL `/vsi*` paths are refused
- **Tile matrix sets** — WebMercatorQuad (EPSG:3857, default) and WorldCRS84Quad

## Configuration

| Variable | Description |
| --- | --- |
| `APP_ROOT_PATH` | Public path prefix (`/raster-api`), passed to uvicorn `--root-path` |
| `RASTER_COG_DIR` | COG folder: listed by `/collections`, and the only folder `url` may name (default `/data`) |
| `HOST_PROTOCOL`, `HOST_URL` | Public origin; `url` on `HOST_PROTOCOL://HOST_URL/cog/` maps to the COG folder |
| `GDAL_CACHEMAX` | GDAL block cache size in MB (`200`) |
| `WEB_CONCURRENCY` | Number of uvicorn workers (`2`) |

## COG requirements

- Must be in Cloud-Optimized GeoTIFF format (internal tiling + overviews)
- STAC metadata is managed separately by `gis-pipeline` and stored in PostGIS
- Recommended compression: DEFLATE or LZW

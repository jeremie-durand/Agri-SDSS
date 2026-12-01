# Quebec LiDAR Query Specifications

## Overview

The `lidar-fetch` OGC Process fetches LiDAR-derived raster products from the Quebec
MRNF open data portal for a given farm polygon. Tiles covering the farm's bounding box
are downloaded, mosaicked if needed, clipped to the farm extent, converted to Cloud
Optimized GeoTIFF (COG), and published to the STAC catalog.

**Data source:** [Produits dérivés de base du LiDAR — Données Québec](https://www.donneesquebec.ca/recherche/dataset/produits-derives-de-base-du-lidar)
**Publisher:** Ministère des Ressources naturelles et des Forêts (MRNF), Gouvernement du Québec
**License:** [Creative Commons Attribution 4.0 (CC BY 4.0)](https://www.donneesquebec.ca/licence/#cc-by)

---

## Tile Index

The process resolves farm geometries to tile download URLs using the MRNF's publicly
available tile index GeoJSON:

```text
https://diffusion.mffp.gouv.qc.ca/Diffusion/DonneeGratuite/Foret/IMAGERIE/
Produits_derives_LiDAR/Produit_derive_lidar/03-Telechargement/URL_Lidar.geojson
```

- **2,630 tiles** covering the surveyed portions of Quebec
- Each tile is approximately **15 km × 15 km**
- Tile geometries are in **EPSG:4326**
- The index is cached locally at `/tmp/quebec_lidar_tile_index.geojson` (TTL: 24 h)

---

## Product Catalogue

| Product key | MRNF column | Description | Resolution | Unit |
| ------------- | ------------- | ------------- | ----------- | ------ |
| `dtm` | `MNT` | Digital Terrain Model — bare ground elevation | 1 m | metres ASL |
| `chm` | `MHC` | Canopy Height Model — vegetation height (DSM − DTM) | 1 m | metres |
| `hillshade` | `MNT_Ombre` | Shaded relief derived from DTM | 2 m | — |
| `slope` | `Pentes` | Slope gradient derived from DTM | 2 m | percent (rise / run × 100) |
| `aspect` | *(derived)* | Downslope compass bearing, derived locally from DTM via `gdaldem aspect` — not an MRNF product | 1 m | degrees (0=North) |

> **Note:** The MRNF dataset does not include a Digital Surface Model (DSM) or aspect
> raster as standalone products. The CHM implicitly encodes the DSM−DTM difference.
> `aspect` is computed on demand from the fetched DTM; requesting it also fetches DTM
> internally even if `dtm` is not itself in `products`.
>
> **Slope is in percent, not degrees.** MRNF's `Pentes` raster stores rise / run × 100,
> so values above 90 are real steep slopes (100 % = 45°, 155 % ≈ 57°), not errors. Do not
> clip the raster to [0, 90].

### Resampling

Every product is clipped with nearest-neighbour resampling (`gdalwarp -r near`) and its
COG overviews are built with `OVERVIEW_RESAMPLING=NEAREST`. `gdalwarp -of COG` otherwise
defaults to cubic for both, which overshoots at sharp edges: it produced negative
slopes and aspect overviews outside 0–360°. Pixel values in a COG are therefore always
values from the MRNF source (or, for aspect, from `gdaldem`).

### Statistics

The STAC band `statistics.mean` of `dtm`, `chm`, and `hillshade` is a **bounding-box
mean** (the COG's full extent, i.e. the farm's rectangular bounding box). For `slope`
and `aspect` it is computed over the **exact farm polygon** (pixels outside the
polygon, and nodata pixels, are excluded): the plain mean percent for `slope`, and a
circular mean in degrees (vector average, since aspect wraps at 360/0 degrees) for
`aspect`. The top-level `slope` and `aspect` summaries carry `mean_percent` and
`mean_degrees`. `slope`'s `mean_degrees` is the average of the per-pixel conversion
(`degrees(atan(percent / 100))`), not a conversion of the mean percent value.

### Agricultural relevance

| Product | Precision agriculture use case |
| --------- | ------------------------------- |
| `dtm` | Drainage modelling, water flow, soil depth proxies |
| `chm` | Crop height monitoring, hedgerow/windbreak mapping |
| `hillshade` | Visual interpretation, slope aspect proxy |
| `slope` | Erosion risk, tillage constraints, equipment access |
| `aspect` | Solar exposure, frost-pocket risk, crop/orientation planning |

---

## Process Inputs

| Input | Type | Required | Default | Description |
| ------- | ------ | ---------- | --------- | ------------- |
| `farm_id` | integer | one of | — | PostGIS row ID; queries `FARM_TABLE_NAME` |
| `farm_geometry` | GeoJSON | one of | — | Polygon or MultiPolygon in EPSG:4326 |
| `products` | array of strings | no | dtm, chm, hillshade, slope | Subset of `["dtm","chm","hillshade","slope","aspect"]`. Requesting `aspect` also fetches `dtm` internally. |

Exactly one of `farm_id` or `farm_geometry` must be provided.

**Area limit:** 200 km². Requests exceeding this threshold return a `ProcessorExecuteError`.

**Time limit:** 570 s for all GDAL work of one request, below gunicorn's 600 s worker
timeout. When it runs out, the running `gdalwarp`/`gdaldem` is killed, nothing is cached or
published for that product, and the process returns a `ProcessorExecuteError` asking for a
smaller area or fewer products. COGs are written under a `.tif.partial` name and renamed only
once complete, so an interrupted run never leaves a cached COG behind.

**Concurrent runs:** each COG is built under an exclusive lock on `<cog>.tif.lock`. When two
runs need the same missing COG at once (a sync request and an async job, or two
`process-worker` replicas), one builds it and the other waits, then reuses it. Builds of
different COGs never wait for each other. A killed run releases its lock, and the next run
rebuilds the COG. The empty `.lock` files stay beside the COGs; remove one together with its
COG, and only when no run is building that COG. The lock holds between processes on one
host only, not across hosts or on NFS.

---

## Process Outputs

```json
{
  "stac_items": [
    "lidar_dtm_farm_4_abc123",
    "lidar_slope_farm_4_def456",
    "lidar_aspect_farm_4_ghi789"
  ],
  "assets": {
    "dtm": {
      "href": "https://<host>/cog/lidar_dtm_farm_4_abc123.tif",
      "type": "image/tiff; application=geotiff; profile=cloud-optimized",
      "title": "Digital Terrain Model (DTM)",
      "roles": ["data"],
      "bands": [{ "nodata": -9999, "data_type": "float32", "unit": "m", "statistics": { "mean": 312.4 } }]
    },
    "slope": {
      "href": "https://<host>/cog/lidar_slope_farm_4_def456.tif",
      "type": "image/tiff; application=geotiff; profile=cloud-optimized",
      "title": "Slope (percent)",
      "roles": ["data"],
      "bands": [{ "nodata": -9999, "data_type": "float32", "unit": "%", "statistics": { "mean": 7.3 } }]
    },
    "aspect": {
      "href": "https://<host>/cog/lidar_aspect_farm_4_ghi789.tif",
      "type": "image/tiff; application=geotiff; profile=cloud-optimized",
      "title": "Aspect (compass bearing, degrees)",
      "roles": ["data"],
      "bands": [{ "nodata": -9999, "data_type": "float32", "unit": "deg", "statistics": { "mean": 187.5 } }]
    }
  },
  "bbox": [-72.05, 45.30, -71.95, 45.40],
  "products": ["dtm", "slope", "aspect"],
  "slope": { "mean_degrees": 4.2, "mean_percent": 7.3 },
  "aspect": { "mean_degrees": 187.5 }
}
```

`assets.<product>.href` is the public download URL (`https://<host>/cog/<file>.tif`,
byte-range capable, so GDAL `/vsicurl` and rasterio read only the blocks they need).
The `/data/<file>.tif` path that appears in the `url=` parameter of preview and TileJSON
links is raster-api's internal container path and is not downloadable (404).

---

## COG Output Specifications

| Setting | Value |
| --------- | ------- |
| Format | Cloud Optimized GeoTIFF (`-of COG`) |
| Compression | DEFLATE |
| Block size | 512 × 512 px |
| Overviews | AUTO |
| CRS | EPSG:4326 |
| Nodata | −9999 |
| Clipping | Farm bounding box (`-te` passed to `gdalwarp`) |

---

## STAC Collection

- **Collection ID:** `lidar_quebec`
- **STAC version:** 1.1.0
- **Extensions:** `projection/v2.0.0`
- **Spatial extent:** Quebec province (−79.75, 41.75, −56.0, 63.0)
- **Temporal extent:** 2015-01-01 / open

One STAC item is published per product per request. Re-running the process for the
same farm updates the existing STAC items (HTTP PUT on 409 Conflict). With
`STAC_PUBLISH_ENABLED=false` nothing is published: `stac_items` still lists the
item ids, and the COGs are written to `LIDAR_OUTPUT_DIR` as usual.

### STAC item properties

| Property | Value |
| ---------- | ------- |
| `platform` | `lidar-mrnf` |
| `instruments` | `["lidar"]` |
| `agri_sdss:product` | product key (e.g. `dtm`) |
| `agri_sdss:source` | `MRNF Quebec open data` |
| `proj:code` | `EPSG:4326` |

---

## Accessing Results

### STAC API

Every API is reached through the single public origin, never at a host port. Against a
local deployment add `-k` (`curl -k https://localhost/...`) — the certificate is self-signed.

```bash
# List all LiDAR items
curl https://<host>/stac-api/collections/lidar_quebec/items

# Get a specific item
curl https://<host>/stac-api/collections/lidar_quebec/items/lidar_dtm_farm_4_abc123
```

### Raster API

LiDAR COGs are registered as STAC assets and can be served as map tiles or inspected via the raster-api:

```bash
# Tile endpoint (use in Leaflet/MapLibre as XYZ source)
https://<host>/raster-api/cog/tiles/WebMercatorQuad/{z}/{x}/{y}?url=<cog_asset_href>

# File info (band count, CRS, nodata, bounds)
curl "https://<host>/raster-api/cog/info?url=<cog_asset_href>"

# Band statistics (min, max, mean, std)
curl "https://<host>/raster-api/cog/statistics?url=<cog_asset_href>"
```

---

## Coverage

Not all of Quebec has been surveyed. The process raises `ProcessorExecuteError` with
message `"No LiDAR tiles found for the supplied geometry"` when the farm falls outside
the surveyed area. Coverage can be inspected visually at:
<https://lidar-telechargement.portailcartographique.gouv.qc.ca/>

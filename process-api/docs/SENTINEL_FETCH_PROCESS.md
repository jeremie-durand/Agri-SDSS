# Sentinel-2 Earth Observation — Query Specifications

Process: `POST /processes/sentinel-fetch/execution`

Fetches Sentinel-2 L2A imagery from the Copernicus Data Space (openEO backend) for a
farm area, computes vegetation indices, stores results as Cloud Optimized GeoTIFFs (COGs),
and publishes metadata to the STAC catalog.

**Implementation:** [eo_sentinel_fetch.py](../processes/eo_sentinel_fetch.py)

---

## Setup

**Authentication required.** Follow [OPENEO_SETUP.md](OPENEO_SETUP.md) to obtain a token.

```bash
# After setting OPENEO_REFRESH_TOKEN in .env:
docker compose build process-api
docker compose up -d process-api
```

The token expires ~30 days — regenerate with `scripts/get_openeo_token.sh`.

---

## Output products

| `output_products` value | Description | Bands used | Output range |
| --- | --- | --- | --- |
| `ndvi` | Normalized Difference Vegetation Index | B08 (NIR), B04 (Red) | −1 to 1 |
| `evi` | Enhanced Vegetation Index | B08 (NIR), B04 (Red), B02 (Blue) | typically 0 to 1 |
| `savi` | Soil Adjusted Vegetation Index | B08 (NIR), B04 (Red) | typically 0 to 1 |
| `true_color` | RGB composite | B04 (Red), B03 (Green), B02 (Blue) | reflectance |
| `raw_bands` | All bands unprocessed | B02, B03, B04, B08 | reflectance |

Multiple products can be requested in a single call.

### Index formulas

```text
NDVI = (NIR - Red) / (NIR + Red)

EVI  = 2.5 × (NIR - Red) / (NIR + 6×Red - 7.5×Blue + 1)

SAVI = 1.5 × (NIR - Red) / (NIR + Red + 0.5)
```

---

## Location

Exactly one of `farm_id` or `farm_geometry` must be provided — not both.

| Field | Type | Description |
| --- | --- | --- |
| `farm_id` | integer | PostGIS primary key — geometry is looked up from the table set in `FARM_TABLE_NAME` (`.env`) |
| `farm_geometry` | object | GeoJSON Polygon or MultiPolygon in EPSG:4326 |

### BDPPAD parcels only

openEO runs at Copernicus, outside Agri-SDSS, so the outline (`farm_geometry`,
or the farm geometry looked up for `farm_id`) is accepted only when it matches
one public BDPPAD parcel, with the same rule as `vegetation-indices` (see
[BDPPAD parcels only](VEGETATION_INDICES_SPECS.md#bdppad-parcels-only)). The
stored parcel then replaces the outline for the openEO extent and mask, the
output file name and the published STAC item. Products are named
`geom_<8 hex>`, a hash of the parcel's bounds at 4 decimals, for `farm_id` too,
so a parcel gets the same files whichever input names it. Any other outline fails with
`Only BDPPAD parcels can be sent to external providers: …` before openEO is
contacted; an unreachable PostGIS fails with
`The parcel could not be checked against BDPPAD; try again later.`

---

## Parameters

| Parameter | Type | Required | Default | Constraints |
| --- | --- | --- | --- | --- |
| `farm_id` | integer | one of the two | — | PostGIS PK |
| `farm_geometry` | object | one of the two | — | GeoJSON Polygon / MultiPolygon |
| `temporal_extent` | array | yes | — | `["YYYY-MM-DD", "YYYY-MM-DD"]` |
| `output_products` | array | yes | — | ≥ 1 value from the products table |
| `aggregation_method` | string | no | `median` | `median` `mean` `min` `max` |
| `cloud_cover_max` | number | no | `20` | 0–100 (%) |
| `cloud_mask` | boolean | no | `true` | per-pixel cloud and shadow mask (below) |

### Cloud filtering

Two filters apply, in this order:

1. **Scene level:** scenes whose STAC `eo:cloud_cover` exceeds `cloud_cover_max`
   are not loaded.
2. **Pixel level** (`cloud_mask`, on by default): inside each retained scene,
   pixels whose Scene Classification Layer (`SCL`) class is 3 (cloud shadow),
   8 (cloud, medium probability), 9 (cloud, high probability) or 10 (thin
   cirrus) are masked before temporal compositing, so the reducer ignores them.
   Class 7 (unclassified) is kept, because it is often valid bare soil or
   vegetation. The mask is not dilated.

The mask is built on the raw `SCL` codes, before the reflectance scale factor,
and the `SCL` band is dropped from the products. Masked products are cached and
published under names ending in `_scl` (for example
`sentinel2_geom_1a2b3c4d_scl_ndvi_2024-06-01_2024-08-31.tif`), so a COG computed
without the mask is never served for a masked request; `cloud_mask: false`
keeps the original names. Each published STAC item records both filters in its
properties (`agri_sdss:cloud_cover_max`, `agri_sdss:cloud_mask`,
`agri_sdss:scl_masked_classes`); the SOM form only reuses items where
`agri_sdss:cloud_mask` is `true`. The item is a composite of many scenes, so it
carries no `eo:cloud_cover`: the threshold is not a measured cloud cover.

A cached COG is reused whenever its file exists, so each one is written under a
`.tif.partial` name and renamed only once `gdalwarp` succeeds: an interrupted
or failed conversion never leaves a truncated COG to be served on the next call.

Each product COG is built under an exclusive lock on `<cog>.tif.lock`, held from
the cache check through the openEO batch job, the download and the conversion.
When two runs need the same missing product at once (a sync request and an
async job, or two `process-worker` replicas), only one openEO batch job runs:
the other run waits, then reuses the COG. Different products never wait for
each other, and a killed run releases its lock. The empty `.lock` files stay
beside the COGs; remove one together with its COG, and only when no run is
building that COG. The lock holds between processes on one host only.

---

## Examples

All services are reached through the single public origin, never at a host port.
Against a local deployment add `-k` (`curl -k https://localhost/...`) because the
certificate is self-signed.

### NDVI + true color, summer composite (farm by ID)

```bash
curl -s -X POST https://<host>/process-api/processes/sentinel-fetch/execution \
  -H "Content-Type: application/json" \
  -d '{
    "inputs": {
      "farm_id": 4,
      "temporal_extent": ["2024-06-01", "2024-08-31"],
      "output_products": ["ndvi", "true_color"],
      "aggregation_method": "median",
      "cloud_cover_max": 20
    }
  }' | python3 -m json.tool
```

### All vegetation indices, strict cloud filter

```bash
curl -s -X POST https://<host>/process-api/processes/sentinel-fetch/execution \
  -H "Content-Type: application/json" \
  -d '{
    "inputs": {
      "farm_id": 75,
      "temporal_extent": ["2024-06-01", "2024-08-31"],
      "output_products": ["ndvi", "evi", "savi"],
      "aggregation_method": "max",
      "cloud_cover_max": 15
    }
  }' | python3 -m json.tool
```

### Max-NDVI growing season (peak greenness)

```bash
curl -s -X POST https://<host>/process-api/processes/sentinel-fetch/execution \
  -H "Content-Type: application/json" \
  -d '{
    "inputs": {
      "farm_id": 27,
      "temporal_extent": ["2024-05-01", "2024-09-30"],
      "output_products": ["ndvi"],
      "aggregation_method": "max",
      "cloud_cover_max": 20
    }
  }' | python3 -m json.tool
```

### Raw bands via explicit polygon geometry

`farm_geometry` must be a BDPPAD parcel outline, for example one fetched from
`/vector-api/parquet/collections/bdppad_demo_an_2025/items`; the rectangle
below only shows the shape of the request and is refused.

```bash
curl -s -X POST https://<host>/process-api/processes/sentinel-fetch/execution \
  -H "Content-Type: application/json" \
  -d '{
    "inputs": {
      "farm_geometry": {
        "type": "Polygon",
        "coordinates": [[
          [-71.5, 45.5], [-71.4, 45.5], [-71.4, 45.6],
          [-71.5, 45.6], [-71.5, 45.5]
        ]]
      },
      "temporal_extent": ["2024-07-01", "2024-07-31"],
      "output_products": ["ndvi", "evi", "true_color"],
      "aggregation_method": "median",
      "cloud_cover_max": 15
    }
  }' | python3 -m json.tool
```

---

## Response

```json
{
  "id": "result",
  "value": {
    "stac_item_id": "sentinel2_geom_1a2b3c4d_2024-06-01_2024-08-31",
    "stac_item": {
      "type": "Feature",
      "id": "sentinel2_geom_1a2b3c4d_2024-06-01_2024-08-31",
      "assets": {
        "ndvi": {"href": "https://<host>/cog/sentinel2_geom_1a2b3c4d_ndvi_2024-06-01_2024-08-31.tif"},
        "ndvi_preview": {"href": "https://<host>/raster-api/cog/preview.png?url=/data/sentinel2_geom_1a2b3c4d_ndvi_2024-06-01_2024-08-31.tif&rescale=0,1"},
        "ndvi_tilejson": {"href": "https://<host>/raster-api/cog/WebMercatorQuad/tilejson.json?url=/data/sentinel2_geom_1a2b3c4d_ndvi_2024-06-01_2024-08-31.tif&rescale=0,1"}
      }
    },
    "assets": {
      "ndvi": "https://<host>/cog/sentinel2_geom_1a2b3c4d_ndvi_2024-06-01_2024-08-31.tif",
      "true_color": "https://<host>/cog/sentinel2_geom_1a2b3c4d_true_color_2024-06-01_2024-08-31.tif"
    },
    "preview_url": "https://<host>/raster-api/cog/preview.png?url=/data/sentinel2_geom_1a2b3c4d_ndvi_2024-06-01_2024-08-31.tif&rescale=0,1",
    "bbox": [-71.5, 45.5, -71.4, 45.6],
    "temporal_extent": ["2024-06-01", "2024-08-31"],
    "area_km2": 98.5
  }
}
```

`stac_item` is abridged above: it is the whole item, with every product asset
and its `<product>_preview` / `<product>_tilejson` pair, returned even when it
was not published. `assets` maps each product to the public URL of its COG.

---

## Data storage

| Location | Content |
| --- | --- |
| `SENTINEL_OUTPUT_DIR` (default `/data`, the host's `data/output/raster_cog/`) | COG files, and a `<stac_item_id>.stac.json` marker per published item |
| `pgstac.collections` → `sentinel2_eo_products` | STAC metadata, unless `STAC_PUBLISH_ENABLED=false` |

### Viewing results

```bash
# TiTiler preview
https://<host>/raster-api/cog/preview.png?url=/data/{filename}&rescale=0,1

# STAC Browser
https://<host>/stac/
```

---

## Caveats

| Item | Detail |
| --- | --- |
| Auth token | `OPENEO_REFRESH_TOKEN` expires ~30 days. Regenerate with `scripts/get_openeo_token.sh`. |
| Sentinel-2 archive | Data starts June 2015. Requests before 2015-06-01 return no data. |
| Revisit time | ~5-day revisit. Periods shorter than 10 days may have very few or no cloud-free scenes. |
| Cloud cover | Low `cloud_cover_max` on a short period may return no valid scenes. Widen the window or raise the threshold. |
| Cloud mask | With `cloud_mask` on, a pixel covered by cloud or shadow on every retained date has no value and appears as nodata in the composite. |
| Aggregation | `median` is recommended for vegetation indices — suppresses cloud edge artifacts better than `mean`. |
| Processing time | Fetching and processing is slow (minutes for large areas). Prefer farm-scale polygons over large bboxes. |

---

## References

- [openEO Documentation](https://openeo.org/documentation/1.0/)
- [Copernicus Data Space](https://dataspace.copernicus.eu)
- [OPENEO_SETUP.md](OPENEO_SETUP.md)

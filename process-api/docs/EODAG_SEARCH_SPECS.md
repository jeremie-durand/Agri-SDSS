# EODAG Product Search — Query Specifications

Process: `POST /processes/eodag-search/execution`

Searches Earth observation products through [EODAG](https://eodag.readthedocs.io/)
on one provider whose search needs no account. Returns a GeoJSON
**FeatureCollection** with one Feature per product.

The process only searches. It downloads nothing, and it computes nothing:
NDVI tiles are rendered by Microsoft Planetary Computer, not by Agri-SDSS.
To produce vegetation-index COGs stored in the platform, use
[`sentinel-fetch`](SENTINEL_FETCH_PROCESS.md).

**Implementation:** [eodag_search.py](../processes/eodag_search.py) and
[eodag_backend/](../processes/eodag_backend/). `EodagBackend.search_products()`
returns the raw EODAG products, with the same error mapping, for backends that
need properties the curated Features leave out.

---

## Providers

| `provider` | Search | Typical speed | Extras in the result |
| --- | --- | --- | --- |
| `planetary_computer` *(default)* | Microsoft Planetary Computer STAC | ~2 s | `quicklook`, `stac_item`, `ndvi_tilejson` (Sentinel-2 L2A) |
| `cop_dataspace` | Copernicus Data Space Ecosystem | ~15 s | `quicklook`, `download_link` |
| `earth_search` | Element 84 Earth Search | — | whatever the provider returns |

Any other provider is rejected before a request is sent, with a message
listing the allowed ones. Providers whose search needs credentials are not
allowed, and no `EODAG__*` credential is configured.

A `cop_dataspace` `download_link` needs the user's own Copernicus account.
Agri-SDSS does not follow it.

Sentinel products are under the
[Copernicus Sentinel licence](https://sentinels.copernicus.eu/documents/247904/690755/Sentinel_Data_Legal_Notice).
Other collections carry their provider's licence (for example USGS terms for
Landsat).

---

## Collections

`collection` is any EODAG collection id (default `S2_MSI_L2A`), for example
`S2_MSI_L1C`, `S1_SAR_GRD` or `LANDSAT_C2L2`. Not every provider offers every
collection. EODAG 4.12, for instance, does not map `S2_MSI_L2A` on
`earth_search`. Such a request fails with
`Collection <collection> is not available on <provider>.`

---

## Parameters

| Parameter | Type | Required | Default | Constraints |
| --- | --- | --- | --- | --- |
| `location_type` | string | yes | — | `farm_id` `point` `bbox` `polygon` |
| `farm_id` / `point` / `bbox` / `polygon` | — | the one `location_type` names | — | see [Location types](#location-types) |
| `provider` | string | no | `planetary_computer` | one of the providers above |
| `collection` | string | no | `S2_MSI_L2A` | `^[A-Za-z0-9_.-]{1,64}$` |
| `start_date` | string | yes | — | `YYYY-MM-DD`, ≤ `end_date` |
| `end_date` | string | yes | — | `YYYY-MM-DD`, inclusive |
| `cloud_cover_max` | number | no | — | 0–100 (%); products above it are dropped |
| `limit` | integer | no | `10` | 1–50; first page only, no paging |

### Location types

| `location_type` | Required field | Searched geometry |
| --- | --- | --- |
| `"farm_id"` | `farm_id` | the stored BDPPAD parcel matching the farm geometry from `FARM_TABLE_NAME` |
| `"point"` | `point` (`[lon, lat]`) | the point |
| `"bbox"` | `bbox` (`[minx, miny, maxx, maxy]`) | the box |
| `"polygon"` | `polygon` (GeoJSON Polygon) | the stored BDPPAD parcel matching the polygon |

All coordinates are EPSG:4326. Products whose footprint intersects the
geometry are returned. Fields that do not match `location_type` are ignored.

The search geometry is sent to the provider, outside Agri-SDSS, so an outline
(`polygon`, or the farm geometry of `farm_id`) is accepted only when it matches
one public BDPPAD parcel, with the same rule as `vegetation-indices` (see
[BDPPAD parcels only](VEGETATION_INDICES_SPECS.md#bdppad-parcels-only)). The
stored parcel and its bounding box replace the outline before anything is sent,
and before the result cache is consulted. `point` and `bbox` are sent as given.

---

## Output

```json
{
  "type": "FeatureCollection",
  "features": [
    {
      "type": "Feature",
      "id": "S2C_MSIL2A_20250730T153831_R011_T18TYR_20250730T210001",
      "geometry": { "type": "Polygon", "coordinates": [[...]] },
      "properties": {
        "provider": "planetary_computer",
        "collection": "S2_MSI_L2A",
        "datetime": "2025-07-30T15:38:31.025000Z",
        "cloud_cover": 12.5,
        "quicklook": "https://planetarycomputer.microsoft.com/...preview.png",
        "stac_item": "https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/...",
        "ndvi_tilejson": "https://planetarycomputer.microsoft.com/api/data/v1/item/tilejson.json?collection=sentinel-2-l2a&item=...&expression=%28%28B08-1000%29-%28B04-1000%29%29%2F%28%28B08-1000%29%2B%28B04-1000%29%29&asset_as_band=true&rescale=-1%2C1&colormap_name=rdylgn"
      }
    }
  ]
}
```

| Property | Always | Source |
| --- | --- | --- |
| `provider`, `collection` | yes | the request |
| `datetime` | yes (may be `null`) | acquisition time |
| `cloud_cover` | yes (may be `null`) | `eo:cloud_cover` |
| `quicklook` | when supplied | provider quicklook, or the `preview.png` asset |
| `download_link` | when supplied | provider download link |
| `stac_item` | when supplied | absolute STAC `self` link |
| `ndvi_tilejson` | `planetary_computer` + `S2_MSI_L2A` only | built from the item id, processing baseline and datetime |

Other provider-specific properties are not returned. An empty search returns
`"features": []`.

### NDVI tiles

`ndvi_tilejson` points to the Planetary Computer data API, which renders
NDVI with the `rdylgn` colour map over `[-1, 1]`. For processing baseline
04.00 or later the expression removes the +1000 DN L2A offset,
`((B08-1000)-(B04-1000))/((B08-1000)+(B04-1000))`; older scenes use
`(B08-B04)/(B08+B04)`. The rule is the one of
[vegetation-indices](VEGETATION_INDICES_SPECS.md#reflectance-offset), from
`vegetation_index_utils.py`. A product with neither a baseline nor a datetime
gets no `ndvi_tilejson`. The
browser loads the tiles directly from Microsoft. Caddy's CSP already allows
`img-src https:` and `connect-src https://planetarycomputer.microsoft.com`.
The link depends on that external service staying up and keeping its query
format. If it does not, the search itself still works.

---

## Errors

All messages are translated (French by default, `lang=en` for English).

| Situation | Message |
| --- | --- |
| Invalid input (dates reversed, `limit` out of range, unknown field value) | `Invalid inputs: …` |
| Provider outside the allow-list | `Invalid inputs: provider: … Provider 'x' is not allowed. Allowed: …` |
| Collection not offered by the provider | `Collection <c> is not available on <p>.` |
| Provider unreachable, timeout, quota, HTTP error | `Provider <p> could not be searched.` |
| `polygon` or farm outline that matches no BDPPAD parcel | `Only BDPPAD parcels can be sent to external providers: …` |
| PostGIS unreachable during the parcel check | `The parcel could not be checked against BDPPAD; try again later.` |

A provider failure is never returned as an empty result. Its cause is logged
in English.

---

## Execution

`jobControlOptions` is `["sync-execute", "async-execute"]`. Send
`Prefer: respond-async` for slow providers (`cop_dataspace`) so the search
runs on `process-worker` rather than holding the single gunicorn worker. The
chatbot always does. Identical searches are cached for 15 minutes in the
process that ran them, so the cache only serves repeated sync requests: each
async job runs in a fresh child process and always queries the provider.

EODAG writes its runtime configuration to `EODAG_CFG_DIR` (`/tmp/eodag`, set
in the Dockerfile), because the image user has no home directory.

---

## Example

```bash
curl -X POST 'http://process-api:5000/processes/eodag-search/execution?lang=en' \
  -H 'Content-Type: application/json' \
  -d '{"inputs": {"location_type": "bbox", "bbox": [-72.1, 45.3, -72.0, 45.4],
       "start_date": "2025-07-01", "end_date": "2025-07-31",
       "cloud_cover_max": 20, "limit": 3}}'
```

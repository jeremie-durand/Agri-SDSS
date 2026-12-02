# vegetation-indices — parcel vegetation index series

Computes a vegetation index (NDVI for now) over one parcel for each clear
Sentinel-2 L2A scene of a date range. Scenes are found on Microsoft
Planetary Computer through EODAG, and the statistics and images are computed
by the [Planetary Computer data API](https://planetarycomputer.microsoft.com/api/data/v1/docs).
Agri-SDSS downloads no imagery and computes no raster.

The home map's SOM modal uses it in its "Vegetation properties" tab.

**Implementation:** [vegetation_indices.py](../processes/vegetation_indices.py)
and [vegetation_backend/](../processes/vegetation_backend/), which searches
through `EodagBackend.search_products()` of
[eodag_backend/](../processes/eodag_backend/).

---

## Inputs

| Input | Type | Default | Rule |
| --- | --- | --- | --- |
| `polygon` | GeoJSON Polygon or MultiPolygon, EPSG:4326 | required | Valid geometry, geodesic area ≤ 10 km², outline of one BDPPAD parcel (see below) |
| `start_date` | `YYYY-MM-DD` | required | ≤ `end_date` |
| `end_date` | `YYYY-MM-DD` | required | At most 366 days after `start_date` |
| `index` | string | `ndvi` | One of the registered indices: `ndvi` |
| `max_cloud_pct` | number 0–100 | `10` | Highest unusable share of the parcel's pixels for a kept scene |

Invalid inputs fail with a translated message (French by default).

### BDPPAD parcels only

The parcel outline is sent to Microsoft Planetary Computer, outside
Agri-SDSS, so only public BDPPAD parcels (CC BY 4.0) are accepted. Before any provider is
contacted, [vegetation_backend/parcels.py](../processes/vegetation_backend/parcels.py)
looks for a parcel in every PostGIS table `public.bdppad*` whose overlap with
the polygon covers at least 98 % of their union. The ratio absorbs coordinate
rounding (vector-api serves 6 decimals), and refuses part of a parcel or a
rectangle drawn over several.

On a match, the process sends the **stored** parcel geometry (the best match,
in EPSG:4326) to Planetary Computer, never the caller's polygon. The ratio
alone would accept a parcel carrying a small extra part or a hole that traces
a private field; replacing the polygon guarantees that only BDPPAD geometry
leaves Agri-SDSS.

- No match, or no `bdppad*` table: the process fails with a translated
  message naming BDPPAD parcels.
- PostGIS unreachable: the process fails with a translated "try again later"
  message. It never falls back to sending the polygon.
- The check runs for sync and async executions alike, so the process now
  depends on the database even when run synchronously.
- BDPPAD years served only as GeoParquet, without a PostGIS table, are
  refused.

## How a series is computed

1. EODAG searches `S2_MSI_L2A` on `planetary_computer` over the parcel, with a
   tile cloud cover of at most 80 %, asking for 51 products. At most 50 are
   processed. A 51st sets `truncated: true`; Planetary Computer returns the
   newest scenes first.
2. For each scene, one `POST /item/statistics` call computes the index and the
   scene classification (`SCL`) together:
   `expression=<index>;SCL&asset_as_band=true&histogram_bins=12&histogram_range=0,12`,
   with the parcel as a GeoJSON Feature body. The SCL histogram then counts the
   pixels of each class from 0 to 11. Four calls run in parallel.
3. The unusable share is the parcel's pixels in SCL classes 0 (no data),
   1 (saturated), 3 (cloud shadow), 8 and 9 (cloud, medium and high
   probability), 10 (thin cirrus) and 11 (snow), plus the pixels the scene
   does not cover at all, over the parcel's expected number of 10 m pixels
   (geodesic area / 100 m²). A scene is kept when that share is at most
   `max_cloud_pct`. Clear scenes read about 1 %, from the gap between the
   geodesic area and the image grid.
4. When several kept scenes share a UTC acquisition date (tile overlaps), only
   the one with the lowest unusable share is listed.

Statistics include the parcel's pixels that are unusable but below the
threshold: up to `max_cloud_pct` % of them.

### Reflectance offset

Since processing baseline 04.00 (January 2022), Sentinel-2 L2A bands carry a
+1000 DN offset that Planetary Computer serves uncorrected. For a scene with a
baseline of 04.00 or later, every band in the index expression is replaced by
itself minus 1000. NDVI becomes
`((B08-1000)-(B04-1000))/((B08-1000)+(B04-1000))`. Older scenes use
`(B08-B04)/(B08+B04)`. A scene without a readable `s2:processing_baseline`
counts as 04.00 or later when acquired on or after 2022-01-25. Without the
correction, NDVI reads low: 0.19 instead of 0.35 on a test field
(2026-12-01).

## Output

`application/json`:

```json
{
  "index": "ndvi",
  "start_date": "2025-04-01",
  "end_date": "2025-10-31",
  "max_cloud_pct": 10,
  "bbox": [-71.95, 45.4, -71.94, 45.407],
  "truncated": false,
  "skipped": {"cloudy": 24, "duplicate_date": 0, "failed": 3},
  "scenes": [
    {
      "date": "2025-07-15",
      "datetime": "2025-07-15T15:38:19.024000Z",
      "item_id": "S2B_MSIL2A_20250715T153819_R011_T18TYR_…",
      "processing_baseline": 5.11,
      "mean": 0.4294, "median": 0.4327, "min": -0.0366, "max": 0.896,
      "unusable_pct": 0.8,
      "image_url": "https://planetarycomputer.microsoft.com/api/data/v1/item/feature.png?…"
    }
  ]
}
```

- `scenes` is sorted by date. `processing_baseline` is `null` when the
  metadata has none.
- `image_url` renders the scene's corrected index, rescaled from -1 to 1 with
  the `rdylgn` colormap, in EPSG:4326. POST the parcel to it as a GeoJSON
  Feature (`{"type": "Feature", "properties": {}, "geometry": …}`) to get a
  PNG covering `bbox` that is transparent outside the parcel. The process
  never fetches the image itself; the map does, from the browser.

## Limits and failures

- **Scene failures.** A scene whose statistics call fails is skipped and
  counted in `skipped.failed`: some scenes answer `500` every time, for
  example where the parcel lies in the swath's no-data area. A `429`, `502`,
  `503` or `504` is retried once, after `Retry-After`, capped at 5 s. The
  process fails, with a translated message, only when every processed scene
  failed. A search failure fails with the EODAG provider message.
- **Series deadline.** A series stops waiting after 120 s, and the scenes not
  done by then count as failed. The deadline bounds the response, not the
  worker's busy time: requests already in flight may run until their own
  timeout (10 s connect, 60 s read) before the worker process exits.
- **Speed.** About 0.3 s per scene, search included: a 7-month season
  (46 scenes) took 14 s on 2026-12-01.

## Execution and caching

- The process accepts `Prefer: respond-async` and runs as a job on
  `process-worker`. The map's "Vegetation properties" tab always runs it
  this way, with `max_cloud_pct` set explicitly by `VEG_MAX_CLOUD_PCT` in
  `vegetation.js`, the value its source line shows.
- Results are kept in an in-process cache for 15 minutes, keyed on the inputs
  and the parcel. Only sync executions benefit, because each async job runs in
  a fresh child process. A result with a failed scene is not cached, so a
  parcel with a permanently failing scene is recomputed every time.

## Example

Fetch the outline of a BDPPAD parcel from vector-api, then send it:

```bash
POLYGON=$(curl -sk "https://localhost/vector-api/parquet/collections/bdppad_demo_an_2025/items?bbox=-72.7539,45.7992,-72.7506,45.8015&limit=1&f=json" \
  | jq -c '.features[0].geometry')
curl -sk -X POST https://localhost/process-api/processes/vegetation-indices/execution \
  -H "Content-Type: application/json" \
  -d "{\"inputs\": {\"polygon\": $POLYGON, \"start_date\": \"2025-04-01\", \"end_date\": \"2025-10-31\"}}"
```

A rectangle or any other polygon that is not a BDPPAD parcel is refused.

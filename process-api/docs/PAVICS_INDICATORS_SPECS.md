# PAVICS Indicators — Query Specifications

`pavics-indicators` computes an agro-climate indicator for a location, a
dataset and a period with **Finch**, the xclim WPS service that PAVICS
(Ouranos) runs next to its THREDDS data. process-api chains the Finch steps
over WPS 1.0 and returns a GeoJSON Feature with one value per period, the
units and the provenance of every remote step. No credentials are needed.

| Process | Endpoint | Purpose |
| --- | --- | --- |
| `pavics-indicators` | `POST /processes/pavics-indicators/execution` | xclim agro indicators computed remotely by Finch |

The locally computed indicators (`climate-indicators`) and the PAVICS
timeseries are in [CLIMATE_WEATHER_SPECS.md](CLIMATE_WEATHER_SPECS.md).

> **Experimental: live run pending.** The process is covered by mocked tests
> only, and its description says so. The end-to-end run on PAVICS Finch, the
> CSV layout of `average_polygon` and rotated-pole outputs, and the units
> listed below are still to be confirmed by a live run. Until then the map's
> growing degree days button discards a missing Finch total or one outside
> 500–4000 °C·d and uses `climate-indicators` instead.

---

## Execution mode

A run takes from tens of seconds to minutes (each Finch step took 4.7–7.1 s
for a point on ERA5-Land, two years, on 2026-11-20). The process declares
`sync-execute` and `async-execute`; use async so the run happens in
`process-worker` instead of holding the single gunicorn worker:

```bash
curl -s -X POST https://<host>/process-api/processes/pavics-indicators/execution \
  -H "Content-Type: application/json" \
  -H "Prefer: respond-async" \
  -d '{
    "inputs": {
      "location_type": "point",
      "point": [-71.9, 45.4],
      "dataset": "era5_land",
      "indicator": "growing_degree_days",
      "start_date": "2020-01-01",
      "end_date": "2022-12-31"
    }
  }'
```

---

## Parameters

| Parameter | Type | Required | Constraints |
| --- | --- | --- | --- |
| `location_type` | string | yes | `farm_id` `point` `bbox` `polygon` |
| `farm_id` / `point` / `bbox` / `polygon` | — | per `location_type` | as in the other PAVICS processes; EPSG:4326 |
| `dataset` | string | yes | see [Datasets](#datasets) |
| `indicator` | string | yes | see [Indicators](#indicators) |
| `start_date` | string | yes | `YYYY-MM-DD`, inside the dataset range |
| `end_date` | string | yes | `YYYY-MM-DD`, ≥ `start_date`, inside the dataset range |
| `scenario` | string | CMIP6 only | `ssp245` `ssp370` `ssp585` |
| `model` | string | CMIP6 only | a model of `cmip6_espo_g6_r2` |
| `thresh` | number | no | in the indicator's threshold unit; Finch's default when omitted |
| `freq` | string | no | `YS` (yearly, default) or `MS` (monthly) |

`scenario` and `model` are required for `cmip6_espo_g6_r2` and ignored for
the other datasets. An indicator that takes no `thresh` or no `freq` rejects
it with a translated validation message (French by default).

---

## Datasets

Registry: `config/finch_datasets.yaml`. Finch opens each dataset over
OPeNDAP from the public PAVICS THREDDS
(`https://pavics.ouranos.ca/twitcher/ows/proxy/thredds/dodsC/…`).

| `dataset` | Title | Period | Variables | Grid (`cell_size_deg`) |
| --- | --- | --- | --- | --- |
| `era5_land` | ERA5-Land | 1950-01-01 → today − 90 days | `tas` `tasmin` `tasmax` `pr` | 0.1, lat/lon |
| `rdrs_v2_1` | RDRS v2.1 (CaSR v2.1) | 1980-01-01 → 2018-12-31 | `tas` `tasmin` `tasmax` `pr` | 0.09, rotated pole |
| `casr_v3_2` | CaSR v3.2 | 1968-01-01 → 2024-12-31 | `tas` `tasmin` `tasmax` `pr` | 0.09, rotated pole |
| `nrcanmet_v2022` | NRCanMET daily v2022 | 1949-01-01 → 2020-12-31 | `tasmin` `tasmax` `pr` | 0.0833333, lat/lon |
| `cmip6_espo_g6_r2` | CMIP6 ESPO-G6-R2 v1.0.0 | 1950-01-01 → 2100-12-31 | `tasmin` `tasmax` `pr` | 0.09, rotated pole |

- `era5_land` and `rdrs_v2_1` reuse the `opendap_path` and range of
  `config/weather_datasets.yaml`; `cmip6_espo_g6_r2` reuses the CMIP6 registry
  and file-name builder of `climate-timeseries` (`config/climate_datasets.yaml`).
- `casr_v3_2` reads `datasets/reanalyses/day_NAM_GovCan_CaSR_v32_1968-2024.ncml`;
  `nrcanmet_v2022` reads
  `datasets/gridded_obs/NRCAN/day_NAM_GovCan_NRCanMET-daily_v2022_1949-2020.ncml`.
- `cell_size_deg` was read from each dataset's coordinate spacing on THREDDS;
  rotated-pole grids are spaced in rotated degrees.
- Acceptance of the CaSR v2.1, CaSR v3.2, NRCanMET and CMIP6 URLs by Finch is
  not yet verified live; ERA5-Land was.

---

## Indicators

xclim indicators as run by Finch. Units are the ones the process reports
(`INDICATORS` in `finch_backend/models.py`); the live run still has to check
them against Finch's output.

| `indicator` | Finch inputs | Units | `thresh` unit | `freq` |
| --- | --- | --- | --- | --- |
| `growing_degree_days` | `tas` | K days | degC | yes |
| `corn_heat_units` | `tasmin` `tasmax` | — (unitless) | not accepted | not accepted: daily values |
| `frost_days` | `tasmin` | days | degC | yes |
| `last_spring_frost` | `tasmin` | day of year | degC | yes |
| `frost_free_season_length` | `tasmin` | days | degC | yes |
| `growing_season_length` | `tas` | days | degC | yes |
| `prcptot` | `pr` | mm | not accepted | yes |
| `wetdays` | `pr` | days | mm/day | yes |

`thresh` is sent to Finch with its unit (for example `"10.0 degC"`).

---

## Chain

process-api orchestrates the chain (`processes/finch_backend/chain.py`); each
step is a WPS 1.0 POST XML `Execute` with `storeExecuteResponse=true` and
`status=true`, polled through its `statusLocation`
(`processes/finch_backend/client.py`). The output reference of a step is the
input of the next.

1. **Reduce**, once per variable the indicator needs, restricted to that
   `variable` and to `start_date`/`end_date`:
   - a `point` → `subset_gridpoint` at the point;
   - a `bbox`, `polygon` or `farm_id` → reduced to its bounding box first.
     When the box is smaller than the dataset's `cell_size_deg` in both
     directions (on rotated-pole grids the longitude extent is first scaled
     by the cosine of the latitude), `subset_gridpoint` at the box centre;
     otherwise `average_polygon` on the box rectangle.
2. **Daily mean**: `tg` on the reduced `tasmin` and `tasmax`, only when the
   indicator needs `tas` and the dataset has none (`nrcanmet_v2022`,
   `cmip6_espo_g6_r2`).
3. **Indicator** with `output_format=csv` and `check_missing=skip`, so a
   period only partly covered by the request (for example April–October) is
   computed on the requested days instead of returning NaN.

The indicator returns a zip holding `out-1.csv` and `out-1.metadata.txt`
(dataset global attributes and xclim history). process-api downloads it as
soon as the step succeeds, reads the CSV in the zip with pandas and keeps the
`time` column and the indicator value column, one row per period.

**Only points and bounding boxes are sent to PAVICS.** A field outline
(`polygon`, `farm_id`) never leaves Agri-SDSS; the output echoes the
requested geometry. The sub-cell rule is decided before any request: a box
smaller than one cell is never sent to `average_polygon` (one hung Finch on
2026-11-30), and there is no fallback after a failure.

---

## Output

A GeoJSON Feature: `geometry` is the requested location, and `properties`
holds:

| Property | Content |
| --- | --- |
| `provider` | `pavics-finch` |
| `dataset`, `dataset_title` | the dataset key and its title |
| `indicator` | the indicator name |
| `parameters` | `thresh`, `thresh_unit`, `freq` (`YS` by default, `null` for `corn_heat_units`), `scenario`, `model` |
| `reduction` | `gridpoint` or `bbox_average` |
| `temporal_extent` | `[start_date, end_date]` |
| `units` | the indicator's units |
| `values` | `[{"period_start": "YYYY-MM-DD", "value": number or null}, …]` |
| `provenance` | see below |

### Provenance

```json
{
  "finch_url": "https://pavics.ouranos.ca/twitcher/ows/proxy/finch",
  "steps": [
    {"process": "subset_gridpoint", "status_url": "https://pavics.ouranos.ca/wpsoutputs/finch/<uuid>.xml", "outputs": {"output": "…"}},
    {"process": "growing_degree_days", "status_url": "…", "outputs": {"output": "…/out-1.zip"}}
  ]
}
```

Steps are listed in execution order. Finch removes status documents and
outputs from PAVICS `wpsoutputs` within about two days, so these URLs are a
record that may expire, not lasting links. W3C PROV records exist only on
PAVICS Weaver and are not provided.

Results are cached in memory for 6 hours, keyed by the validated inputs and
the reduction; a cached result keeps the provenance of the run that produced
it. The cache belongs to one process: it serves only repeated synchronous
requests, because each async job runs in a new child process of
`process-worker`.

---

## Errors

Finch failures are returned as translated `ProcessorExecuteError`s (French by
default); the step's status URL is logged in English.

| Situation | Message (English msgid) |
| --- | --- |
| Unreachable host, HTTP error, `ProcessFailed`, WPS exception report, an unreadable or oversized zip or one without a CSV | The PAVICS remote computation service (Finch) failed. Please try again later. |
| The chain exceeds `FINCH_TIMEOUT_SECONDS`, including a step stuck in `ProcessStarted` | The PAVICS remote computation service (Finch) did not finish in time. Please try again later. |
| `ServerBusy` ("Maximum number of parallel running processes reached") | The PAVICS remote computation service (Finch) is busy. Please try again later. |
| A step still `ProcessAccepted` after `FINCH_ACCEPT_TIMEOUT_SECONDS`, or any request within `FINCH_OUTAGE_COOLDOWN_SECONDS` after that | The PAVICS remote computation service (Finch), run by Ouranos, is not starting computations at the moment. The problem is on the Ouranos side, not in Agri-SDSS. Please try again later. |
| CSV without a single value column or without `time` | The PAVICS indicator result could not be read. |

A step that stays queued means Finch is not starting jobs at all, not just
busy. The client then writes the outage marker; while it is younger than
`FINCH_OUTAGE_COOLDOWN_SECONDS`, every request fails at once with the
Ouranos-side message and sends nothing to Finch, so no more jobs pile up in
its queue. The marker is a file because each async job runs in a new child
process of `process-worker`. A step that starts or succeeds deletes it.
Marker read or write errors are logged and never block a request.

A step stopped by the deadline keeps running on Finch: WPS 1.0 offers no
dismiss. Status and exception XML is size-capped before parsing with the
stdlib `xml.etree.ElementTree`; the zip is size-capped too.

---

## Differences with `climate-indicators`

| | `climate-indicators` | `pavics-indicators` |
| --- | --- | --- |
| Where it computes | in process-api (numpy), after an OPeNDAP read | on PAVICS Finch (xclim) |
| Indicators | `gdd`, `frost_days`, `heat_stress_days`, `pr_total`, `pr_days` | the xclim indicators listed above |
| Datasets | `era5_land`, `rdrs_v2_1`, `cmip6_espo_g6_r2` | the same, plus `casr_v3_2` and `nrcanmet_v2022` |
| Area reduction | 2D lat/lon mask of the location | grid point, or the average over the bounding box |
| Duration | seconds | tens of seconds to minutes |
| Provenance | — | Finch steps, status documents and outputs |

Values can differ between the two processes even for the same indicator
(daily mean, missing-value rules, xclim definitions). This is expected, not
a bug; both processes stay available so they can be compared.

---

## Why Finch and not PAVICS Weaver

PAVICS also runs Weaver 6.8.3, an OGC API – Processes front of the same
Finch. Its provider jobs to Finch fail at dispatch with
`ReadTimeout … (read timeout=5)` or hang: Weaver builds its WPS client with a
hard-coded `timeout=5` (`weaver/wps/utils.py`, `_get_wps_client_cached`,
still on `master`), while one synchronous Finch step takes about 5–7 s. The
request formats were ruled out by a retest on 2026-11-30. Only
`processes/finch_backend/client.py` knows the WPS protocol, so moving to
Weaver later replaces that module and keeps the process contract. The
upstream report is tracked in #249.

---

## Configuration

`FinchConfig` in `processes/config.py`, set in `.env` (template
`.env.example`):

| Variable | Default | Role |
| --- | --- | --- |
| `FINCH_URL` | `https://pavics.ouranos.ca/twitcher/ows/proxy/finch` | Finch WPS 1.0 endpoint |
| `FINCH_POLL_SECONDS` | `3` | interval between two reads of a step's status document |
| `FINCH_TIMEOUT_SECONDS` | `540` | whole chain; stays under the 600 s gunicorn timeout of sync runs |
| `FINCH_REQUEST_TIMEOUT_SECONDS` | `30` | one HTTP call (a submit alone took up to 17 s) |
| `FINCH_ACCEPT_TIMEOUT_SECONDS` | `60` | longest a step may stay `ProcessAccepted` before the Ouranos-side outage error |
| `FINCH_OUTAGE_MARKER` | `/data/.finch-outage` | outage marker file, on the volume process-api and process-worker share |
| `FINCH_OUTAGE_COOLDOWN_SECONDS` | `300` | how long after an outage requests fail at once without contacting Finch; `0` turns it off |

No credentials and no `Authorization` header are sent. Apply a change with
`docker compose up -d --build process-api process-worker`, then
`docker compose restart home`.

# EMIT L2A surface reflectance

Hyperspectral surface reflectance from NASA's Earth Surface Mineral Dust
Source Investigation (EMIT), an imaging spectrometer on the International
Space Station.

## Overview

The `hyperspectral` service downloads EMIT L2A scenes over the BDPPAD parcels
to estimate crop residue cover per parcel. EMIT samples the whole
visible–shortwave-infrared range in narrow bands, which resolves the
cellulose and lignin absorption near 2100 nm that separates crop residue
from bare soil.

## Data Details

| Property | Value |
| ---------- | ------- |
| **Products** | EMITL2ARFL v002 (reflectance), EMITL2AMASK v003 (cloud and quality masks) |
| **DOIs** | [10.5067/EMIT/EMITL2ARFL.002](https://doi.org/10.5067/EMIT/EMITL2ARFL.002), [10.5067/EMIT/EMITL2AMASK.003](https://doi.org/10.5067/EMIT/EMITL2AMASK.003) |
| **Format** | NetCDF-4 per granule, in sensor geometry with a geometry lookup table (GLT) to an EPSG:4326 grid |
| **Resolution** | ~60 m (grid step 0.000542°) |
| **Bands** | 285, 381–2493 nm; the product flags the water-absorption bands (about 1327–1432 and 1804–1960 nm) as unusable |
| **Granule size** | ~1.9 GB reflectance, ~45 MB mask |
| **Coverage** | Opportunistic acquisitions from the ISS orbit, between about 52° N and 52° S |
| **Provider** | NASA Land Processes DAAC (LP DAAC), through NASA CMR and Earthdata Login |
| **License** | NASA open data — see the [Earthdata data use guidance](https://www.earthdata.nasa.gov/engage/open-data-services-software-policies/data-use-guidance) |

## Integration

This dataset is **not ingested** by gis-pipeline. The `hyperspectral`
service fetches it on demand:

- **Search**: NASA CMR (`earthaccess.search_data`) by parcel bbox, date range,
  months and scene cloud cover.
- **Download**: HTTPS with the `EARTHDATA_USERNAME` and `EARTHDATA_PASSWORD`
  Earthdata Login credentials, into `data/output/hyperspectral/emit/`.
- **Reading**: only the window covering the parcels, orthorectified through
  the GLT, with the cloud, cirrus, dilated-cloud and SpecTf cloud flags and
  the unusable bands masked.
- **Code**: [hyperspectral/README.md](../../../hyperspectral/README.md).

## Reference spectra

The service compares EMIT spectra with the USGS Spectral Library Version 7
(splib07a; Kokaly et al. 2017,
[10.5066/F7RR1WDJ](https://doi.org/10.5066/F7RR1WDJ)). A selection is
resampled to the EMIT bands and committed as
`hyperspectral/src/hyperspectral/resources/usgs_splib07_emit.csv`, whose
header describes the modification. The USGS metadata sets no use
constraints and asks that modifications be described.

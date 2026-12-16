# hyperspectral

Batch service that analyses hyperspectral satellite scenes for the
Agri-SDSS parcels. It finds NASA EMIT L2A surface reflectance granules over
the BDPPAD parcels, estimates crop residue cover per parcel with basic
(absorption indices, Spectral Feature Fitting) and advanced (MNF, VCA,
unmixing, matched filter) methods, and writes the results to GeoParquet. On
request it also publishes them to PostGIS, where vector-api serves them.

Operators and researchers run it by hand. It serves no HTTP route and
publishes no port: the container sleeps (`sleep infinity`) and does work only
when a command is executed in it.

## Running

```bash
docker compose up -d hyperspectral          # start the idle container
make test-hyperspectral                     # rebuild the image and run the tests

# Run a command in the running container (src/, test/, scripts/ and
# notebooks/ are bind-mounted, so code edits need no rebuild)
docker compose exec hyperspectral python -m hyperspectral residue --help
```

Rebuild the image only after a change to a requirements file or the
`Dockerfile`: `docker compose up -d --build hyperspectral`.

## Configuration

Set in `.env`. Compose passes the Earthdata variables to this service only.

| Variable | Use |
| --- | --- |
| `EARTHDATA_USERNAME`, `EARTHDATA_PASSWORD` | NASA Earthdata Login, needed to download EMIT granules |
| `DB_USER`, `DB_PASS` | Least-privileged database role, mapped to `POSTGRES_USER` and `POSTGRES_PASS` |

## Scene access

The service searches NASA CMR for EMIT L2A reflectance granules over a bbox
and a bare-soil season, downloads each granule with its cloud mask, and reads
only the window that covers the parcels
([source details](../docs/data/sources/EMIT.md)):

```bash
docker compose exec hyperspectral python -c "
from datetime import date
from hyperspectral.emit_search import search_granules, download_scene
from hyperspectral.emit_reader import read_window
bbox = (-73.2, 45.45, -72.7, 45.8)
granule = search_granules(bbox, date(2025, 4, 1), date(2025, 5, 31))[-1]
scene = download_scene(granule)
window = read_window(scene.reflectance, scene.mask, bbox)
print(granule.granule_id, window.cube.shape)
"
```

A granule is about 1.9 GB; a cached file is reused. The demo bbox gives a
window of about 650 × 920 cells × 248 bands (0.6 GB in memory).

## Residue command

`residue` estimates crop residue cover for every parcel of a BDPPAD table
covered by a usable EMIT scene, and writes one row per parcel and scene to
`/data/output/hyperspectral/<output-name>.parquet`. Without `--publish` it
only reads the database. The output name, the Earthdata credentials and the
parcel table are checked before any download.

The example uses the 2024 demo parcels (spring 2025 residue comes from the
2024 crops; see [the data catalog](../docs/data/CATALOG.md)). Load them once
with gis-pipeline, from their own folder so only that file is ingested:

```bash
mkdir -p data/input/bdppad_demo_an_2024
cp data/demo/bdppad/bdppad_demo_an_2024.gpkg data/input/bdppad_demo_an_2024/
docker compose exec gis-pipeline python3 -m gis_pipeline.main \
    --input /data/input/bdppad_demo_an_2024
docker compose exec hyperspectral python -m hyperspectral residue \
    --parcel-table bdppad_demo_an_2024 \
    --output-name emit_residue_2025_spring \
    --start 2025-04-01 --end 2025-05-31
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--parcel-table` | required | BDPPAD table in `public` (columns `idanpar`, `idpar`, `datetime`, `descodpr1`, `prcsuppr1`, `geometry`) |
| `--output-name` | required | GeoParquet name; lowercase identifier starting with `emit_residue_` |
| `--start`, `--end` | required | Acquisition dates, inclusive (`YYYY-MM-DD`) |
| `--months` | `4,5,10,11` | Calendar months kept (bare-soil season) |
| `--max-cloud` | `30` | Highest scene cloud cover, in percent |
| `--inner-buffer-m` | `30` | Inward parcel buffer before counting pixels, in metres |
| `--min-pixels` | `3` | Fewest valid non-green pixels to keep a parcel |
| `--endmembers` | `6` | Endmembers extracted by VCA per scene, 2 to 30 |
| `--max-angle` | `0.15` | Spectral angle (rad) above which an endmember is labelled unknown |
| `--publish` | off | Also replace the PostGIS table `public.<output-name>` with the results |

Each row holds the parcel identifiers and polygon, the declared main crop
(`crop`, `crop_share`, `crop_year`), the granule and acquisition time,
`n_pixels`, and the mean and standard deviation of every estimator: `cai`,
`band_depth`, `band_area`, `band_min_nm`, `band_asymmetry`, `sff_scale`,
`sff_rms`, `residue_fraction` and `mf_score`. The log ends with the run
report: scenes found, used and skipped (with the reason), then one line per
scene used with the parcels kept and excluded by reason
(`empty_after_buffer`, `outside_grid`, `too_few_pixels`, `masked`) and
their total, which equals the parcel count, and the rows kept.

### Publishing to PostGIS

With `--publish`, the command replaces `public.<output-name>` with the rows
of the run, after the GeoParquet file is written. The table is written as
`DB_USER`, gets a `gid` primary key, and holds only the latest run, even
when that run found no usable scene and wrote no row. A
database failure exits with an error that names the table and leaves the
GeoParquet file in place. The `emit_residue_` prefix keeps the table outside
the `bdppad*` tables that process-api searches as parcels.

```bash
docker compose exec hyperspectral python -m hyperspectral residue \
    --parcel-table bdppad_demo_an_2024 \
    --output-name emit_residue_2025_spring \
    --start 2025-04-01 --end 2025-05-31 --publish
```

vector-api lists the table under `/postgis/collections` as
`public.<output-name>`; if it is missing, run
`docker compose restart vector-api home`.

## Notebook

`notebooks/emit_residue.ipynb` reads the GeoParquet results of the
`residue` command (`emit_residue_2025_spring` and `emit_residue_2026_fall`),
the cached 2025-04-17 granule and the `bdppad_demo_an_2024` parcel table
(database running), draws the course figures and records the
tuned defaults. Open it in a one-off container bound to localhost, or run it
headless; the figures go to `data/output/hyperspectral/figures/`:

```bash
docker compose run --rm -p 127.0.0.1:8888:8888 hyperspectral \
    jupyter lab --ip 0.0.0.0 --no-browser
docker compose exec hyperspectral jupyter nbconvert --execute --to notebook \
    --output-dir /data/output/hyperspectral/figures notebooks/emit_residue.ipynb
```

## Reference library

`src/hyperspectral/resources/usgs_splib07_emit.csv` holds USGS splib07
spectra (dry plant matter, soil proxies, green vegetation) resampled to the
EMIT bands; `reference_library.py` loads it aligned to a scene's kept bands.
Rebuild it after changing the selection in the script:

```bash
docker compose exec hyperspectral python scripts/build_usgs_reference.py \
    /data/output/hyperspectral/emit/EMIT_L2A_RFL_002_20250417T160012.nc
```

## Data

| Path in the container | Host path | Content |
| --- | --- | --- |
| `/data/output/hyperspectral/` | `./data/output/hyperspectral/` (gitignored) | Granule cache, per-parcel GeoParquet results, figures |

The cache sits outside `data/input/`, so the gis-pipeline ingestion run never
picks up a granule.

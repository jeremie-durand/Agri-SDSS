# GIS Pipeline - Architecture

---

## Table of Contents

1. [Overview](#overview)
2. [Architecture](#architecture)
3. [Core Components](#core-components)
4. [Module Structure](#module-structure)
5. [Data Flow](#data-flow)
6. [Pipeline Rules](#pipeline-rules)
7. [Database Integration](#database-integration)
8. [Testing Strategy](#testing-strategy)
9. [Extending the Pipeline](#extending-the-pipeline)
10. [Future Improvements](#future-improvements)
11. [Troubleshooting](#troubleshooting)

---

## Overview

### Purpose

The **gis-pipeline** is a geospatial data processing system designed to automate the extraction, transformation, and publication of GIS data into a distributed API ecosystem. It provides an automated, reproducible pipeline for handling multiple data types (vector and raster) while enforcing consistent standards and metadata enrichment.

### Key Features

- **Multi-format Support**: Handles shapefiles, GeoJSON, GeoPackages, geodatabases, CSVs, and GeoTIFFs
- **Automatic Data Discovery**: Recursively scans input directories for geospatial data
- **CRS Harmonization**: Reprojects all data to a global CRS (default: EPSG:4326)
- **Dual Database Backend**: PostGIS tables, plus GeoParquet and per-table `.duckdb` files that vector-api's Parquet backend serves
- **STAC Compliance**: Generates STAC Collections and Items for raster data with complete metadata
- **CSV Intelligence**: Distinguishes spatial vs. non-spatial CSV files with automatic routing
- **Metadata Enrichment**: Extracts and normalizes metadata from multiple sources
- **API Integration**: Publishes raster items to the STAC API and notifies Vector API after each Parquet rebuild; Vector API and Raster API serve its PostGIS tables, Parquet files and COGs

---

## Architecture

### High-Level Design

```mermaid
graph TD
   A[Input Data] --> B[Data Discovery & Classification]
   B --> C[Vector Data]
   B --> D[Raster Data]

   %% Vector path
   C --> E[GeoDataFrame Normalization<br/>Harmonize columns<br/>Validate geometries<br/>Handle nulls]
   E --> F[PostGIS]
   F --> G[Vector API]
   
   %% Raster path
   D --> H[COG Generation]
   H --> I[STAC Metadata Extraction]
   I --> J[STAC API Ingestion]
   H --> K[Raster API]

   %% Parquet path
   F --> L[GeoParquet + per-table .duckdb]
   L --> G
```

---

## Core Components

- **main.py**: Orchestrates the run—sets up logging, parses args, discovers data, then branches to vector and raster pipelines.
- **core/config.py**: Loads defaults from `config.yaml`, lets env vars override, exposes a `Config` class consumed across modules.
- **core/logging_setup.py**: Centralized structured logging + helpers like `handle_error` for consistent failures.
- **core/exceptions.py**: Thin layer for pipeline-specific exceptions.
- **core/utils.py**: `harmonize_name()` for table and file names, and the run report.

### Execution Flow (high level)

```mermaid
graph TD
   M[main.py] --> A[setup_logging]
   A --> B[parse_args]
   B --> C[discover_geodata]
   C --> D[process_vector_pipeline]
   C --> E[process_raster_pipeline]
```

---

## Module Structure

- **modules/io_tools**: `input_data.py` handles discovery of rasters/vectors and robust CSV loading with encoding/geometry detection.
- **modules/processing**: `geoprocessing.py` runs vector/raster workflows; `processing_stac.py` builds/ingests STAC collections/items.
- **modules/db**: `pg_utils.py` wraps PostGIS ingestion/indexing via SQLAlchemy; `duckdb_utils.py` manages DuckDB + spatial extension and Parquet export; `materialize_trigger.py` builds `<table>.duckdb` through `materialize.py` (a copy of vector-api's) and POSTs `/invalidate`.
- **services/mapping.py**: Enums for supported formats, column aliases, null normalization, and type mappings used across the pipeline.

## Data Flow

### Vector Pipeline

```mermaid
graph TD
   V0[Input vectors<br/>CSV/Shapefile/GeoJSON/etc.] --> V1[discover_geodata]
   V1 --> V2[detect_non_spatial_csv]

   %% Non-spatial CSV: Parquet only, no PostGIS
   V2 -->|non-spatial CSV| V_ns[save_df_to_parquet<br/>Parquet, no PostGIS]
   V2 -->|spatial CSV, other layers| V3{layer}

   %% Spatial table
   V3 -->|geometry column| V5[validate_vector_data]
   V5 --> V6[harmonize_gdf<br/>renames columns, normalizes null tokens]
   V6 --> V7[clean_geometries_gdf]
   V7 --> V8[harmonize_crs_gdf]
   V8 --> V8b[split_large_geometries_gdf]
   V8b --> V9[insert_table_data<br/>PostGIS table + spatial index]
   V9 --> V10[save_gdf_to_geoparquet<br/>GeoParquet export]
   V10 -->|whole table| V13[trigger_materialize_and_notify<br/>table.duckdb + vector-api invalidate]

   %% Chunked layer: parts staged, then combined
   V10 -->|chunked layer| V11["parts under .chunks/#lt;table#gt;/"]
   V11 --> V12[finalize_chunked_geoparquet]
   V12 --> V13

   %% Layer without a geometry column
   V3 -->|no geometry column| V4[column rename]
   V4 --> V4b[insert_table_data]
   V4b --> V4c[save_df_to_parquet<br/>plain Parquet]
```

### Raster Pipeline

```mermaid
graph TD
    R0[Input rasters<br/>GeoTIFF] --> R1[discover_geodata]
    R1 --> R2[GeoprocessingRaster<br/>checks CRS and band count, skips invalid]
    R2 --> R2b[reads bounds and tags metadata]
    R2b --> R3[process_raster_to_cog]
    R3 --> R4[_warp_raster<br/>gdalwarp, or gdal_translate if same CRS]
    R4 --> R5["#lt;name#gt;_cog.tif<br/>in RASTER_COG_PATH"]

    %% Metadata
    R5 --> R6[prepare_cog_metadata_for_stac<br/>WGS84 bbox, bands, datetime, COG href]
    R6 --> R7[insert_cog_metadata<br/>PostGIS cogs table]

    %% STAC publication
    R7 --> R8[build_stac_items_from_cog]
    R8 --> R9[build_stac_collection_from_items]
    R9 --> R10[StacApiClient<br/>post_collection + upsert_items, PUT on 409]
```

### Large Geometry Splitting

`split_large_geometries_gdf` runs after `harmonize_crs_gdf` and before the
PostGIS write (#292). It cuts each Polygon or MultiPolygon above
`SPLIT_MAX_VERTICES` (100 000, `services/mapping.py`) into pieces of at most
that many vertices. It halves the bounds with `clip_by_rect`, so every source
vertex and the source area are kept, and only the cut lines add vertices.

- **New columns.** A layer with at least one split gets `split_source_gid`
  (the gid the feature would have had) and `split_part` (1 for an unsplit
  feature). Its attributes are copied to every piece, and `gid` is dropped so
  `insert_table_data()` numbers the rows again.
- **Chunked layers are never split**, only logged (`feature_not_split`,
  reason `chunked`): generated gids are offset by the source row
  (`gid_offset`), so pieces would collide with the next chunk's gids.
- **Column conflict.** A layer that already has one of the two column names
  is left unsplit too (reason `column_conflict`). For both reasons the logged
  `feature` is the gid stored for it, `gid_offset` included.
- **Lines and points** are never split.
- **GPKG foreign keys.** Pieces copy every attribute, so a GPKG parent layer
  that gets split loses its unique key. A foreign key that targets one of its
  attribute columns is then skipped
  (`gpkg_fk_unique_skipped_duplicate_data`). One that targets `gid` is still
  applied, but against the renumbered gids, so child rows that point at a
  split parent reach the wrong rows; clients must use `split_source_gid`.
- **Depth limit.** Recursion stops at `MAX_SPLIT_DEPTH`; a piece still above
  the threshold then is kept and logged as `feature_split_incomplete`.

## Pipeline Rules

Keep these invariants when changing processing code.

### Vector

- Non-spatial CSVs (no lat/lon aliases) go straight to DuckDB Parquet and
  skip PostGIS.
- Spatial CSVs load in one shot. Every other format is read **layer by layer
  in chunks of `CHUNK_SIZE` (50 000) rows** to bound memory:
  - the first chunk uses `override_method="replace"` and later chunks use
    `"append"`;
  - `gid_offset` keeps GIDs unique across chunks;
  - chunk GeoParquet parts are staged under `.chunks/<table>/`, then combined by
    `DuckDBManager.finalize_chunked_geoparquet()`.
- `insert_table_data()` mutates `gid` in place to apply the offset. The
  GeoParquet export relies on that, so keep the frame shared (no defensive
  `.copy()`).
- Per-table steps, in order: `validate_vector_data` → `harmonize_gdf` →
  `clean_geometries_gdf` → `harmonize_crs_gdf` →
  `split_large_geometries_gdf` → PostGIS → GeoParquet →
  `trigger_materialize_and_notify`.
- `split_large_geometries_gdf` bounds the size of a single stored
  feature ([large geometry
  splitting](#large-geometry-splitting)):
  - only a Polygon or MultiPolygon above `SPLIT_MAX_VERTICES` is split, and
    every source vertex and the source area are kept;
  - a chunked layer always stays whole (`feature_not_split`, reason `chunked`): its
    gids are offset by the source row, so pieces would collide with the next
    chunk's gids;
  - a split layer gets `split_source_gid` and `split_part`, and its `gid` is
    renumbered, so a layer that already has either column stays unsplit
    (`column_conflict`);
  - a split GPKG parent loses its unique key: an FK on one of its attributes
    is skipped and one on `gid` reaches the wrong rows, so children must use
    `split_source_gid`;
  - lines and points always stay whole;
  - recursion stops at `MAX_SPLIT_DEPTH`, keeping an oversized piece and
    logging `feature_split_incomplete`.
- `is_ingested_layer()` (`io_tools/input_data.py`) decides which layers are
  skipped, for `main.py` and `convert_vector_files_to_gdf()` alike. It leaves
  out QGIS internal layers (`QGISInternalLayers`) and ESRI geometric-network
  system tables: non-spatial `N_<number>_<name>` layers of a `.gdb`
  (`EsriSystemLayerPatterns`). They carry no geometry, and their `BLOB`
  pages broke vector-api (#289). A skipped layer is logged as `layer_skipped`
  and changes no report counter. Always add a new rule there, instead of at a call site.
- GPKG foreign keys are re-applied after all layers of the file are loaded.
- After all vectors, `stamp_gee_flags_on_field_boundaries()` sets `gee_field_id`
  and `has_gee_data` on `som_field_boundaries` and rewrites its GeoParquet so
  both stores agree ([`gid` is not
  `FIELD_ID`](../../.claude/rules/python.md#cross-service-contracts)).
  `scripts/build_field_id_map.py` regenerates the CSV from the source layers.
- Tables are **replaced** each run, not upserted.

### Raster

- Target CRS is `--crs`, unless the file stem matches a
  `RasterTargetCRSOverrides` keyword (e.g. `siigsol` → EPSG:32198).
- Same source and target CRS → `gdal_translate`, so there is no resampling pass.
  Otherwise `gdalwarp` with bilinear resampling. Pass `near` for categorical
  rasters.
- COG profile `default`: DEFLATE, BIGTIFF=YES, overviews AUTO. Output is
  `<harmonized_name>_cog.tif` in `Config.RASTER_COG_PATH`.
- `GeoprocessingRaster._render_params` computes the `bidx` and `rescale` that
  TiTiler needs. Keep it in step with the href rules in
  [../../docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md#stac-asset-hrefs).
- STAC datetime priority: metadata keys/tags → shallow metadata values →
  filename (`YYYYMMDD[_T-]HHMMSS`, `YYYYMMDD`, bare `19xx`/`20xx` year) →
  `Config.DEFAULT_DATETIME` (1950-01-01 UTC).
- The collection is POSTed once per run. Each item is POSTed, then PUT on
  `409`, so every re-run updates in place.
- Every STAC payload goes through `_clean_metadata()`, which converts numpy
  scalars, NaN/Inf and dates to JSON-safe values.

### Ingestion rules

- **GID**: existing `gid` (after alias renaming) → a `RangeIndex` shifted to
  start at 1 → generated sequence. Null GIDs are repaired, not dropped. A
  PRIMARY KEY is added afterwards so TiPg detects it.
- **Identifiers**: `harmonize_name()` truncates to
  `POSTGRES_MAX_NAME_LENGTH` (50) and appends `_` plus 6 MD5 hex characters.
- **Geometry repair**: `shapely.make_valid`, keeping only parts of the input
  dimension. A geometry left with none is dropped with a warning. Overlaps are
  logged and kept.
- `services/mapping.py` enums are the single source of truth for formats,
  column aliases, null tokens, CSV source CRS, raster CRS overrides, naming
  patterns and SQL types. Always extend them there, instead of inline.
- **Vector column types** come from `VectorSqlTypes` and
  `VECTOR_SQL_TYPE_BY_KIND` in `mapping.py`: `TypeMapper.postgres_dtypes()`
  passes them as `dtype=` to every `to_postgis`/`to_sql` call. The table copies
  pandas' own defaults, and `test_postgres_dtypes_match_pandas_defaults` fails
  when they drift (on a pandas bump, decide there). The raster `cogs` table
  uses `RasterStacColumns` instead.

### Failure model

- The run always continues past one bad file or layer. `main.py` catches per-layer
  and per-file errors and counts them in the run report.
- A raster batch fails (`RasterProcessingError`) only if **every** raster
  fails.
- STAC publishing, the materialize trigger, the vector-api notification and
  GEE stamping are best-effort: they always log and continue.
- Raise the service hierarchy in `core/exceptions.py` (`GISPipelineError` →
  `VectorProcessingError`, `RasterProcessingError`, `ConfigurationError`).
  Wrap unexpected errors at the pipeline boundary with `raise … from e`.
- `handle_error(logger, msg, exc_class)` logs with a traceback and then raises.
  Use it for fatal paths.

---

## Database Integration

### PostGIS Strategy

**Purpose**: Structured vector data storage with spatial indexing.

**Key Features**:

- Geometry column typed by geopandas, with the layer's SRID (EPSG:4326 by default)
- `gid` as a `bigint` NOT NULL primary key, added after the insert so TiPg detects it
- GIST spatial index `idx_<table>_geometry`, created with the table
- Attribute columns keep the source layer's columns. Integer and float fields
  of file layers are cast to `Int64`/`float64` first (`apply_source_dtypes`),
  then the types come from `VectorSqlTypes` in `services/mapping.py`. No
  `datetime` or `metadata` column is added.

**Table Schema Example** (a point layer with two attributes; the full type
table is in [docs/data/postgis_schema.md](../../docs/data/postgis_schema.md#attribute-types)):

```sql
CREATE TABLE my_dataset (
    name TEXT,
    year BIGINT,
    geometry geometry(POINT, 4326),
    gid BIGINT NOT NULL,
    CONSTRAINT my_dataset_pkey PRIMARY KEY (gid)
);

CREATE INDEX idx_my_dataset_geometry ON my_dataset USING GIST(geometry);
```

**Connection Pattern**:

```python
with PostGISManager() as pm:
    pm.insert_table_data(gdf, "my_dataset")
    # Automatic cleanup on exit
```

### DuckDB Strategy

**Purpose**: Write the files that vector-api's Parquet backend reads.

**File Organization** (`DUCKDB_DATA_DIR`, default `/data/duckdb`):

```text
<DUCKDB_DATA_DIR>/
├── <table>.parquet     # GeoParquet per spatial layer; plain Parquet per non-spatial layer or CSV
├── <table>.duckdb      # Materialized table built from <table>.parquet
├── .chunks/<table>/    # Staging parts of a chunked layer, combined by finalize_chunked_geoparquet()
└── eoapi.duckdb        # Opened only to load the spatial extension; holds no table
```

**Materialization**: When `VECTOR_API_URL` is set, `trigger_materialize_and_notify()` builds `<table>.duckdb.new`, renames it over `<table>.duckdb`, then POSTs `<VECTOR_API_URL>/parquet/collections/<table>/invalidate`. The build-then-rename keeps vector-api readers working, since DuckDB locks readers out while a write connection is open. The step is best-effort and logs failures instead of raising.

Column types are in [GeoParquet and DuckDB Files](../../docs/data/postgis_schema.md#geoparquet-and-duckdb-files).

---

## Testing Strategy

### Test Structure

```text
test/
├── core/                   # Config, exceptions, logging, utils
├── modules/
│   ├── db/                 # PostGIS, DuckDB and materialize tests
│   ├── io_tools/           # Discovery and CSV loading tests
│   └── processing/         # Vector, raster, STAC and splitting tests
├── services/               # mapping.py enums
├── test_main.py            # main.py entry point
├── test_orchestration.py   # Vector and raster orchestration, run report
└── conftest.py             # Sample GeoDataFrames, test raster, logging reset
```

### Testing Approach

1. **Unit Tests**: individual functions, with `unittest.mock` for PostGIS and
   HTTP, `responses` for the STAC API, and in-memory frames or `tmp_path`
   rasters for data. DuckDB runs in-process against temp files.
2. **Live-database test**: `test/modules/db/test_pg_utils_integration.py` runs
   `PostGISManager` writes on throwaway `zz_it_*` tables, and skips when
   PostgreSQL is unreachable.

### CI/CD Integration

- `make test-gis-pipeline` runs `pytest gis_pipeline/test/ -v` in the
  `gis-pipeline` container, built from the `test` target.

---

## Extending the Pipeline

### Adding New Data Types

**Example: Adding support for `.xyz` raster format**

1. Update `SupportedRasterFormats` enum:

   ```python
   class SupportedRasterFormats(Enum):
       TIF = ".tif"
       TIFF = ".tiff"
       XYZ = ".xyz"  # New format
   ```

2. Implement reading logic:

   ```python
   def read_xyz_raster(raster_path: Path) -> rasterio.DatasetReader:
       """Read XYZ raster format"""
       return rasterio.open(raster_path)
   ```

### Adding New Column Mappings

**Example: Adding support for `elevation` column alias**

```python
class ColumnMappings(Enum):
    ELEVATION = ColumnName(
        canonical="elevation",
        alias=["elev", "dem", "height", "altitude"]
    )
```

Now all variations are automatically normalized during processing.

---

## Future Improvements

### High-Priority Enhancements

1. **Async Processing for Large Datasets**
   - Current: Sequential processing of files
   - Proposed: Use `asyncio` or multiprocessing to parallelize vector/raster ingestion
   - Benefit: Significant speedup for bulk imports (potentially 3-5x faster)

2. **Incremental Updates**
   - Current: Full re-ingestion on every run
   - Proposed: Track file checksums/timestamps, skip unchanged files
   - Benefit: Faster re-runs, reduced database churn

3. **Enhanced Error Recovery**
   - Current: A failing file or layer is logged and counted in the run report, and
     the run continues; a raster batch aborts only when every raster fails. Only the
     STAC API client retries (`urllib3.Retry` with backoff on 5xx); PostGIS writes
     and the vector-api invalidate call are attempted once.
   - Proposed: Extend retry with backoff to PostGIS writes and the vector-api
     notification
   - Benefit: More resilient to transient database and network failures

---

## Troubleshooting

### Common Issues

| Issue | Cause | Solution |
| ------- | ------- | ---------- |
| `PostGIS extension not enabled` | Database not configured | `CREATE EXTENSION postgis;` in PostgreSQL |
| `PROJ_LIB not found` | Projection database missing | Set env var: `PROJ_LIB=/usr/share/proj` |
| `CSV not recognized as spatial` | Missing lat/lon columns | Ensure columns match `ColumnMappings.LATITUDE/LONGITUDE` aliases |
| `Table name too long` | > 50 characters | Names auto-truncated and hashed (handled internally) |
| `Encoding errors reading CSV` | Non-UTF8 file | Pipeline tries UTF-8 then Latin-1 automatically |

---

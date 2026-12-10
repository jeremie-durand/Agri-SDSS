# GIS Pipeline - Architecture

---

## Table of Contents

1. [Overview](#overview)
2. [Architecture](#architecture)
3. [Core Components](#core-components)
4. [Module Structure](#module-structure)
5. [Data Flow](#data-flow)
6. [Database Integration](#database-integration)
7. [Testing Strategy](#testing-strategy)
8. [Extending the Pipeline](#extending-the-pipeline)
9. [Future Improvements](#future-improvements)
10. [Troubleshooting](#troubleshooting)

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
- **API Integration**: Publishes results to STAC API, PyGeoAPI, Raster API, and Vector API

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
- **modules/db**: `pg_utils.py` wraps PostGIS ingestion/indexing via SQLAlchemy; `duckdb_utils.py` manages DuckDB + spatial extension and Parquet export.
- **services/mapping.py**: Enums for supported formats, column aliases, null normalization, and type mappings used across the pipeline.

## Data Flow

### Vector Pipeline

```mermaid
graph TD
   V0[Input vectors<br/>CSV/Shapefile/GeoJSON/etc.] --> V1[discover_geodata]
   V1 --> V2[detect_non_spatial_csv]

   %% Branch: spatial vs non-spatial CSV
   V2 -->|non-spatial CSV| V_ns[Parquet write]
   V2 -->|spatial files| V5[validate_vector_data]

   %% Spatial path (no explicit GeoDataFrame step)
   V5 --> V6[rename_gdf_columns]
   V6 --> V7[handle_null_values]
   V7 --> V8[reproject]
   V8 --> V8b[split_large_geometries]
   V8b --> V9[insert_table_data]
   V9 --> V10[PostGIS table + spatial index]
   V9 --> V11[Post in API]
   V10 --> V12[GeoParquet export]
   V12 --> V13[trigger_materialize_and_notify<br/>table.duckdb + vector-api invalidate]
```

### Raster Pipeline

```mermaid
graph TD
    R0[Input rasters<br/>GeoTIFF] --> R1[discover_geodata]
    R1 --> R2[validate_raster<br/>check CRS, bands, nodata]
    R2 --> R3[generate_cog<br/>reproject + COG + store locally]

    %% Metadata extraction
    R3 --> R4[extract metadata<br/>aux.xml + datetime + clean]

    %% STAC generation
    R4 --> R5[build STAC items from COG]
    R5 --> R6[attach assets & validate]
    R6 --> R7[build STAC collection]
    R7 --> R8[STAC API ingestion<br/>POST collection/items]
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
├── modules/
│   ├── db/               # Database utilities tests
│   ├── io_tools/         # Input/output tests
│   └── processing/       # Geoprocessing logic tests
└── conftest.py           # Fixtures and setup
```

### Testing Approach

1. **Unit Tests**: Individual functions with mocked dependencies
2. **Integration Tests**: Full pipeline with Docker services
3. **Fixture-Based**: Shared test data and database setup

### CI/CD Integration

- **pytest** with `--cov` for coverage reporting
- **Docker Compose** for isolated test environment
- **conftest.py** manages service setup/teardown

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

3. **Streaming COG Generation**
   - Current: Load entire raster into memory for COG conversion
   - Proposed: Use GDAL streaming API for >2GB rasters
   - Benefit: Handle arbitrarily large rasters without OOM errors

4. **Enhanced Error Recovery**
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

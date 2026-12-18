# PostGIS Schema

Authoritative table layouts created by the pipeline for vector data and raster STAC metadata, based on the implementation in `gis_pipeline`.

## Conventions

- CRS: EPSG:4326 by default (`--crs` sets another target CRS)
- Table names: must match `^[A-Za-z_][A-Za-z0-9_]*$` and are truncated to `POSTGRES_MAX_NAME_LENGTH` (50)
- Keys and indexes: spatial tables get a NOT NULL `gid` PRIMARY KEY and a GIST index on their geometry column. GeoPackage foreign keys are re-applied after loading: the referenced column gets a UNIQUE constraint (`uq_<table>_<column>`, which PostgreSQL backs with an index) and the referencing column a `NOT VALID` FOREIGN KEY; when the referenced column holds duplicates, both are skipped (`gpkg_fk_unique_skipped_duplicate_data`). Nothing else is indexed
- **ID Column Standard**: spatial tables use `gid` as the primary key column name

### ID Column Normalization

The pipeline automatically normalizes ID column names to the standard `gid` name to ensure consistency across PostGIS tables and Parquet exports. This normalization occurs during:

- PostGIS table ingestion (via `GeoprocessingVector._rename_gdf_columns()`)
- GeoParquet file export (via `DuckDBManager.save_gdf_to_geoparquet()`)

**Supported ID Column Aliases** (automatically renamed to `gid`):

- `id`
- `id_station`
- `station_id`
- `no`

**Example log messages:**

```text
[info] id_column_renamed              canonical=gid column=id
[info] column_alias_renamed           canonical=gid column=station_id
```

**Behavior:**

- If input data contains any of the supported aliases, it will be renamed to `gid`
- If `gid` already exists alongside an alias, the alias and canonical columns are compared value-by-value:
  - **Identical values** → the alias column is silently dropped (redundant)
  - **Different values** → a `ValueError` is raised; the pipeline cannot determine the authoritative source
- If multiple aliases exist (e.g., both `id` and `station_id`) with no explicit `gid`, the first alias encountered (by column order) is renamed to `gid`, then each remaining alias is compared against it using the same identity check above
- Original input data remains unmodified; renaming applies only to processed copies
- Parquet files transparently normalize ID columns on export, ensuring all archived data uses `gid`

**Split layers (#292):** in a layer where at least one Polygon or MultiPolygon holds more than 100 000 vertices, that feature is stored as several pieces. The source id then moves to `split_source_gid`, and `gid` is numbered 1..N again over every row of the layer, split or not. Join on `split_source_gid`, not `gid`, to reach the source feature. Layers read in chunks (more than 50 000 rows) are never split.

## Vector Data Tables

Created by `PostGISManager.insert_table_data()`. Each layer is written with `GeoDataFrame.to_postgis()`; a non-spatial layer (for example a GeoPackage attribute table) with `DataFrame.to_sql()` into `public`. Non-spatial CSV files skip PostGIS and go only to Parquet (see [GeoParquet and DuckDB Files](#geoparquet-and-duckdb-files)).

The pipeline adds two columns to a spatial layer; every other column comes from the source layer, with its name harmonized:

- `gid`: `bigint`, the source ID (see [ID Column Normalization](#id-column-normalization)) or a generated sequence (1..N). In a chunked layer the first row index of the chunk is added to every `gid` of that chunk, source IDs included. Made NOT NULL and PRIMARY KEY after the insert, with no sequence or default.
- `geometry`: `geometry(<type>, <srid>)`. geopandas uses the layer's geometry type when it has a single one, else `GEOMETRY`, with a `Z` suffix (`POINTZ`, …) when geometries carry Z. In a chunked layer the first chunk decides. The SRID is that of the layer after reprojection (EPSG:4326 by default). geopandas also creates the GIST index `idx_<table>_geometry`.

Non-spatial tables get neither column, nor a primary key (a source `id` alias is still renamed to `gid`).

Columns of a split layer only (see Split layers above), both integers in
PostGIS and in the GeoParquet:

- split_source_gid: the gid the source feature would have had
- split_part: the piece number, 1 to n (1 for a feature that was not split)

### Attribute types

Before writing, the pipeline casts the fields of a file layer (GeoPackage, Shapefile, File Geodatabase, …) by the kind the layer declares, whatever the declared width: every integer field to nullable `Int64` and every float field to `float64` (`apply_source_dtypes`), so they land as `bigint` and `double precision`. Spatial CSV columns keep the types `pandas.read_csv` infers (`int64`, `float64`, `bool`, text). Other fields keep the type the reader gives them.

The PostgreSQL types then come from `VectorSqlTypes` and `VECTOR_SQL_TYPE_BY_KIND` in [`services/mapping.py`](../../gis-pipeline/src/gis_pipeline/services/mapping.py), passed as `dtype=` to every write. They depend on the pandas kind of the column (`pandas.api.types.infer_dtype`, ignoring nulls) and, for numbers, its width. The table copies pandas' own `to_sql` defaults, and a unit test fails when the two drift.

| Pandas column | PostgreSQL type |
| --- | --- |
| datetime with a time zone | `timestamp with time zone` |
| datetime without a time zone | `timestamp without time zone` |
| `int8`, `uint8`, `int16` | `smallint` |
| `uint16`, `int32` (also nullable `Int32`) | `integer` |
| `int64`, `uint32` (also nullable `Int64`), timedelta | `bigint` (a timedelta is stored as a count of its unit, nanoseconds for `timedelta64[ns]`, and logged as `timedelta_column_stored_as_bigint`) |
| numpy `float32` | `real` |
| any other float (`float64`, nullable `Float32`/`Float64`) | `double precision` |
| boolean | `boolean` |
| `datetime.date` values | `date` |
| `datetime.time` values | `time` |
| anything else: strings, mixed values, dicts and lists, an object (text) column that is null in every row | `text` |

`smallint`, `integer` and `real` follow from the table, but the cast layer columns never produce them. `uint64` and complex columns are rejected, as pandas rejects them. No `datetime` or `metadata` column is added.

One table is changed after loading: `som_field_boundaries` gets `has_gee_data boolean DEFAULT false` and `gee_field_id integer` on every run (`stamp_gee_flags_on_field_boundaries()`), and its GeoParquet is then re-exported from PostGIS, so its Arrow types are those pandas reads back from SQL.

A spatial layer read in chunks (more than 50 000 rows) is created by its first chunk; later chunks are appended, so the table keeps the types of the first chunk.

Example DDL for a point layer with three attributes:

```sql
CREATE TABLE public.my_vector_table (
 name TEXT,
 area DOUBLE PRECISION,
 year BIGINT,
 geometry geometry(POINT, 4326),
 gid BIGINT NOT NULL,
 CONSTRAINT my_vector_table_pkey PRIMARY KEY (gid)
);
CREATE INDEX idx_my_vector_table_geometry
 ON public.my_vector_table USING GIST (geometry);
```

## GeoParquet and DuckDB Files

Every spatial layer is also written to `<DUCKDB_DATA_DIR>/<table>.parquet` by `DuckDBManager.save_gdf_to_geoparquet()`, from the same GeoDataFrame as the PostGIS table:

- GeoParquet `geo` metadata, with the geometry as WKB (`binary` in Arrow) and its geometry types listed (for a chunked layer, those of the first chunk).
- `gid` as `int64`.
- Arrow types follow the pandas dtypes after the casts above, not `VectorSqlTypes`: `int64` for integer fields, `double` for floats, `bool`, `large_string` (or `string`), and `timestamp[us, tz=UTC]` for a UTC datetime. An object (text) column that is null in every row has the Arrow `null` type, while PostGIS stores it as `text`; an all-null numeric field keeps `int64` or `double`.
- Chunked layers are combined from their chunk files; a text column that is empty in one chunk takes the type of the others.

A non-spatial layer is written to `<table>.parquet` by `DuckDBManager.save_df_to_parquet()`, with the same pandas-driven Arrow types and no geometry. A non-spatial CSV goes the same way to `<csv file stem>.parquet`, without name harmonization or ID-alias renaming.

After each GeoParquet write of a spatial layer, when `VECTOR_API_URL` is set, the pipeline builds `<table>.duckdb` (`materialize_collection()`, written to `<table>.duckdb.new` and renamed) and notifies vector-api, which reads it. The step is best-effort: a failure is logged and the run goes on. The file holds one table, `items`:

- the GeoParquet columns with DuckDB types: `BIGINT`, `DOUBLE`, `BOOLEAN`, `VARCHAR`, `TIMESTAMP WITH TIME ZONE`, and `"NULL"` for an all-null object column;
- the geometry cast to `GEOMETRY`, with an RTREE index `idx_items_geom`.

## Raster STAC Metadata Table

Created by `PostGISManager.insert_cog_metadata()` using `RasterStacColumns`.

Columns:

- gid: TEXT PRIMARY KEY
- datetime: TIMESTAMP WITH TIME ZONE
- bbox: FLOAT[]  -- [minx, miny, maxx, maxy]
- geometry: geometry(Polygon, 4326)
- file_url: TEXT -- producing host's absolute local path to the COG (e.g.
  `/data/output/raster_cog/x.tif`), not a URL. The public href a client fetches
  the asset from lives in the STAC item, not this column.
- metadata: JSONB

Example DDL:

```sql
CREATE TABLE public.cogs (
 gid TEXT PRIMARY KEY,
 datetime TIMESTAMP WITH TIME ZONE,
 bbox FLOAT[],
 geometry geometry(Polygon,4326),
 file_url TEXT,
 metadata JSONB
);
```

Upsert behavior on `gid` is implemented in the pipeline when inserting COG metadata.

## Notes

- Column types are declared in [gis-pipeline/src/gis_pipeline/services/mapping.py](../../gis-pipeline/src/gis_pipeline/services/mapping.py): `RasterStacColumns` for the `cogs` table, created through SQLAlchemy, and `VectorSqlTypes` for vector attributes, passed to `to_postgis`/`to_sql`.
- Spatial indexes are created with the tables; add other indexes where queries need them.

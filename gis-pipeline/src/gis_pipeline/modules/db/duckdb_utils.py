import json
from pathlib import Path

import duckdb
import geopandas as gpd
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import structlog
from gis_pipeline.core.config import Config
from gis_pipeline.core.logging_setup import handle_error
from gis_pipeline.services.mapping import ColumnMappings

logger = structlog.get_logger()


class DuckDBSpatialExtensionError(duckdb.Error):
    """Raised when the DuckDB spatial extension cannot be loaded."""

    pass


class DuckDBManager:
    def __init__(self, conn: duckdb.DuckDBPyConnection | None = None):
        """Initialize the DuckDBManager with a persistent connection."""
        self.conn = conn or duckdb.connect(database=Config.DUCKDB_DATABASE)
        self._init_extensions()

    def __enter__(self):
        """Support for context manager."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Close connection when exiting context."""
        self.conn.close()

    @staticmethod
    def _load_spatial_extension(conn: duckdb.DuckDBPyConnection) -> None:
        """Install and load the spatial extension on the given connection.

        Raises:
            DuckDBSpatialExtensionError: If loading the extension fails.
        """
        try:
            conn.execute("INSTALL spatial")
        except duckdb.IOException:
            logger.debug("Spatial extension already installed.")

        try:
            conn.execute("LOAD spatial")
        except duckdb.Error:
            error_msg = "Failed to load spatial extension in DuckDB"
            handle_error(
                logger=logger,
                error_msg=error_msg,
                exc_class=DuckDBSpatialExtensionError,
            )

    def _init_extensions(self) -> None:
        """Install/load spatial extension."""
        DuckDBManager._load_spatial_extension(self.conn)

    @staticmethod
    def _cleanup_temp_file(tmp_path: Path) -> None:
        """Helper function to clean up temporary file if it exists.

        Args:
            tmp_path: Path to the temporary file to clean up.
        """
        try:
            if tmp_path.exists():
                tmp_path.unlink()
                logger.info(f"Cleaned up temporary file: {tmp_path}")
        except duckdb.Error as cleanup_error:
            error_msg = f"Failed to clean up temporary file {tmp_path}: {cleanup_error}"
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

    @staticmethod
    def save_df_to_parquet(
        df: pd.DataFrame,
        output_file_name: str,
        engine: str = "pyarrow",
        overwrite: bool = True,
    ):
        """Save a DataFrame to a Parquet file.

        Args:
            df: The DataFrame to save.
            output_file_name: The name of the output Parquet file (without extension).
            engine: The Parquet engine to use.
            overwrite: Whether to overwrite existing files.
        """
        if not output_file_name or not output_file_name.strip():
            error_msg = "Output file name must not be empty"
            handle_error(
                logger=logger,
                error_msg=error_msg,
                exc_class=ValueError,
            )

        if df.empty:
            error_msg = "Cannot save empty DataFrame"
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        parquet_path = Path(Config.DUCKDB_DATA_DIR) / f"{output_file_name}.parquet"
        tmp_path = parquet_path.with_suffix(".tmp")

        try:
            if parquet_path.exists() and not overwrite:
                logger.warning(
                    f"File '{parquet_path}' already exists and overwrite=False. Skipping save."
                )
                return

            df.to_parquet(tmp_path, engine=engine, index=False)

            tmp_path.replace(parquet_path)

            if not parquet_path.exists():
                error_msg = (
                    f"Parquet file '{parquet_path}' was not created after rename."
                )
                handle_error(
                    logger=logger,
                    error_msg=error_msg,
                    exc_class=RuntimeError,
                )

            file_size = parquet_path.stat().st_size
            logger.info(
                f"DataFrame saved to Parquet '{parquet_path}' successfully. "
                f"Size: {file_size:,} bytes, Rows: {len(df):,}"
            )
        except (OSError, IOError) as e:
            DuckDBManager._cleanup_temp_file(tmp_path=tmp_path)
            error_msg = f"File system error saving DataFrame to Parquet: {e}"
            handle_error(
                logger=logger,
                error_msg=error_msg,
                exc_class=RuntimeError,
            )
        except RuntimeError:
            DuckDBManager._cleanup_temp_file(tmp_path=tmp_path)
            raise
        except Exception as e:
            DuckDBManager._cleanup_temp_file(tmp_path=tmp_path)
            error_msg = f"Unexpected error saving DataFrame to Parquet: {e}"
            handle_error(
                logger=logger,
                error_msg=error_msg,
                exc_class=RuntimeError,
            )

    @staticmethod
    def _resolve_column_alias_gdf(
        gdf_copy: gpd.GeoDataFrame, col: str
    ) -> gpd.GeoDataFrame:
        """Apply column alias resolution for one non-geometry column of a GeoDataFrame.

        Args:
            gdf_copy: Working copy of the GeoDataFrame (modified in place).
            col: Column name to check against ColumnMappings.

        Returns:
            The (possibly modified) GeoDataFrame copy.

        Raises:
            ValueError: If the alias and canonical columns contain conflicting values.
        """
        mapping = ColumnMappings.find(col.lower().strip())
        if not (mapping and mapping.value.canonical != col):
            return gdf_copy

        canonical_name = mapping.value.canonical
        # Only rename if canonical name doesn't already exist (avoid duplicates)
        if canonical_name not in gdf_copy.columns:
            gdf_copy.rename(columns={col: canonical_name}, inplace=True)
            logger.info(
                f"Renamed column '{col}' to '{canonical_name}' during Parquet export"
            )
        else:
            # Both alias and canonical exist — compare values to decide
            alias_vals = gdf_copy[col].reset_index(drop=True)
            canonical_vals = gdf_copy[canonical_name].reset_index(drop=True)
            if alias_vals.equals(canonical_vals):
                gdf_copy.drop(columns=[col], inplace=True)
                logger.info(
                    f"Dropped redundant alias column '{col}' — identical to canonical '{canonical_name}'"
                )
            else:
                error_msg = (
                    f"Column conflict: alias '{col}' and canonical '{canonical_name}' "
                    f"contain different values. Cannot determine authoritative source."
                )
                handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)
        return gdf_copy

    @staticmethod
    def save_gdf_to_geoparquet(
        gdf: gpd.GeoDataFrame,
        output_file_name: str,
        engine: str = "pyarrow",
        overwrite: bool = True,
    ):
        """Save a GeoDataFrame to a GeoParquet file.

        Args:
            gdf: The GeoDataFrame to save.
            output_file_name: The name of the output GeoParquet file (without extension).
            engine: The Parquet engine to use.
            overwrite: Whether to overwrite existing files.
        """
        if not output_file_name or not output_file_name.strip():
            error_msg = "Output file name must not be empty"
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        if gdf.empty:
            error_msg = "Cannot save empty GeoDataFrame"
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        parquet_path = Path(Config.DUCKDB_DATA_DIR) / f"{output_file_name}.parquet"
        tmp_path = parquet_path.with_suffix(".tmp")

        if parquet_path.exists() and overwrite is not True:
            error_msg = f"File '{parquet_path}' already exists and overwrite=False"
            handle_error(logger=logger, error_msg=error_msg, exc_class=FileExistsError)

        try:
            tmp_path.parent.mkdir(parents=True, exist_ok=True)

            if tmp_path.exists():
                logger.warning(f"Removing existing temp file: {tmp_path}")
                tmp_path.unlink()

            gdf_copy = gdf.copy()

            # Apply column normalization to rename ID column aliases to canonical names
            for col in gdf_copy.columns:
                # Skip geometry column
                if col == gdf_copy.geometry.name:
                    continue
                gdf_copy = DuckDBManager._resolve_column_alias_gdf(gdf_copy, col)

            # Ensure output directory exists
            Path(Config.DUCKDB_DATA_DIR).mkdir(parents=True, exist_ok=True)

            # Use a temporary file and then rename to avoid partial writes
            parquet_path = Path(Config.DUCKDB_DATA_DIR) / f"{output_file_name}.parquet"
            tmp_path = parquet_path.with_suffix(".tmp")

            # Save to GeoParquet
            gdf_copy.to_parquet(tmp_path, engine=engine, index=False)

            if not tmp_path.exists():
                error_msg = f"Temporary file '{tmp_path}' was not created."
                handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

            tmp_path.replace(parquet_path)

            if not parquet_path.exists():
                error_msg = f"Failed to create GeoParquet file at '{parquet_path}'."
                handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

            file_size = parquet_path.stat().st_size
            logger.info(
                f"GeoDataFrame saved to GeoParquet '{parquet_path}' successfully. "
                f"Size: {file_size:,} bytes, Rows: {len(gdf):,}",
                table=output_file_name,
            )

        except (OSError, IOError) as e:
            error_msg = f"File system error saving GeoDataFrame to GeoParquet: {e}"
            DuckDBManager._cleanup_temp_file(tmp_path=tmp_path)
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)
        except duckdb.Error as e:
            error_msg = f"Unexpected error saving GeoDataFrame to GeoParquet: {e}"
            DuckDBManager._cleanup_temp_file(tmp_path=tmp_path)
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

    @staticmethod
    def _unify_chunk_schemas(chunk_files: list[Path]) -> pa.Schema:
        """Build the schema of a combined file from all of its chunks.

        A text column has no Arrow type in a chunk where it is entirely NULL, and
        its string type can differ between chunks. The GeoParquet metadata comes
        from the first chunk, with each geometry bbox widened to cover every chunk.

        Args:
            chunk_files: Staged chunk files, in order.

        Returns:
            The unified Arrow schema, carrying the combined `geo` metadata.
        """
        schemas = [pq.read_schema(chunk_file) for chunk_file in chunk_files]
        metadata = dict(schemas[0].metadata or {})
        chunk_geos = [json.loads(s.metadata[b"geo"]) for s in schemas]

        geo = chunk_geos[0]
        for name, column in geo["columns"].items():
            bboxes = [chunk["columns"][name].get("bbox") for chunk in chunk_geos]
            if all(bboxes):
                column["bbox"] = [
                    *map(min, zip(*(bbox[:2] for bbox in bboxes), strict=True)),
                    *map(max, zip(*(bbox[2:] for bbox in bboxes), strict=True)),
                ]
            else:
                column.pop("bbox", None)
        metadata[b"geo"] = json.dumps(geo).encode()

        return pa.unify_schemas(schemas, promote_options="permissive").with_metadata(
            metadata
        )

    @staticmethod
    def finalize_chunked_geoparquet(table: str) -> None:
        """Combine a table's per-chunk staged Parquet files into one final file.

        Reads every part*.parquet file staged under
        Config.DUCKDB_DATA_DIR/.chunks/<table>/ (written once per chunk by
        save_gdf_to_geoparquet, via _process_spatial_table's chunk_index
        handling) and combines them into a single <table>.parquet using the
        same tmp-file-then-atomic-rename idiom as every other export in this
        class, then removes the staging directory.

        Args:
            table: Table name whose staged chunks should be combined.

        Raises:
            RuntimeError: If no staged chunk files are found, or the combine
                query fails.
        """
        staging_dir = Path(Config.DUCKDB_DATA_DIR) / ".chunks" / table
        chunk_files = sorted(staging_dir.glob("*.parquet"))
        if not chunk_files:
            error_msg = (
                f"No staged chunk files found for table '{table}' in {staging_dir}"
            )
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

        parquet_path = Path(Config.DUCKDB_DATA_DIR) / f"{table}.parquet"
        tmp_path = parquet_path.with_suffix(".tmp")

        try:
            schema = DuckDBManager._unify_chunk_schemas(chunk_files)
            with pq.ParquetWriter(tmp_path, schema) as writer:
                for chunk_file in chunk_files:
                    for batch in pq.ParquetFile(chunk_file).iter_batches():
                        writer.write_table(pa.Table.from_batches([batch]).cast(schema))
        except (
            pa.ArrowInvalid,
            pa.ArrowNotImplementedError,
            pa.ArrowTypeError,
            OSError,
            ValueError,
        ) as e:
            error_msg = f"Failed to combine chunked GeoParquet for table '{table}': {e}"
            DuckDBManager._cleanup_temp_file(tmp_path=tmp_path)
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

        tmp_path.replace(parquet_path)

        for chunk_file in chunk_files:
            chunk_file.unlink()
        staging_dir.rmdir()

        logger.info(
            "chunked_geoparquet_finalized",
            table=table,
            output_path=str(parquet_path),
            chunk_count=len(chunk_files),
        )

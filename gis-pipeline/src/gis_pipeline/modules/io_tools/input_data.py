"""Input discovery and reading: geodata, layers, CSVs, GeoPackage foreign keys."""

import re
import sqlite3
from difflib import get_close_matches
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyogrio
import structlog

from gis_pipeline.core.config import Config
from gis_pipeline.core.utils import harmonize_name
from gis_pipeline.services.mapping import (
    ColumnMappings,
    CSVDataRegistryForSourceCRS,
    EsriSystemLayerPatterns,
    NamingPatterns,
    QGISInternalLayers,
    SupportedRasterFormats,
    SupportedVectorFormats,
)

logger = structlog.get_logger()


def _is_esri_network_table(vector_file: Path, layer: str) -> bool:
    """Tell whether a layer is a table ESRI stores for a geometric network.

    These are the non-spatial ``N_<number>_<name>`` tables of a file
    geodatabase. The layer metadata is read only for a matching name, and a
    layer whose metadata cannot be read is not treated as one, so the caller
    meets the read error on the normal path and reports it.
    """
    if vector_file.suffix.lower() != SupportedVectorFormats.GDB.value:
        return False
    pattern = EsriSystemLayerPatterns.GEOMETRIC_NETWORK_TABLE.value
    if not re.fullmatch(pattern, layer, flags=re.IGNORECASE):
        return False
    try:
        return pyogrio.read_info(vector_file, layer=layer)["geometry_type"] is None
    except Exception as e:  # noqa: BLE001 - unreadable layer is skipped
        logger.warning(
            "layer_metadata_unreadable",
            file=vector_file.name,
            layer=layer,
            error=str(e),
        )
        return False


def is_ingested_layer(vector_file: Path, layer: str) -> bool:
    """Tell whether a layer of a vector source is ingested.

    QGIS internal layers and ESRI geometric-network system tables are left
    out, and each skip is logged.

    Args:
        vector_file: Path to the vector file.
        layer: Layer name inside the file.

    Returns:
        False for a layer the pipeline must skip.
    """
    if layer.lower() in {e.value for e in QGISInternalLayers}:
        reason = "qgis_internal_layer"
    elif _is_esri_network_table(vector_file, layer):
        reason = "esri_network_table"
    else:
        return True
    logger.info("layer_skipped", file=vector_file.name, layer=layer, reason=reason)
    return False


def read_source_dtypes(vector_file: Path, layer: str) -> dict[str, str]:
    """Read the field types a vector layer declares, regardless of its values.

    Args:
        vector_file: Path to the vector file.
        layer: Layer name inside the file.

    Returns:
        Mapping of field name to the dtype name reported by pyogrio.
    """
    info = pyogrio.read_info(vector_file, layer=layer)
    return {
        field: str(dtype)
        for field, dtype in zip(info["fields"], info["dtypes"], strict=True)
    }


def apply_source_dtypes(
    gdf: gpd.GeoDataFrame, source_dtypes: dict[str, str]
) -> gpd.GeoDataFrame:
    """Give a chunk the types its layer declares, so that all chunks share a schema.

    Without this, pandas infers types from each chunk's values: an integer field
    with NULLs becomes float64, and a float field can look like an integer.

    Args:
        gdf: Chunk read from the layer.
        source_dtypes: Mapping returned by read_source_dtypes.

    Returns:
        The same GeoDataFrame with its columns cast.
    """
    for col, dtype in source_dtypes.items():
        if col not in gdf.columns:
            continue
        if dtype.startswith(("int", "uint")):
            gdf[col] = gdf[col].astype("Int64")
        elif dtype.startswith("float"):
            gdf[col] = gdf[col].astype("float64")
    return gdf


def discover_geodata(input_path: Path) -> dict[str, list[Path]]:
    """Discover vector and raster data files in the input directory.

    Args:
        input_path: Path to the directory containing input data files.

    Returns:
        Dictionary with keys 'vectors' and 'rasters', each containing a list of Paths.
    """
    rasters: list[Path] = []
    vectors: list[Path] = []

    raster_extensions = {e.value for e in SupportedRasterFormats}
    vector_extensions = {e.value for e in SupportedVectorFormats}

    for item in input_path.rglob("*"):
        # Handle directories for GeoDatabases (.gdb)
        if item.is_dir():
            if item.suffix.lower() in vector_extensions:
                vectors.append(item)
                continue  # .gdb is a directory-based vector format; process as a single unit, not by its contents

        else:
            if item.suffix.lower() in raster_extensions:
                rasters.append(item)
            elif item.suffix.lower() in vector_extensions:
                vectors.append(item)

    logger.info(
        "geodata_discovered", raster_count=len(rasters), vector_count=len(vectors)
    )
    return {"rasters": rasters, "vectors": vectors}


def read_csv_file(
    vector_file: Path, encodings: list[str] | None = None, **read_csv_kwargs: object
) -> pd.DataFrame:
    """Utility to centralise pd.read_csv calls with sensible defaults and encoding fallback.

    - Tries a list of encodings (utf-8, latin1 by default).
    - Uses pandas' sep autodetection (engine='python', sep=None) so both ',' and ';' CSVs are accepted.
    - Accepts additional pd.read_csv kwargs via read_csv_kwargs.

    Args:
        vector_file: Path to the CSV file to read.
        encodings: List of encodings to try. Defaults to ['utf-8', 'latin1'].
        **read_csv_kwargs: Additional keyword arguments to pass to pd.read_csv.

    Returns:
        DataFrame read from the CSV file.

    Raises:
        ValueError: If ``encodings`` is empty.
        Exception: The error of the last encoding tried, when every one fails.
    """
    if encodings is None:
        encodings = ["utf-8", "latin1"]

    last_exc: Exception | None = None
    for enc in encodings:
        try:
            # use sep=None with engine='python' to let pandas sniff delimiter
            df = pd.read_csv(
                vector_file, encoding=enc, sep=None, engine="python", **read_csv_kwargs
            )
            logger.debug("csv_read", path=str(vector_file), encoding=enc)
            return df
        except Exception as e:  # noqa: BLE001 - next encoding is tried
            logger.debug(
                "csv_read_encoding_failed",
                path=str(vector_file),
                encoding=enc,
                error=str(e),
            )
            last_exc = e

    logger.error("csv_read_failed", path=str(vector_file), encodings=encodings)
    if last_exc is None:
        raise ValueError(f"No encodings provided to read CSV {vector_file}")
    raise last_exc


def _harmonize_pg_name(name: str) -> str:
    """Return ``name`` harmonized the way ingestion names tables and columns."""
    return harmonize_name(
        name, NamingPatterns.PATTERN_GDF_NAME.value, Config.POSTGRES_MAX_NAME_LENGTH
    )


def _append_layer_fk_defs(
    cursor: sqlite3.Cursor,
    sqlite_table: str,
    layer_name_map: dict[str, str],
    gpkg_path: Path,
    fk_defs: list[dict[str, str]],
) -> None:
    """Append the foreign keys one GeoPackage layer declares to ``fk_defs``.

    Appends in place so a layer that fails part-way keeps the definitions it
    already produced; returning a new list would lose them.

    Args:
        cursor: Cursor on the open GeoPackage.
        sqlite_table: Layer whose ``PRAGMA foreign_key_list`` is read.
        layer_name_map: {SQLite layer name → harmonized PostgreSQL table name}.
        gpkg_path: Path of the GeoPackage, for the log events.
        fk_defs: List the pg-safe definitions are appended to.
    """
    pg_table = layer_name_map[sqlite_table]
    cursor.execute("SELECT * FROM pragma_foreign_key_list(?)", (sqlite_table,))
    for row in cursor.fetchall():
        # Columns: id, seq, table, from, to, on_update, on_delete, match
        _, _, ref_table, from_col, to_col = row[:5]
        pg_ref = layer_name_map.get(ref_table)
        if pg_ref is None:
            logger.warning(
                "gpkg_fk_unknown_ref_table",
                from_table=sqlite_table,
                ref_table=ref_table,
                path=str(gpkg_path),
            )
            continue
        if to_col is None:
            cursor.execute(
                "SELECT name FROM pragma_table_info(?) WHERE pk > 0", (ref_table,)
            )
            primary_key = cursor.fetchall()
            if len(primary_key) != 1:
                logger.warning(
                    "gpkg_fk_unsupported_parent_key",
                    from_table=sqlite_table,
                    from_col=from_col,
                    ref_table=ref_table,
                    primary_key_columns=len(primary_key),
                    path=str(gpkg_path),
                )
                continue
            to_col = primary_key[0][0]
        fk_defs.append(
            {
                "from_table": pg_table,
                "from_col": _harmonize_pg_name(from_col),
                "to_table": pg_ref,
                "to_col": _harmonize_pg_name(to_col),
            }
        )


def extract_gpkg_fk_schema(
    gpkg_path: Path,
    layer_name_map: dict[str, str],
) -> list[dict[str, str]]:
    """Extract foreign key relationships from a GeoPackage file.

    Reads SQLite PRAGMA foreign_key_list for each layer in layer_name_map,
    maps table and column names through harmonize_name(), and returns FK
    definitions ready for PostGISManager.apply_foreign_keys().

    Args:
        gpkg_path: Path to the .gpkg file.
        layer_name_map: {original SQLite layer name → harmonized PostgreSQL table name}.
            Built by the caller using the same harmonization applied during ingestion.

    Returns:
        List of dicts with keys {from_table, from_col, to_table, to_col}, all
        pg-safe. Never raises: an unreadable layer is skipped (gpkg_fk_layer_failed,
        then gpkg_fk_partial_extraction lists the lost layers), and a file that
        cannot be opened yields [] (gpkg_fk_extraction_failed).
    """
    fk_defs: list[dict[str, str]] = []
    failed_layers: list[str] = []
    try:
        with sqlite3.connect(str(gpkg_path)) as conn:
            cursor = conn.cursor()
            for sqlite_table in layer_name_map:
                try:
                    _append_layer_fk_defs(
                        cursor, sqlite_table, layer_name_map, gpkg_path, fk_defs
                    )
                # One layer's FKs must not drop the others.
                except Exception as exc:  # noqa: BLE001
                    failed_layers.append(sqlite_table)
                    logger.warning(
                        "gpkg_fk_layer_failed",
                        layer=sqlite_table,
                        path=str(gpkg_path),
                        error=str(exc),
                    )
    except Exception as exc:  # noqa: BLE001 - FKs are optional
        logger.warning("gpkg_fk_extraction_failed", path=str(gpkg_path), error=str(exc))

    if failed_layers:
        logger.warning(
            "gpkg_fk_partial_extraction",
            path=str(gpkg_path),
            failed_layers=failed_layers,
            extracted=len(fk_defs),
        )
    return fk_defs


def detect_non_spatial_csv(csv_files: list[Path]) -> list[Path]:
    """Detect CSVs and classify as non-spatial.

    Args:
        csv_files: List of Path objects pointing to CSV files.

    Returns:
        List of Paths to non-spatial CSV files.
    """
    known_csv_stems = {e.value[0].lower() for e in CSVDataRegistryForSourceCRS}

    non_spatial_files: list[Path] = []

    for csv_file in csv_files:
        stem = csv_file.stem.lower()

        if not get_close_matches(stem, known_csv_stems, n=1, cutoff=0.8):
            try:
                df = pd.read_csv(csv_file, nrows=3)  # Only read first 3 rows for speed
                columns_lower = [c.lower() for c in df.columns]

                lat_cols = ColumnMappings.LATITUDE.value.all_names()
                lon_cols = ColumnMappings.LONGITUDE.value.all_names()

                if not any(c in columns_lower for c in lat_cols) or not any(
                    c in columns_lower for c in lon_cols
                ):
                    non_spatial_files.append(csv_file)

            except Exception:  # noqa: BLE001 - unreadable CSV counts as non-spatial
                # If the CSV is unreadable, consider it non-spatial
                non_spatial_files.append(csv_file)

    return non_spatial_files

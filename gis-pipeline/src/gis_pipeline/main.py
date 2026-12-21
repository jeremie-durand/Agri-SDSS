"""Command-line entry point: discover the input, run the vector and raster pipelines.

The heavy stack (fiona, geopandas, the DB managers) is imported inside the
functions that use it, so --help, generate_args_md and make smoke-entrypoints
stay light.
"""

import argparse
import shutil
import sys
import uuid
from pathlib import Path
from typing import Literal, overload

import structlog

from gis_pipeline.core.config import Config
from gis_pipeline.core.exceptions import RasterProcessingError

logger = structlog.get_logger()

ReportData = dict[str, dict[str, int]]


@overload
def parse_args(return_parser: Literal[False] = False) -> argparse.Namespace: ...


@overload
def parse_args(return_parser: Literal[True]) -> argparse.ArgumentParser: ...


def parse_args(
    return_parser: bool = False,
) -> argparse.Namespace | argparse.ArgumentParser:
    """Parse command-line arguments for the geoprocessing pipeline.

    Args:
        return_parser: Return the parser itself instead of the parsed
            arguments (generate_args_md reads it).

    Returns:
        The parsed arguments, or the parser when return_parser is True.
    """
    parser = argparse.ArgumentParser(description="Run the geoprocessing pipeline.")

    parser.add_argument(
        "--input",
        type=Path,
        default=Path(Config.INPUT_DATA_PATH),
        help="Path to the input source for data ingestion.",
    )
    parser.add_argument(
        "--crs",
        type=int,
        default=Config.GLOBAL_CRS,
        help="Global CRS to reproject all data to (EPSG code).",
    )
    parser.add_argument(
        "--collection",
        type=str,
        default=Config.STAC_COLLECTION_ID,
        help="Collection ID to associate with the ingested data.",
    )

    if return_parser:
        return parser
    return parser.parse_args()


def _process_non_spatial_csvs(
    vector_files: list[Path], report_data: ReportData
) -> list[Path]:
    """Write each CSV without coordinate columns to Parquet only.

    Args:
        vector_files: Every vector file of the run.
        report_data: The run's report counters, updated in place.

    Returns:
        The non-spatial CSVs found; empty when their detection failed.
    """
    from gis_pipeline.modules.db.duckdb_utils import DuckDBManager
    from gis_pipeline.modules.io_tools.input_data import (
        detect_non_spatial_csv,
        read_csv_file,
    )

    non_spatial_csv_files: list[Path] = []
    try:
        csv_files = [vf for vf in vector_files if vf.suffix.lower() == ".csv"]
        non_spatial_csv_files = detect_non_spatial_csv(csv_files=csv_files) or []
        report_data["vector_data"]["non_spatial_csv"] += len(non_spatial_csv_files)

        if non_spatial_csv_files:
            with DuckDBManager() as duckdb_manager:
                for non_spatial_csv_file in non_spatial_csv_files:
                    df = read_csv_file(vector_file=non_spatial_csv_file)
                    duckdb_manager.save_df_to_parquet(
                        df=df,
                        output_file_name=non_spatial_csv_file.stem,
                    )
    except Exception as e:  # noqa: BLE001 - counted in the run report; the run goes on
        logger.error("non_spatial_csv_failed", error=str(e))
        report_data["vector_data"]["errors"] += 1
    return non_spatial_csv_files


def _process_spatial_csv(
    vector_file: Path, args: argparse.Namespace, report_data: ReportData
) -> None:
    """Load a spatial CSV in one shot (they are small by nature).

    Args:
        vector_file: The CSV with coordinate columns.
        args: Parsed command-line arguments.
        report_data: The run's report counters, updated in place.
    """
    from gis_pipeline.modules.processing.geoprocessing import (
        GeoprocessingVector,
        geoprocessing_vector_data,
    )

    try:
        gdf_list = GeoprocessingVector.convert_vector_files_to_gdf([vector_file])
        if gdf_list:
            geoprocessing_vector_data(
                gdf_list=gdf_list,
                target_crs=args.crs,
                collection_id=args.collection,
            )
            report_data["vector_data"]["processed"] += len(gdf_list)
    except Exception as e:  # noqa: BLE001 - counted in the run report; the run goes on
        logger.error("spatial_csv_failed", file=vector_file.name, error=str(e))
        report_data["vector_data"]["errors"] += 1


def _load_layer_chunks(
    vector_file: Path,
    layer: str,
    clean_name: str,
    total_rows: int,
    is_chunked: bool,
    source_dtypes: dict[str, str],
    args: argparse.Namespace,
) -> None:
    """Read one layer CHUNK_SIZE rows at a time and process each chunk.

    The first chunk replaces the table and later ones append to it, with
    gid_offset keeping gids unique; a layer of more than one chunk stages its
    GeoParquet parts under .chunks/.

    Args:
        vector_file: The file holding the layer.
        layer: The layer name.
        clean_name: The layer's table name.
        total_rows: The layer's row count.
        is_chunked: Whether the layer spans more than one chunk.
        source_dtypes: The source column types to restore on each chunk.
        args: Parsed command-line arguments.
    """
    import geopandas as gpd

    from gis_pipeline.modules.io_tools.input_data import apply_source_dtypes
    from gis_pipeline.modules.processing.geoprocessing import (
        geoprocessing_vector_data,
    )
    from gis_pipeline.services.mapping import CHUNK_SIZE

    for chunk_idx, start in enumerate(range(0, total_rows, CHUNK_SIZE)):
        gdf_chunk = gpd.read_file(
            vector_file, layer=layer, rows=slice(start, start + CHUNK_SIZE)
        )
        gdf_chunk = apply_source_dtypes(gdf_chunk, source_dtypes)

        geoprocessing_vector_data(
            gdf_list=[(clean_name, gdf_chunk)],
            target_crs=args.crs,
            collection_id=args.collection,
            override_method="replace" if chunk_idx == 0 else "append",
            write_parquet=True,
            gid_offset=start,
            chunk_index=chunk_idx if is_chunked else None,
        )


def _process_vector_layer(
    vector_file: Path, layer: str, multi_layer: bool, args: argparse.Namespace
) -> tuple[str, bool] | None:
    """Load one layer into PostGIS and GeoParquet, chunk by chunk.

    Args:
        vector_file: The file holding the layer.
        layer: The layer name.
        multi_layer: Whether the file has more than one ingested layer, so the
            table name carries the layer name.
        args: Parsed command-line arguments.

    Returns:
        The table name and whether the layer was chunked, or None for an
        empty layer, which is skipped.
    """
    import fiona

    from gis_pipeline.modules.io_tools.input_data import read_source_dtypes
    from gis_pipeline.modules.processing.geoprocessing import GeoprocessingVector
    from gis_pipeline.services.mapping import CHUNK_SIZE

    with fiona.open(vector_file, layer=layer) as src:
        total_rows = len(src)

    if total_rows == 0:
        logger.info("empty_layer_skipped", layer=layer, file=vector_file.name)
        return None

    raw_name = (
        f"{vector_file.stem}_{layer.strip()}" if multi_layer else vector_file.stem
    )
    clean_name = GeoprocessingVector._harmonize_name_gdf(name=raw_name)
    is_chunked = total_rows > CHUNK_SIZE
    source_dtypes = read_source_dtypes(vector_file, layer)

    if is_chunked:
        staging_dir = Path(Config.DUCKDB_DATA_DIR) / ".chunks" / clean_name
        if staging_dir.exists():
            shutil.rmtree(staging_dir)

    _load_layer_chunks(
        vector_file, layer, clean_name, total_rows, is_chunked, source_dtypes, args
    )
    return clean_name, is_chunked


def _finalize_chunked_layer(clean_name: str) -> None:
    """Combine a chunked layer's GeoParquet parts, then rebuild its .duckdb.

    Args:
        clean_name: The layer's table name.
    """
    from gis_pipeline.modules.db.duckdb_utils import DuckDBManager
    from gis_pipeline.modules.db.materialize_trigger import (
        trigger_materialize_and_notify,
    )

    DuckDBManager.finalize_chunked_geoparquet(clean_name)
    trigger_materialize_and_notify(clean_name)


def _apply_gpkg_foreign_keys(
    vector_file: Path, fk_layer_name_map: dict[str, str]
) -> None:
    """Re-apply a GeoPackage's foreign keys between its loaded tables.

    A failure is logged and not counted: the tables stay loaded.

    Args:
        vector_file: The GeoPackage.
        fk_layer_name_map: Each loaded layer's table name, by layer name.
    """
    from gis_pipeline.modules.db.pg_utils import PostGISManager
    from gis_pipeline.modules.io_tools.input_data import extract_gpkg_fk_schema

    try:
        fk_defs = extract_gpkg_fk_schema(vector_file, fk_layer_name_map)
        if fk_defs:
            with PostGISManager() as pg_manager:
                pg_manager.apply_foreign_keys(fk_defs)
            logger.info("gpkg_fk_applied", file=vector_file.name, count=len(fk_defs))
    # FKs are optional; the layers are already loaded.
    except Exception as e:  # noqa: BLE001
        logger.warning("gpkg_fk_failed", file=vector_file.name, error=str(e))


def _process_vector_file_layers(
    vector_file: Path, args: argparse.Namespace, report_data: ReportData
) -> None:
    """Load every ingested layer of one file, then its GeoPackage foreign keys.

    One layer at a time, and one chunk at a time within it, bounds peak RAM.

    Args:
        vector_file: Any vector file but a CSV.
        args: Parsed command-line arguments.
        report_data: The run's report counters, updated in place.
    """
    import fiona

    from gis_pipeline.modules.io_tools.input_data import is_ingested_layer

    try:
        all_layers = fiona.listlayers(vector_file)
    except Exception as e:  # noqa: BLE001 - counted in the run report; the run goes on
        logger.warning("vector_layers_unlisted", file=vector_file.name, error=str(e))
        report_data["vector_data"]["errors"] += 1
        return

    valid_layers = [
        layer for layer in all_layers if is_ingested_layer(vector_file, layer)
    ]
    is_gpkg = vector_file.suffix.lower() == ".gpkg"
    fk_layer_name_map: dict[str, str] = {}

    for layer in valid_layers:
        try:
            loaded = _process_vector_layer(
                vector_file, layer, len(valid_layers) > 1, args
            )
            if loaded is None:
                continue
            clean_name, is_chunked = loaded
            if is_gpkg:
                fk_layer_name_map[layer] = clean_name
            report_data["vector_data"]["processed"] += 1
            if is_chunked:
                _finalize_chunked_layer(clean_name)
        # Counted in the run report; the run goes on.
        except Exception as e:  # noqa: BLE001
            logger.error(
                "vector_layer_failed", layer=layer, file=vector_file.name, error=str(e)
            )
            report_data["vector_data"]["errors"] += 1

    if is_gpkg and fk_layer_name_map:
        _apply_gpkg_foreign_keys(vector_file, fk_layer_name_map)


def process_vector_pipeline(
    vector_files: list[Path], args: argparse.Namespace, report_data: ReportData
) -> None:
    """Process vector data.

    Non-spatial CSVs go to Parquet only, spatial CSVs load in one shot, and
    every other file is loaded layer by layer; GEE flags are stamped last.

    Args:
        vector_files: List of vector file paths to process.
        args: Parsed command-line arguments.
        report_data: Dictionary to store processing report data.
    """
    from gis_pipeline.modules.processing.geoprocessing import (
        stamp_gee_flags_on_field_boundaries,
    )

    if len(vector_files) == 0:
        logger.info("vector_pipeline_skipped", reason="no_files")
        report_data["vector_data"]["skipped"] += 1
        return

    non_spatial_csv_files = _process_non_spatial_csvs(vector_files, report_data)
    spatial_files = [vf for vf in vector_files if vf not in non_spatial_csv_files]

    for vector_file in spatial_files:
        if vector_file.suffix.lower() == ".csv":
            _process_spatial_csv(vector_file, args, report_data)
        else:
            _process_vector_file_layers(vector_file, args, report_data)

    # Runs after every vector layer, so som_field_boundaries is loaded first.
    stamp_gee_flags_on_field_boundaries()


def process_raster_pipeline(
    raster_files: list[Path], args: argparse.Namespace, report_data: ReportData
) -> None:
    """Process raster data.

    Args:
        raster_files: List of raster file paths to process.
        args: Parsed command-line arguments.
        report_data: Dictionary to store processing report data.
    """
    from gis_pipeline.modules.processing.geoprocessing import geoprocessing_raster_data

    if len(raster_files) == 0:
        logger.info("raster_pipeline_skipped", reason="no_files")
        report_data["raster_data"]["skipped"] += 1

    else:
        try:
            geoprocessing_raster_data(
                rasters=raster_files,
                target_crs=args.crs,
                stac_collection_id=args.collection,
                api_url=Config.STAC_API_URL,
            )
            report_data["raster_data"]["processed"] += len(raster_files)
        except RasterProcessingError as e:
            logger.error("raster_processing_failed", error=str(e))
            report_data["raster_data"]["errors"] += 1


def _new_report() -> ReportData:
    """Return the run report with every counter at zero.

    Returns:
        The vector_data and raster_data counters.
    """
    return {
        "vector_data": {
            "processed": 0,
            "errors": 0,
            "skipped": 0,
            "non_spatial_csv": 0,
        },
        "raster_data": {"processed": 0, "errors": 0, "skipped": 0},
    }


def _exit_on_errors(report_data: ReportData) -> None:
    """Exit with status 1 when either pipeline counted an error.

    Args:
        report_data: The run's report counters.
    """
    if report_data["vector_data"]["errors"] or report_data["raster_data"]["errors"]:
        sys.exit(1)


def main() -> None:
    """Run the geoprocessing pipeline.

    Parses the arguments, sets up logging, discovers the input, runs the
    vector pipeline (files -> PostGIS/GeoParquet -> vector-api) and the raster
    pipeline (files -> COG -> PostGIS -> STAC API), then logs the run report.
    """
    from gis_pipeline.core.logging_setup import setup_logging
    from gis_pipeline.core.utils import (
        add_section_to_logger,
        generate_processing_report,
    )
    from gis_pipeline.modules.io_tools.input_data import discover_geodata

    setup_logging()
    structlog.contextvars.bind_contextvars(run_id=str(uuid.uuid4())[:8])

    global logger
    logger = structlog.get_logger()

    args = parse_args()

    add_section_to_logger(logger, "EOAPI Geoprocessing Pipeline")
    report_data = _new_report()

    add_section_to_logger(logger, "Discovering geospatial data in input path")
    geodata = discover_geodata(args.input)

    add_section_to_logger(logger, "Processing vector data pipeline")
    process_vector_pipeline(
        vector_files=geodata["vectors"],
        args=args,
        report_data=report_data,
    )

    add_section_to_logger(logger, "Processing raster data pipeline")
    process_raster_pipeline(
        raster_files=geodata["rasters"],
        args=args,
        report_data=report_data,
    )

    generate_processing_report(log=logger, report_data=report_data)
    _exit_on_errors(report_data)


if __name__ == "__main__":
    main()

"""Unit tests for gis_pipeline/main.py — CLI parsing and pipeline orchestration."""

import argparse
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import geopandas as gpd
import pandas as pd
import pytest
import structlog
from gis_pipeline import main as main_module
from gis_pipeline.main import process_vector_pipeline
from gis_pipeline.modules.processing.geoprocessing import GeoprocessingVector
from shapely.geometry import Point
from structlog.testing import capture_logs

ROOT_LEVEL_AT_IMPORT: int = logging.getLogger().level

# ------------------------------------------
# parse_args
# ------------------------------------------


@pytest.mark.unit
def test_parse_args_return_parser_true_gives_argumentparser():
    """parse_args(return_parser=True) must return an ArgumentParser, not a Namespace."""
    from gis_pipeline.main import parse_args

    result = parse_args(return_parser=True)
    assert isinstance(result, argparse.ArgumentParser)


@pytest.mark.unit
def test_parse_args_defaults_match_config():
    """Default argument values must match Config class constants."""
    from gis_pipeline.core.config import Config
    from gis_pipeline.main import parse_args

    parser = parse_args(return_parser=True)
    args = parser.parse_args([])

    assert args.crs == Config.GLOBAL_CRS
    assert args.collection == Config.STAC_COLLECTION_ID
    assert args.input == Path(Config.INPUT_DATA_PATH)


@pytest.mark.unit
def test_parse_args_custom_crs():
    """--crs flag must override the default CRS value."""
    from gis_pipeline.main import parse_args

    parser = parse_args(return_parser=True)
    args = parser.parse_args(["--crs", "32198"])

    assert args.crs == 32198


@pytest.mark.unit
def test_parse_args_custom_collection():
    """--collection flag must set the collection ID."""
    from gis_pipeline.main import parse_args

    parser = parse_args(return_parser=True)
    args = parser.parse_args(["--collection", "my-dataset-2024"])

    assert args.collection == "my-dataset-2024"


# ------------------------------------------
# process_vector_pipeline
# ------------------------------------------


def _make_report():
    return {
        "vector_data": {
            "processed": 0,
            "errors": 0,
            "skipped": 0,
            "non_spatial_csv": 0,
        },
        "raster_data": {"processed": 0, "errors": 0, "skipped": 0},
    }


def _make_args(crs=4326, collection="test-collection"):
    return SimpleNamespace(crs=crs, collection=collection)


@pytest.mark.unit
def test_process_vector_pipeline_empty_list_increments_skipped():
    """An empty vector file list must increment the skipped counter and return early."""
    from gis_pipeline.main import process_vector_pipeline

    report_data = _make_report()
    with capture_logs() as logs:
        process_vector_pipeline([], _make_args(), report_data)

    assert report_data["vector_data"]["skipped"] == 1
    assert report_data["vector_data"]["processed"] == 0
    assert logs == [
        {"event": "vector_pipeline_skipped", "reason": "no_files", "log_level": "info"}
    ]


@pytest.mark.unit
def test_process_vector_pipeline_empty_list_does_not_call_geoprocessing():
    """An empty vector file list must not invoke geoprocessing functions."""
    from gis_pipeline.main import process_vector_pipeline

    report_data = _make_report()
    with patch(
        "gis_pipeline.modules.processing.geoprocessing.geoprocessing_vector_data"
    ) as mock_geo:
        process_vector_pipeline([], _make_args(), report_data)
        mock_geo.assert_not_called()


@pytest.mark.unit
def test_process_vector_pipeline_calls_geoprocessing_vector_data():
    """With spatial vector files, geoprocessing_vector_data must be called."""
    import geopandas as gpd
    from gis_pipeline.main import process_vector_pipeline
    from shapely.geometry import Point

    report_data = _make_report()
    fake_files = [Path("/data/input/parcels.geojson")]
    minimal_gdf = gpd.GeoDataFrame(
        {"gid": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326"
    )

    mock_src = MagicMock()
    mock_src.__len__ = MagicMock(return_value=1)
    mock_fiona_open = MagicMock()
    mock_fiona_open.return_value.__enter__ = MagicMock(return_value=mock_src)
    mock_fiona_open.return_value.__exit__ = MagicMock(return_value=False)

    with (
        patch(
            "gis_pipeline.modules.io_tools.input_data.detect_non_spatial_csv",
            return_value=[],
        ),
        patch("fiona.listlayers", return_value=["layer1"]),
        patch("fiona.open", mock_fiona_open),
        patch("geopandas.read_file", return_value=minimal_gdf),
        patch(
            "gis_pipeline.modules.io_tools.input_data.read_source_dtypes",
            return_value={},
        ),
        patch(
            "gis_pipeline.modules.processing.geoprocessing.geoprocessing_vector_data"
        ) as mock_geo,
    ):
        process_vector_pipeline(fake_files, _make_args(), report_data)
        mock_geo.assert_called_once()

    assert report_data["vector_data"]["processed"] == 1


@pytest.mark.unit
def test_process_vector_pipeline_skips_esri_network_tables():
    """Geometric-network tables of a .gdb are neither ingested nor counted."""
    report_data = _make_report()
    gdb_file = Path("/data/input/GRHQ_03AJ.gdb")
    minimal_gdf = gpd.GeoDataFrame(
        {"gid": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326"
    )

    mock_src = MagicMock()
    mock_src.__len__ = MagicMock(return_value=1)
    mock_fiona_open = MagicMock()
    mock_fiona_open.return_value.__enter__ = MagicMock(return_value=mock_src)
    mock_fiona_open.return_value.__exit__ = MagicMock(return_value=False)

    with (
        patch(
            "gis_pipeline.modules.io_tools.input_data.detect_non_spatial_csv",
            return_value=[],
        ),
        patch(
            "fiona.listlayers",
            return_value=["RH_L", "N_1_Desc", "N_1_EDesc", "N_1_FloDir"],
        ),
        patch("fiona.open", mock_fiona_open),
        patch("geopandas.read_file", return_value=minimal_gdf) as mock_read_file,
        patch(
            "gis_pipeline.modules.io_tools.input_data.read_source_dtypes",
            return_value={},
        ),
        patch(
            "gis_pipeline.modules.io_tools.input_data.pyogrio.read_info",
            return_value={"geometry_type": None},
        ),
        patch(
            "gis_pipeline.modules.processing.geoprocessing.geoprocessing_vector_data"
        ) as mock_geo,
    ):
        process_vector_pipeline([gdb_file], _make_args(), report_data)

    mock_geo.assert_called_once()
    assert [call.kwargs["layer"] for call in mock_read_file.call_args_list] == ["RH_L"]
    assert report_data["vector_data"]["processed"] == 1
    assert report_data["vector_data"]["errors"] == 0


@pytest.mark.unit
def test_process_vector_pipeline_gis_error_increments_errors():
    """An error during vector layer reading must increment errors, not raise."""
    from gis_pipeline.main import process_vector_pipeline

    report_data = _make_report()
    fake_files = [Path("/data/input/bad.geojson")]

    with (
        patch(
            "gis_pipeline.modules.io_tools.input_data.detect_non_spatial_csv",
            return_value=[],
        ),
        patch("fiona.listlayers", side_effect=Exception("vector error")),
        capture_logs() as logs,
    ):
        process_vector_pipeline(fake_files, _make_args(), report_data)

    assert report_data["vector_data"]["errors"] == 1
    assert report_data["vector_data"]["processed"] == 0
    assert {
        "event": "vector_layers_unlisted",
        "file": "bad.geojson",
        "error": "vector error",
        "log_level": "warning",
    } in logs


# ------------------------------------------
# process_raster_pipeline
# ------------------------------------------


@pytest.mark.unit
def test_process_vector_pipeline_non_spatial_csv_increments_counter():
    """When detect_non_spatial_csv returns files, non_spatial_csv counter increments."""
    import pandas as pd
    from gis_pipeline.main import process_vector_pipeline

    report_data = _make_report()
    fake_csv = [Path("/data/input/nonspatial.csv")]

    with (
        patch(
            "gis_pipeline.modules.io_tools.input_data.detect_non_spatial_csv",
            return_value=fake_csv,
        ),
        patch(
            "gis_pipeline.modules.io_tools.input_data.read_csv_file",
            return_value=pd.DataFrame({"a": [1]}),
        ),
        patch("gis_pipeline.modules.db.duckdb_utils.DuckDBManager"),
        patch(
            "gis_pipeline.modules.processing.geoprocessing.GeoprocessingVector"
            ".convert_vector_files_to_gdf",
            return_value=[],
        ),
        patch(
            "gis_pipeline.modules.processing.geoprocessing.geoprocessing_vector_data"
        ),
    ):
        process_vector_pipeline(fake_csv, _make_args(), report_data)

    assert report_data["vector_data"]["non_spatial_csv"] == 1


# ------------------------------------------
# process_raster_pipeline
# ------------------------------------------


@pytest.mark.unit
def test_process_raster_pipeline_empty_list_increments_skipped():
    """An empty raster file list must increment the skipped counter."""
    from gis_pipeline.main import process_raster_pipeline

    report_data = _make_report()
    with capture_logs() as logs:
        process_raster_pipeline([], _make_args(), report_data)

    assert report_data["raster_data"]["skipped"] == 1
    assert report_data["raster_data"]["processed"] == 0
    assert logs == [
        {"event": "raster_pipeline_skipped", "reason": "no_files", "log_level": "info"}
    ]


@pytest.mark.unit
def test_process_raster_pipeline_calls_geoprocessing_raster_data():
    """With raster files, geoprocessing_raster_data must be called."""
    from gis_pipeline.main import process_raster_pipeline

    report_data = _make_report()
    fake_files = [Path("/data/input/dem.tif"), Path("/data/input/ndvi.tif")]

    with patch(
        "gis_pipeline.modules.processing.geoprocessing.geoprocessing_raster_data"
    ) as mock_geo:
        process_raster_pipeline(fake_files, _make_args(), report_data)
        mock_geo.assert_called_once()

    assert report_data["raster_data"]["processed"] == 2


@pytest.mark.unit
def test_process_raster_pipeline_gis_error_increments_errors():
    """RasterProcessingError during raster processing must increment errors, not raise."""
    from gis_pipeline.core.exceptions import RasterProcessingError
    from gis_pipeline.main import process_raster_pipeline

    report_data = _make_report()
    fake_files = [Path("/data/input/bad.tif")]

    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing.geoprocessing_raster_data",
            side_effect=RasterProcessingError("raster error"),
        ),
        capture_logs() as logs,
    ):
        process_raster_pipeline(fake_files, _make_args(), report_data)

    assert report_data["raster_data"]["errors"] == 1
    assert logs == [
        {
            "event": "raster_processing_failed",
            "error": "raster error",
            "log_level": "error",
        }
    ]
    assert report_data["raster_data"]["processed"] == 0


@pytest.mark.unit
@pytest.mark.parametrize("pipeline", ["vector_data", "raster_data"])
@pytest.mark.usefixtures("restore_logging_state")
def test_main_exits_non_zero_when_a_pipeline_reports_errors(
    pipeline: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "logger", main_module.logger)

    def add_error(*, report_data, **_):
        report_data[pipeline]["errors"] += 1

    with (
        patch("sys.argv", ["main.py"]),
        patch(
            "gis_pipeline.modules.io_tools.input_data.discover_geodata",
            return_value={"vectors": [], "rasters": []},
        ),
        patch.object(main_module, "process_vector_pipeline", side_effect=add_error),
        patch.object(main_module, "process_raster_pipeline"),
        pytest.raises(SystemExit) as exc_info,
    ):
        main_module.main()

    assert exc_info.value.code == 1


@pytest.mark.unit
@pytest.mark.usefixtures("restore_logging_state")
def test_main_returns_normally_without_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_module, "logger", main_module.logger)

    with (
        patch("sys.argv", ["main.py"]),
        patch(
            "gis_pipeline.modules.io_tools.input_data.discover_geodata",
            return_value={"vectors": [], "rasters": []},
        ),
        patch.object(main_module, "process_vector_pipeline"),
        patch.object(main_module, "process_raster_pipeline"),
    ):
        main_module.main()


@pytest.mark.unit
def test_main_tests_leave_no_logging_state() -> None:
    """Fail if the main() tests leaked logging state or a stale main.logger.

    Relies on pytest running this file in definition order, after them.
    """
    root = logging.getLogger()

    with capture_logs() as logs:
        structlog.get_logger().debug("debug_event")
        main_module.logger.info("main_event")

    assert logs == [
        {"event": "debug_event", "log_level": "debug"},
        {"event": "main_event", "log_level": "info"},
    ]
    assert root.level == ROOT_LEVEL_AT_IMPORT
    assert structlog.contextvars.get_contextvars() == {}
    assert not [
        handler
        for handler in root.handlers
        if isinstance(handler.formatter, structlog.stdlib.ProcessorFormatter)
    ]


# ------------------------------------------
# Pins of the process_vector_pipeline steps split into helpers
# ------------------------------------------

_GEO = "gis_pipeline.modules.processing.geoprocessing"
_INPUT = "gis_pipeline.modules.io_tools.input_data"


class _VectorRun:
    """Patches for process_vector_pipeline that record each store call in order."""

    def __init__(self, layer_rows: dict[str, int], chunk_size: int = 50_000) -> None:
        """Describe the layers each file holds and the chunk size.

        Args:
            layer_rows: Row count of each layer, in listing order.
            chunk_size: The CHUNK_SIZE to run with.
        """
        self.layer_rows = layer_rows
        self.chunk_size = chunk_size
        self.calls: list[tuple[object, ...]] = []
        self.fk_defs: list[dict[str, str]] = []
        self.fk_error: Exception | None = None
        self.vector_error_layers: set[str] = set()

    def _fiona_open(self, path: Path, layer: str) -> MagicMock:
        src = MagicMock()
        src.__len__ = MagicMock(return_value=self.layer_rows[layer])
        handle = MagicMock()
        handle.__enter__ = MagicMock(return_value=src)
        handle.__exit__ = MagicMock(return_value=False)
        return handle

    def _read_file(self, path: Path, layer: str, rows: slice) -> gpd.GeoDataFrame:
        self.calls.append(("read", layer, rows.start, rows.stop))
        return gpd.GeoDataFrame({"a": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326")

    def _vector_data(
        self,
        *,
        gdf_list: list[tuple[str, gpd.GeoDataFrame]],
        override_method: str,
        gid_offset: int,
        chunk_index: int | None,
        **_: object,
    ) -> None:
        table = gdf_list[0][0]
        if any(layer in table for layer in self.vector_error_layers):
            raise RuntimeError(f"boom {table}")
        self.calls.append(("vector", table, override_method, gid_offset, chunk_index))

    def _apply_fks(self, fk_defs: list[dict[str, str]]) -> None:
        if self.fk_error is not None:
            raise self.fk_error
        self.calls.append(("fk", fk_defs))

    def run(self, files: list[Path], report: dict[str, dict[str, int]]) -> None:
        """Run process_vector_pipeline on files with every store patched.

        Args:
            files: The vector files to process.
            report: The report counters, updated in place.
        """
        pg = MagicMock()
        pg.return_value.__enter__.return_value.apply_foreign_keys.side_effect = (
            self._apply_fks
        )
        with (
            patch(f"{_INPUT}.detect_non_spatial_csv", return_value=[]),
            patch("fiona.listlayers", return_value=list(self.layer_rows)),
            patch("fiona.open", side_effect=self._fiona_open),
            patch("geopandas.read_file", side_effect=self._read_file),
            patch(f"{_INPUT}.read_source_dtypes", return_value={}),
            patch(f"{_INPUT}.is_ingested_layer", return_value=True),
            patch(
                f"{_INPUT}.extract_gpkg_fk_schema",
                side_effect=lambda f, m: (
                    self.calls.append(("fk_schema", m)),
                    self.fk_defs,
                )[1],
            ),
            patch("gis_pipeline.services.mapping.CHUNK_SIZE", self.chunk_size),
            patch(f"{_GEO}.geoprocessing_vector_data", side_effect=self._vector_data),
            patch(
                "gis_pipeline.modules.db.duckdb_utils.DuckDBManager.finalize_chunked_geoparquet",
                side_effect=lambda t: self.calls.append(("finalize", t)),
            ),
            patch(
                "gis_pipeline.modules.db.materialize_trigger.trigger_materialize_and_notify",
                side_effect=lambda t: self.calls.append(("trigger", t)),
            ),
            patch("gis_pipeline.modules.db.pg_utils.PostGISManager", pg),
            patch(
                f"{_GEO}.stamp_gee_flags_on_field_boundaries",
                side_effect=lambda: self.calls.append(("stamp",)),
            ),
        ):
            process_vector_pipeline(files, _make_args(), report)


def _table(stem: str, layer: str | None = None) -> str:
    """Return the harmonized table name of a file stem, and layer if any."""
    return GeoprocessingVector._harmonize_name_gdf(
        f"{stem}_{layer}" if layer is not None else stem
    )


@pytest.mark.mocked
def test_process_vector_pipeline_chunks_a_large_layer_then_finalizes_and_triggers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A layer above CHUNK_SIZE is read in chunks, then combined and triggered once."""
    monkeypatch.setattr(
        "gis_pipeline.core.config.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )
    table = _table("big")
    stale = tmp_path / ".chunks" / table
    stale.mkdir(parents=True)
    (stale / "part0009.parquet").touch()
    run = _VectorRun({"only": 5}, chunk_size=2)
    report = _make_report()

    run.run([Path("/data/input/big.geojson")], report)

    assert run.calls == [
        ("read", "only", 0, 2),
        ("vector", table, "replace", 0, 0),
        ("read", "only", 2, 4),
        ("vector", table, "append", 2, 1),
        ("read", "only", 4, 6),
        ("vector", table, "append", 4, 2),
        ("finalize", table),
        ("trigger", table),
        ("stamp",),
    ]
    assert not stale.exists()
    assert report["vector_data"] == {
        "processed": 1,
        "errors": 0,
        "skipped": 0,
        "non_spatial_csv": 0,
    }


@pytest.mark.mocked
def test_process_vector_pipeline_skips_empty_layers_and_counts_layer_errors() -> None:
    """An empty layer is skipped uncounted; a failing layer is counted and logged."""
    run = _VectorRun({"empty": 0, "bad": 1, "good": 1})
    run.vector_error_layers = {"bad"}
    report = _make_report()

    with capture_logs() as logs:
        run.run([Path("/data/input/multi.gpkg")], report)

    assert {
        "event": "empty_layer_skipped",
        "layer": "empty",
        "file": "multi.gpkg",
        "log_level": "info",
    } in logs
    assert {
        "event": "vector_layer_failed",
        "layer": "bad",
        "file": "multi.gpkg",
        "error": f"boom {_table('multi', 'bad')}",
        "log_level": "error",
    } in logs

    assert run.calls == [
        ("read", "bad", 0, 50_000),
        ("read", "good", 0, 50_000),
        ("vector", _table("multi", "good"), "replace", 0, None),
        ("fk_schema", {"good": _table("multi", "good")}),
        ("stamp",),
    ]
    assert report["vector_data"]["processed"] == 1
    assert report["vector_data"]["errors"] == 1


@pytest.mark.mocked
def test_process_vector_pipeline_applies_gpkg_foreign_keys_after_every_layer() -> None:
    """The GPKG foreign keys are applied once, after every layer is loaded."""
    run = _VectorRun({"parent": 1, "child": 1})
    run.fk_defs = [{"table": "child", "column": "parent_id"}]
    report = _make_report()

    with capture_logs() as logs:
        run.run([Path("/data/input/links.gpkg")], report)

    assert {
        "event": "gpkg_fk_applied",
        "file": "links.gpkg",
        "count": 1,
        "log_level": "info",
    } in logs

    parent, child = _table("links", "parent"), _table("links", "child")
    assert [call[0] for call in run.calls] == [
        "read",
        "vector",
        "read",
        "vector",
        "fk_schema",
        "fk",
        "stamp",
    ]
    assert run.calls[4] == ("fk_schema", {"parent": parent, "child": child})
    assert run.calls[5] == ("fk", run.fk_defs)
    assert report["vector_data"]["processed"] == 2
    assert report["vector_data"]["errors"] == 0


@pytest.mark.mocked
def test_process_vector_pipeline_foreign_key_failure_is_not_counted() -> None:
    """A failing FK application is logged, not counted as an error."""
    run = _VectorRun({"parent": 1})
    run.fk_defs = [{"table": "child", "column": "parent_id"}]
    run.fk_error = RuntimeError("fk failed")
    report = _make_report()

    with capture_logs() as logs:
        run.run([Path("/data/input/links.gpkg")], report)

    assert report["vector_data"]["errors"] == 0
    assert run.calls[-1] == ("stamp",)
    assert {
        "event": "gpkg_fk_failed",
        "file": "links.gpkg",
        "error": "fk failed",
        "log_level": "warning",
    } in logs


@pytest.mark.mocked
def test_process_vector_pipeline_non_gpkg_file_applies_no_foreign_keys() -> None:
    """Only a GeoPackage has its foreign keys extracted."""
    run = _VectorRun({"a": 1, "b": 1})

    run.run([Path("/data/input/two.gdb")], _make_report())

    assert "fk_schema" not in [call[0] for call in run.calls]


@pytest.mark.mocked
@pytest.mark.parametrize(
    ("convert_result", "convert_error", "expected"),
    [
        ([("sites", "gdf")], None, {"processed": 1, "errors": 0}),
        ([], None, {"processed": 0, "errors": 0}),
        (None, RuntimeError("bad csv"), {"processed": 0, "errors": 1}),
    ],
    ids=["one-table", "nothing-read", "error"],
)
def test_process_vector_pipeline_spatial_csv_is_loaded_in_one_shot(
    convert_result: list[tuple[str, str]] | None,
    convert_error: Exception | None,
    expected: dict[str, int],
) -> None:
    """A spatial CSV goes through convert_vector_files_to_gdf and one vector call."""
    report = _make_report()
    csv_file = Path("/data/input/sites.csv")

    with (
        patch(f"{_INPUT}.detect_non_spatial_csv", return_value=[]),
        patch(
            f"{_GEO}.GeoprocessingVector.convert_vector_files_to_gdf",
            return_value=convert_result,
            side_effect=convert_error,
        ) as convert,
        patch(f"{_GEO}.geoprocessing_vector_data") as vector_data,
        patch(f"{_GEO}.stamp_gee_flags_on_field_boundaries") as stamp,
        capture_logs() as logs,
    ):
        process_vector_pipeline([csv_file], _make_args(crs=32198), report)

    convert.assert_called_once_with([csv_file])
    failed = [log for log in logs if log["event"] == "spatial_csv_failed"]
    assert [(log["file"], log["error"]) for log in failed] == (
        [("sites.csv", "bad csv")] if convert_error else []
    )
    if convert_result:
        vector_data.assert_called_once_with(
            gdf_list=convert_result, target_crs=32198, collection_id="test-collection"
        )
    else:
        vector_data.assert_not_called()
    assert {k: report["vector_data"][k] for k in expected} == expected
    stamp.assert_called_once_with()


@pytest.mark.mocked
def test_process_vector_pipeline_non_spatial_csv_error_is_counted_and_run_goes_on() -> (
    None
):
    """A failing non-spatial CSV export counts one error and the run continues."""
    report = _make_report()
    csv_file = Path("/data/input/table.csv")

    with (
        patch(f"{_INPUT}.detect_non_spatial_csv", return_value=[csv_file]),
        patch(f"{_INPUT}.read_csv_file", side_effect=OSError("unreadable")),
        patch("gis_pipeline.modules.db.duckdb_utils.DuckDBManager"),
        patch(f"{_GEO}.stamp_gee_flags_on_field_boundaries") as stamp,
        capture_logs() as logs,
    ):
        process_vector_pipeline([csv_file], _make_args(), report)

    assert {
        "event": "non_spatial_csv_failed",
        "error": "unreadable",
        "log_level": "error",
    } in logs

    assert report["vector_data"]["non_spatial_csv"] == 1
    assert report["vector_data"]["errors"] == 1
    stamp.assert_called_once_with()


@pytest.mark.mocked
def test_process_vector_pipeline_writes_each_non_spatial_csv_to_parquet() -> None:
    """Each non-spatial CSV is saved under its stem, in one DuckDB session."""
    report = _make_report()
    files = [Path("/data/input/a.csv"), Path("/data/input/b.csv")]
    frames = [pd.DataFrame({"x": [1]}), pd.DataFrame({"x": [2]})]

    with (
        patch(f"{_INPUT}.detect_non_spatial_csv", return_value=files),
        patch(f"{_INPUT}.read_csv_file", side_effect=frames),
        patch("gis_pipeline.modules.db.duckdb_utils.DuckDBManager") as duckdb_manager,
        patch(f"{_GEO}.stamp_gee_flags_on_field_boundaries"),
    ):
        process_vector_pipeline(files, _make_args(), report)

    session = duckdb_manager.return_value.__enter__.return_value
    assert duckdb_manager.call_count == 1
    assert [call.kwargs for call in session.save_df_to_parquet.call_args_list] == [
        {"df": frames[0], "output_file_name": "a"},
        {"df": frames[1], "output_file_name": "b"},
    ]
    assert report["vector_data"]["non_spatial_csv"] == 2


@pytest.mark.mocked
def test_process_vector_pipeline_csv_detection_error_is_counted_and_spatial_files_go_on() -> (
    None
):
    """A failing CSV detection counts one error and every file goes on as spatial."""
    report = _make_report()
    geojson = Path("/data/input/parcels.geojson")

    with (
        patch(f"{_INPUT}.detect_non_spatial_csv", side_effect=OSError("unreadable")),
        patch("fiona.listlayers", side_effect=OSError("no layers")),
        patch(f"{_GEO}.stamp_gee_flags_on_field_boundaries") as stamp,
    ):
        process_vector_pipeline([geojson], _make_args(), report)

    assert report["vector_data"]["errors"] == 2
    assert report["vector_data"]["non_spatial_csv"] == 0
    stamp.assert_called_once_with()

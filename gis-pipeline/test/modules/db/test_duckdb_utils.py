"""Unit tests for modules/db/duckdb_utils.py: Parquet and GeoParquet exports."""

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

import duckdb
import geopandas as gpd
import pandas as pd
import pyarrow.parquet as pq
import pytest
from shapely.geometry import Point
from structlog.testing import capture_logs

from gis_pipeline.core.config import Config
from gis_pipeline.modules.db.duckdb_utils import (
    DuckDBManager,
    DuckDBSpatialExtensionError,
)
from gis_pipeline.modules.db.materialize import (
    MATERIALIZED_TABLE_NAME,
    materialize_collection,
)


@pytest.fixture(autouse=True)
def in_memory_duckdb() -> Iterator[None]:
    """Fixture to provide an in-memory DuckDB instance."""
    with (
        patch.object(Config, "DUCKDB_DATABASE", ":memory:"),
        patch.object(Config, "DUCKDB_DATA_DIR", "/tmp"),
    ):
        yield


# ------------------------------------------
# Fixtures - GeoDataFrames
# ------------------------------------------
@pytest.fixture
def gdf_points_fixture_v2() -> gpd.GeoDataFrame:
    """Simple GeoDataFrame with points for testing (version 2 for functions that uses two gdf)."""
    gdf = gpd.GeoDataFrame(
        {
            "gid": [10, 20, 30],
            "name": ["A", "B", "C"],
            "geometry": gpd.points_from_xy([10, 20, 30], [10, 20, 30]),
        },
        crs="EPSG:4326",
    )
    return gdf


# ------------------------------------------
# Test cases for save_df_to_parquet()
# ------------------------------------------
@pytest.fixture(autouse=True)
def patch_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure DUCKDB_DATA_DIR points to a temp dir for all tests in this module."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )


def test_save_df_to_parquet_success(tmp_path: Path) -> None:
    """Test successful saving of a simple DataFrame to Parquet."""
    df = pd.DataFrame({"gid": [1, 2], "name": ["a", "b"]})
    output_name = "success_test"

    DuckDBManager.save_df_to_parquet(df=df, output_file_name=output_name)

    expected = Path(tmp_path) / f"{output_name}.parquet"
    assert expected.exists()
    # verify readable and content preserved
    df_read = pd.read_parquet(expected)
    assert list(df_read["gid"]) == [1, 2]
    assert list(df_read["name"]) == ["a", "b"]


def test_save_df_to_parquet_empty_dataframe_raises() -> None:
    """Test that saving an empty DataFrame raises a ValueError."""
    df = pd.DataFrame()
    with pytest.raises(ValueError, match="Cannot save empty DataFrame"):
        DuckDBManager.save_df_to_parquet(df=df, output_file_name="any")


def test_save_df_to_parquet_empty_filename_raises() -> None:
    """Test that saving with an empty output file name raises a ValueError."""
    df = pd.DataFrame({"x": [1]})
    with pytest.raises(ValueError, match="Output file name must not be empty"):
        DuckDBManager.save_df_to_parquet(df=df, output_file_name=" ")


def test_save_df_to_parquet_overwrite_false_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that saving with overwrite=False return empty when file exists."""
    # Patch the directory used by the function
    monkeypatch.setattr(Config, "DUCKDB_DATA_DIR", str(tmp_path))

    df = pd.DataFrame({"x": [1]})
    output_name = "already_there"

    target = tmp_path / f"{output_name}.parquet"
    target.write_bytes(b"existing")

    DuckDBManager.save_df_to_parquet(
        df=df, output_file_name=output_name, overwrite=False
    )
    # file should be unchanged
    assert target.read_bytes() == b"existing"


def test_save_df_to_parquet_removes_existing_tmp_and_creates_parquet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that stale tmp file is removed and parquet is created successfully."""
    df = pd.DataFrame({"a": [1, 2, 3]})
    output_name = "tmp_remove_test"

    # Patch the DUCKDB_DATA_DIR to use pytest's tmp_path
    monkeypatch.setattr(Config, "DUCKDB_DATA_DIR", str(tmp_path))

    parquet_path = tmp_path / f"{output_name}.parquet"
    tmp_file = tmp_path / f"{output_name}.tmp"

    # Create a stale tmp file
    tmp_file.write_bytes(b"stale temp")

    DuckDBManager.save_df_to_parquet(df=df, output_file_name=output_name)

    assert parquet_path.exists()  # now passes
    assert not tmp_file.exists()  # tmp removed

    df_read = pd.read_parquet(parquet_path)
    assert len(df_read) == 3


def test_save_df_to_parquet_filesystem_error_triggers_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that a filesystem error during save triggers cleanup of tmp file."""
    df = pd.DataFrame({"a": [1]})
    output_name = "fs_error_test"

    # force DataFrame.to_parquet to raise OSError
    def raise_oserror(self: pd.DataFrame, *args: object, **kwargs: object) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(pd.DataFrame, "to_parquet", raise_oserror)

    cleanup_mock = Mock()
    # patch the class method directly so calls to DuckDBManager._cleanup_temp_file are intercepted
    monkeypatch.setattr(DuckDBManager, "_cleanup_temp_file", cleanup_mock)

    with pytest.raises(
        RuntimeError, match="File system error saving DataFrame to Parquet"
    ):
        DuckDBManager.save_df_to_parquet(df=df, output_file_name=output_name)

    # cleanup may be called with a positional arg or a keyword arg (tmp_path)
    call_args, call_kwargs = cleanup_mock.call_args
    if call_kwargs:
        assert "tmp_path" in call_kwargs
        assert isinstance(call_kwargs["tmp_path"], Path)
    else:
        assert len(call_args) == 1
        assert isinstance(call_args[0], Path)


# ------------------------------------------
# Test cases for save_gdf_to_geoparquet()
# ------------------------------------------
def test_save_gdf_to_geoparquet_simple_success(
    gdf_points_fixture_id: gpd.GeoDataFrame,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test successful saving of a simple GeoDataFrame to GeoParquet."""
    # Mock the Config.DUCKDB_DATA_DIR to use tmp_path
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    output_file_name = "test_simple"

    DuckDBManager.save_gdf_to_geoparquet(
        gdf=gdf_points_fixture_id, output_file_name=output_file_name
    )

    # Verify file creation
    expected_path = tmp_path / f"{output_file_name}.parquet"
    assert expected_path.exists()

    # Verify file can be read back
    gdf_read = gpd.read_parquet(expected_path)
    assert len(gdf_read) == 2
    assert list(gdf_read["gid"]) == [1, 2]
    assert list(gdf_read["name"]) == ["Feature1", "Feature2"]


def test_save_gdf_to_geoparquet_with_null_like_values(
    gdf_points_with_null_like_values_fixture: gpd.GeoDataFrame,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test saving GeoDataFrame with null-like values that need normalization."""
    # Mock the Config.DUCKDB_DATA_DIR to use tmp_path
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    output_file_name = "test_null_values"

    DuckDBManager.save_gdf_to_geoparquet(
        gdf=gdf_points_with_null_like_values_fixture, output_file_name=output_file_name
    )

    # Verify file creation
    expected_path = tmp_path / f"{output_file_name}.parquet"
    assert expected_path.exists()


def test_save_gdf_to_geoparquet_overwrites_existing_file(
    gdf_points_fixture_id: gpd.GeoDataFrame,
    gdf_points_fixture_v2: gpd.GeoDataFrame,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that saving overwrites an existing file."""
    # Mock the Config.DUCKDB_DATA_DIR to use tmp_path
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    output_file_name = "test_overwrite"
    expected_path = tmp_path / f"{output_file_name}.parquet"

    # Create initial file
    DuckDBManager.save_gdf_to_geoparquet(
        gdf=gdf_points_fixture_id, output_file_name=output_file_name
    )
    assert expected_path.exists()

    # Overwrite the file
    DuckDBManager.save_gdf_to_geoparquet(
        gdf=gdf_points_fixture_v2, output_file_name=output_file_name
    )

    # Verify the file was overwritten
    assert expected_path.exists()

    # Verify content is from the new GeoDataFrame
    gdf_read = gpd.read_parquet(expected_path)
    assert len(gdf_read) == 3
    assert list(gdf_read["gid"]) == [10, 20, 30]


# ------------------------------------------
# Test cases for save_gdf_to_geoparquet() column normalization
# ------------------------------------------
def test_save_gdf_to_geoparquet_renames_id_to_gid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that id column is renamed to gid during export."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    # Create GeoDataFrame with 'id' column
    gdf = gpd.GeoDataFrame(
        {
            "id": [100, 200],
            "name": ["LocationA", "LocationB"],
            "geometry": gpd.points_from_xy([5, 10], [5, 10]),
        },
        crs="EPSG:4326",
    )

    output_file_name = "test_id_rename"
    DuckDBManager.save_gdf_to_geoparquet(gdf=gdf, output_file_name=output_file_name)

    # Verify file was created and id was renamed to gid
    expected_path = tmp_path / f"{output_file_name}.parquet"
    assert expected_path.exists()

    gdf_read = gpd.read_parquet(expected_path)
    assert "gid" in gdf_read.columns
    assert "id" not in gdf_read.columns
    assert list(gdf_read["gid"]) == [100, 200]


def test_save_gdf_to_geoparquet_renames_station_id_to_gid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that station_id column is renamed to gid during export."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    # Create GeoDataFrame with 'station_id' column
    gdf = gpd.GeoDataFrame(
        {
            "station_id": [5, 6, 7],
            "measurement": [12.5, 13.1, 14.2],
            "geometry": gpd.points_from_xy([1, 2, 3], [1, 2, 3]),
        },
        crs="EPSG:4326",
    )

    output_file_name = "test_station_id_rename"
    DuckDBManager.save_gdf_to_geoparquet(gdf=gdf, output_file_name=output_file_name)

    # Verify file was created and station_id was renamed to gid
    expected_path = tmp_path / f"{output_file_name}.parquet"
    assert expected_path.exists()

    gdf_read = gpd.read_parquet(expected_path)
    assert "gid" in gdf_read.columns
    assert "station_id" not in gdf_read.columns
    assert list(gdf_read["gid"]) == [5, 6, 7]


def test_save_gdf_to_geoparquet_preserves_existing_gid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that existing gid column is preserved (no renaming)."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    # Create GeoDataFrame with 'gid' column already
    gdf = gpd.GeoDataFrame(
        {
            "gid": [50, 51],
            "category": ["A", "B"],
            "geometry": gpd.points_from_xy([0, 1], [0, 1]),
        },
        crs="EPSG:4326",
    )

    output_file_name = "test_gid_preserved"
    DuckDBManager.save_gdf_to_geoparquet(gdf=gdf, output_file_name=output_file_name)

    # Verify file was created and gid remains unchanged
    expected_path = tmp_path / f"{output_file_name}.parquet"
    assert expected_path.exists()

    gdf_read = gpd.read_parquet(expected_path)
    assert "gid" in gdf_read.columns
    assert list(gdf_read["gid"]) == [50, 51]


def test_save_gdf_to_geoparquet_original_gdf_unmodified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that original GeoDataFrame is not modified during export."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    # Create GeoDataFrame with 'id' column
    gdf = gpd.GeoDataFrame(
        {
            "id": [9, 10],
            "value": [100, 200],
            "geometry": gpd.points_from_xy([2, 3], [2, 3]),
        },
        crs="EPSG:4326",
    )

    # Save original column names
    original_columns = list(gdf.columns)

    output_file_name = "test_original_unmodified"
    DuckDBManager.save_gdf_to_geoparquet(gdf=gdf, output_file_name=output_file_name)

    # Verify original GeoDataFrame is unmodified
    assert list(gdf.columns) == original_columns
    assert "id" in gdf.columns
    assert "gid" not in gdf.columns


def test_save_gdf_to_geoparquet_column_rename_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that column renaming is logged at INFO level."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2],
            "name": ["X", "Y"],
            "geometry": gpd.points_from_xy([0, 1], [0, 1]),
        },
        crs="EPSG:4326",
    )

    with capture_logs() as logs:
        DuckDBManager.save_gdf_to_geoparquet(gdf=gdf, output_file_name="test_logging")

    assert {
        "event": "column_alias_renamed",
        "column": "id",
        "canonical": "gid",
        "log_level": "info",
    } in logs


def test_save_gdf_to_geoparquet_multiple_id_columns_conflicting_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two ID-alias columns with different values raise ValueError.

    Both map to the same canonical name, so neither can be dropped.
    """
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    # id=[1,2] will be renamed to gid first; then station_id=[100,200] conflicts
    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2],
            "station_id": [100, 200],  # different values → conflict
            "name": ["A", "B"],
            "geometry": gpd.points_from_xy([0, 1], [0, 1]),
        },
        crs="EPSG:4326",
    )

    with pytest.raises(ValueError, match="Column conflict"):
        DuckDBManager.save_gdf_to_geoparquet(
            gdf=gdf, output_file_name="test_multiple_ids_conflict"
        )


def test_save_gdf_to_geoparquet_multiple_id_columns_identical_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redundant alias column equal to the canonical one is dropped.

    Its values are identical to the canonical column already renamed from
    another alias, so dropping it loses nothing.
    """
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    # id=[1,2] will be renamed to gid; station_id=[1,2] is identical → dropped
    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2],
            "station_id": [1, 2],  # same values as id → redundant
            "name": ["A", "B"],
            "geometry": gpd.points_from_xy([0, 1], [0, 1]),
        },
        crs="EPSG:4326",
    )

    output_file_name = "test_multiple_ids_identical"
    with capture_logs() as logs:
        DuckDBManager.save_gdf_to_geoparquet(gdf=gdf, output_file_name=output_file_name)

    expected_path = tmp_path / f"{output_file_name}.parquet"
    assert expected_path.exists()

    gdf_read = gpd.read_parquet(expected_path)
    assert "gid" in gdf_read.columns
    assert "id" not in gdf_read.columns
    assert "station_id" not in gdf_read.columns  # dropped as redundant
    assert list(gdf_read["gid"]) == [1, 2]
    assert {
        "event": "column_alias_dropped",
        "column": "station_id",
        "canonical": "gid",
        "log_level": "info",
    } in logs


@pytest.mark.unit
def test_save_gdf_to_geoparquet_empty_gdf_raises_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passing an empty GeoDataFrame to save_gdf_to_geoparquet must raise ValueError."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )
    empty_gdf = gpd.GeoDataFrame()

    with pytest.raises(ValueError, match="Cannot save empty GeoDataFrame"):
        DuckDBManager.save_gdf_to_geoparquet(
            gdf=empty_gdf, output_file_name="empty_test"
        )


def test_finalize_chunked_geoparquet_combines_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staged chunks are combined into one GeoParquet with every row."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    staging_dir = tmp_path / ".chunks" / "my_table"
    staging_dir.mkdir(parents=True)

    chunk0 = gpd.GeoDataFrame(
        {"gid": [1, 2], "geometry": gpd.points_from_xy([0, 1], [0, 1])},
        crs="EPSG:4326",
    )
    chunk0.to_parquet(staging_dir / "part0000.parquet")

    chunk1 = gpd.GeoDataFrame(
        {"gid": [3, 4], "geometry": gpd.points_from_xy([2, 3], [2, 3])},
        crs="EPSG:4326",
    )
    chunk1.to_parquet(staging_dir / "part0001.parquet")

    DuckDBManager.finalize_chunked_geoparquet("my_table")

    output_path = tmp_path / "my_table.parquet"
    assert output_path.exists()
    combined = gpd.read_parquet(output_path)
    assert sorted(combined["gid"].tolist()) == [1, 2, 3, 4]


def test_finalize_chunked_geoparquet_preserves_projected_crs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Combining chunks must not drop the CRS.

    Uses a projected CRS because the 4326 case is indistinguishable from the
    OGC:CRS84 that a CRS-less GeoParquet reads back as.
    """
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    staging_dir = tmp_path / ".chunks" / "proj_table"
    staging_dir.mkdir(parents=True)
    for i, xy in enumerate([([0.0], [0.0]), ([100.0], [100.0])]):
        gpd.GeoDataFrame(
            {"gid": [i], "geometry": gpd.points_from_xy(*xy)}, crs="EPSG:32198"
        ).to_parquet(staging_dir / f"part{i:04d}.parquet")

    DuckDBManager.finalize_chunked_geoparquet("proj_table")

    combined = gpd.read_parquet(tmp_path / "proj_table.parquet")
    assert combined.crs is not None, "CRS was dropped when combining chunks"
    assert combined.crs.to_epsg() == 32198
    assert sorted(combined["gid"].tolist()) == [0, 1]


def test_finalize_chunked_geoparquet_merges_text_column_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An all-null chunk and a text chunk merge into one string column."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )
    staging_dir = tmp_path / ".chunks" / "my_table"
    staging_dir.mkdir(parents=True)

    all_null = gpd.GeoDataFrame(
        {"label": pd.Series([None], dtype="object")},
        geometry=gpd.points_from_xy([0], [0]),
        crs="EPSG:4326",
    )
    all_null.to_parquet(staging_dir / "part0000.parquet")
    with_values = gpd.GeoDataFrame(
        {"label": ["a"]}, geometry=gpd.points_from_xy([1], [1]), crs="EPSG:4326"
    )
    with_values.to_parquet(staging_dir / "part0001.parquet")

    DuckDBManager.finalize_chunked_geoparquet("my_table")

    combined = gpd.read_parquet(tmp_path / "my_table.parquet")
    assert combined["label"].isna().tolist() == [True, False]
    assert combined["label"].iloc[1] == "a"


def test_finalize_chunked_geoparquet_bbox_covers_all_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The GeoParquet bbox metadata spans every chunk."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )
    staging_dir = tmp_path / ".chunks" / "my_table"
    staging_dir.mkdir(parents=True)

    for index, (x, y) in enumerate([(0, 5), (3, 1)]):
        chunk = gpd.GeoDataFrame(
            {"gid": [index]},
            geometry=gpd.points_from_xy([x], [y]),
            crs="EPSG:4326",
        )
        chunk.to_parquet(staging_dir / f"part{index:04d}.parquet")

    DuckDBManager.finalize_chunked_geoparquet("my_table")

    schema = pq.read_schema(tmp_path / "my_table.parquet")
    geo = json.loads(schema.metadata[b"geo"])
    assert geo["columns"]["geometry"]["bbox"] == [0, 1, 3, 5]


def test_finalize_chunked_geoparquet_removes_staging_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The staging directory is deleted after a successful combine."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )

    staging_dir = tmp_path / ".chunks" / "my_table"
    staging_dir.mkdir(parents=True)
    gdf = gpd.GeoDataFrame(
        {"gid": [1], "geometry": gpd.points_from_xy([0], [0])}, crs="EPSG:4326"
    )
    gdf.to_parquet(staging_dir / "part0000.parquet")

    DuckDBManager.finalize_chunked_geoparquet("my_table")

    assert not staging_dir.exists()


def test_finalize_chunked_geoparquet_raises_when_no_chunks_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty staging directory raises RuntimeError."""
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )
    (tmp_path / ".chunks" / "my_table").mkdir(parents=True)

    with pytest.raises(RuntimeError, match="No staged chunk files"):
        DuckDBManager.finalize_chunked_geoparquet("my_table")


@pytest.mark.unit
def test_geoparquet_and_materialized_types_follow_pandas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The types postgis_schema.md documents for GeoParquet and the .duckdb file.

    The columns are what ingestion produces: apply_source_dtypes casts every
    integer field to nullable Int64 and every float field to float64.
    """
    monkeypatch.setattr(
        "gis_pipeline.modules.db.duckdb_utils.Config.DUCKDB_DATA_DIR", str(tmp_path)
    )
    layer = gpd.GeoDataFrame(
        {
            "gid": pd.Series([1, 2], dtype="int64"),
            "count": pd.Series([1, None], dtype="Int64"),
            "no_count": pd.Series([None, None], dtype="Int64"),
            "share": [0.5, 1.0],
            "no_share": [float("nan"), float("nan")],
            "active": [True, False],
            "label": ["a", "b"],
            "observed": pd.to_datetime(["2024-01-01", "2024-06-01"], utc=True),
            "empty": pd.Series([None, None], dtype=object),
        },
        geometry=[Point(-72, 46), Point(-71.9, 46)],
        crs="EPSG:4326",
    )

    DuckDBManager.save_gdf_to_geoparquet(gdf=layer, output_file_name="layer")
    parquet_path = tmp_path / "layer.parquet"
    schema = pq.read_schema(parquet_path)
    geo = json.loads(schema.metadata[b"geo"])
    materialize_collection(parquet_path, tmp_path / "layer.duckdb")
    with duckdb.connect(str(tmp_path / "layer.duckdb"), read_only=True) as conn:
        duckdb_types = dict(
            conn.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name = ?",
                [MATERIALIZED_TABLE_NAME],
            ).fetchall()
        )
        index_sql = conn.execute("SELECT sql FROM duckdb_indexes()").fetchall()

    assert {field.name: str(field.type) for field in schema} == {
        "gid": "int64",
        "count": "int64",
        "no_count": "int64",
        "share": "double",
        "no_share": "double",
        "active": "bool",
        "label": "large_string",
        "observed": "timestamp[us, tz=UTC]",
        "empty": "null",
        "geometry": "binary",
    }
    assert "version" in geo
    assert geo["primary_column"] == "geometry"
    assert geo["columns"]["geometry"]["encoding"] == "WKB"
    assert geo["columns"]["geometry"]["geometry_types"] == ["Point"]
    assert duckdb_types == {
        "gid": "BIGINT",
        "count": "BIGINT",
        "no_count": "BIGINT",
        "share": "DOUBLE",
        "no_share": "DOUBLE",
        "active": "BOOLEAN",
        "label": "VARCHAR",
        "observed": "TIMESTAMP WITH TIME ZONE",
        "empty": '"NULL"',
        "geometry": "GEOMETRY",
    }
    assert any("USING RTREE (geometry)" in sql for (sql,) in index_sql)


# ------------------------------------------
# Error paths of the Parquet exports
# ------------------------------------------
@pytest.mark.unit
def test_cleanup_temp_file_unlink_error_raises_runtime_error(tmp_path: Path) -> None:
    """A PermissionError from unlink during cleanup becomes a RuntimeError."""
    tmp_file = tmp_path / "locked.tmp"
    tmp_file.write_bytes(b"partial")
    with (
        patch.object(Path, "unlink", side_effect=PermissionError("locked")),
        pytest.raises(RuntimeError, match="Failed to clean up temporary file"),
    ):
        DuckDBManager._cleanup_temp_file(tmp_file)


@pytest.mark.mocked
def test_save_df_to_parquet_missing_file_after_rename_raises_and_cleans_tmp(
    tmp_path: Path,
) -> None:
    """A rename that leaves no Parquet file re-raises the RuntimeError, tmp removed."""
    df = pd.DataFrame({"a": [1]})
    with (
        patch.object(Path, "replace", lambda self, target: target),
        pytest.raises(RuntimeError, match="was not created after rename"),
    ):
        DuckDBManager.save_df_to_parquet(df=df, output_file_name="no_rename")

    assert not (tmp_path / "no_rename.tmp").exists()
    assert not (tmp_path / "no_rename.parquet").exists()


@pytest.mark.mocked
def test_save_df_to_parquet_unexpected_error_wraps_and_cleans_tmp(
    tmp_path: Path,
) -> None:
    """A non-OS error from to_parquet becomes a RuntimeError and the tmp is removed."""
    df = pd.DataFrame({"a": [1]})

    def write_then_fail(self: pd.DataFrame, path: Path, **kwargs: object) -> None:
        Path(path).write_bytes(b"partial")
        raise ValueError("bad column type")

    with (
        patch.object(pd.DataFrame, "to_parquet", write_then_fail),
        pytest.raises(
            RuntimeError,
            match="Unexpected error saving DataFrame to Parquet: bad column type",
        ),
    ):
        DuckDBManager.save_df_to_parquet(df=df, output_file_name="unexpected")

    assert not (tmp_path / "unexpected.tmp").exists()


@pytest.mark.unit
def test_save_gdf_to_geoparquet_empty_filename_raises(
    gdf_points_fixture_id: gpd.GeoDataFrame,
) -> None:
    """A blank output name is rejected before any write."""
    with pytest.raises(ValueError, match="Output file name must not be empty"):
        DuckDBManager.save_gdf_to_geoparquet(
            gdf=gdf_points_fixture_id, output_file_name=" "
        )


@pytest.mark.unit
def test_save_gdf_to_geoparquet_existing_file_without_overwrite_raises(
    tmp_path: Path, gdf_points_fixture_id: gpd.GeoDataFrame
) -> None:
    """overwrite=False on an existing file raises FileExistsError, file untouched."""
    target = tmp_path / "kept.parquet"
    target.write_bytes(b"existing")

    with pytest.raises(FileExistsError, match="already exists and overwrite=False"):
        DuckDBManager.save_gdf_to_geoparquet(
            gdf=gdf_points_fixture_id, output_file_name="kept", overwrite=False
        )

    assert target.read_bytes() == b"existing"


@pytest.mark.unit
def test_save_gdf_to_geoparquet_removes_stale_tmp_and_logs_it(
    tmp_path: Path, gdf_points_fixture_id: gpd.GeoDataFrame
) -> None:
    """A stale tmp file is removed before the write, and the removal is logged."""
    (tmp_path / "stale.tmp").write_bytes(b"stale")

    with capture_logs() as logs:
        DuckDBManager.save_gdf_to_geoparquet(
            gdf=gdf_points_fixture_id, output_file_name="stale"
        )

    assert not (tmp_path / "stale.tmp").exists()
    assert gpd.read_parquet(tmp_path / "stale.parquet")["gid"].tolist() == [1, 2]
    assert [log for log in logs if log["log_level"] == "warning"] == [
        {
            "event": "stale_temp_file_removed",
            "path": str(tmp_path / "stale.tmp"),
            "log_level": "warning",
        }
    ]


@pytest.mark.mocked
def test_save_gdf_to_geoparquet_tmp_not_written_raises(
    tmp_path: Path, gdf_points_fixture_id: gpd.GeoDataFrame
) -> None:
    """A writer that leaves no tmp file raises before any rename."""
    with (
        patch.object(gpd.GeoDataFrame, "to_parquet", lambda self, *a, **k: None),
        pytest.raises(RuntimeError, match="Temporary file .* was not created"),
    ):
        DuckDBManager.save_gdf_to_geoparquet(
            gdf=gdf_points_fixture_id, output_file_name="no_tmp"
        )

    assert not (tmp_path / "no_tmp.parquet").exists()


@pytest.mark.mocked
def test_save_gdf_to_geoparquet_missing_file_after_rename_raises(
    tmp_path: Path, gdf_points_fixture_id: gpd.GeoDataFrame
) -> None:
    """A rename that leaves no GeoParquet file raises, without cleaning the tmp."""
    with (
        patch.object(Path, "replace", lambda self, target: target),
        pytest.raises(RuntimeError, match="Failed to create GeoParquet file"),
    ):
        DuckDBManager.save_gdf_to_geoparquet(
            gdf=gdf_points_fixture_id, output_file_name="no_rename"
        )

    assert (tmp_path / "no_rename.tmp").exists()


@pytest.mark.mocked
@pytest.mark.parametrize(
    ("error", "message"),
    [
        (OSError("disk full"), "File system error saving GeoDataFrame"),
        (duckdb.IOException("io"), "Unexpected error saving GeoDataFrame"),
    ],
)
def test_save_gdf_to_geoparquet_write_error_wraps_and_cleans_tmp(
    tmp_path: Path,
    gdf_points_fixture_id: gpd.GeoDataFrame,
    error: Exception,
    message: str,
) -> None:
    """OS and DuckDB errors become RuntimeError, and the partial tmp is removed."""

    def write_then_fail(self: gpd.GeoDataFrame, path: Path, **kwargs: object) -> None:
        Path(path).write_bytes(b"partial")
        raise error

    with (
        patch.object(gpd.GeoDataFrame, "to_parquet", write_then_fail),
        pytest.raises(RuntimeError, match=message),
    ):
        DuckDBManager.save_gdf_to_geoparquet(
            gdf=gdf_points_fixture_id, output_file_name="write_error"
        )

    assert not (tmp_path / "write_error.tmp").exists()


@pytest.mark.unit
def test_finalize_chunked_geoparquet_unreadable_chunk_raises_and_keeps_chunks(
    tmp_path: Path, gdf_points_fixture_id: gpd.GeoDataFrame
) -> None:
    """A corrupt chunk fails the combine: RuntimeError, no output, chunks kept."""
    staging_dir = tmp_path / ".chunks" / "broken"
    staging_dir.mkdir(parents=True)
    gdf_points_fixture_id.to_parquet(staging_dir / "part0000.parquet")
    (staging_dir / "part0001.parquet").write_bytes(b"not parquet")

    with pytest.raises(
        RuntimeError, match="Failed to combine chunked GeoParquet for table 'broken'"
    ):
        DuckDBManager.finalize_chunked_geoparquet("broken")

    assert not (tmp_path / "broken.parquet").exists()
    assert not (tmp_path / "broken.tmp").exists()
    assert sorted(p.name for p in staging_dir.iterdir()) == [
        "part0000.parquet",
        "part0001.parquet",
    ]


@pytest.mark.mocked
def test_finalize_chunked_geoparquet_read_failure_removes_tmp(
    tmp_path: Path, gdf_points_fixture_id: gpd.GeoDataFrame
) -> None:
    """A chunk failing after the writer opened removes the temp file."""
    staging_dir = tmp_path / ".chunks" / "late"
    staging_dir.mkdir(parents=True)
    gdf_points_fixture_id.to_parquet(staging_dir / "part0000.parquet")

    with (
        patch(
            "gis_pipeline.modules.db.duckdb_utils.pq.ParquetFile",
            side_effect=OSError("read failed"),
        ),
        pytest.raises(RuntimeError, match="read failed"),
    ):
        DuckDBManager.finalize_chunked_geoparquet("late")

    assert not (tmp_path / "late.tmp").exists()
    assert not (tmp_path / "late.parquet").exists()
    assert (staging_dir / "part0000.parquet").exists()


@pytest.mark.mocked
def test_load_spatial_extension_already_installed_logs_and_loads() -> None:
    """An IOException on INSTALL is logged; LOAD still runs."""
    conn = Mock()
    conn.execute.side_effect = [duckdb.IOException("offline"), None]

    with capture_logs() as logs:
        DuckDBManager._load_spatial_extension(conn)

    assert [log["event"] for log in logs] == ["duckdb_spatial_already_installed"]
    assert conn.execute.call_args_list[-1].args == ("LOAD spatial",)


@pytest.mark.mocked
def test_load_spatial_extension_load_failure_raises() -> None:
    """A failing LOAD raises DuckDBSpatialExtensionError."""
    conn = Mock()
    conn.execute.side_effect = [None, duckdb.Error("no extension")]

    with pytest.raises(
        DuckDBSpatialExtensionError, match="Failed to load spatial extension"
    ):
        DuckDBManager._load_spatial_extension(conn)


# ------------------------------------------
# Export events
# ------------------------------------------
@pytest.mark.unit
def test_save_df_to_parquet_logs_parquet_saved(tmp_path: Path) -> None:
    """parquet_saved carries the path, the file size and the row count."""
    df = pd.DataFrame({"a": [1, 2, 3]})

    with capture_logs() as logs:
        DuckDBManager.save_df_to_parquet(df=df, output_file_name="logged")

    path = tmp_path / "logged.parquet"
    assert logs == [
        {
            "event": "parquet_saved",
            "path": str(path),
            "size_bytes": path.stat().st_size,
            "row_count": 3,
            "log_level": "info",
        }
    ]


@pytest.mark.unit
def test_save_df_to_parquet_existing_file_logs_parquet_exists_skipped(
    tmp_path: Path,
) -> None:
    """overwrite=False on an existing file logs parquet_exists_skipped."""
    target = tmp_path / "kept.parquet"
    target.write_bytes(b"existing")

    with capture_logs() as logs:
        DuckDBManager.save_df_to_parquet(
            df=pd.DataFrame({"a": [1]}), output_file_name="kept", overwrite=False
        )

    assert logs == [
        {"event": "parquet_exists_skipped", "path": str(target), "log_level": "warning"}
    ]


@pytest.mark.unit
def test_save_gdf_to_geoparquet_logs_geoparquet_saved(
    tmp_path: Path, gdf_points_fixture_id: gpd.GeoDataFrame
) -> None:
    """geoparquet_saved carries the table, path, file size and row count."""
    with capture_logs() as logs:
        DuckDBManager.save_gdf_to_geoparquet(
            gdf=gdf_points_fixture_id, output_file_name="logged_geo"
        )

    path = tmp_path / "logged_geo.parquet"
    assert logs == [
        {
            "event": "geoparquet_saved",
            "table": "logged_geo",
            "path": str(path),
            "size_bytes": path.stat().st_size,
            "row_count": 2,
            "log_level": "info",
        }
    ]


@pytest.mark.mocked
def test_save_df_to_parquet_failed_write_logs_temp_file_removed(
    tmp_path: Path,
) -> None:
    """The cleanup of a partial temp file logs temp_file_removed with its path."""

    def write_then_fail(self: pd.DataFrame, path: Path, **kwargs: object) -> None:
        Path(path).write_bytes(b"partial")
        raise OSError("disk full")

    with (
        patch.object(pd.DataFrame, "to_parquet", write_then_fail),
        capture_logs() as logs,
        pytest.raises(RuntimeError),
    ):
        DuckDBManager.save_df_to_parquet(
            df=pd.DataFrame({"a": [1]}), output_file_name="partial"
        )

    assert {
        "event": "temp_file_removed",
        "path": str(tmp_path / "partial.tmp"),
        "log_level": "info",
    } in logs

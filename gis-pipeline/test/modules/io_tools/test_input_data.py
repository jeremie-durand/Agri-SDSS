"""Unit tests for modules/io_tools/input_data.py: discovery, CSV reads, GPKG FKs."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Self
from unittest.mock import MagicMock, patch

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import Point
from structlog.testing import capture_logs

from gis_pipeline.modules.io_tools.input_data import (
    apply_source_dtypes,
    detect_non_spatial_csv,
    discover_geodata,
    extract_gpkg_fk_schema,
    is_ingested_layer,
    read_csv_file,
    read_source_dtypes,
)


# ------------------------------------------
# Fixtures
# ------------------------------------------
@pytest.fixture
def temp_directory_structure(tmp_path: Path) -> Path:
    """Create a temporary directory structure with test files."""
    # Create subdirectories
    raster_dir = tmp_path / "rasters"
    vector_dir = tmp_path / "vectors"
    mixed_dir = tmp_path / "mixed"
    empty_dir = tmp_path / "empty"

    raster_dir.mkdir()
    vector_dir.mkdir()
    mixed_dir.mkdir()
    empty_dir.mkdir()

    # Create raster files
    (raster_dir / "image1.tif").write_text("dummy raster")
    (raster_dir / "image2.TIFF").write_text("dummy raster")  # Test case sensitivity
    (raster_dir / "sentinel.jp2").write_text("dummy raster")  # Unsupported format

    # Create vector files
    (vector_dir / "polygons.shp").write_text("dummy vector")
    (vector_dir / "points.geojson").write_text("dummy vector")
    (vector_dir / "data.gpkg").write_text("dummy vector")

    # Create mixed directory
    (mixed_dir / "mixed_raster.tif").write_text("dummy raster")
    (mixed_dir / "mixed_vector.shp").write_text("dummy vector")
    (mixed_dir / "unsupported.txt").write_text("text file")  # Unsupported format
    (mixed_dir / "no_extension").write_text("no extension")

    # Create nested structure
    nested_dir = mixed_dir / "nested"
    nested_dir.mkdir()
    (nested_dir / "deep_raster.tiff").write_text("nested raster")
    (nested_dir / "deep_vector.kml").write_text("nested vector")  # Unsupported format

    return tmp_path


# ------------------------------------------
# Test cases for discover_geodata()
# ------------------------------------------
def test_discover_geodata_empty_directory(tmp_path: Path) -> None:
    """Test discover_geodata with empty directory."""
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()

    result = discover_geodata(input_path=empty_dir)

    assert result == {"rasters": [], "vectors": []}
    assert isinstance(result["rasters"], list)
    assert isinstance(result["vectors"], list)


@pytest.mark.unit
def test_discover_geodata_logs_counts(tmp_path: Path) -> None:
    """geodata_discovered carries the raster and vector counts."""
    (tmp_path / "image.tif").write_text("dummy")
    (tmp_path / "a.geojson").write_text("dummy")
    (tmp_path / "b.csv").write_text("dummy")

    with capture_logs() as logs:
        discover_geodata(input_path=tmp_path)

    assert logs == [
        {
            "event": "geodata_discovered",
            "raster_count": 1,
            "vector_count": 2,
            "log_level": "info",
        }
    ]


def test_discover_geodata_only_raster_files(tmp_path: Path) -> None:
    """Test discover_geodata with only raster files."""
    raster_dir = tmp_path / "rasters"
    raster_dir.mkdir()

    raster1 = raster_dir / "image1.tif"

    raster1.write_text("dummy")

    result = discover_geodata(input_path=raster_dir)

    assert len(result["rasters"]) == 1
    assert len(result["vectors"]) == 0
    assert raster1 in result["rasters"]


def test_discover_geodata_only_vector_files(tmp_path: Path) -> None:
    """Test discover_geodata with only vector files."""
    vector_dir = tmp_path / "vectors"
    vector_dir.mkdir()

    vector1 = vector_dir / "polygons.shp"
    vector2 = vector_dir / "points.geojson"
    vector3 = vector_dir / "data.gpkg"

    vector1.write_text("dummy")
    vector2.write_text("dummy")
    vector3.write_text("dummy")

    result = discover_geodata(input_path=vector_dir)

    assert len(result["rasters"]) == 0
    assert len(result["vectors"]) == 3
    assert vector1 in result["vectors"]
    assert vector2 in result["vectors"]
    assert vector3 in result["vectors"]


def test_discover_geodata_mixed_files(tmp_path: Path) -> None:
    """Test discover_geodata with mixed raster and vector files."""
    mixed_dir = tmp_path / "mixed"
    mixed_dir.mkdir()

    # Create mixed files
    raster1 = mixed_dir / "image.tif"
    vector1 = mixed_dir / "shapes.shp"
    unsupported = mixed_dir / "document.txt"

    raster1.write_text("dummy")
    vector1.write_text("dummy")
    unsupported.write_text("dummy")

    result = discover_geodata(input_path=mixed_dir)

    assert len(result["rasters"]) == 1
    assert len(result["vectors"]) == 1
    assert raster1 in result["rasters"]
    assert vector1 in result["vectors"]
    assert unsupported not in result["rasters"]
    assert unsupported not in result["vectors"]


def test_discover_geodata_recursive_search(tmp_path: Path) -> None:
    """Test discover_geodata recursive search in nested directories."""
    # Create nested structure
    root_dir = tmp_path / "root"
    sub_dir1 = root_dir / "level1"
    sub_dir2 = sub_dir1 / "level2"

    root_dir.mkdir()
    sub_dir1.mkdir()
    sub_dir2.mkdir()

    # Create files at different levels
    root_raster = root_dir / "root.tif"
    level1_vector = sub_dir1 / "level1.shp"
    level2_raster = sub_dir2 / "level2.tif"

    root_raster.write_text("dummy")
    level1_vector.write_text("dummy")
    level2_raster.write_text("dummy")

    result = discover_geodata(input_path=root_dir)

    assert len(result["rasters"]) == 2
    assert len(result["vectors"]) == 1
    assert root_raster in result["rasters"]
    assert level2_raster in result["rasters"]
    assert level1_vector in result["vectors"]


def test_discover_geodata_case_insensitive_extensions(tmp_path: Path) -> None:
    """Test discover_geodata handles case-insensitive file extensions."""
    test_dir = tmp_path / "case_test"
    test_dir.mkdir()

    # Create files with different cases
    files = [
        test_dir / "image1.tif",  # lowercase
        test_dir / "image2.TIF",  # uppercase
        test_dir / "image3.Tif",  # mixed case
        test_dir / "vector1.shp",  # lowercase
        test_dir / "vector2.SHP",  # uppercase
        test_dir / "vector3.Shp",  # mixed case
    ]

    for file in files:
        file.write_text("dummy")

    result = discover_geodata(input_path=test_dir)

    assert len(result["rasters"]) == 3
    assert len(result["vectors"]) == 3

    # Verify all files are found regardless of case
    for file in files[:3]:
        assert file in result["rasters"]
    for file in files[3:]:
        assert file in result["vectors"]


def test_discover_geodata_ignores_directories(tmp_path: Path) -> None:
    """Test discover_geodata ignores directories even if they have supported extensions."""
    test_dir = tmp_path / "test"
    test_dir.mkdir()

    fake_raster_dir = test_dir / "not_a_file.tif"
    fake_raster_dir.mkdir()

    real_raster = test_dir / "real_file.tif"
    real_raster.write_text("dummy")

    result = discover_geodata(input_path=test_dir)

    assert len(result["rasters"]) == 1
    assert real_raster in result["rasters"]
    assert fake_raster_dir not in result["rasters"]


def test_discover_geodata_nonexistent_directory() -> None:
    """Test discover_geodata with non-existent directory."""
    non_existent = Path("/non/existent/path")

    result = discover_geodata(input_path=non_existent)
    assert result == {"rasters": [], "vectors": []}


def test_discover_geodata_comprehensive_structure(
    temp_directory_structure: Path,
) -> None:
    """Test discover_geodata with comprehensive directory structure."""
    result = discover_geodata(input_path=temp_directory_structure)

    assert (
        len(result["rasters"]) == 4
    )  # image1.tif, image2.TIFF, mixed_raster.tif, deep_raster.tiff
    assert (
        len(result["vectors"]) == 4
    )  # polygons.shp, points.geojson, data.gpkg, mixed_vector.shp

    raster_files = [f.name for f in result["rasters"]]
    vector_files = [f.name for f in result["vectors"]]

    assert "image1.tif" in raster_files
    assert "image2.TIFF" in raster_files
    assert "mixed_raster.tif" in raster_files
    assert "deep_raster.tiff" in raster_files

    assert "polygons.shp" in vector_files
    assert "points.geojson" in vector_files
    assert "data.gpkg" in vector_files

    assert "deep_vector.kml" not in vector_files  # Unsupported format
    assert "sentinel.jp2" not in raster_files  # Unsupported format
    assert "unsupported.txt" not in raster_files  # Unsupported format


def test_discover_geodata_performance_with_many_files(tmp_path: Path) -> None:
    """Test discover_geodata performance with large number of files."""
    test_dir = tmp_path / "performance"
    test_dir.mkdir()

    num_files = 100
    for i in range(num_files):
        if i % 2 == 0:
            (test_dir / f"raster_{i}.tif").write_text("dummy")
        else:
            (test_dir / f"vector_{i}.shp").write_text("dummy")

    result = discover_geodata(input_path=test_dir)

    assert len(result["rasters"]) == 50
    assert len(result["vectors"]) == 50


def test_discover_geodata_edge_case_extensions(tmp_path: Path) -> None:
    """Test discover_geodata with edge case extensions."""
    test_dir = tmp_path / "edge_cases"
    test_dir.mkdir()

    files = [
        test_dir / "file.tif",  # valid raster
        test_dir / "file.",  # dot only
        test_dir / "file",  # no extension (empty string)
        test_dir / "file.unknown",  # unsupported
    ]

    # Patch the Enums by replacing them with iterables of SimpleNamespace(value=...)
    with (
        patch(
            "gis_pipeline.modules.io_tools.input_data.SupportedRasterFormats",
            new=[SimpleNamespace(value=".tif"), SimpleNamespace(value=".")],
        ),
        patch(
            "gis_pipeline.modules.io_tools.input_data.SupportedVectorFormats",
            new=[SimpleNamespace(value=".shp"), SimpleNamespace(value="")],
        ),
    ):

        for file in files:
            file.write_text("dummy")

        result = discover_geodata(input_path=test_dir)

        # Only .tif should be found as raster
        assert len(result["rasters"]) == 1
        assert files[0] in result["rasters"]


# ------------------------------------------
# Test cases for read_csv_file()
# ------------------------------------------
def test_read_csv_file_utf8_default(tmp_path: Path) -> None:
    """Reads a simple UTF-8 encoded CSV with default settings."""
    csv_file = tmp_path / "utf8.csv"
    csv_file.write_text("colA,colB\n1,2\nx,y", encoding="utf-8")

    df = read_csv_file(csv_file)

    assert df.shape == (2, 2)
    assert "colA" in df.columns
    assert "colB" in df.columns


def test_read_csv_file_latin1_fallback_and_semicolon_sep(tmp_path: Path) -> None:
    """Ensures fallback to latin1 when utf-8 fails and semicolon separator is detected."""
    csv_file = tmp_path / "latin1_semicolon.csv"
    # bytes that are valid latin1 but invalid utf-8 for the é character
    csv_bytes = b"col1;col2\nv1;caf\xe9\n"
    csv_file.write_bytes(csv_bytes)

    df = read_csv_file(csv_file)  # default encodings try utf-8 then latin1

    assert df.shape == (1, 2)
    # pandas should have detected ';' as separator and decoded to 'café'
    assert df.iloc[0]["col2"] == "café"


def test_read_csv_file_accepts_read_csv_kwargs(tmp_path: Path) -> None:
    """Passes additional kwargs to pandas.read_csv (header/names)."""
    csv_file = tmp_path / "no_header.csv"
    csv_file.write_text("a;bb\nc;d", encoding="utf-8")

    df = read_csv_file(csv_file, header=None, names=["first", "second"])

    assert list(df.columns) == ["first", "second"]
    assert df.shape == (2, 2)


def test_read_csv_file_no_encodings_provided_raises_value_error(tmp_path: Path) -> None:
    """If encodings list is empty the function should raise ValueError."""
    csv_file = tmp_path / "some.csv"
    csv_file.write_text("col1,col2\n1,2", encoding="utf-8")

    with pytest.raises(ValueError, match="No encodings provided"):
        read_csv_file(csv_file, encodings=[])


def test_read_csv_file_propagates_last_exception_when_all_fail(tmp_path: Path) -> None:
    """If pandas.read_csv raises for all attempts, the last exception is propagated."""
    csv_file = tmp_path / "bad.csv"
    csv_file.write_text("not,a,csv", encoding="utf-8")

    with (
        patch(
            "gis_pipeline.modules.io_tools.input_data.pd.read_csv",
            side_effect=RuntimeError("read failure"),
        ),
        pytest.raises(RuntimeError, match="read failure"),
    ):
        read_csv_file(csv_file, encodings=["utf-8", "latin1"])


@pytest.mark.mocked
def test_read_csv_file_logs_each_failed_encoding_then_csv_read_failed(
    tmp_path: Path,
) -> None:
    """Every failed encoding is logged, then csv_read_failed names the file."""
    csv_file = tmp_path / "bad.csv"
    csv_file.write_text("not,a,csv", encoding="utf-8")

    with (
        patch(
            "gis_pipeline.modules.io_tools.input_data.pd.read_csv",
            side_effect=RuntimeError("read failure"),
        ),
        capture_logs() as logs,
        pytest.raises(RuntimeError, match="read failure"),
    ):
        read_csv_file(csv_file, encodings=["utf-8", "latin1"])

    assert logs == [
        {
            "event": "csv_read_encoding_failed",
            "path": str(csv_file),
            "encoding": encoding,
            "error": "read failure",
            "log_level": "debug",
        }
        for encoding in ("utf-8", "latin1")
    ] + [
        {
            "event": "csv_read_failed",
            "path": str(csv_file),
            "encodings": ["utf-8", "latin1"],
            "log_level": "error",
        }
    ]


@pytest.mark.unit
def test_read_csv_file_logs_csv_read_with_the_encoding_used(tmp_path: Path) -> None:
    """A successful read logs csv_read with the file and the encoding that worked."""
    csv_file = tmp_path / "ok.csv"
    csv_file.write_text("a,b\n1,2\n", encoding="utf-8")

    with capture_logs() as logs:
        read_csv_file(csv_file)

    assert logs == [
        {
            "event": "csv_read",
            "path": str(csv_file),
            "encoding": "utf-8",
            "log_level": "debug",
        }
    ]


# ------------------------------------------
# Test cases for detect_non_spatial_csv()
# ------------------------------------------
def test_detect_non_spatial_csv_mixed(tmp_path: Path) -> None:
    """Detects non-spatial CSVs when mixed with known spatial CSVs."""
    with patch(
        "gis_pipeline.modules.io_tools.input_data.CSVDataRegistryForSourceCRS",
        new=[
            SimpleNamespace(value=["spatial1"]),
            SimpleNamespace(value=["spatial2"]),
        ],
    ):
        known1 = tmp_path / "spatial1.csv"
        known2 = tmp_path / "spatial2.csv"
        unknown = tmp_path / "other.csv"

        known1.write_text("a")
        known2.write_text("b")
        unknown.write_text("c")

        result = detect_non_spatial_csv([known1, known2, unknown])

        assert isinstance(result, list)
        assert result == [unknown]


def test_detect_non_spatial_csv_case_insensitive(tmp_path: Path) -> None:
    """Stems comparison should be case-insensitive."""
    with patch(
        "gis_pipeline.modules.io_tools.input_data.CSVDataRegistryForSourceCRS",
        new=[SimpleNamespace(value=["spatialX"])],
    ):
        file_upper = tmp_path / "SPATIALX.csv"
        file_mixed = tmp_path / "Spatialx.csv"
        unknown = tmp_path / "other.csv"

        file_upper.write_text("x")
        file_mixed.write_text("y")
        unknown.write_text("z")

        result = detect_non_spatial_csv([file_upper, file_mixed, unknown])

        # both spatialX variants should be treated as known -> only unknown returned
        assert result == [unknown]


def test_detect_non_spatial_csv_empty_input(tmp_path: Path) -> None:
    """Returns empty list for empty input."""
    with patch(
        "gis_pipeline.modules.io_tools.input_data.CSVDataRegistryForSourceCRS",
        new=[SimpleNamespace(value=["spatial"])],
    ):
        result = detect_non_spatial_csv([])
        assert result == []


@pytest.mark.unit
def test_read_csv_file_nonexistent_path_raises() -> None:
    """read_csv_file with a path that does not exist propagates an exception."""
    with pytest.raises(Exception, match="No such file or directory"):
        read_csv_file(Path("/nonexistent/path/missing.csv"))


@pytest.mark.unit
def test_detect_non_spatial_csv_all_known_spatial_returns_empty(tmp_path: Path) -> None:
    """When all CSV files match the spatial registry, detect_non_spatial_csv returns []."""
    with patch(
        "gis_pipeline.modules.io_tools.input_data.CSVDataRegistryForSourceCRS",
        new=[
            SimpleNamespace(value=["farm_data"]),
            SimpleNamespace(value=["parcel_data"]),
        ],
    ):
        f1 = tmp_path / "farm_data.csv"
        f2 = tmp_path / "parcel_data.csv"
        f1.write_text("a,b\n1,2")
        f2.write_text("x,y\n3,4")
        result = detect_non_spatial_csv([f1, f2])
        assert result == []


@pytest.mark.unit
def test_read_csv_file_utf8_bom_readable(tmp_path: Path) -> None:
    """read_csv_file must not raise on a UTF-8 BOM file and return the correct data."""
    csv_path = tmp_path / "bom.csv"
    # Write UTF-8 BOM + CSV content as bytes
    csv_path.write_bytes("name,value\nalice,1\nbob,2\n".encode("utf-8-sig"))

    df = read_csv_file(csv_path)

    assert df is not None
    assert len(df) == 2
    assert df.shape[1] == 2
    # Data values are accessible regardless of how the BOM affects the column name
    assert "alice" in df.iloc[:, 0].values
    assert 1 in df.iloc[:, 1].values


@pytest.mark.unit
def test_detect_non_spatial_csv_single_row_treated_as_non_spatial(
    tmp_path: Path,
) -> None:
    """A CSV with only one data row and no lat/lon columns is classified as non-spatial."""
    csv_path = tmp_path / "one_row.csv"
    csv_path.write_text("name,category\nforest,vegetation")

    with patch(
        "gis_pipeline.modules.io_tools.input_data.CSVDataRegistryForSourceCRS",
        new=[SimpleNamespace(value=["known_spatial"])],
    ):
        result = detect_non_spatial_csv([csv_path])

    assert csv_path in result


# ------------------------------------------
# Test cases for extract_gpkg_fk_schema()
# ------------------------------------------


def _make_gpkg_with_fks(path: Path) -> None:
    """Create a minimal SQLite file mimicking a .gpkg with FK relationships."""
    with sqlite3.connect(str(path)) as conn:
        conn.execute(
            "CREATE TABLE Couverture_pedologique "
            "(Code_polygone TEXT PRIMARY KEY, Description TEXT)"
        )
        conn.execute(
            "CREATE TABLE Couverture_pps "
            "(id INTEGER, Code_polygone TEXT, "
            "FOREIGN KEY (Code_polygone) REFERENCES Couverture_pedologique (Code_polygone))"
        )


@pytest.mark.unit
def test_extract_gpkg_fk_schema_returns_harmonized_defs(tmp_path: Path) -> None:
    """FK definitions are extracted and column/table names harmonized correctly."""
    gpkg = tmp_path / "soil.gpkg"
    _make_gpkg_with_fks(gpkg)

    layer_map = {
        "Couverture_pedologique": "soil_couverture_pedologique",
        "Couverture_pps": "soil_couverture_pps",
    }
    result = extract_gpkg_fk_schema(gpkg, layer_map)

    assert len(result) == 1
    assert result[0] == {
        "from_table": "soil_couverture_pps",
        "from_col": "code_polygone",
        "to_table": "soil_couverture_pedologique",
        "to_col": "code_polygone",
    }


@pytest.mark.unit
def test_extract_gpkg_fk_schema_layer_name_with_quote(tmp_path: Path) -> None:
    """A layer name holding a double quote is read like any other."""
    gpkg = tmp_path / "quoted.gpkg"
    with sqlite3.connect(str(gpkg)) as conn:
        conn.execute("CREATE TABLE Parent (code TEXT PRIMARY KEY)")
        conn.execute(
            'CREATE TABLE "Child ""a""" (id INTEGER, code TEXT, '
            "FOREIGN KEY (code) REFERENCES Parent (code))"
        )

    result = extract_gpkg_fk_schema(gpkg, {'Child "a"': "child_a", "Parent": "parent"})

    assert result == [
        {
            "from_table": "child_a",
            "from_col": "code",
            "to_table": "parent",
            "to_col": "code",
        }
    ]


@pytest.mark.unit
def test_extract_gpkg_fk_schema_no_fks_returns_empty(tmp_path: Path) -> None:
    """Returns empty list when no FK relationships are defined."""
    gpkg = tmp_path / "no_fk.gpkg"
    with sqlite3.connect(str(gpkg)) as conn:
        conn.execute("CREATE TABLE StandaloneTable (id INTEGER, name TEXT)")

    result = extract_gpkg_fk_schema(gpkg, {"StandaloneTable": "standalone_table"})

    assert result == []


class _FlakyCursor:
    """Cursor that delegates to a real one but fails on the Nth execute()."""

    def __init__(self, cursor: sqlite3.Cursor, fail_on: int) -> None:
        self._cursor = cursor
        self._fail_on = fail_on
        self._calls = 0

    def execute(self, sql: str, *args: object, **kwargs: object) -> sqlite3.Cursor:
        self._calls += 1
        if self._calls == self._fail_on:
            raise sqlite3.OperationalError("disk I/O error")
        return self._cursor.execute(sql, *args, **kwargs)

    def fetchall(self) -> list[tuple[object, ...]]:
        return self._cursor.fetchall()


class _FlakyConnection:
    """Connection wrapper handing out a _FlakyCursor."""

    def __init__(self, connection: sqlite3.Connection, fail_on: int) -> None:
        self._connection = connection
        self._fail_on = fail_on

    def cursor(self) -> _FlakyCursor:
        return _FlakyCursor(self._connection.cursor(), self._fail_on)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


@pytest.mark.unit
def test_extract_gpkg_fk_schema_layer_failure_keeps_other_layers(
    tmp_path: Path,
) -> None:
    """A layer that cannot be read is skipped; the remaining FKs still come back."""
    gpkg = tmp_path / "flaky.gpkg"
    with sqlite3.connect(str(gpkg)) as conn:
        for i in (1, 2, 3):
            conn.execute(f"CREATE TABLE Parent{i} (code TEXT PRIMARY KEY)")
            conn.execute(
                f"CREATE TABLE Child{i} (id INTEGER, code TEXT, "
                f"FOREIGN KEY (code) REFERENCES Parent{i} (code))"
            )

    layer_map = {f"Child{i}": f"child{i}" for i in (1, 2, 3)}
    layer_map.update({f"Parent{i}": f"parent{i}" for i in (1, 2, 3)})

    real_connect = sqlite3.connect
    with patch(
        "gis_pipeline.modules.io_tools.input_data.sqlite3.connect",
        lambda path, *a, **k: _FlakyConnection(real_connect(path), fail_on=2),
    ):
        result = extract_gpkg_fk_schema(gpkg, layer_map)

    # Child2 raised; Child3 is read anyway. Aborting the whole loop would lose it.
    assert [fk["from_table"] for fk in result] == ["child1", "child3"]


@pytest.mark.unit
def test_implicit_parent_key(tmp_path: Path) -> None:
    """Resolve an omitted column alongside an explicit reference."""
    gpkg = tmp_path / "implicit.gpkg"
    with sqlite3.connect(str(gpkg)) as conn:
        conn.execute("CREATE TABLE Parent (label TEXT, code TEXT PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE Child (a TEXT REFERENCES Parent, "
            "b TEXT REFERENCES Parent(code))"
        )
    with capture_logs() as logs:
        result = extract_gpkg_fk_schema(gpkg, {"Child": "child", "Parent": "parent"})

    assert sorted((fk["from_col"], fk["to_col"]) for fk in result) == [
        ("a", "code"),
        ("b", "code"),
    ]
    assert not logs


@pytest.mark.unit
@pytest.mark.parametrize("schema", ["a TEXT", "a TEXT, b TEXT, PRIMARY KEY(a, b)"])
def test_unsupported_implicit_key_keeps_other_fks(tmp_path: Path, schema: str) -> None:
    """Skip only the reference that has no single-column primary key."""
    gpkg = tmp_path / "unsupported.gpkg"
    with sqlite3.connect(str(gpkg)) as conn:
        conn.execute(f"CREATE TABLE Parent ({schema})")
        conn.execute("CREATE TABLE Valid (code TEXT PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE Child (a TEXT REFERENCES Valid(code), b TEXT REFERENCES Parent)"
        )
    layers = {"Child": "child", "Parent": "parent", "Valid": "valid"}
    with capture_logs() as logs:
        result = extract_gpkg_fk_schema(gpkg, layers)

    assert [fk["from_col"] for fk in result] == ["a"]
    assert [log["event"] for log in logs] == ["gpkg_fk_unsupported_parent_key"]


@pytest.mark.unit
def test_extract_gpkg_fk_schema_layer_failure_is_logged(tmp_path: Path) -> None:
    """The failing layer is named in the logs rather than silently dropped."""
    gpkg = tmp_path / "flaky_log.gpkg"
    with sqlite3.connect(str(gpkg)) as conn:
        conn.execute("CREATE TABLE Parent (code TEXT PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE Child (id INTEGER, code TEXT, "
            "FOREIGN KEY (code) REFERENCES Parent (code))"
        )

    real_connect = sqlite3.connect
    with (
        patch(
            "gis_pipeline.modules.io_tools.input_data.sqlite3.connect",
            lambda path, *a, **k: _FlakyConnection(real_connect(path), fail_on=1),
        ),
        patch("gis_pipeline.modules.io_tools.input_data.logger") as mock_logger,
    ):
        result = extract_gpkg_fk_schema(gpkg, {"Child": "child"})

    assert result == []
    events = [call.args[0] for call in mock_logger.warning.call_args_list]
    assert "gpkg_fk_layer_failed" in events
    assert "gpkg_fk_partial_extraction" in events


@pytest.mark.unit
def test_extract_gpkg_fk_schema_unknown_ref_table_is_logged(tmp_path: Path) -> None:
    """An FK whose target layer is not ingested is skipped and logged."""
    gpkg = tmp_path / "partial_log.gpkg"
    with sqlite3.connect(str(gpkg)) as conn:
        conn.execute("CREATE TABLE Parent (code TEXT PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE Child (id INTEGER, code TEXT, "
            "FOREIGN KEY (code) REFERENCES Parent (code))"
        )

    # Parent is NOT in the map: the FK is skipped, and the skip is logged.
    with capture_logs() as logs:
        result = extract_gpkg_fk_schema(gpkg, {"Child": "child"})

    assert result == []
    assert logs == [
        {
            "event": "gpkg_fk_unknown_ref_table",
            "from_table": "Child",
            "ref_table": "Parent",
            "path": str(gpkg),
            "log_level": "warning",
        }
    ]


@pytest.mark.unit
def test_extract_gpkg_fk_schema_unopenable_file_logs_extraction_failed(
    tmp_path: Path,
) -> None:
    """A file sqlite3 cannot open yields [] and logs gpkg_fk_extraction_failed."""
    gpkg = tmp_path / "locked.gpkg"
    with (
        patch(
            "gis_pipeline.modules.io_tools.input_data.sqlite3.connect",
            side_effect=sqlite3.OperationalError("unable to open database file"),
        ),
        capture_logs() as logs,
    ):
        result = extract_gpkg_fk_schema(gpkg, {"Layer": "layer"})

    assert result == []
    assert logs == [
        {
            "event": "gpkg_fk_extraction_failed",
            "path": str(gpkg),
            "error": "unable to open database file",
            "log_level": "warning",
        }
    ]


@pytest.mark.unit
def test_extract_gpkg_fk_schema_bad_file_returns_empty(tmp_path: Path) -> None:
    """Returns empty list (no raise) when the file is not a valid SQLite database."""
    bad_file = tmp_path / "not_a_db.gpkg"
    bad_file.write_bytes(b"this is not sqlite")

    result = extract_gpkg_fk_schema(bad_file, {"SomeLayer": "some_layer"})

    assert result == []


@pytest.mark.unit
def test_extract_gpkg_fk_schema_nonexistent_file_returns_empty(tmp_path: Path) -> None:
    """Returns empty list (no raise) when the file does not exist."""
    result = extract_gpkg_fk_schema(tmp_path / "missing.gpkg", {"Layer": "layer"})

    assert result == []


@pytest.mark.unit
def test_extract_gpkg_fk_schema_multiple_fks(tmp_path: Path) -> None:
    """All FK relationships across multiple tables are returned."""
    gpkg = tmp_path / "multi.gpkg"
    with sqlite3.connect(str(gpkg)) as conn:
        conn.execute("CREATE TABLE TypeSol (Code_sol TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE Composante (Composante TEXT PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE DetailSol (id INTEGER, Code_sol TEXT, Composante TEXT, "
            "FOREIGN KEY (Code_sol) REFERENCES TypeSol (Code_sol), "
            "FOREIGN KEY (Composante) REFERENCES Composante (Composante))"
        )

    layer_map = {
        "TypeSol": "type_sol",
        "Composante": "composante",
        "DetailSol": "detail_sol",
    }
    result = extract_gpkg_fk_schema(gpkg, layer_map)

    assert len(result) == 2
    from_cols = {r["from_col"] for r in result}
    assert from_cols == {"code_sol", "composante"}


# ------------------------------------------
# Source dtypes
# ------------------------------------------
@pytest.fixture
def gpkg_chunks(tmp_path: Path) -> Path:
    """A layer whose first rows hide the real type of each field in chunks of 2."""
    path = tmp_path / "layer.gpkg"
    gdf = gpd.GeoDataFrame(
        {
            "share": [None, None, 66.5, 66.0],
            "order_no": [1, 2, None, 4],
            "label": [None, None, "a", "b"],
        },
        geometry=[Point(i, i) for i in range(4)],
        crs="EPSG:4326",
    )
    gdf["order_no"] = gdf["order_no"].astype("Int64")
    gdf["label"] = gdf["label"].astype("object")
    gdf.to_file(path, layer="layer", driver="GPKG")
    return path


def test_read_source_dtypes_returns_declared_field_types(gpkg_chunks: Path) -> None:
    """read_source_dtypes returns the declared type of each field."""
    dtypes = read_source_dtypes(gpkg_chunks, "layer")

    assert dtypes["share"].startswith("float")
    assert dtypes["order_no"].startswith("int")
    assert dtypes["label"] == "object"


def test_apply_source_dtypes_gives_all_chunks_the_same_numeric_types(
    gpkg_chunks: Path,
) -> None:
    """Chunks whose first rows hide a type all get the declared numeric dtypes."""
    dtypes = read_source_dtypes(gpkg_chunks, "layer")

    first = apply_source_dtypes(
        gpd.read_file(gpkg_chunks, layer="layer", rows=slice(0, 2)), dtypes
    )
    second = apply_source_dtypes(
        gpd.read_file(gpkg_chunks, layer="layer", rows=slice(2, 4)), dtypes
    )

    for chunk in (first, second):
        assert chunk["share"].dtype == "float64"
        assert chunk["order_no"].dtype == "Int64"


def test_apply_source_dtypes_ignores_fields_missing_from_the_chunk() -> None:
    """A declared field absent from the chunk is skipped."""
    gdf = gpd.GeoDataFrame({"a": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326")

    result = apply_source_dtypes(gdf, {"a": "int32", "missing": "float64"})

    assert list(result.columns) == ["a", "geometry"]
    assert pd.api.types.is_extension_array_dtype(result["a"].dtype)


# ------------------------------------------
# is_ingested_layer
# ------------------------------------------
GDB_FILE = Path("/data/input/GRHQ_03AJ.gdb")


@pytest.fixture
def read_info() -> Iterator[MagicMock]:
    """Patched pyogrio.read_info, reporting a layer without geometry."""
    with patch(
        "gis_pipeline.modules.io_tools.input_data.pyogrio.read_info",
        return_value={"geometry_type": None},
    ) as mock_read_info:
        yield mock_read_info


@pytest.mark.unit
@pytest.mark.parametrize("layer", ["layer_styles", "QGIS_Projects"])
def test_is_ingested_layer_skips_qgis_internal_layers(
    layer: str, read_info: MagicMock
) -> None:
    """QGIS internal layers are skipped without reading metadata."""
    assert is_ingested_layer(Path("/data/input/soils.gpkg"), layer) is False
    read_info.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("layer", ["N_1_EDesc", "N_1_Desc", "n_12_jtopo"])
def test_is_ingested_layer_skips_esri_network_tables(
    layer: str, read_info: MagicMock
) -> None:
    """Non-spatial N_<n>_<name> layers of a .gdb are skipped and logged."""
    with capture_logs() as logs:
        assert is_ingested_layer(GDB_FILE, layer) is False

    read_info.assert_called_once_with(GDB_FILE, layer=layer)
    assert logs == [
        {
            "event": "layer_skipped",
            "log_level": "info",
            "file": GDB_FILE.name,
            "layer": layer,
            "reason": "esri_network_table",
        }
    ]


@pytest.mark.unit
def test_is_ingested_layer_keeps_spatial_layer_named_like_a_network_table(
    read_info: MagicMock,
) -> None:
    """A spatial layer named like a network table is kept."""
    read_info.return_value = {"geometry_type": "LineString"}

    assert is_ingested_layer(GDB_FILE, "N_1_Roads") is True


@pytest.mark.unit
def test_is_ingested_layer_keeps_matching_name_outside_a_geodatabase(
    read_info: MagicMock,
) -> None:
    """A network-like name outside a .gdb is kept without reading metadata."""
    assert is_ingested_layer(Path("/data/input/network.gpkg"), "N_1_Desc") is True
    read_info.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("layer", ["RH_L", "N_1", "RN_1_Desc", "N_x_Desc"])
def test_is_ingested_layer_keeps_other_layers_without_reading_metadata(
    layer: str, read_info: MagicMock
) -> None:
    """Other layer names are kept without reading metadata."""
    assert is_ingested_layer(GDB_FILE, layer) is True
    read_info.assert_not_called()


@pytest.mark.unit
def test_is_ingested_layer_keeps_layer_whose_metadata_cannot_be_read(
    read_info: MagicMock,
) -> None:
    """A layer whose metadata cannot be read is kept and logged."""
    read_info.side_effect = RuntimeError("cannot open layer")

    with capture_logs() as logs:
        assert is_ingested_layer(GDB_FILE, "N_1_EDesc") is True

    assert logs == [
        {
            "event": "layer_metadata_unreadable",
            "log_level": "warning",
            "file": GDB_FILE.name,
            "layer": "N_1_EDesc",
            "error": "cannot open layer",
        }
    ]

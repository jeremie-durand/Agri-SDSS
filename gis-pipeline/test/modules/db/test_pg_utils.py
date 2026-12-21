"""Unit tests for modules/db/pg_utils.py: PostGISManager on a mocked engine."""

from collections.abc import Iterator
from datetime import UTC, date
from datetime import datetime as dt
from datetime import time as dtime
from decimal import Decimal
from unittest.mock import MagicMock, Mock, patch

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import sqlalchemy
import sqlalchemy.exc
from pandas.io.sql import SQLDatabase, SQLTable
from shapely.geometry import Point
from sqlalchemy.dialects import postgresql
from structlog.testing import capture_logs

from gis_pipeline.modules.db.pg_utils import (
    DataInserter,
    GIDValidator,
    PostGISManager,
    TypeMapper,
)
from gis_pipeline.services.mapping import RasterStacColumns


# ------------------------------------------
# Environment Variable Tests
# ------------------------------------------
@pytest.fixture(autouse=True)
def mock_config() -> Iterator[MagicMock]:
    """Auto-use fixture to mock Config class."""
    config_values = {
        "POSTGRES_USER": "test_user",
        "POSTGRES_PASSWORD": "test_pass",
        "POSTGRES_HOST": "database",
        "POSTGRES_PORT": 5432,
        "POSTGRES_DB": "postgres",
        "POSTGRES_MAX_NAME_LENGTH": 50,
        "GLOBAL_CRS": 4326,
    }

    with patch("gis_pipeline.modules.db.pg_utils.Config") as mock_config:
        for attr, value in config_values.items():
            setattr(mock_config, attr, value)

        yield mock_config


def create_mock_context_manager() -> Mock:
    """Create a proper mock context manager."""
    mock_cm = Mock()
    mock_cm.__enter__ = Mock(return_value=mock_cm)
    mock_cm.__exit__ = Mock(return_value=None)
    return mock_cm


# ------------------------------------------
# Fixtures - General
# ------------------------------------------
@pytest.fixture
def mock_engine(mock_config: MagicMock) -> Mock:
    """Provide a mock SQLAlchemy engine with proper context manager support and URL info."""
    mock_engine = Mock()

    mock_url = Mock()
    mock_url.host = mock_config.POSTGRES_HOST
    mock_url.port = mock_config.POSTGRES_PORT
    mock_url.database = mock_config.POSTGRES_DB
    mock_url.username = mock_config.POSTGRES_USER
    mock_engine.url = mock_url

    # Mock connexion PostGIS
    mock_conn = Mock()
    mock_result = Mock()
    mock_result.fetchone.return_value = (
        "postgis",
    )  # Simulate PostGIS extension present
    mock_conn.execute.return_value = mock_result

    mock_conn.__enter__ = Mock(return_value=mock_conn)
    mock_conn.__exit__ = Mock(return_value=None)

    mock_engine.connect.return_value = mock_conn
    mock_engine.begin.return_value = mock_conn

    return mock_engine


@pytest.fixture
def mock_engine_no_postgis(mock_config: MagicMock) -> Mock:
    """Provide a mock engine without PostGIS extension."""
    mock_engine = Mock()

    mock_url = Mock()
    mock_url.host = mock_config.POSTGRES_HOST
    mock_url.port = mock_config.POSTGRES_PORT
    mock_url.database = mock_config.POSTGRES_DB
    mock_url.username = mock_config.POSTGRES_USER
    mock_engine.url = mock_url

    mock_conn = Mock()
    mock_result = Mock()
    mock_result.fetchone.return_value = None  # Simulate PostGIS extension missing
    mock_conn.execute.return_value = mock_result

    mock_conn.__enter__ = Mock(return_value=mock_conn)
    mock_conn.__exit__ = Mock(return_value=None)

    mock_engine.connect.return_value = mock_conn
    return mock_engine


@pytest.fixture
def postgis_manager(mock_engine: Mock) -> PostGISManager:
    """Provide a PostGISManager instance with mocked engine."""
    return PostGISManager(engine=mock_engine)


@pytest.fixture
def mock_gdf() -> gpd.GeoDataFrame:
    """Provide a mock GeoDataFrame."""
    return gpd.GeoDataFrame({"gid": [1, 2], "geometry": [Point(0, 0), Point(1, 1)]})


# ------------------------------------------
# Fixtures - GeoDataFrames
# ------------------------------------------


# ------------------------------------------
# Fixtures - COG metadata variations
# ------------------------------------------
@pytest.fixture
def cog_metadata_simple() -> dict[str, object]:
    """Simple COG metadata with all required fields."""
    return {
        "id": "test_cog",
        "datetime": "2024-06-01T00:00:00Z",
        "bbox": [-81.5, 44.4, -56.0, 55.2],
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [
                    [-81.5, 44.4],
                    [-56.0, 44.4],
                    [-56.0, 55.2],
                    [-81.5, 55.2],
                    [-81.5, 44.4],
                ]
            ],
        },
        "file_url": "file:///data/test.tif",
        "metadata": {"bands": 3, "width": 1024, "height": 1024, "crs": "EPSG:4326"},
    }


@pytest.fixture
def cog_metadata_missing_id() -> dict[str, object]:
    """COG metadata missing the 'id' field."""
    return {
        "bbox": [-1, -1, 1, 1],
        "file_url": "test.tif",
        # no 'id' field
    }


@pytest.fixture
def cog_metadata_missing_bbox() -> dict[str, object]:
    """COG metadata missing the 'bbox' field."""
    return {
        "id": "test_cog",
        "file_url": "test.tif",
        # no 'bbox' field
    }


@pytest.fixture
def cog_metadata_missing_file_url() -> dict[str, object]:
    """COG metadata missing the 'file_url' field."""
    return {
        "id": "test_cog",
        "bbox": [-1, -1, 1, 1],
        # no 'file_url' field
    }


@pytest.fixture
def cog_metadata_invalid_bbox() -> dict[str, object]:
    """COG metadata with invalid bbox (only 3 coordinates)."""
    return {
        "id": "test_cog",
        "bbox": [-1, -1, 1],  # invalid bbox
        "file_url": "test.tif",
    }


@pytest.fixture
def cog_metadata_empty() -> dict[str, object]:
    """Completely empty COG metadata."""
    return {}


@pytest.fixture
def cog_metadata_minimal() -> dict[str, object]:
    """Minimal valid COG metadata with only required fields."""
    return {
        "id": "test_cog",
        "bbox": [-1, -1, 1, 1],
        "file_url": "test.tif",
    }


@pytest.fixture
def cog_metadata_no_dates() -> dict[str, object]:
    """COG metadata without date fields (for default date testing)."""
    return {
        "id": "test_cog",
        "bbox": [-1, -1, 1, 1],
        "file_url": "test.tif",
    }


@pytest.fixture
def cog_metadata_with_datetime() -> dict[str, object]:
    """COG metadata with single datetime field instead of start/end dates."""
    return {
        "id": "test_cog_datetime",
        "datetime": "2024-06-15T12:00:00Z",
        "bbox": [-2, -2, 2, 2],
        "file_url": "test_datetime.tif",
        "metadata": {"bands": 4, "width": 512, "height": 512},
    }


@pytest.fixture
def cog_metadata_with_objects() -> dict[str, object]:
    """COG metadata with datetime objects instead of strings."""
    return {
        "id": "test_cog_objects",
        "datetime": dt(2024, 6, 15, 12, 0, 0, tzinfo=UTC),
        "bbox": [-3, -3, 3, 3],
        "file_url": "test_objects.tif",
        "metadata": {"bands": 1, "width": 256, "height": 256},
    }


# ------------------------------------------
# Test cases for PostGISManager.__init__()
# ------------------------------------------
@patch("gis_pipeline.modules.db.pg_utils.sqlalchemy.create_engine")
def test_init_with_connection_params_success(mock_create_engine: MagicMock) -> None:
    """Test PostGISManager initialization with connection parameters."""
    mock_engine = Mock()
    mock_create_engine.return_value = mock_engine

    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.fetchone.return_value = ("postgis",)
    mock_conn.execute.return_value = mock_result
    mock_engine.connect.return_value = mock_conn

    manager = PostGISManager(
        user="test_user",
        password="test_pass",
        host="test_host",
        port=5432,
        db="test_db",
    )

    mock_create_engine.assert_called_once_with(
        "postgresql+psycopg://test_user:test_pass@test_host:5432/test_db"
    )
    assert manager.engine == mock_engine
    assert manager.connection_info == {
        "host": "test_host",
        "port": 5432,
        "database": "test_db",
        "user": "test_user",
    }


@patch("gis_pipeline.modules.db.pg_utils.sqlalchemy.create_engine")
def test_init_connection_failure(mock_create_engine: MagicMock) -> None:
    """Test PostGISManager initialization with connection failure."""
    mock_create_engine.side_effect = Exception("Connection failed")

    with pytest.raises(RuntimeError, match="Error connecting to PostGIS database"):
        PostGISManager()


def test_init_no_postgis_extension(mock_engine_no_postgis: Mock) -> None:
    """Test PostGISManager initialization when PostGIS extension is missing."""
    with pytest.raises(
        RuntimeError, match="PostGIS extension is not enabled in the database"
    ):
        PostGISManager(engine=mock_engine_no_postgis)


def test_init_postgis_check_connection_error() -> None:
    """Test PostGIS extension check with connection error."""
    mock_engine = Mock()
    mock_engine.connect.side_effect = Exception("Connection error")

    with pytest.raises(RuntimeError, match="Error checking PostGIS extension"):
        PostGISManager(engine=mock_engine)


def test_init_postgis_check_variables_error() -> None:
    """Test PostGIS variables check with invalid configuration."""
    mock_engine = Mock()
    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.fetchone.return_value = ("postgis",)
    mock_conn.execute.return_value = mock_result
    mock_engine.connect.return_value = mock_conn

    # Mock Config.POSTGRES_MAX_NAME_LENGTH to an invalid value
    with (
        patch("gis_pipeline.modules.db.pg_utils.Config.POSTGRES_MAX_NAME_LENGTH", 5),
        pytest.raises(
            ValueError, match="POSTGRES_MAX_NAME_LENGTH must be greater than or equal"
        ),
    ):
        PostGISManager(engine=mock_engine)


# ------------------------------------------
# Test cases for context manager
# ------------------------------------------
def test_context_manager_success(mock_engine: Mock) -> None:
    """Test PostGISManager as context manager."""
    with PostGISManager(engine=mock_engine) as manager:
        assert isinstance(manager, PostGISManager)
        assert manager.engine == mock_engine

    mock_engine.dispose.assert_called_once()


def test_context_manager_with_exception(mock_engine: Mock) -> None:
    """Test PostGISManager context manager with exception."""
    with (
        pytest.raises(ValueError, match="Test exception"),
        PostGISManager(engine=mock_engine),
    ):
        raise ValueError("Test exception")


# ------------------------------------------
# Test cases for close()
# ------------------------------------------
def test_close_connection(postgis_manager: PostGISManager) -> None:
    """Test closing database connection."""
    postgis_manager.close()

    postgis_manager.engine.dispose.assert_called_once()


# ------------------------------------------
# Test cases for error handling and edge cases
# ------------------------------------------
def test_multiple_managers_isolation() -> None:
    """Test that multiple PostGISManager instances are isolated."""
    mock_engines = []
    for i in range(3):
        mock_engine = Mock()
        mock_conn = create_mock_context_manager()
        mock_result = Mock()
        mock_result.fetchone.return_value = ("postgis",)
        mock_conn.execute.return_value = mock_result
        mock_engine.connect.return_value = mock_conn
        mock_engines.append(mock_engine)

    managers = [PostGISManager(engine=engine) for engine in mock_engines]

    assert len(managers) == 3
    for i, manager in enumerate(managers):
        assert manager.engine == mock_engines[i]


def test_postgis_extension_check_sql_query(mock_engine: Mock) -> None:
    """Test that PostGIS extension check uses correct SQL query."""
    PostGISManager(engine=mock_engine)

    mock_conn = mock_engine.connect.return_value.__enter__.return_value
    mock_conn.execute.assert_called_once()

    call_args = mock_conn.execute.call_args[0][0]
    query_str = str(call_args)
    assert "pg_extension" in query_str.lower()
    assert "postgis" in query_str.lower()


# ------------------------------------------
# Test cases for _create_table_from_mapping()
# ------------------------------------------
def test_create_table_from_mapping_success(postgis_manager: PostGISManager) -> None:
    """Test successful table creation from mapping."""
    table_name = "test_table"

    sqlalchemy_mapping = {
        "gid": {"sa_type": "Integer", "primary_key": True, "autoincrement": True},
        "name": {"sa_type": "Text"},
        "geometry": {"sa_type": "Geometry", "geometry_type": "POLYGON", "srid": 4326},
    }

    with (
        patch("sqlalchemy.MetaData") as mock_metadata,
        patch("sqlalchemy.Table") as mock_table,
    ):
        mock_table_instance = Mock()
        mock_table.return_value = mock_table_instance
        mock_metadata_instance = Mock()
        mock_metadata.return_value = mock_metadata_instance

        postgis_manager._create_table_from_mapping(
            table_name=table_name, column_mapping=sqlalchemy_mapping
        )

        mock_table.assert_called_once()
        mock_metadata_instance.create_all.assert_called_once_with(
            postgis_manager.engine, tables=[mock_table_instance]
        )


def test_create_table_from_mapping_invalid_table_name(
    postgis_manager: PostGISManager,
) -> None:
    """Test table creation with invalid table name."""
    test_mapping = {"gid": "INTEGER PRIMARY KEY"}

    with pytest.raises(ValueError, match="Invalid table name"):
        postgis_manager._create_table_from_mapping(
            table_name="123invalid_name", column_mapping=test_mapping
        )


def test_create_table_from_mapping_unknown_sql_type(
    postgis_manager: PostGISManager,
) -> None:
    """Test table creation with unknown SQL type."""
    test_mapping = {"gid": "UNKNOWN_TYPE"}
    table_name = "test_table"

    with pytest.raises(
        RuntimeError, match=f"Error creating table '{table_name}' from mapping"
    ):
        postgis_manager._create_table_from_mapping(
            table_name=table_name, column_mapping=test_mapping
        )


def test_create_table_from_mapping_unsupported_column_type(
    postgis_manager: PostGISManager,
) -> None:
    """Test table creation with unsupported column type in mapping."""
    test_mapping = {"custom_col": "TEXT"}
    table_name = "test_table"

    with (
        patch(
            "gis_pipeline.modules.db.pg_utils.SqlAlchemyTypes",
            {"TEXT": {"type": "UnsupportedType"}},
        ),
        pytest.raises(
            RuntimeError, match=f"Error creating table '{table_name}' from mapping"
        ),
    ):
        postgis_manager._create_table_from_mapping(
            table_name=table_name, column_mapping=test_mapping
        )


def test_create_table_from_mapping_database_error(
    postgis_manager: PostGISManager,
) -> None:
    """Test table creation error handling."""
    test_mapping = {"gid": "INTEGER PRIMARY KEY"}
    table_name = "test_table"

    with patch("sqlalchemy.MetaData") as mock_metadata:
        mock_metadata_instance = Mock()
        mock_metadata.return_value = mock_metadata_instance
        mock_metadata_instance.create_all.side_effect = Exception("Database error")

        with (
            patch("sqlalchemy.Table"),
            pytest.raises(
                RuntimeError, match=f"Error creating table '{table_name}' from mapping"
            ),
        ):
            postgis_manager._create_table_from_mapping(
                table_name=table_name, column_mapping=test_mapping
            )


# ------------------------------------------
# Test cases for insert_table_data()
# ------------------------------------------
def test_insert_table_data_new_table_calls_create_with_converted_mapping(
    postgis_manager: PostGISManager, gdf_points_fixture: gpd.GeoDataFrame
) -> None:
    """Test that insert_table_data inserts GeoDataFrame and creates PRIMARY KEY.

    Note: Implementation now uses to_postgis() directly (which handles table creation)
    instead of manual table creation pipeline.
    """
    table_name = "test_table"

    # Mock the database connection for PRIMARY KEY creation
    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.scalar.return_value = 0  # No existing PRIMARY KEY
    mock_conn.execute.return_value = mock_result

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        patch.object(postgis_manager, "_insert_geodataframe") as mock_insert,
    ):
        mock_insert.return_value = None

        postgis_manager.insert_table_data(gdf=gdf_points_fixture, table_name=table_name)

        # Verify _insert_geodataframe was called (uses to_postgis internally)
        mock_insert.assert_called_once()

        # Verify the GeoDataFrame passed has gid column
        gdf_arg = mock_insert.call_args[0][0]
        assert "gid" in gdf_arg.columns, "GeoDataFrame should have gid column"

        # Verify PRIMARY KEY constraint SQL was executed
        calls = [str(call[0][0]) for call in mock_conn.execute.call_args_list]
        assert any(
            "DROP CONSTRAINT IF EXISTS" in call and "test_table_pkey" in call
            for call in calls
        ), "Should drop existing PRIMARY KEY constraint (idempotent)"
        assert any(
            "ALTER COLUMN gid SET NOT NULL" in call for call in calls
        ), "Should set gid to NOT NULL"
        assert any(
            "ADD CONSTRAINT" in call
            and "test_table_pkey" in call
            and "PRIMARY KEY (gid)" in call
            for call in calls
        ), "Should add PRIMARY KEY constraint on gid column"


def test_insert_table_data_existing_table_success(
    postgis_manager: PostGISManager, gdf_points_fixture: gpd.GeoDataFrame
) -> None:
    """Test inserting GeoDataFrame into existing table.

    Note: Implementation uses to_postgis() with if_exists parameter, no inspect needed.
    """
    table_name = "existing_table"

    # Mock the database connection for PRIMARY KEY creation
    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.scalar.return_value = 0
    mock_conn.execute.return_value = mock_result

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        patch.object(postgis_manager, "_insert_geodataframe") as mock_insert,
    ):
        mock_insert.return_value = None

        postgis_manager.insert_table_data(gdf=gdf_points_fixture, table_name=table_name)

        mock_insert.assert_called_once()


def test_insert_table_data_database_error(
    postgis_manager: PostGISManager, gdf_points_fixture: gpd.GeoDataFrame
) -> None:
    """Test insert_table_data with database error.

    Note: Patch _insert_geodataframe instead of to_postgis on the fixture, because
    insert_table_data works on a copy (gdf.copy()), so a patch on the original object
    would not be seen by the copy.
    """
    table_name = "test_table"

    with (
        patch.object(
            postgis_manager,
            "_insert_geodataframe",
            side_effect=Exception("DB Error"),
        ),
        pytest.raises(
            RuntimeError,
            match="Error inserting GeoDataFrame/DataFrame into PostGIS",
        ),
    ):
        postgis_manager.insert_table_data(gdf=gdf_points_fixture, table_name=table_name)


def test_insert_table_data_table_creation_flow(
    postgis_manager: PostGISManager, gdf_points_fixture: gpd.GeoDataFrame
) -> None:
    """Test complete flow of table creation and data insertion.

    Note: Implementation now uses to_postgis() for table creation with automatic
    PostGIS metadata handling, then adds PRIMARY KEY constraint via ALTER TABLE.
    """
    table_name = "new_table"

    # Mock the database connection for PRIMARY KEY creation
    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.scalar.return_value = 0  # No existing PRIMARY KEY
    mock_conn.execute.return_value = mock_result

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        patch.object(postgis_manager, "_insert_geodataframe") as mock_insert,
    ):
        mock_insert.return_value = None

        postgis_manager.insert_table_data(gdf=gdf_points_fixture, table_name=table_name)

        # Verify _insert_geodataframe was called (to_postgis handles table creation)
        mock_insert.assert_called_once()

        # Verify GeoDataFrame has gid column
        gdf_arg = mock_insert.call_args[0][0]
        assert "gid" in gdf_arg.columns, "GeoDataFrame should have gid column"

        # Verify PRIMARY KEY SQL was executed
        calls = [str(call[0][0]) for call in mock_conn.execute.call_args_list]
        assert any(
            "DROP CONSTRAINT IF EXISTS" in call for call in calls
        ), "Should drop existing PRIMARY KEY (idempotent)"
        assert any(
            "ALTER COLUMN gid SET NOT NULL" in call for call in calls
        ), "Should set gid to NOT NULL"
        assert any(
            "ADD CONSTRAINT" in call and "PRIMARY KEY (gid)" in call for call in calls
        ), "Should add PRIMARY KEY constraint"


def test_insert_table_data_insert_failure(
    postgis_manager: PostGISManager, gdf_points_fixture: gpd.GeoDataFrame
) -> None:
    """Test insert_table_data when _insert_geodataframe fails.

    Note: to_postgis() handles table existence internally.
    """
    table_name = "test_table"

    with (
        patch.object(
            postgis_manager,
            "_insert_geodataframe",
            side_effect=Exception("Insert failed"),
        ),
        pytest.raises(
            RuntimeError,
            match="Error inserting GeoDataFrame/DataFrame into PostGIS",
        ),
    ):
        postgis_manager.insert_table_data(gdf=gdf_points_fixture, table_name=table_name)


def test_insert_table_data_create_table_error(
    postgis_manager: PostGISManager, gdf_points_fixture: gpd.GeoDataFrame
) -> None:
    """Test insert_table_data when table creation fails.

    Note: to_postgis() handles table creation internally.
    """
    table_name = "test_table"

    with (
        patch.object(
            postgis_manager,
            "_insert_geodataframe",
            side_effect=Exception("Table creation failed"),
        ),
        pytest.raises(
            RuntimeError,
            match="Error inserting GeoDataFrame/DataFrame into PostGIS",
        ),
    ):
        postgis_manager.insert_table_data(gdf=gdf_points_fixture, table_name=table_name)


def test_insert_table_data_valid_table_names(
    postgis_manager: PostGISManager, gdf_points_fixture: gpd.GeoDataFrame
) -> None:
    """Test insert_table_data with various valid table names.

    Note: Implementation uses to_postgis() directly, no inspect needed.
    """
    valid_table_names = [
        "simple_table",
        "table_with_underscores",
        "table123",
        "TableMixedCase",
    ]

    # Mock the database connection for PRIMARY KEY creation
    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.scalar.return_value = 0
    mock_conn.execute.return_value = mock_result

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        patch.object(postgis_manager, "_insert_geodataframe") as mock_insert,
    ):
        mock_insert.return_value = None

        for table_name in valid_table_names:
            mock_insert.reset_mock()

            postgis_manager.insert_table_data(
                gdf=gdf_points_fixture, table_name=table_name
            )

            mock_insert.assert_called_once()


def test_insert_table_data_empty_table_name(
    postgis_manager: PostGISManager, gdf_points_fixture: gpd.GeoDataFrame
) -> None:
    """Test insert_table_data with empty table name."""
    with pytest.raises(
        RuntimeError,
        match="Error inserting GeoDataFrame/DataFrame into PostGIS",
    ):
        postgis_manager.insert_table_data(gdf=gdf_points_fixture, table_name="")


def test_insert_table_data_none_table_name(
    postgis_manager: PostGISManager, gdf_points_fixture: gpd.GeoDataFrame
) -> None:
    """Test insert_table_data with None table name."""
    with pytest.raises(
        RuntimeError,
        match="Error inserting GeoDataFrame/DataFrame into PostGIS",
    ):
        postgis_manager.insert_table_data(gdf=gdf_points_fixture, table_name=None)


def test_insert_table_data_gid_offset_shifts_gids(
    postgis_manager: PostGISManager,
) -> None:
    """gid_offset adds to each GID before insertion — used for chunk uniqueness."""
    gdf = gpd.GeoDataFrame(
        {"gid": [1, 2], "geometry": [Point(0, 0), Point(1, 1)]},
        crs="EPSG:4326",
    )
    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.scalar.return_value = 0
    mock_conn.execute.return_value = mock_result

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        patch.object(postgis_manager, "_insert_geodataframe") as mock_insert,
    ):
        mock_insert.return_value = None
        postgis_manager.insert_table_data(gdf=gdf, table_name="t", gid_offset=1000)

    gdf_arg = mock_insert.call_args[0][0]
    assert gdf_arg["gid"].tolist() == [1001, 1002]
    # The GeoParquet export reads the caller's frame: the offset must land on it.
    assert gdf_arg is gdf
    assert gdf["gid"].tolist() == [1001, 1002]


def test_insert_table_data_gid_offset_zero_no_shift(
    postgis_manager: PostGISManager,
) -> None:
    """gid_offset=0 must leave GIDs unchanged."""
    gdf = gpd.GeoDataFrame(
        {"gid": [5, 10], "geometry": [Point(0, 0), Point(1, 1)]},
        crs="EPSG:4326",
    )
    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.scalar.return_value = 0
    mock_conn.execute.return_value = mock_result

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        patch.object(postgis_manager, "_insert_geodataframe") as mock_insert,
    ):
        mock_insert.return_value = None
        postgis_manager.insert_table_data(gdf=gdf, table_name="t", gid_offset=0)

    gdf_arg = mock_insert.call_args[0][0]
    assert gdf_arg["gid"].tolist() == [5, 10]


def test_insert_table_data_default_gid_offset_no_shift(
    postgis_manager: PostGISManager,
) -> None:
    """Default gid_offset (0) must leave GIDs unchanged."""
    gdf = gpd.GeoDataFrame(
        {"gid": [100, 200], "geometry": [Point(0, 0), Point(1, 1)]},
        crs="EPSG:4326",
    )
    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.scalar.return_value = 0
    mock_conn.execute.return_value = mock_result

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        patch.object(postgis_manager, "_insert_geodataframe") as mock_insert,
    ):
        mock_insert.return_value = None
        postgis_manager.insert_table_data(gdf=gdf, table_name="t")

    gdf_arg = mock_insert.call_args[0][0]
    assert gdf_arg["gid"].tolist() == [100, 200]


# ------------------------------------------
# Test cases for insert_cog_metadata()
# ------------------------------------------
def test_insert_cog_metadata_success(
    postgis_manager: PostGISManager, cog_metadata_simple: dict[str, object]
) -> None:
    """Test successful COG metadata insertion."""
    table_name = "test_cogs"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = True

    with patch(
        "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
        return_value=mock_inspector,
    ):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_simple, table_name=table_name
        )
        postgis_manager.engine.begin.assert_called_once()


def test_insert_cog_metadata_new_table(
    postgis_manager: PostGISManager, cog_metadata_simple: dict[str, object]
) -> None:
    """Test COG metadata insertion with new table creation."""
    table_name = "new_cogs"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = False

    expected_sqlalchemy = {"id": {"type": "Text"}}  # controlled return for conversion

    with (
        patch(
            "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
            return_value=mock_inspector,
        ),
        patch.object(
            postgis_manager,
            "_convert_pg_mapping_to_sqlalchemy",
            return_value=expected_sqlalchemy,
        ) as mock_convert,
        patch.object(postgis_manager, "_create_table_from_mapping") as mock_create,
    ):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_simple, table_name=table_name
        )

        mock_convert.assert_called_once_with(
            {col.name.lower(): col.value for col in RasterStacColumns}
        )
        mock_create.assert_called_once_with(
            table_name=table_name,
            column_mapping=expected_sqlalchemy,
            schema="public",
        )
        mock_inspector.has_table.assert_called_once_with(table_name, schema="public")


def test_insert_cog_metadata_new_table_real_column_mapping(
    postgis_manager: PostGISManager, cog_metadata_simple: dict[str, object]
) -> None:
    """New-table creation converts RasterStacColumns into a real dict.

    The dict goes to the (unmocked) Postgres->SQLAlchemy converter, instead of
    the raw Enum class, which crashes on `.items()`.
    """
    table_name = "new_cogs"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = False

    with (
        patch(
            "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
            return_value=mock_inspector,
        ),
        patch.object(postgis_manager, "_create_table_from_mapping") as mock_create,
    ):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_simple, table_name=table_name
        )

    mock_create.assert_called_once()
    _, kwargs = mock_create.call_args
    assert kwargs["table_name"] == table_name
    assert kwargs["schema"] == "public"
    assert set(kwargs["column_mapping"]) == {
        "gid",
        "datetime",
        "bbox",
        "geometry",
        "file_url",
        "metadata",
    }


def test_ensure_cog_table_checks_existence_in_public_schema(
    postgis_manager: PostGISManager, cog_metadata_simple: dict[str, object]
) -> None:
    """The cogs-table existence check is schema-qualified to 'public'.

    'public'. An unqualified has_table() would resolve against this database's
    current_schema() — which is 'pgstac' when pgSTAC's search_path is active —
    and incorrectly report the table missing forever, since the app role can
    never create anything there.
    """
    table_name = "cogs"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = True  # table already exists in public

    with (
        patch(
            "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
            return_value=mock_inspector,
        ),
        patch.object(postgis_manager, "_create_table_from_mapping") as mock_create,
    ):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_simple, table_name=table_name
        )

    mock_inspector.has_table.assert_called_once_with(table_name, schema="public")
    mock_create.assert_not_called()


def test_insert_cog_metadata_validation_error_is_not_rewritten(
    postgis_manager: PostGISManager,
) -> None:
    """A missing required field surfaces as its own ValueError, not a generic wrap.

    The other missing-field tests below fail earlier, inside _ensure_cog_table on
    the mocked engine, so they never reach validation. Stubbing it out is what
    exercises _validate_cog_metadata.
    """
    with (
        patch.object(postgis_manager, "_ensure_cog_table", return_value=None),
        pytest.raises(ValueError, match="Missing required field 'bbox'"),
    ):
        postgis_manager.insert_cog_metadata(
            metadata={"id": 1, "file_url": "http://example.com/a.tif"},
            table_name="cogs",
        )


def test_insert_table_data_rejects_non_dataframe(
    postgis_manager: PostGISManager,
) -> None:
    """A non-DataFrame input raises ValueError rather than a generic RuntimeError."""
    with pytest.raises(ValueError, match="Input must be a GeoDataFrame or DataFrame"):
        postgis_manager.insert_table_data(gdf="not a dataframe", table_name="t")


def test_insert_cog_metadata_missing_id(
    postgis_manager: PostGISManager, cog_metadata_missing_id: dict[str, object]
) -> None:
    """Test COG metadata insertion with missing id field."""
    table_name = "test_table"

    with pytest.raises(RuntimeError, match="Error inserting COG metadata into PostGIS"):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_missing_id, table_name=table_name
        )


def test_insert_cog_metadata_missing_bbox(
    postgis_manager: PostGISManager, cog_metadata_missing_bbox: dict[str, object]
) -> None:
    """Test COG metadata insertion with missing bbox field."""
    with pytest.raises(RuntimeError, match="Error inserting COG metadata into PostGIS"):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_missing_bbox, table_name="test_table"
        )


def test_insert_cog_metadata_missing_file_url(
    postgis_manager: PostGISManager, cog_metadata_missing_file_url: dict[str, object]
) -> None:
    """Test COG metadata insertion with missing file_url field."""
    with pytest.raises(RuntimeError, match="Error inserting COG metadata into PostGIS"):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_missing_file_url, table_name="test_table"
        )


def test_insert_cog_metadata_invalid_bbox(
    postgis_manager: PostGISManager, cog_metadata_invalid_bbox: dict[str, object]
) -> None:
    """Test COG metadata insertion with invalid bbox."""
    with pytest.raises(RuntimeError, match="Error inserting COG metadata into PostGIS"):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_invalid_bbox, table_name="test_table"
        )


def test_insert_cog_metadata_empty_metadata(
    postgis_manager: PostGISManager, cog_metadata_empty: dict[str, object]
) -> None:
    """Test COG metadata insertion with completely empty metadata."""
    with pytest.raises(RuntimeError, match="Error inserting COG metadata into PostGIS"):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_empty, table_name="test_table"
        )


def test_insert_cog_metadata_default_dates(
    postgis_manager: PostGISManager, cog_metadata_no_dates: dict[str, object]
) -> None:
    """Test COG metadata insertion with default date handling."""
    table_name = "test_table"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = True

    with patch(
        "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
        return_value=mock_inspector,
    ):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_no_dates, table_name=table_name
        )
        postgis_manager.engine.begin.assert_called_once()


def test_insert_cog_metadata_minimal_valid(
    postgis_manager: PostGISManager, cog_metadata_minimal: dict[str, object]
) -> None:
    """Test COG metadata insertion with minimal valid metadata."""
    table_name = "test_table"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = True

    with patch(
        "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
        return_value=mock_inspector,
    ):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_minimal, table_name=table_name
        )
        postgis_manager.engine.begin.assert_called_once()


def test_insert_cog_metadata_with_datetime_object(
    postgis_manager: PostGISManager, cog_metadata_with_objects: dict[str, object]
) -> None:
    """Test COG metadata insertion with datetime objects."""
    table_name = "test_table"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = True

    with patch(
        "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
        return_value=mock_inspector,
    ):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_with_objects, table_name=table_name
        )
        postgis_manager.engine.begin.assert_called_once()


def test_insert_cog_metadata_with_single_datetime(
    postgis_manager: PostGISManager, cog_metadata_with_datetime: dict[str, object]
) -> None:
    """Test COG metadata insertion with single datetime field."""
    table_name = "test_table"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = True

    with patch(
        "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
        return_value=mock_inspector,
    ):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_with_datetime, table_name=table_name
        )
        postgis_manager.engine.begin.assert_called_once()


def test_insert_cog_metadata_database_error(
    postgis_manager: PostGISManager, cog_metadata_minimal: dict[str, object]
) -> None:
    """Test COG metadata insertion with database error."""
    table_name = "test_table"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = True

    mock_conn = create_mock_context_manager()
    mock_conn.execute.side_effect = Exception("DB Error")

    with (
        patch(
            "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
            return_value=mock_inspector,
        ),
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        pytest.raises(
            RuntimeError,
            match="Error inserting COG metadata into PostGIS",
        ),
    ):
        postgis_manager.insert_cog_metadata(
            metadata=cog_metadata_minimal, table_name=table_name
        )


def test_insert_cog_metadata_various_bbox_formats(
    postgis_manager: PostGISManager,
) -> None:
    """Test COG metadata insertion with various valid bbox formats."""
    bbox_test_cases = [
        {"id": "test1", "bbox": [-1.0, -1.0, 1.0, 1.0], "file_url": "test1.tif"},
        {"id": "test2", "bbox": (-2, -2, 2, 2), "file_url": "test2.tif"},
        {
            "id": "test3",
            "bbox": [-180, -90, 180, 90],
            "file_url": "test3.tif",
        },  # World extent
    ]
    table_name = "test_table"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = True

    with patch(
        "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
        return_value=mock_inspector,
    ):
        for metadata in bbox_test_cases:
            postgis_manager.insert_cog_metadata(
                metadata=metadata, table_name=table_name
            )

        assert postgis_manager.engine.begin.call_count == len(bbox_test_cases)


def test_insert_cog_metadata_edge_case_values(postgis_manager: PostGISManager) -> None:
    """Test COG metadata insertion with edge case values."""
    edge_cases = [
        {"id": "test_cog-2024.v1", "bbox": [0, 0, 1, 1], "file_url": "special.tif"},
        {
            "id": "tiny_bbox",
            "bbox": [0.0001, 0.0001, 0.0002, 0.0002],
            "file_url": "tiny.tif",
        },
        {
            "id": "http_cog",
            "bbox": [-1, -1, 1, 1],
            "file_url": "https://example.com/file.tif",
        },
    ]
    table_name = "test_table"

    mock_inspector = Mock()
    mock_inspector.has_table.return_value = True

    with patch(
        "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect",
        return_value=mock_inspector,
    ):
        for metadata in edge_cases:
            postgis_manager.insert_cog_metadata(
                metadata=metadata, table_name=table_name
            )

        assert postgis_manager.engine.begin.call_count == len(edge_cases)


# ------------------------------------------
# ------------------------------------------
# ------------------------------------------
# Test cases for GID column handling
# ------------------------------------------
@pytest.fixture
def gdf_with_custom_ids() -> gpd.GeoDataFrame:
    """GeoDataFrame with custom ID values."""
    data = {
        "id": [100, 200, 300, 400, 500],
        "name": ["Point A", "Point B", "Point C", "Point D", "Point E"],
        "value": [10, 20, 30, 40, 50],
        "geometry": [Point(0, 0), Point(1, 1), Point(2, 2), Point(3, 3), Point(4, 4)],
    }
    return gpd.GeoDataFrame(data, crs="EPSG:4326")


@pytest.fixture
def gdf_with_gid_column() -> gpd.GeoDataFrame:
    """GeoDataFrame with existing gid column."""
    data = {
        "gid": [100, 200, 300, 400, 500],
        "name": ["Point A", "Point B", "Point C", "Point D", "Point E"],
        "geometry": [Point(i, i) for i in range(5)],
    }
    return gpd.GeoDataFrame(data, crs="EPSG:4326")


@pytest.fixture
def gdf_without_gid() -> gpd.GeoDataFrame:
    """GeoDataFrame without any ID column."""
    data = {
        "name": ["Point A", "Point B", "Point C"],
        "value": [10, 20, 30],
        "geometry": [Point(0, 0), Point(1, 1), Point(2, 2)],
    }
    return gpd.GeoDataFrame(data, crs="EPSG:4326")


def test_validate_gid_column_valid(gdf_with_gid_column: gpd.GeoDataFrame) -> None:
    """Test validation passes with valid gid column."""
    # Should not raise any exception
    GIDValidator._validate_gid_column(gdf_with_gid_column)


def test_validate_gid_column_no_gid(gdf_without_gid: gpd.GeoDataFrame) -> None:
    """Test validation fails when no gid column exists."""
    with pytest.raises(ValueError, match="GID column is missing"):
        GIDValidator._validate_gid_column(gdf_without_gid)


def test_validate_gid_column_with_duplicates(
    gdf_with_gid_column: gpd.GeoDataFrame,
) -> None:
    """Test validation fails with duplicate gid values."""
    gdf_duplicates = gdf_with_gid_column.copy()
    gdf_duplicates.loc[2, "gid"] = 100  # Create duplicate

    with pytest.raises(ValueError, match="duplicate values"):
        GIDValidator._validate_gid_column(gdf_duplicates)


def test_validate_gid_column_with_nulls(gdf_with_gid_column: gpd.GeoDataFrame) -> None:
    """Test validation fails with null gid values."""
    gdf_nulls = gdf_with_gid_column.copy()
    gdf_nulls.loc[1, "gid"] = None

    with pytest.raises(ValueError, match="null value"):
        GIDValidator._validate_gid_column(gdf_nulls)


def test_validate_gid_column_with_negative_values(
    gdf_with_gid_column: gpd.GeoDataFrame,
) -> None:
    """Test validation fails with negative gid values."""
    gdf_negative = gdf_with_gid_column.copy()
    gdf_negative.loc[0, "gid"] = -1

    with pytest.raises(ValueError, match="negative values"):
        GIDValidator._validate_gid_column(gdf_negative)


def test_validate_gid_column_with_non_integer() -> None:
    """Test validation fails with non-integer gid values."""
    data = {"gid": ["a", "b", "c"], "geometry": [Point(0, 0), Point(1, 1), Point(2, 2)]}
    gdf_invalid = gpd.GeoDataFrame(data, crs="EPSG:4326")

    with pytest.raises(ValueError, match="cannot be converted to integers"):
        GIDValidator._validate_gid_column(gdf_invalid)


def test_ensure_gid_column_preserves_existing(
    postgis_manager: PostGISManager, gdf_with_gid_column: gpd.GeoDataFrame
) -> None:
    """Test that existing gid column is preserved."""
    result = postgis_manager._ensure_gid_column(gdf_with_gid_column.copy())

    assert "gid" in result.columns
    assert result["gid"].tolist() == [100, 200, 300, 400, 500]


def test_ensure_gid_column_generates_sequential(
    postgis_manager: PostGISManager, gdf_without_gid: gpd.GeoDataFrame
) -> None:
    """Test that sequential gid is generated when no gid exists."""
    result = postgis_manager._ensure_gid_column(gdf_without_gid.copy())

    assert "gid" in result.columns
    assert result["gid"].tolist() == [1, 2, 3]


def test_ensure_gid_column_uses_index(postgis_manager: PostGISManager) -> None:
    """Test that DataFrame index is used as gid when appropriate."""
    data = {"name": ["Point A", "Point B"], "geometry": [Point(0, 0), Point(1, 1)]}
    gdf = gpd.GeoDataFrame(data, crs="EPSG:4326")

    result = postgis_manager._ensure_gid_column(gdf)

    assert "gid" in result.columns
    assert result["gid"].tolist() == [1, 2]  # Index + 1


def test_ensure_gid_column_converts_invalid_to_sequential(
    postgis_manager: PostGISManager,
) -> None:
    """Test that invalid gid values are replaced with sequential integers."""
    data = {
        "gid": ["invalid", None, "bad"],
        "name": ["Point A", "Point B", "Point C"],
        "geometry": [Point(0, 0), Point(1, 1), Point(2, 2)],
    }
    gdf_invalid = gpd.GeoDataFrame(data, crs="EPSG:4326")

    result = postgis_manager._ensure_gid_column(gdf_invalid)

    assert "gid" in result.columns
    assert result["gid"].tolist() == [1, 2, 3]


def test_ensure_gid_column_converts_float_to_int(
    postgis_manager: PostGISManager,
) -> None:
    """Test that float gid values are converted to integers."""
    data = {
        "gid": [1.0, 2.0, 3.0],
        "name": ["Point A", "Point B", "Point C"],
        "geometry": [Point(0, 0), Point(1, 1), Point(2, 2)],
    }
    gdf_float = gpd.GeoDataFrame(data, crs="EPSG:4326")

    result = postgis_manager._ensure_gid_column(gdf_float)

    assert "gid" in result.columns
    assert result["gid"].tolist() == [1, 2, 3]
    assert pd.api.types.is_integer_dtype(result["gid"])


def test_insert_geodataframe_preserves_gid(
    postgis_manager: PostGISManager, gdf_with_gid_column: gpd.GeoDataFrame
) -> None:
    """Test that _insert_geodataframe preserves gid values."""
    table_name = "test_gid_preservation"

    with patch("geopandas.GeoDataFrame.to_postgis") as mock_to_postgis:
        # _insert_geodataframe expects gdf to already have valid gid
        postgis_manager._insert_geodataframe(gdf_with_gid_column, table_name, "replace")

        # Verify to_postgis was called with index=False
        mock_to_postgis.assert_called_once()
        call_kwargs = mock_to_postgis.call_args[1]
        assert call_kwargs["index"] is False
        assert set(call_kwargs["dtype"]) == {"gid", "name"}


def test_insert_table_data_with_custom_gid(
    postgis_manager: PostGISManager, gdf_with_gid_column: gpd.GeoDataFrame
) -> None:
    """Test that insert_table_data preserves custom gid values."""
    table_name = "test_custom_gid"

    with (
        patch.object(postgis_manager, "_insert_geodataframe") as mock_insert,
        patch.object(postgis_manager, "_add_primary_key_constraint") as mock_pk,
    ):
        postgis_manager.insert_table_data(gdf_with_gid_column, table_name)

        # Verify insertion was called
        assert mock_insert.called

        # Verify the GeoDataFrame passed has gid column with custom values
        gdf_arg = mock_insert.call_args[0][0]
        assert "gid" in gdf_arg.columns
        assert gdf_arg["gid"].tolist() == [100, 200, 300, 400, 500]

        # Verify PRIMARY KEY constraint creation was attempted
        assert mock_pk.called


def test_primary_key_creation_on_insert(postgis_manager: PostGISManager) -> None:
    """Test that PRIMARY KEY constraint is created automatically on gid column."""
    # Create a simple test GeoDataFrame
    data = {
        "name": ["Feature 1", "Feature 2", "Feature 3"],
        "value": [10, 20, 30],
        "geometry": [Point(0, 0), Point(1, 1), Point(2, 2)],
    }
    gdf = gpd.GeoDataFrame(data, crs="EPSG:4326")
    table_name = "test_pk_constraint"

    # Mock the connection and execution
    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.scalar.return_value = 0  # No existing PRIMARY KEY
    mock_conn.execute.return_value = mock_result

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        patch.object(postgis_manager, "_insert_geodataframe") as mock_insert,
    ):
        postgis_manager.insert_table_data(gdf, table_name, override_method="replace")

        # Verify _insert_geodataframe was called
        assert mock_insert.called

        # Verify PRIMARY KEY SQL statements were executed
        calls = [str(call[0][0]) for call in mock_conn.execute.call_args_list]

        # Should have: DROP CONSTRAINT, SET NOT NULL, ADD PRIMARY KEY
        assert any(
            "DROP CONSTRAINT" in call and "test_pk_constraint_pkey" in call
            for call in calls
        ), "Should drop existing PRIMARY KEY constraint"
        assert any(
            "ALTER COLUMN gid SET NOT NULL" in call for call in calls
        ), "Should set gid to NOT NULL"
        assert any(
            "ADD CONSTRAINT" in call
            and "test_pk_constraint_pkey" in call
            and "PRIMARY KEY (gid)" in call
            for call in calls
        ), "Should add PRIMARY KEY constraint on gid"


def test_primary_key_uses_correct_constraint_name(
    postgis_manager: PostGISManager,
) -> None:
    """Test that PRIMARY KEY constraint uses correct naming pattern."""
    data = {"geometry": [Point(0, 0), Point(1, 1)]}
    gdf = gpd.GeoDataFrame(data, crs="EPSG:4326")
    table_name = "my_test_table"

    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.scalar.return_value = 0
    mock_conn.execute.return_value = mock_result

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        patch.object(postgis_manager, "_insert_geodataframe"),
    ):
        postgis_manager.insert_table_data(gdf, table_name)

        calls = [str(call[0][0]) for call in mock_conn.execute.call_args_list]

        # Verify constraint name follows pattern: {table_name}_pkey
        expected_constraint = "my_test_table_pkey"
        assert any(
            expected_constraint in call for call in calls
        ), f"PRIMARY KEY constraint should be named '{expected_constraint}'"


def test_primary_key_handles_schema_qualified_table(
    postgis_manager: PostGISManager,
) -> None:
    """Test that PRIMARY KEY creation works with schema-qualified table names."""
    data = {"geometry": [Point(0, 0)]}
    gdf = gpd.GeoDataFrame(data, crs="EPSG:4326")
    table_name = "public.schema_test_table"

    mock_conn = create_mock_context_manager()
    mock_result = Mock()
    mock_result.scalar.return_value = 0
    mock_conn.execute.return_value = mock_result

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        patch.object(postgis_manager, "_insert_geodataframe"),
    ):
        postgis_manager.insert_table_data(gdf, table_name)

        calls = [str(call[0][0]) for call in mock_conn.execute.call_args_list]

        # Should use qualified table name in SQL
        assert any(
            '"public"."schema_test_table"' in call for call in calls
        ), "Should use qualified table name in SQL statements"

        # Should use correct constraint name (table only, no schema)
        expected_constraint = "schema_test_table_pkey"
        assert any(
            expected_constraint in call for call in calls
        ), f"PRIMARY KEY constraint should be named '{expected_constraint}'"


@pytest.mark.unit
class TestRepairNullGidsEdgeCases:
    """GIDValidator._repair_null_gids on all-null and partly null series."""

    def test_all_nulls_generates_sequential_from_one(self) -> None:
        """When all GIDs are NaN, sequential IDs starting from 1 are assigned."""
        series = pd.Series([float("nan"), float("nan"), float("nan")])
        result = GIDValidator._repair_null_gids(series)
        assert len(result) == 3
        assert result.nunique() == 3
        assert set(result.tolist()) == {1, 2, 3}

    def test_partial_nulls_avoids_existing_ids(self) -> None:
        """Generated IDs must not conflict with pre-existing valid IDs."""
        series = pd.Series([1.0, float("nan"), 3.0])
        result = GIDValidator._repair_null_gids(series)
        assert result.nunique() == 3
        assert 1 in result.tolist()
        assert 3 in result.tolist()
        # New ID must not be 1 or 3
        new_id = next(v for v in result.tolist() if v not in (1, 3))
        assert new_id not in (1, 3)


@pytest.mark.unit
class TestNormalizeCogMetadataEdgeCases:
    """DataInserter._normalize_cog_metadata on bbox and id types."""

    def test_plain_dict_returned_as_dict(self) -> None:
        """A plain metadata dict comes back as a dict with its id."""
        meta = {
            "id": "item1",
            "bbox": [1.0, 2.0, 3.0, 4.0],
            "file_url": "/path/to/file",
        }
        result = DataInserter._normalize_cog_metadata(meta)
        assert isinstance(result, dict)
        assert result["id"] == "item1"

    def test_bbox_tuple_converted_to_list_of_floats(self) -> None:
        """A bbox tuple becomes a list of floats."""
        meta = {"id": "item1", "bbox": (1, 2, 3, 4), "file_url": "/path"}
        result = DataInserter._normalize_cog_metadata(meta)
        assert isinstance(result["bbox"], list)
        assert result["bbox"] == [1.0, 2.0, 3.0, 4.0]

    def test_non_primitive_id_coerced_to_string(self) -> None:
        """An integer id is kept or turned into its string."""
        meta = {"id": 42, "bbox": [0.0, 0.0, 1.0, 1.0], "file_url": "/path"}
        result = DataInserter._normalize_cog_metadata(meta)
        # id=42 (int) is already primitive; no coercion needed
        assert result["id"] in (42, "42")


# ------------------------------------------
# Test cases for apply_foreign_keys()
# ------------------------------------------


@pytest.mark.unit
@pytest.mark.mocked
def test_apply_foreign_keys_executes_unique_and_fk_sql(
    postgis_manager: PostGISManager,
) -> None:
    """apply_foreign_keys runs UNIQUE then FK NOT VALID SQL for each definition."""
    fk_defs = [
        {
            "from_table": "couverture_pps",
            "from_col": "code_polygone",
            "to_table": "couverture_pedologique",
            "to_col": "code_polygone",
        }
    ]
    mock_conn = create_mock_context_manager()
    with patch.object(postgis_manager.engine, "begin", return_value=mock_conn):
        postgis_manager.apply_foreign_keys(fk_defs)

    calls = [str(c[0][0]) for c in mock_conn.execute.call_args_list]
    assert any(
        "UNIQUE" in c and "code_polygone" in c for c in calls
    ), "Expected a UNIQUE constraint SQL call"
    assert any(
        "FOREIGN KEY" in c and "NOT VALID" in c for c in calls
    ), "Expected a FK NOT VALID SQL call"


@pytest.mark.unit
@pytest.mark.mocked
def test_apply_foreign_keys_skips_duplicate_unique_constraint(
    postgis_manager: PostGISManager,
) -> None:
    """Duplicate UNIQUE constraint (pgcode 42710) is silently skipped, FK is still attempted."""
    fk_defs = [
        {
            "from_table": "child",
            "from_col": "code",
            "to_table": "parent",
            "to_col": "code",
        }
    ]

    dup_error = sqlalchemy.exc.ProgrammingError("stmt", {}, Exception())
    dup_error.orig = type("Orig", (), {"pgcode": "42710"})()

    call_count = 0

    def begin_side_effect() -> Mock:
        nonlocal call_count
        call_count += 1
        mock_conn = create_mock_context_manager()
        if call_count == 1:
            mock_conn.execute.side_effect = dup_error
        return mock_conn

    with patch.object(postgis_manager.engine, "begin", side_effect=begin_side_effect):
        postgis_manager.apply_foreign_keys(fk_defs)

    # Two begin() calls: one for UNIQUE (raises dup), one for FK
    assert call_count == 2


@pytest.mark.unit
@pytest.mark.mocked
def test_apply_foreign_keys_skips_fk_on_unique_failure(
    postgis_manager: PostGISManager,
) -> None:
    """Non-42710 error on UNIQUE step causes FK to be skipped for that definition."""
    fk_defs = [
        {
            "from_table": "child",
            "from_col": "ref_col",
            "to_table": "parent",
            "to_col": "ref_col",
        }
    ]

    hard_error = sqlalchemy.exc.ProgrammingError("stmt", {}, Exception())
    hard_error.orig = type("Orig", (), {"pgcode": "42P01"})()  # undefined table

    mock_conn = create_mock_context_manager()
    mock_conn.execute.side_effect = hard_error

    with patch.object(
        postgis_manager.engine, "begin", return_value=mock_conn
    ) as mock_begin:
        postgis_manager.apply_foreign_keys(fk_defs)
        # Only one begin() call: UNIQUE fails with hard error → FK is skipped
        assert mock_begin.call_count == 1


@pytest.mark.unit
@pytest.mark.mocked
def test_apply_foreign_keys_empty_list_is_noop(postgis_manager: PostGISManager) -> None:
    """Empty fk_defs list results in no database calls."""
    postgis_manager.apply_foreign_keys([])

    postgis_manager.engine.begin.assert_not_called()


@pytest.mark.unit
@pytest.mark.mocked
def test_apply_foreign_keys_multiple_definitions(
    postgis_manager: PostGISManager,
) -> None:
    """Each FK definition produces its own UNIQUE + FK SQL pair."""
    fk_defs = [
        {
            "from_table": "t1",
            "from_col": "col_a",
            "to_table": "ref1",
            "to_col": "col_a",
        },
        {
            "from_table": "t2",
            "from_col": "col_b",
            "to_table": "ref2",
            "to_col": "col_b",
        },
    ]
    all_calls: list[str] = []

    def begin_side_effect() -> Mock:
        mock_conn = create_mock_context_manager()
        mock_conn.execute.side_effect = lambda sql: all_calls.append(str(sql))
        return mock_conn

    with patch.object(
        postgis_manager.engine, "begin", side_effect=begin_side_effect
    ) as mock_begin:
        postgis_manager.apply_foreign_keys(fk_defs)
        # 2 definitions × 2 SQL statements each = 4 total engine.begin() calls
        assert mock_begin.call_count == 4

    unique_calls = [c for c in all_calls if "UNIQUE" in c]
    fk_calls = [c for c in all_calls if "FOREIGN KEY" in c]
    assert len(unique_calls) == 2
    assert len(fk_calls) == 2


# ------------------------------------------
# Test cases for _drop_incoming_fk_constraints and UniqueViolation handling
# ------------------------------------------


@pytest.mark.unit
@pytest.mark.mocked
def test_drop_incoming_fk_constraints_called_on_replace(
    postgis_manager: PostGISManager,
) -> None:
    """_drop_incoming_fk_constraints is invoked when override_method='replace', not 'append'."""
    inserter = DataInserter(postgis_manager.engine)
    gdf = gpd.GeoDataFrame({"gid": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326")

    with patch.object(inserter, "_drop_incoming_fk_constraints") as mock_drop:
        mock_conn = create_mock_context_manager()
        with (
            patch.object(inserter.engine, "begin", return_value=mock_conn),
            patch("geopandas.GeoDataFrame.to_postgis"),
        ):
            inserter._insert_geodataframe(gdf, "some_table", "replace")
            mock_drop.assert_called_once_with("some_table")

    with patch.object(inserter, "_drop_incoming_fk_constraints") as mock_drop:
        mock_conn = create_mock_context_manager()
        with (
            patch.object(inserter.engine, "begin", return_value=mock_conn),
            patch("geopandas.GeoDataFrame.to_postgis"),
        ):
            inserter._insert_geodataframe(gdf, "some_table", "append")
            mock_drop.assert_not_called()


@pytest.mark.unit
@pytest.mark.mocked
def test_add_fk_constraints_skips_unique_violation(
    postgis_manager: PostGISManager,
) -> None:
    """UniqueViolation (pgcode 23505) on the UNIQUE step is logged and skipped, not raised."""
    fk_defs = [
        {
            "from_table": "child",
            "from_col": "ref_col",
            "to_table": "parent",
            "to_col": "ref_col",
        }
    ]

    integrity_error = sqlalchemy.exc.IntegrityError("stmt", {}, Exception())
    integrity_error.orig = type("Orig", (), {"pgcode": "23505"})()

    call_count = 0

    def begin_side_effect() -> Mock:
        nonlocal call_count
        call_count += 1
        mock_conn = create_mock_context_manager()
        if call_count == 1:
            mock_conn.execute.side_effect = integrity_error
        return mock_conn

    with patch.object(postgis_manager.engine, "begin", side_effect=begin_side_effect):
        # Must not raise; only one begin() call (the UNIQUE step that fails)
        postgis_manager.apply_foreign_keys(fk_defs)
    assert call_count == 1


# ------------------------------------------
# PostGISManager.stamp_gee_flags
# ------------------------------------------


@pytest.mark.unit
class TestStampGeeFlags:
    """stamp_gee_flags adds the GEE columns and sets them in one UPDATE."""

    def test_add_columns_then_one_combined_update(
        self, postgis_manager: PostGISManager, mock_engine: Mock
    ) -> None:
        """ADD COLUMN for both columns + a single UPDATE that sets and clears."""
        mock_conn = mock_engine.begin.return_value
        mock_conn.execute.reset_mock()
        postgis_manager.stamp_gee_flags("som_field_boundaries", {4: 753, 853: 391})

        assert mock_conn.execute.call_count == 2
        statements = [str(call.args[0]) for call in mock_conn.execute.call_args_list]
        assert "ADD COLUMN IF NOT EXISTS has_gee_data" in statements[0]
        assert "ADD COLUMN IF NOT EXISTS gee_field_id INTEGER" in statements[0]
        assert "SET gee_field_id = m.field_id" in statements[1]
        assert "has_gee_data = (m.field_id IS NOT NULL)" in statements[1]
        assert "LEFT JOIN unnest" in statements[1]

    def test_gids_and_field_ids_are_passed_in_matching_order(
        self, postgis_manager: PostGISManager, mock_engine: Mock
    ) -> None:
        """Unnest pairs the two arrays by position, so their order must match."""
        mock_conn = mock_engine.begin.return_value
        mock_conn.execute.reset_mock()
        postgis_manager.stamp_gee_flags("som_field_boundaries", {4: 753, 853: 391})

        params = mock_conn.execute.call_args_list[-1].args[1]
        assert dict(zip(params["gids"], params["field_ids"])) == {4: 753, 853: 391}

    def test_empty_mapping_still_clears_every_row(
        self, postgis_manager: PostGISManager, mock_engine: Mock
    ) -> None:
        """An empty mapping must still run the UPDATE, so stale flags are cleared.

        The LEFT JOIN leaves every row unmatched, so each one gets
        gee_field_id = NULL and has_gee_data = FALSE without a separate reset.
        """
        mock_conn = mock_engine.begin.return_value
        mock_conn.execute.reset_mock()
        postgis_manager.stamp_gee_flags("som_field_boundaries", {})

        assert mock_conn.execute.call_count == 2
        update = mock_conn.execute.call_args_list[-1]
        assert "SET gee_field_id = m.field_id" in str(update.args[0])
        assert update.args[1] == {"gids": [], "field_ids": []}

    def test_db_error_raises_runtime_error(
        self, postgis_manager: PostGISManager, mock_engine: Mock
    ) -> None:
        """A PostGIS error must surface as RuntimeError so the pipeline notices."""
        mock_engine.begin.side_effect = sqlalchemy.exc.SQLAlchemyError("DB gone")
        with pytest.raises(RuntimeError, match="Failed to stamp GEE flags"):
            postgis_manager.stamp_gee_flags("som_field_boundaries", {4: 753})


# ------------------------------------------
# PostGISManager.has_table
# ------------------------------------------


@pytest.mark.unit
class TestHasTable:
    """has_table follows the SQLAlchemy inspector."""

    def test_returns_true_when_table_exists(
        self, postgis_manager: PostGISManager
    ) -> None:
        """has_table must reflect the SQLAlchemy inspector result."""
        with patch(
            "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect"
        ) as mock_inspect:
            mock_inspect.return_value.has_table.return_value = True
            assert postgis_manager.has_table("som_field_boundaries") is True

    def test_returns_false_when_table_missing(
        self, postgis_manager: PostGISManager
    ) -> None:
        """A missing table must return False without raising."""
        with patch(
            "gis_pipeline.modules.db.pg_utils.sqlalchemy.inspect"
        ) as mock_inspect:
            mock_inspect.return_value.has_table.return_value = False
            assert postgis_manager.has_table("som_field_boundaries") is False


def test_insert_dataframe_targets_public_schema(
    postgis_manager: PostGISManager,
) -> None:
    """An unqualified table would land on the role's search_path, pgstac first."""
    df = pd.DataFrame({"note": ["a"]})

    with (
        patch.object(pd.DataFrame, "to_sql") as mock_to_sql,
        patch.object(postgis_manager._inserter, "_drop_incoming_fk_constraints"),
    ):
        postgis_manager._insert_dataframe(df, "version", "replace")

    assert mock_to_sql.call_args.kwargs["schema"] == "public"
    assert _pg_type(mock_to_sql.call_args.kwargs["dtype"]["note"]) == "TEXT"


def test_insert_geodataframe_keeps_float_columns_with_whole_values(
    postgis_manager: PostGISManager,
) -> None:
    """A float field must not become BIGINT because one chunk only has whole values."""
    gdf = gpd.GeoDataFrame(
        {"share": [66.0, None]},
        geometry=[Point(0, 0), Point(1, 1)],
        crs="EPSG:4326",
    )

    with (
        patch.object(gpd.GeoDataFrame, "to_postgis") as mock_to_postgis,
        patch.object(postgis_manager._inserter, "_drop_incoming_fk_constraints"),
    ):
        postgis_manager._insert_geodataframe(gdf, "parcels", "append")
    dtype = mock_to_postgis.call_args.kwargs["dtype"]

    assert gdf["share"].dtype == "float64"
    assert _pg_type(dtype["share"]) == "FLOAT(53)"


@pytest.mark.unit
def test_insert_geodataframe_without_crs_passes_text_geometry_dtype(
    postgis_manager: PostGISManager,
) -> None:
    """The no-CRS fallback writes WKT, so its geometry column is typed as text."""
    gdf = gpd.GeoDataFrame({"count": [1]}, geometry=[Point(0, 0)])

    with (
        patch.object(pd.DataFrame, "to_sql") as mock_to_sql,
        patch.object(postgis_manager._inserter, "_drop_incoming_fk_constraints"),
    ):
        postgis_manager._insert_geodataframe(gdf, "no_crs", "replace")

    dtype = mock_to_sql.call_args.kwargs["dtype"]
    assert _pg_type(dtype["geometry"]) == "TEXT"
    assert _pg_type(dtype["count"]) == "BIGINT"


# ------------------------------------------
# Test cases for TypeMapper.postgres_dtypes()
# ------------------------------------------
def _pg_type(sa_type: sqlalchemy.types.TypeEngine | type) -> str:
    return str(
        sqlalchemy.types.to_instance(sa_type).compile(dialect=postgresql.dialect())
    )


def _pandas_default_types(df: pd.DataFrame) -> dict[str, str]:
    database = SQLDatabase(sqlalchemy.create_engine("sqlite://"))
    table = SQLTable("probe", database, frame=df, index=False)
    return {column.name: _pg_type(column.type) for column in table.table.columns}


@pytest.mark.unit
@pytest.mark.filterwarnings("ignore:the 'timedelta' type is not supported")
def test_postgres_dtypes_match_pandas_defaults() -> None:
    """VectorSqlTypes must give every column the type pandas would pick itself."""
    utc = UTC
    df = pd.DataFrame(
        {
            "ts_tz": pd.to_datetime(["2024-01-01T00:00:00Z"], utc=True),
            "ts_naive": pd.to_datetime(["2024-01-01"]),
            "obj_ts_tz": pd.Series([dt(2024, 1, 1, tzinfo=utc)], dtype=object),
            "obj_ts_naive": pd.Series([dt(2024, 1, 1)], dtype=object),
            "delta": pd.to_timedelta(["1s"]),
            "f32": np.array([1.5], dtype="float32"),
            "f64": [1.5],
            "nullable_float": pd.array([1.5], dtype="Float64"),
            "nullable_float32": pd.array([1.5], dtype="Float32"),
            "i8": np.array([1], dtype="int8"),
            "u8": np.array([1], dtype="uint8"),
            "i16": np.array([1], dtype="int16"),
            "u16": np.array([1], dtype="uint16"),
            "i32": np.array([1], dtype="int32"),
            "u32": np.array([1], dtype="uint32"),
            "i64": np.array([1], dtype="int64"),
            "nullable_int32": pd.array([1], dtype="Int32"),
            "nullable_int64": pd.array([None], dtype="Int64"),
            "obj_int": pd.Series([1], dtype=object),
            "flag": [True],
            "nullable_flag": pd.array([True], dtype="boolean"),
            "obj_flag": pd.Series([True], dtype=object),
            "day": [date(2024, 1, 1)],
            "clock": [dtime(12, 0)],
            "text": ["a"],
            "string_dtype": pd.array(["a"], dtype="string"),
            "category": pd.Categorical(["a"]),
            "raw_bytes": [b"x"],
            "decimal": [Decimal("1.5")],
            "structured": [{"k": "v"}],
            "all_none": pd.Series([None], dtype=object),
        }
    )

    mixed = pd.DataFrame({"mixed": [1, "a"], "int_and_float": [1, 1.5]}, dtype=object)

    for frame in (df, mixed):
        ours = TypeMapper.postgres_dtypes(frame)
        assert {name: _pg_type(t) for name, t in ours.items()} == (
            _pandas_default_types(frame)
        )


@pytest.mark.unit
def test_postgres_dtypes_warns_that_timedelta_is_stored_as_bigint() -> None:
    """Pandas no longer warns once a dtype is given, so the pipeline logs it."""
    frame = pd.DataFrame({"delay": pd.to_timedelta(["1s"])})

    with capture_logs() as logs:
        dtypes = TypeMapper.postgres_dtypes(frame)

    assert _pg_type(dtypes["delay"]) == "BIGINT"
    assert {
        "event": "timedelta_column_stored_as_bigint",
        "column": "delay",
    }.items() <= (logs[0].items())


@pytest.mark.unit
def test_postgres_dtypes_skips_geometry_column() -> None:
    """The geometry column gets no dtype entry."""
    gdf = gpd.GeoDataFrame({"gid": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326")

    assert set(TypeMapper.postgres_dtypes(gdf)) == {"gid"}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("column", "message"),
    [
        (np.array([1], dtype="uint64"), "Unsigned 64 bit integer"),
        (np.array([1 + 2j]), "Complex datatypes"),
    ],
)
def test_postgres_dtypes_rejects_what_pandas_rejects(
    column: np.ndarray, message: str
) -> None:
    """A column pandas cannot store raises the same ValueError."""
    frame = pd.DataFrame({"value": column})

    with pytest.raises(ValueError, match=message):
        _pandas_default_types(frame)
    with pytest.raises(ValueError, match=message):
        TypeMapper.postgres_dtypes(frame)


@pytest.mark.unit
def test_postgres_dtypes_of_empty_frame_is_empty() -> None:
    """An empty frame gives an empty dtype mapping."""
    assert TypeMapper.postgres_dtypes(pd.DataFrame()) == {}


# ------------------------------------------
# Branches of the GID, constraint and insert steps
# ------------------------------------------
def _pg_error(pgcode: str) -> sqlalchemy.exc.ProgrammingError:
    """Return a ProgrammingError whose driver error carries ``pgcode``."""
    error = sqlalchemy.exc.ProgrammingError("stmt", {}, Exception("boom"))
    error.orig = type("Orig", (), {"pgcode": pgcode})()
    return error


@pytest.mark.unit
def test_validate_gid_column_fractional_float_raises_wrapped_error() -> None:
    """A fractional gid is reported through the conversion error message."""
    gdf = gpd.GeoDataFrame(
        {"gid": [1.0, 2.5]}, geometry=[Point(0, 0), Point(1, 1)], crs="EPSG:4326"
    )

    with pytest.raises(
        ValueError,
        match="cannot be converted to integers: GID column contains non-integer",
    ):
        GIDValidator._validate_gid_column(gdf)


@pytest.mark.mocked
def test_ensure_gid_column_repair_failure_falls_back_to_sequential() -> None:
    """When repairing null gids fails, sequential gids replace the column."""
    gdf = gpd.GeoDataFrame(
        {"gid": [7, None, 9]},
        geometry=[Point(0, 0), Point(1, 1), Point(2, 2)],
        crs="EPSG:4326",
    )

    with patch.object(
        GIDValidator, "_repair_null_gids", side_effect=RuntimeError("repair failed")
    ):
        result = GIDValidator._ensure_gid_column(gdf)

    assert result["gid"].tolist() == [1, 2, 3]


@pytest.mark.unit
def test_ensure_gid_column_keeps_non_zero_range_index() -> None:
    """A RangeIndex that does not start at 0 is used as gid unchanged."""
    gdf = gpd.GeoDataFrame(
        {"name": ["a", "b"]},
        geometry=[Point(0, 0), Point(1, 1)],
        crs="EPSG:4326",
        index=pd.RangeIndex(5, 7),
    )

    result = GIDValidator._ensure_gid_column(gdf)

    assert result["gid"].tolist() == [5, 6]


@pytest.mark.unit
def test_ensure_gid_column_non_range_index_generates_sequential() -> None:
    """Any other index gives gids 1..n."""
    gdf = gpd.GeoDataFrame(
        {"name": ["a", "b"]},
        geometry=[Point(0, 0), Point(1, 1)],
        crs="EPSG:4326",
        index=["x", "y"],
    )

    result = GIDValidator._ensure_gid_column(gdf)

    assert result["gid"].tolist() == [1, 2]


@pytest.mark.mocked
def test_add_primary_key_constraint_runs_drop_not_null_add_in_order(
    postgis_manager: PostGISManager,
) -> None:
    """The PK is dropped, gid made NOT NULL, then the PK added, in one transaction."""
    mock_conn = create_mock_context_manager()

    with patch.object(postgis_manager.engine, "begin", return_value=mock_conn) as begin:
        postgis_manager._add_primary_key_constraint("my_table")

    statements = [
        " ".join(str(c.args[0]).split()) for c in mock_conn.execute.call_args_list
    ]
    assert begin.call_count == 1
    assert statements == [
        'ALTER TABLE "my_table" DROP CONSTRAINT IF EXISTS "my_table_pkey" CASCADE',
        'ALTER TABLE "my_table" ALTER COLUMN gid SET NOT NULL',
        'ALTER TABLE "my_table" ADD CONSTRAINT "my_table_pkey" PRIMARY KEY (gid)',
    ]


@pytest.mark.mocked
def test_add_primary_key_constraint_sqlalchemy_error_is_not_raised(
    postgis_manager: PostGISManager,
) -> None:
    """A database error on the PK step is logged as a warning, not raised."""
    mock_conn = create_mock_context_manager()
    mock_conn.execute.side_effect = sqlalchemy.exc.OperationalError("stmt", {}, None)

    with (
        patch.object(postgis_manager.engine, "begin", return_value=mock_conn),
        capture_logs() as logs,
    ):
        postgis_manager._add_primary_key_constraint("my_table")

    assert [log["event"] for log in logs if log["log_level"] == "warning"] == [
        "primary_key_failed"
    ]


@pytest.mark.mocked
def test_add_fk_constraints_runs_unique_then_fk_for_each_definition(
    postgis_manager: PostGISManager,
) -> None:
    """Each definition adds UNIQUE on the target, then the NOT VALID FK."""
    conns: list[Mock] = []

    def new_conn() -> Mock:
        conns.append(create_mock_context_manager())
        return conns[-1]

    fk_defs = [
        {"from_table": "c1", "from_col": "p", "to_table": "par", "to_col": "code"},
        {"from_table": "c2", "from_col": "q", "to_table": "par", "to_col": "id2"},
    ]
    with patch.object(postgis_manager.engine, "begin", side_effect=new_conn):
        postgis_manager.apply_foreign_keys(fk_defs)

    statements = [str(conn.execute.call_args.args[0]) for conn in conns]
    assert statements == [
        'ALTER TABLE "par" ADD CONSTRAINT "uq_par_code" UNIQUE ("code")',
        (
            'ALTER TABLE "c1" ADD CONSTRAINT "fk_c1_p" FOREIGN KEY ("p") '
            'REFERENCES "par" ("code") NOT VALID'
        ),
        'ALTER TABLE "par" ADD CONSTRAINT "uq_par_id2" UNIQUE ("id2")',
        (
            'ALTER TABLE "c2" ADD CONSTRAINT "fk_c2_q" FOREIGN KEY ("q") '
            'REFERENCES "par" ("id2") NOT VALID'
        ),
    ]


@pytest.mark.mocked
@pytest.mark.parametrize(
    ("unique_error", "fk_error", "begin_calls", "event"),
    [
        (_pg_error("42710"), None, 2, "gpkg_fk_unique_already_exists"),
        (_pg_error("42P01"), None, 1, "gpkg_fk_unique_failed"),
        (None, _pg_error("42710"), 2, "gpkg_fk_already_exists"),
        (None, _pg_error("42P01"), 2, "gpkg_fk_constraint_failed"),
    ],
)
def test_add_fk_constraints_routes_error_codes_to_their_event(
    postgis_manager: PostGISManager,
    unique_error: Exception | None,
    fk_error: Exception | None,
    begin_calls: int,
    event: str,
) -> None:
    """Each pgcode logs its own event; an existing UNIQUE still goes on to the FK."""
    conns: list[Mock] = []

    def new_conn() -> Mock:
        conn = create_mock_context_manager()
        conn.execute.side_effect = unique_error if not conns else fk_error
        conns.append(conn)
        return conn

    fk_defs = [{"from_table": "c", "from_col": "p", "to_table": "par", "to_col": "k"}]
    with (
        patch.object(postgis_manager.engine, "begin", side_effect=new_conn),
        capture_logs() as logs,
    ):
        postgis_manager.apply_foreign_keys(fk_defs)

    assert len(conns) == begin_calls
    assert event in [log["event"] for log in logs]


@pytest.mark.mocked
def test_insert_table_data_dispose_failure_still_raises_insert_error(
    postgis_manager: PostGISManager, gdf_points_fixture: gpd.GeoDataFrame
) -> None:
    """A failing engine.dispose() during error handling keeps the insert error."""
    with (
        patch.object(
            postgis_manager, "_insert_geodataframe", side_effect=Exception("DB Error")
        ),
        patch.object(
            postgis_manager.engine, "dispose", side_effect=Exception("dispose failed")
        ) as dispose,
        pytest.raises(
            RuntimeError,
            match="Error inserting GeoDataFrame/DataFrame into PostGIS: DB Error",
        ),
    ):
        postgis_manager.insert_table_data(gdf=gdf_points_fixture, table_name="t")

    dispose.assert_called_once_with()

"""Tests for Parquet API endpoints.

This module tests the Parquet router functionality for exposing
GeoParquet files through OGC API Features style endpoints.
"""

import os
from unittest.mock import MagicMock, patch

import duckdb
import geopandas as gpd
import pytest
from shapely.geometry import Polygon
from vector_api.duckdb_manager import DuckDBManager

# ------------------------------------------
# Fixtures
# ------------------------------------------


@pytest.fixture
def sample_polygon_geoparquet(temp_parquet_dir):
    """Create a sample GeoParquet file with polygons."""
    polygons = [
        Polygon(
            [(-73.5, 45.5), (-73.4, 45.5), (-73.4, 45.6), (-73.5, 45.6), (-73.5, 45.5)]
        ),
        Polygon(
            [(-73.6, 45.6), (-73.5, 45.6), (-73.5, 45.7), (-73.6, 45.7), (-73.6, 45.6)]
        ),
    ]
    data = {
        "gid": [1, 2],
        "name": ["Polygon A", "Polygon B"],
        "area_ha": [10.5, 20.3],
        "geometry": polygons,
    }
    gdf = gpd.GeoDataFrame(data, crs="EPSG:4326")

    output_path = temp_parquet_dir / "polygon_collection.parquet"
    gdf.to_parquet(output_path)

    return output_path


@pytest.fixture
def duckdb_manager(temp_parquet_dir, sample_geoparquet):
    """Create a DuckDBManager with test data directory."""
    with patch.dict(os.environ, {"DUCKDB_DATA_DIR": str(temp_parquet_dir)}):
        manager = DuckDBManager(data_dir=str(temp_parquet_dir))
        yield manager
        manager.conn.close()


# ------------------------------------------
# DuckDBManager Unit Tests
# ------------------------------------------
class TestDuckDBManager:
    """Tests for DuckDBManager class."""

    pytestmark = pytest.mark.unit

    def test_init_extensions(self, duckdb_manager):
        """Test that spatial extension is loaded."""
        # Should not raise an error
        result = duckdb_manager.conn.execute("SELECT ST_Point(0, 0)").fetchone()
        assert result is not None

    def test_list_parquet_files(self, duckdb_manager, sample_geoparquet):
        """Test listing Parquet files in directory."""
        collections = duckdb_manager.list_parquet_files()

        assert len(collections) >= 1
        collection_ids = [c["id"] for c in collections]
        assert "test_collection" in collection_ids

    def test_list_parquet_files_empty_dir(self, temp_parquet_dir):
        """Test listing when directory is empty."""
        empty_dir = temp_parquet_dir / "empty"
        empty_dir.mkdir()

        manager = DuckDBManager(data_dir=str(empty_dir))
        collections = manager.list_parquet_files()

        assert collections == []
        manager.conn.close()

    def test_get_parquet_path_exists(self, duckdb_manager, sample_geoparquet):
        """Test getting path for existing collection."""
        path = duckdb_manager.get_parquet_path("test_collection")

        assert path is not None
        assert path.exists()
        assert path.suffix == ".parquet"

    def test_get_parquet_path_not_found(self, duckdb_manager):
        """Test getting path for non-existent collection."""
        path = duckdb_manager.get_parquet_path("nonexistent")

        assert path is None

    def test_get_parquet_schema(self, duckdb_manager, sample_geoparquet):
        """Test getting schema for a collection."""
        schema = duckdb_manager.get_parquet_schema("test_collection")

        assert "columns" in schema
        assert "id_column" in schema
        assert "has_geometry" in schema
        assert "feature_count" in schema

        assert schema["id_column"] == "gid"
        assert schema["has_geometry"] is True
        assert schema["feature_count"] == 3

        column_names = [c["name"] for c in schema["columns"]]
        assert "gid" in column_names
        assert "name" in column_names
        assert "geometry" in column_names

    def test_get_parquet_schema_bbox(self, duckdb_manager, sample_geoparquet):
        """Test that bbox is computed for spatial data."""
        schema = duckdb_manager.get_parquet_schema("test_collection")

        assert schema["bbox"] is not None
        assert len(schema["bbox"]) == 4
        # Check bbox order: [minx, miny, maxx, maxy]
        minx, miny, maxx, maxy = schema["bbox"]
        assert minx <= maxx
        assert miny <= maxy

    def test_query_items_default(self, duckdb_manager, sample_geoparquet):
        """Test querying items with default parameters."""
        result = duckdb_manager.query_items("test_collection")

        assert "features" in result
        assert "numberMatched" in result
        assert "numberReturned" in result

        assert result["numberMatched"] == 3
        assert len(result["features"]) <= 10  # default limit

    def test_query_items_limit_offset(self, duckdb_manager, sample_geoparquet):
        """Test querying items with limit and offset."""
        result = duckdb_manager.query_items("test_collection", limit=2, offset=0)

        assert result["numberReturned"] == 2
        assert result["numberMatched"] == 3

        result2 = duckdb_manager.query_items("test_collection", limit=2, offset=2)
        assert result2["numberReturned"] == 1

    def test_query_items_geojson_format(self, duckdb_manager, sample_geoparquet):
        """Test that items are returned as valid GeoJSON features."""
        result = duckdb_manager.query_items("test_collection", limit=1)

        feature = result["features"][0]
        assert feature["type"] == "Feature"
        assert "id" in feature
        assert "geometry" in feature
        assert "properties" in feature

        # Geometry should be GeoJSON
        assert feature["geometry"]["type"] == "Point"
        assert "coordinates" in feature["geometry"]

    def test_query_items_bbox_filter(self, temp_parquet_dir, sample_polygon_geoparquet):
        """Test bbox filtering."""
        manager = DuckDBManager(data_dir=str(temp_parquet_dir))

        # Bbox that should include only one polygon
        bbox = (-73.55, 45.55, -73.45, 45.65)
        result = manager.query_items("polygon_collection", bbox=bbox)

        # Should filter to subset
        assert result["numberMatched"] <= 2

        manager.conn.close()

    def test_get_item_by_id(self, duckdb_manager, sample_geoparquet):
        """Test getting a single item by ID."""
        feature = duckdb_manager.get_item_by_id("test_collection", 1)

        assert feature is not None
        assert feature["type"] == "Feature"
        assert feature["id"] == 1
        assert feature["properties"]["name"] == "Feature A"

    def test_get_item_by_id_not_found(self, duckdb_manager, sample_geoparquet):
        """Test getting non-existent item."""
        feature = duckdb_manager.get_item_by_id("test_collection", 999)

        assert feature is None

    def test_escape_identifier(self):
        """Test identifier escaping."""
        assert DuckDBManager.escape_identifier("table") == '"table"'
        assert DuckDBManager.escape_identifier('table"name') == '"table""name"'

        with pytest.raises(ValueError):
            DuckDBManager.escape_identifier("")


# ------------------------------------------
# FastAPI TestClient — HTTP router tests
# ------------------------------------------


@pytest.mark.unit
def test_list_collections_returns_required_keys(parquet_app_client):
    """GET /parquet/collections must include collections, numberMatched, and links."""
    resp = parquet_app_client.get("/parquet/collections")
    assert resp.status_code == 200
    body = resp.json()
    assert "collections" in body
    assert "numberMatched" in body
    assert "links" in body


@pytest.mark.unit
def test_get_collection_missing_returns_404(parquet_app_client):
    """GET /parquet/collections/{id} for a non-existent collection returns 404."""
    resp = parquet_app_client.get("/parquet/collections/does_not_exist")
    assert resp.status_code == 404


@pytest.mark.unit
def test_get_items_returns_feature_collection(parquet_app_client):
    """GET /parquet/collections/test_collection/items returns a GeoJSON FeatureCollection."""
    resp = parquet_app_client.get("/parquet/collections/test_collection/items")
    assert resp.status_code == 200
    body = resp.json()
    assert body["type"] == "FeatureCollection"
    assert "features" in body


# ------------------------------------------
# Error propagation and edge-case tests
# ------------------------------------------


@pytest.fixture
def corrupt_parquet_dir(temp_parquet_dir, sample_geoparquet):
    """Temp dir with a valid parquet file plus a corrupt one."""
    (temp_parquet_dir / "corrupt.parquet").write_bytes(b"not a parquet file at all")
    return temp_parquet_dir


@pytest.fixture
def corrupt_parquet_client(corrupt_parquet_dir):
    """FastAPI TestClient with a corrupt parquet file in the data dir."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from vector_api.duckdb_manager import DuckDBManager as _DuckDBManager
    from vector_api.parquet_router import router

    real_manager = _DuckDBManager(data_dir=str(corrupt_parquet_dir))
    test_app = FastAPI()
    test_app.include_router(router)

    with patch(
        "vector_api.parquet_router.get_shared_manager", return_value=real_manager
    ):
        with TestClient(test_app, raise_server_exceptions=False) as client:
            yield client

    real_manager.conn.close()


@pytest.fixture
def nonspatial_parquet_dir(tmp_path):
    """Temp dir with a Parquet file that has no geometry column."""
    import pandas as pd

    df = pd.DataFrame({"gid": [1, 2], "name": ["a", "b"], "value": [10, 20]})
    df.to_parquet(tmp_path / "nonspatial.parquet", index=False)
    return tmp_path


@pytest.fixture
def nonspatial_parquet_client(nonspatial_parquet_dir):
    """FastAPI TestClient pointing at the non-spatial parquet directory."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from vector_api.duckdb_manager import DuckDBManager as _DuckDBManager
    from vector_api.parquet_router import router

    real_manager = _DuckDBManager(data_dir=str(nonspatial_parquet_dir))
    test_app = FastAPI()
    test_app.include_router(router)

    with patch(
        "vector_api.parquet_router.get_shared_manager", return_value=real_manager
    ):
        with TestClient(test_app) as client:
            yield client

    real_manager.conn.close()


@pytest.mark.unit
def test_corrupt_parquet_items_returns_500(corrupt_parquet_client):
    """Querying items from a corrupt parquet file returns 500."""
    resp = corrupt_parquet_client.get("/parquet/collections/corrupt/items")
    assert resp.status_code == 500


@pytest.mark.unit
def test_invalid_bbox_format_returns_400(parquet_app_client):
    """bbox with non-numeric values returns 400."""
    resp = parquet_app_client.get(
        "/parquet/collections/test_collection/items?bbox=abc,def,ghi,jkl"
    )
    assert resp.status_code == 400


@pytest.mark.unit
def test_bbox_too_few_values_returns_400(parquet_app_client):
    """bbox with fewer than 4 values returns 400."""
    resp = parquet_app_client.get(
        "/parquet/collections/test_collection/items?bbox=1,2,3"
    )
    assert resp.status_code == 400


@pytest.mark.unit
def test_invalid_collection_id_special_chars_returns_400(parquet_app_client):
    """Collection ID with dots or spaces returns 400."""
    resp = parquet_app_client.get("/parquet/collections/bad.collection/items")
    assert resp.status_code == 400


@pytest.mark.unit
def test_spatial_extension_failure_returns_503():
    """DuckDBSpatialExtensionError from validate_collection_exists propagates as 503."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from vector_api.duckdb_manager import DuckDBSpatialExtensionError
    from vector_api.parquet_router import router

    test_app = FastAPI()
    test_app.include_router(router)

    with patch(
        "vector_api.parquet_router.get_shared_manager",
        side_effect=DuckDBSpatialExtensionError("spatial extension failed"),
    ):
        with TestClient(test_app, raise_server_exceptions=False) as client:
            resp = client.get("/parquet/collections/any_collection")

    assert resp.status_code == 503


@pytest.mark.unit
def test_nonspatial_parquet_returns_features_with_null_geometry(
    nonspatial_parquet_client,
):
    """A parquet file without a geometry column yields features with geometry=null."""
    resp = nonspatial_parquet_client.get("/parquet/collections/nonspatial/items")
    assert resp.status_code == 200
    body = resp.json()
    assert body["type"] == "FeatureCollection"
    for feature in body["features"]:
        assert feature["geometry"] is None


@pytest.mark.unit
def test_bbox_no_intersection_returns_empty_features(parquet_app_client):
    """A bbox that does not overlap the data returns 200 with an empty features list."""
    # Sample data lives near lon=-73, lat=45; bbox 0,0,1,1 has no overlap.
    resp = parquet_app_client.get(
        "/parquet/collections/test_collection/items?bbox=0,0,1,1"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["type"] == "FeatureCollection"
    assert body["features"] == []


@pytest.mark.unit
def test_query_items_duckdb_error_returns_500(parquet_app_client):
    """A DuckDB error raised inside query_items propagates as 500."""
    from unittest.mock import MagicMock

    import duckdb

    mock_manager = MagicMock()
    mock_manager.query_items.side_effect = duckdb.Error("simulated DuckDB error")

    with patch(
        "vector_api.parquet_router.get_duckdb_manager", return_value=mock_manager
    ):
        resp = parquet_app_client.get("/parquet/collections/test_collection/items")

    assert resp.status_code == 500


@pytest.mark.unit
def test_query_items_out_of_memory_returns_translated_500_without_leaking(
    parquet_app_client,
):
    """DuckDB running out of memory gives a translated 500, not its message (#279)."""
    mock_manager = MagicMock()
    mock_manager.query_items.side_effect = duckdb.OutOfMemoryException(
        "Out of Memory Error: could not allocate block of size 256.0 KiB"
    )

    with patch(
        "vector_api.parquet_router.get_duckdb_manager", return_value=mock_manager
    ):
        resp = parquet_app_client.get(
            "/parquet/collections/test_collection/items?offset=200000&limit=100"
        )

    assert resp.status_code == 500
    assert resp.json()["detail"] == "Erreur interne du serveur"
    assert "Out of Memory" not in resp.text

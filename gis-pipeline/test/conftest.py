"""Shared fixtures: sample GeoDataFrames, a test raster, logging state reset."""

import logging
from collections.abc import Iterator
from datetime import UTC
from datetime import datetime as dt
from pathlib import Path

import geopandas as gpd
import numpy as np
import pytest
import rasterio
import structlog
from rasterio.transform import from_origin
from shapely.geometry import Point


@pytest.fixture(scope="session")
def tmp_raster_valid_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Write a 10x10 single-band uint8 GeoTIFF in EPSG:4326."""
    raster_path = tmp_path_factory.mktemp("raster") / "test.tif"
    data = np.ones((1, 10, 10), dtype=np.uint8)
    transform = from_origin(0, 10, 1, 1)
    with rasterio.open(
        raster_path,
        "w",
        driver="GTiff",
        height=10,
        width=10,
        count=1,
        dtype=data.dtype,
        crs="EPSG:4326",
        transform=transform,
    ) as dst:
        dst.write(data)
    return raster_path


@pytest.fixture(scope="session")
def gdf_points_fixture() -> gpd.GeoDataFrame:
    """Two points with gid, name, datetime, bbox, file_url and metadata."""
    return gpd.GeoDataFrame(
        {
            "gid": [1, 2],
            "name": ["Feature1", "Feature2"],
            "datetime": [
                dt(2024, 6, 1, tzinfo=UTC),
                dt(2024, 6, 2, tzinfo=UTC),
            ],
            "bbox": [[-10, -10, 10, 10], [-20, -20, 20, 20]],
            "file_url": ["file1.tif", "file2.tif"],
            "metadata": [{"bands": 3}, {"bands": 4}],
            "geometry": [Point(0, 0), Point(1, 1)],
        },
        crs="EPSG:4326",
    )


@pytest.fixture(scope="session")
def gdf_points_fixture_id() -> gpd.GeoDataFrame:
    """Two points with gid and name only."""
    return gpd.GeoDataFrame(
        {
            "gid": [1, 2],
            "name": ["Feature1", "Feature2"],
            "geometry": gpd.points_from_xy([0, 0], [0, 1]),
        },
        crs="EPSG:4326",
    )


@pytest.fixture(scope="session")
def gdf_points_with_null_like_values_fixture() -> gpd.GeoDataFrame:
    """Three points whose status column holds null-like tokens."""
    return gpd.GeoDataFrame(
        {
            "gid": [1, 2, 3],
            "status": ["active", "N/A", "NULL"],
            "geometry": gpd.points_from_xy([0, 1, 2], [0, 1, 2]),
        },
        crs="EPSG:4326",
    )


@pytest.fixture(scope="session")
def gdf_polygon_fixture() -> gpd.GeoDataFrame:
    """Two point geometries with an integer column, CRS set after creation."""
    data = {"geometry": [Point(0, 0), Point(1, 1)], "other": [1, 2]}
    gdf = gpd.GeoDataFrame(data, geometry="geometry")
    gdf.crs = "EPSG:4326"
    return gdf


@pytest.fixture
def restore_logging_state() -> Iterator[None]:
    """Undo what setup_logging() changes: its root handlers, root level, structlog."""
    root = logging.getLogger()
    handlers_before = list(root.handlers)
    level_before = root.level
    config_before = structlog.get_config()
    config_before["processors"] = list(config_before["processors"])
    contextvars_before = structlog.contextvars.get_contextvars()
    yield
    for handler in root.handlers[:]:
        if handler not in handlers_before and isinstance(
            handler.formatter, structlog.stdlib.ProcessorFormatter
        ):
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level_before)
    structlog.configure(**config_before)
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(**contextvars_before)

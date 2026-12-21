"""Shared fixtures for the raster-api tests."""

from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin


@pytest.fixture(scope="session")
def tmp_raster_valid_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Write a 10x10 uint8 EPSG:4326 GeoTIFF of ones and return its path."""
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


@pytest.fixture(autouse=True)
def cog_dir_fixture(
    tmp_raster_valid_fixture: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Make the fixture GeoTIFF's folder the COG folder the url guard admits."""
    monkeypatch.setenv("RASTER_COG_DIR", str(tmp_raster_valid_fixture.parent))
    return tmp_raster_valid_fixture.parent

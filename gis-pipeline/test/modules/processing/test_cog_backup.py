"""Regression coverage for per-raster backup failures."""

from pathlib import Path
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from gis_pipeline.modules.processing.geoprocessing import GeoprocessingRaster


@pytest.mark.unit
def test_backup_failure_preserves_original_and_continues(tmp_path: Path) -> None:
    """A failed rename must not stop the next raster or overwrite the old COG."""
    raster = object.__new__(GeoprocessingRaster)
    first, second = tmp_path / "one.tif", tmp_path / "two.tif"
    raster.raster_paths = [first, second]
    old, new = tmp_path / "old.tif", tmp_path / "new.tif"
    old.write_bytes(b"original")

    with (
        patch.object(raster, "_harmonized_cog_path", side_effect=[old, new]),
        patch.object(Path, "rename", side_effect=PermissionError("denied")),
        patch.object(raster, "_write_cog") as write,
        capture_logs() as logs,
    ):
        result = raster.process_raster_to_cog(
            tmp_path, target_crs=4326, overwrite_existing=False
        )

    assert result == [(second, new)]
    assert old.read_bytes() == b"original"
    write.assert_called_once_with(second, new, 4326, "default", None, False)
    assert [e["count"] for e in logs if e["event"] == "rasters_partially_failed"] == [1]
    assert not any(e["event"] == "cog_backup_created" for e in logs)

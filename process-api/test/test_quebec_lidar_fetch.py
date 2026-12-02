"""
Unit and mocked tests for the Quebec LiDAR fetch process.
Tests quebec_lidar_fetch.py and lidar_backend/quebec_lidar_tile_index.py.
"""

import json
import math
import multiprocessing
import os
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import rasterio
from processes.lidar_backend.quebec_lidar_config import PRODUCT_COLUMN, VALID_PRODUCTS
from processes.lidar_backend.quebec_lidar_tile_index import LidarTileIndex
from processes.quebec_lidar_fetch import LidarFetchProcessor
from processes.quebec_lidar_fetch_metadata import PROCESS_METADATA
from pygeoapi.process.base import ProcessorExecuteError
from rasterio.transform import from_origin

import agri_i18n


@pytest.fixture(autouse=True)
def _english_messages():
    """Assert against the English msgids rather than the French default.

    Message content is localised, so these tests pin the source language.
    French rendering is covered in agri_i18n/test and vector-api/test.
    """
    with agri_i18n.use_locale("en"):
        yield


def _deadline(seconds=60.0):
    """A GDAL deadline ``seconds`` from now, on the clock the processor uses."""
    return time.monotonic() + seconds


def _write_test_raster(path, values, nodata=None):
    """Write a small single-band GeoTIFF for zonal-statistics tests.

    The raster origin is fixed at (-72.0, 46.0) with 0.01-degree pixels, so
    tests can build simple, hand-computable polygons in EPSG:4326.
    """
    array = np.asarray(values, dtype="float32")
    transform = from_origin(-72.0, 46.0, 0.01, 0.01)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=array.shape[0],
        width=array.shape[1],
        count=1,
        dtype=array.dtype,
        crs="EPSG:4326",
        transform=transform,
        nodata=nodata,
    ) as dst:
        dst.write(array, 1)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_farm_geometry():
    """Small farm polygon entirely inside Quebec LiDAR coverage."""
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [-71.5, 45.5],
                [-71.4, 45.5],
                [-71.4, 45.6],
                [-71.5, 45.6],
                [-71.5, 45.5],
            ]
        ],
    }


@pytest.fixture
def sample_farm_geometry_large():
    """Polygon exceeding the 200 km² area limit (~1° × 1° ≈ 7 700 km²)."""
    return {
        "type": "Polygon",
        "coordinates": [
            [[-71.0, 45.0], [-70.0, 45.0], [-70.0, 46.0], [-71.0, 46.0], [-71.0, 45.0]]
        ],
    }


@pytest.fixture
def processor_instance():
    """LidarFetchProcessor instance."""
    LidarFetchProcessor._collection_checked = False
    return LidarFetchProcessor({"name": "lidar-fetch"})


@pytest.fixture
def mock_tile_index_geojson():
    """Minimal GeoJSON tile index with two features covering the sample bbox."""
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [-71.6, 45.4],
                            [-71.3, 45.4],
                            [-71.3, 45.7],
                            [-71.6, 45.7],
                            [-71.6, 45.4],
                        ]
                    ],
                },
                "properties": {
                    "NUM": 1,
                    "Feuillet20K": "31H05NE",
                    "MNT": "https://example.com/MNT_31H05NE.tif",
                    "MHC": "https://example.com/MHC_31H05NE.tif",
                    "MNT_Ombre": "https://example.com/MNT_Ombre_31H05NE.tif",
                    "Pentes": "https://example.com/Pentes_31H05NE.tif",
                },
            },
            {
                "type": "Feature",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [-72.0, 46.0],
                            [-71.0, 46.0],
                            [-71.0, 47.0],
                            [-72.0, 47.0],
                            [-72.0, 46.0],
                        ]
                    ],
                },
                "properties": {
                    "NUM": 2,
                    "Feuillet20K": "31H06NO",
                    "MNT": "https://example.com/MNT_31H06NO.tif",
                    "MHC": "https://example.com/MHC_31H06NO.tif",
                    "MNT_Ombre": "https://example.com/MNT_Ombre_31H06NO.tif",
                    "Pentes": "https://example.com/Pentes_31H06NO.tif",
                },
            },
        ],
    }


@pytest.fixture
def mock_db_connection():
    """Mock psycopg connection returning a valid geometry JSON string."""
    json_string = json.dumps(
        {
            "type": "Polygon",
            "coordinates": [
                [
                    [-71.5, 45.5],
                    [-71.4, 45.5],
                    [-71.4, 45.6],
                    [-71.5, 45.6],
                    [-71.5, 45.5],
                ]
            ],
        }
    )
    mock_cursor = MagicMock()
    mock_cursor.fetchone.return_value = (json_string,)
    mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
    mock_cursor.__exit__ = MagicMock(return_value=False)

    mock_conn = MagicMock()
    mock_conn.cursor.return_value = mock_cursor
    mock_conn.__enter__ = MagicMock(return_value=mock_conn)
    mock_conn.__exit__ = MagicMock(return_value=False)
    return mock_conn


# ---------------------------------------------------------------------------
# Process metadata tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_process_metadata_structure():
    """PROCESS_METADATA must have the required OGC Process fields."""
    assert PROCESS_METADATA["id"] == "lidar-fetch"
    assert "version" in PROCESS_METADATA
    assert "inputs" in PROCESS_METADATA
    assert "outputs" in PROCESS_METADATA
    assert "sync-execute" in PROCESS_METADATA["jobControlOptions"]


@pytest.mark.unit
def test_aspect_is_valid_but_not_an_mrnf_column():
    """'aspect' is a valid product but has no MRNF tile column — it must
    never be sent to LidarTileIndex.get_tile_urls, which would KeyError."""
    assert "aspect" in VALID_PRODUCTS
    assert "aspect" not in PRODUCT_COLUMN


@pytest.mark.unit
def test_process_inputs_defined():
    """All expected inputs are present with correct schema."""
    inputs = PROCESS_METADATA["inputs"]
    assert "farm_geometry" in inputs
    assert "farm_id" in inputs
    assert "products" in inputs

    product_enum = inputs["products"]["schema"]["items"]["enum"]
    assert set(product_enum) == {"dtm", "chm", "hillshade", "slope", "aspect"}


@pytest.mark.unit
def test_process_outputs_document_statistics_and_summary():
    """Outputs schema documents per-asset statistics and the slope/aspect
    top-level summary fields, so external callers don't have to read the
    processor source to know they exist."""
    properties = PROCESS_METADATA["outputs"]["result"]["schema"]["properties"]
    assert "slope" in properties
    assert "aspect" in properties
    description = PROCESS_METADATA["outputs"]["result"]["description"]
    assert "assets.<product>.bands" in description
    assert "assets.<product>.statistics" not in description


@pytest.mark.unit
def test_process_outputs_defined():
    """Result output schema is present."""
    assert "result" in PROCESS_METADATA["outputs"]
    assert PROCESS_METADATA["outputs"]["result"]["schema"]["type"] == "object"


# ---------------------------------------------------------------------------
# LidarTileIndex unit tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_tile_index_returns_matching_urls(mock_tile_index_geojson):
    """get_tile_urls returns URLs for tiles that intersect the bbox."""
    index = LidarTileIndex()
    index._features = mock_tile_index_geojson["features"]

    # bbox overlaps only the first feature
    bbox = (-71.55, 45.45, -71.35, 45.65)
    result = index.get_tile_urls(bbox, ["dtm", "slope"])

    assert "dtm" in result
    assert "slope" in result
    assert result["dtm"] == ["https://example.com/MNT_31H05NE.tif"]
    assert result["slope"] == ["https://example.com/Pentes_31H05NE.tif"]


@pytest.mark.unit
def test_tile_index_no_match_returns_empty(mock_tile_index_geojson):
    """get_tile_urls returns an empty dict when no tile intersects the bbox."""
    index = LidarTileIndex()
    index._features = mock_tile_index_geojson["features"]

    # bbox far outside both features
    bbox = (-60.0, 50.0, -59.0, 51.0)
    result = index.get_tile_urls(bbox, ["dtm"])

    assert result == {}


@pytest.mark.unit
def test_tile_index_unknown_product_raises():
    """get_tile_urls raises ValueError for unknown product names."""
    index = LidarTileIndex()
    index._features = []

    with pytest.raises(ValueError, match="Unknown LiDAR product"):
        index.get_tile_urls((-71.5, 45.5, -71.4, 45.6), ["dsm"])


@pytest.mark.unit
def test_tile_index_multiple_tiles(mock_tile_index_geojson):
    """get_tile_urls collects URLs from multiple intersecting tiles."""
    index = LidarTileIndex()
    index._features = mock_tile_index_geojson["features"]

    # Wide bbox covering both features
    bbox = (-72.1, 45.3, -70.9, 47.1)
    result = index.get_tile_urls(bbox, ["dtm"])

    assert len(result["dtm"]) == 2


# ---------------------------------------------------------------------------
# Zonal statistics tests (exact-polygon masking, slope, aspect)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_masked_zonal_values_excludes_pixels_outside_polygon(
    processor_instance, tmp_path
):
    """Only pixels whose center falls inside the polygon are returned, even
    though the raster covers a larger rectangular extent."""
    raster_path = tmp_path / "values.tif"
    _write_test_raster(
        raster_path,
        [[1, 2, 3, 4], [5, 6, 7, 8], [9, 10, 11, 12], [13, 14, 15, 16]],
    )
    # Left half only (cols 0-1) of the 4x4 raster, which spans
    # x=[-72.00,-71.96], y=[45.96,46.00].
    left_half = {
        "type": "Polygon",
        "coordinates": [
            [
                [-72.00, 45.96],
                [-71.98, 45.96],
                [-71.98, 46.00],
                [-72.00, 46.00],
                [-72.00, 45.96],
            ]
        ],
    }

    values = processor_instance._masked_zonal_values(str(raster_path), left_half)

    assert sorted(values.tolist()) == [1.0, 2.0, 5.0, 6.0, 9.0, 10.0, 13.0, 14.0]


@pytest.mark.unit
def test_slope_statistics_treats_raster_as_percent(processor_instance, tmp_path):
    """MRNF's Pentes product is in percent, so mean_percent is the plain mean
    and mean_degrees averages the per-pixel degrees(atan(percent / 100)) —
    not a conversion of the mean percent, which differs for non-uniform
    input."""
    raster_path = tmp_path / "slope.tif"
    percent = [[10.0, 20.0], [30.0, 150.0]]
    _write_test_raster(raster_path, percent)
    full_coverage = {
        "type": "Polygon",
        "coordinates": [
            [
                [-72.00, 45.98],
                [-71.98, 45.98],
                [-71.98, 46.00],
                [-72.00, 46.00],
                [-72.00, 45.98],
            ]
        ],
    }

    stats = processor_instance._slope_statistics(str(raster_path), full_coverage)

    flat_percent = np.array([10.0, 20.0, 30.0, 150.0])
    expected_mean_percent = float(flat_percent.mean())
    expected_mean_degrees = float(np.degrees(np.arctan(flat_percent / 100.0)).mean())
    wrong_way_degrees = math.degrees(math.atan(expected_mean_percent / 100.0))

    assert stats["mean_percent"] == pytest.approx(expected_mean_percent)
    assert stats["mean_degrees"] == pytest.approx(expected_mean_degrees, abs=1e-3)
    assert stats["mean_degrees"] != pytest.approx(wrong_way_degrees, abs=0.5)
    assert stats["mean_degrees"] < 90.0


@pytest.mark.unit
def test_slope_statistics_empty_polygon_returns_none(processor_instance, tmp_path):
    """A polygon that covers no pixels returns None rather than NaN/crashing."""
    raster_path = tmp_path / "slope_empty.tif"
    _write_test_raster(raster_path, [[10.0, 20.0], [30.0, 40.0]])
    outside_polygon = {
        "type": "Polygon",
        "coordinates": [
            [
                [-60.0, 50.0],
                [-59.99, 50.0],
                [-59.99, 50.01],
                [-60.0, 50.01],
                [-60.0, 50.0],
            ]
        ],
    }

    stats = processor_instance._slope_statistics(str(raster_path), outside_polygon)

    assert stats == {"mean_degrees": None, "mean_percent": None}


@pytest.mark.unit
def test_masked_zonal_values_excludes_nodata_pixels_inside_polygon(
    processor_instance, tmp_path
):
    """Pixels that are inside the polygon but flagged as nodata must be
    excluded from the result — polygon coverage alone isn't sufficient."""
    raster_path = tmp_path / "values_with_nodata.tif"
    _write_test_raster(
        raster_path,
        [[1, 2], [-9999, 4]],
        nodata=-9999,
    )
    full_coverage = {
        "type": "Polygon",
        "coordinates": [
            [
                [-72.00, 45.98],
                [-71.98, 45.98],
                [-71.98, 46.00],
                [-72.00, 46.00],
                [-72.00, 45.98],
            ]
        ],
    }

    values = processor_instance._masked_zonal_values(str(raster_path), full_coverage)

    assert sorted(values.tolist()) == [1.0, 2.0, 4.0]


@pytest.mark.unit
def test_aspect_statistics_circular_mean_handles_wraparound(
    processor_instance, tmp_path
):
    """350 deg and 10 deg must average to ~0 deg (near-north), not ~180 deg
    — a naive arithmetic mean gets this exactly backwards."""
    raster_path = tmp_path / "aspect_wrap.tif"
    _write_test_raster(raster_path, [[350.0, 10.0]])
    full_coverage = {
        "type": "Polygon",
        "coordinates": [
            [
                [-72.00, 45.99],
                [-71.98, 45.99],
                [-71.98, 46.00],
                [-72.00, 46.00],
                [-72.00, 45.99],
            ]
        ],
    }

    stats = processor_instance._aspect_statistics(str(raster_path), full_coverage)

    assert stats["mean_degrees"] == pytest.approx(0.0, abs=1e-4) or stats[
        "mean_degrees"
    ] == pytest.approx(360.0, abs=1e-4)


@pytest.mark.unit
def test_aspect_statistics_excludes_nodata_flat_cells(processor_instance, tmp_path):
    """gdaldem aspect marks flat/edge cells as nodata (-9999) — those must
    not pollute the circular mean."""
    raster_path = tmp_path / "aspect_nodata.tif"
    _write_test_raster(raster_path, [[45.0, -9999.0], [90.0, -9999.0]], nodata=-9999.0)
    full_coverage = {
        "type": "Polygon",
        "coordinates": [
            [
                [-72.00, 45.98],
                [-71.98, 45.98],
                [-71.98, 46.00],
                [-72.00, 46.00],
                [-72.00, 45.98],
            ]
        ],
    }

    stats = processor_instance._aspect_statistics(str(raster_path), full_coverage)

    assert stats["mean_degrees"] == pytest.approx(67.5, abs=0.01)


@pytest.mark.unit
def test_aspect_statistics_empty_polygon_returns_none(processor_instance, tmp_path):
    """A polygon that covers no pixels returns None rather than crashing."""
    raster_path = tmp_path / "aspect_empty.tif"
    _write_test_raster(raster_path, [[45.0, 90.0]])
    outside_polygon = {
        "type": "Polygon",
        "coordinates": [
            [
                [-60.0, 50.0],
                [-59.99, 50.0],
                [-59.99, 50.01],
                [-60.0, 50.01],
                [-60.0, 50.0],
            ]
        ],
    }

    stats = processor_instance._aspect_statistics(str(raster_path), outside_polygon)

    assert stats == {"mean_degrees": None}


@pytest.mark.unit
@pytest.mark.parametrize(
    "product, statistics, expected_mean, expected_unit",
    [
        ("slope", {"mean_degrees": 4.2, "mean_percent": 7.3}, 7.3, "%"),
        ("aspect", {"mean_degrees": 187.5}, 187.5, "deg"),
    ],
)
def test_add_product_asset_publishes_a_stac_band(
    processor_instance, tmp_path, product, statistics, expected_mean, expected_unit
):
    """In STAC the band mean is in the band's own unit; the degree/percent
    pair stays in the top-level summary."""
    cog_path = str(tmp_path / f"{product}.tif")
    _write_test_raster(cog_path, [[1.0, 2.0], [3.0, 4.0]], nodata=-9999)
    assets: dict = {}
    summaries: dict = {}
    stats_method = "_slope_statistics" if product == "slope" else "_aspect_statistics"

    with (
        patch.object(LidarFetchProcessor, stats_method, return_value=statistics),
        patch.object(
            LidarFetchProcessor, "_create_stac_item", return_value={"id": "x"}
        ),
    ):
        processor_instance._add_product_asset(
            assets=assets,
            stac_items=[],
            summaries=summaries,
            product=product,
            cog_path=cog_path,
            geometry_geojson={"type": "Point", "coordinates": [0, 0]},
            bbox=(0.0, 0.0, 1.0, 1.0),
            farm_identifier="farm",
        )

    asset = assets[product]
    assert "statistics" not in asset
    assert "raster:bands" not in asset
    [band] = asset["bands"]
    assert band["name"] == product
    assert band["unit"] == expected_unit
    assert band["statistics"] == {"mean": expected_mean}
    assert band["nodata"] == -9999
    assert summaries[product] == statistics


@pytest.mark.unit
def test_add_product_asset_omits_statistics_when_the_mean_is_unknown(
    processor_instance, tmp_path
):
    cog_path = str(tmp_path / "slope.tif")
    _write_test_raster(cog_path, [[1.0, 2.0], [3.0, 4.0]])
    assets: dict = {}

    with (
        patch.object(
            LidarFetchProcessor,
            "_slope_statistics",
            return_value={"mean_degrees": None, "mean_percent": None},
        ),
        patch.object(
            LidarFetchProcessor, "_create_stac_item", return_value={"id": "x"}
        ),
    ):
        processor_instance._add_product_asset(
            assets=assets,
            stac_items=[],
            summaries={},
            product="slope",
            cog_path=cog_path,
            geometry_geojson={"type": "Point", "coordinates": [0, 0]},
            bbox=(0.0, 0.0, 1.0, 1.0),
            farm_identifier="farm",
        )

    assert "statistics" not in assets["slope"]["bands"][0]


def _product_band(processor, tmp_path, product, values, nodata=None):
    cog_path = str(tmp_path / f"{product}.tif")
    _write_test_raster(cog_path, values, nodata=nodata)
    assets: dict = {}
    with patch.object(
        LidarFetchProcessor, "_create_stac_item", return_value={"id": "x"}
    ):
        processor._add_product_asset(
            assets=assets,
            stac_items=[],
            summaries={},
            product=product,
            cog_path=cog_path,
            geometry_geojson={"type": "Point", "coordinates": [0, 0]},
            bbox=(0.0, 0.0, 1.0, 1.0),
            farm_identifier="farm",
        )
    return assets[product]["bands"][0]


@pytest.mark.unit
def test_dtm_band_carries_name_unit_file_nodata_and_masked_mean(
    processor_instance, tmp_path
):
    band = _product_band(
        processor_instance,
        tmp_path,
        "dtm",
        [[10.0, 20.0], [30.0, -9999.0]],
        nodata=-9999,
    )

    assert band["name"] == "dtm"
    assert band["unit"] == "m"
    assert band["nodata"] == -9999
    assert band["statistics"] == {"mean": pytest.approx(20.0)}


@pytest.mark.unit
def test_hillshade_band_has_no_unit(processor_instance, tmp_path):
    band = _product_band(
        processor_instance, tmp_path, "hillshade", [[1.0, 2.0], [3.0, 4.0]]
    )

    assert band["name"] == "hillshade"
    assert "unit" not in band


@pytest.mark.unit
def test_band_mean_excludes_nan_outside_the_nodata_mask(processor_instance, tmp_path):
    band = _product_band(
        processor_instance,
        tmp_path,
        "dtm",
        [[10.0, float("nan")], [30.0, -9999.0]],
        nodata=-9999,
    )

    assert band["statistics"] == {"mean": pytest.approx(20.0)}


@pytest.mark.unit
def test_all_nan_band_has_no_statistics(processor_instance, tmp_path):
    band = _product_band(processor_instance, tmp_path, "dtm", [[float("nan")] * 2] * 2)

    assert "statistics" not in band


@pytest.mark.unit
def test_band_without_file_nodata_omits_nodata(processor_instance, tmp_path):
    band = _product_band(processor_instance, tmp_path, "dtm", [[1.0, 2.0], [3.0, 4.0]])

    assert "nodata" not in band


@pytest.mark.unit
def test_band_writes_non_finite_nodata_as_a_string(processor_instance, tmp_path):
    band = _product_band(
        processor_instance,
        tmp_path,
        "dtm",
        [[1.0, float("nan")], [3.0, 4.0]],
        nodata=float("nan"),
    )

    assert band["nodata"] == "nan"


@pytest.mark.unit
def test_slope_summary_is_filled_on_a_cache_hit(tmp_path, monkeypatch):
    monkeypatch.setenv("HOST_URL", "agri-sdss.duckdns.org")
    cog_path = tmp_path / "lidar_slope_geom_abc123.tif"
    _write_test_raster(str(cog_path), [[1.0, 2.0], [3.0, 4.0]])
    cached = {
        "id": "lidar_slope_geom_abc123",
        "stac_version": "1.1.0",
        "assets": {"slope": {}, "preview": {}, "tilejson": {}},
    }
    with open(str(cog_path) + ".stac.json", "w") as f:
        json.dump(cached, f)
    statistics = {"mean_degrees": 4.2, "mean_percent": 7.3}
    summaries: dict = {}
    processor = LidarFetchProcessor.__new__(LidarFetchProcessor)

    with (
        patch.object(LidarFetchProcessor, "_slope_statistics", return_value=statistics),
        patch.object(LidarFetchProcessor, "_post_to_stac_api") as mock_post,
    ):
        processor._add_product_asset(
            assets={},
            stac_items=[],
            summaries=summaries,
            product="slope",
            cog_path=str(cog_path),
            geometry_geojson={"type": "Point", "coordinates": [0, 0]},
            bbox=(0.0, 0.0, 1.0, 1.0),
            farm_identifier="geom_abc123",
        )

    mock_post.assert_not_called()
    assert summaries["slope"] == statistics


@pytest.mark.unit
def test_compute_aspect_cog_invokes_gdaldem(processor_instance, tmp_path):
    """_compute_aspect_cog shells out to gdaldem aspect with the DTM COG
    as input, mirroring how _clip_and_convert_to_cog shells out to
    gdalwarp."""
    dtm_path = str(tmp_path / "dtm.tif")
    aspect_path = str(tmp_path / "aspect.tif")

    with patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        processor_instance._compute_aspect_cog(dtm_path, aspect_path, _deadline())

    args = mock_run.call_args.args[0]
    assert args[0] == "gdaldem"
    assert args[1] == "aspect"
    assert dtm_path in args
    assert aspect_path in args


@pytest.mark.unit
def test_compute_aspect_cog_raises_on_gdal_failure(processor_instance, tmp_path):
    """A non-zero gdaldem exit code raises a generic ProcessorExecuteError,
    keeping the stderr output in the logs, matching the gdalwarp pattern."""
    with patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=1, stderr="gdaldem: some error")
        with pytest.raises(
            ProcessorExecuteError, match="Could not compute the aspect raster"
        ) as excinfo:
            processor_instance._compute_aspect_cog(
                str(tmp_path / "dtm.tif"), str(tmp_path / "aspect.tif"), _deadline()
            )

    assert "gdaldem: some error" not in str(
        excinfo.value
    ), "gdaldem stderr must stay in the logs, not reach the caller"


@pytest.mark.unit
def test_clip_uses_nearest_resampling_for_warp_and_overviews(
    processor_instance, tmp_path
):
    """gdalwarp -of COG defaults to cubic for both the warp and the overviews,
    and cubic overshoots at sharp edges (negative slopes, aspect past 360)."""
    with patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        processor_instance._clip_and_convert_to_cog(
            ["/vsicurl/https://example/Pentes.tif"],
            str(tmp_path / "slope.tif"),
            (-72.0, 45.98, -71.98, 46.0),
            _deadline(),
        )

    args = mock_run.call_args.args[0]
    assert args[args.index("-r") + 1] == "near"
    assert "OVERVIEW_RESAMPLING=NEAREST" in args


@pytest.mark.unit
def test_aspect_cog_overviews_use_nearest_resampling(processor_instance, tmp_path):
    """Aspect wraps at 360/0, so any interpolating overview is wrong."""
    with patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        processor_instance._compute_aspect_cog(
            str(tmp_path / "dtm.tif"), str(tmp_path / "aspect.tif"), _deadline()
        )

    assert "OVERVIEW_RESAMPLING=NEAREST" in mock_run.call_args.args[0]


@pytest.mark.unit
def test_gdal_gets_the_remaining_time_budget_as_timeout(processor_instance, tmp_path):
    """Every GDAL call is bounded by what is left of the request's budget."""
    with patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        processor_instance._clip_and_convert_to_cog(
            ["/vsicurl/https://example/MNT.tif"],
            str(tmp_path / "dtm.tif"),
            (-72.0, 45.98, -71.98, 46.0),
            _deadline(100.0),
        )
        processor_instance._compute_aspect_cog(
            str(tmp_path / "dtm.tif"), str(tmp_path / "aspect.tif"), _deadline(50.0)
        )

    clip_timeout, aspect_timeout = (
        call.kwargs["timeout"] for call in mock_run.call_args_list
    )
    assert 99.0 < clip_timeout <= 100.0
    assert 49.0 < aspect_timeout <= 50.0


@pytest.mark.unit
@pytest.mark.parametrize("command", ["gdalwarp", "gdaldem"])
def test_gdal_timeout_raises_a_clear_error(processor_instance, tmp_path, command):
    """subprocess.run kills the command on timeout; the caller gets a message
    naming the limit, not gunicorn's HTML error page after 600 s."""
    with patch(
        "processes.quebec_lidar_fetch.subprocess.run",
        side_effect=subprocess.TimeoutExpired(command, 1.0),
    ):
        with pytest.raises(ProcessorExecuteError, match="exceeded the time limit"):
            if command == "gdalwarp":
                processor_instance._clip_and_convert_to_cog(
                    ["/vsicurl/https://example/Pentes.tif"],
                    str(tmp_path / "slope.tif"),
                    (-72.0, 45.98, -71.98, 46.0),
                    _deadline(),
                )
            else:
                processor_instance._compute_aspect_cog(
                    str(tmp_path / "dtm.tif"), str(tmp_path / "aspect.tif"), _deadline()
                )


@pytest.mark.unit
def test_run_gdal_kills_a_real_command_at_the_deadline(processor_instance, tmp_path):
    """The command is killed and reaped, not left running past the request."""
    pid_file = tmp_path / "pid"
    started = time.monotonic()

    with pytest.raises(ProcessorExecuteError, match="exceeded the time limit"):
        processor_instance._run_gdal(
            ["sh", "-c", f"echo $$ > {pid_file}; exec sleep 30"], _deadline(0.5)
        )

    assert time.monotonic() - started < 5
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


@pytest.mark.unit
def test_spent_budget_does_not_start_gdal(processor_instance, tmp_path):
    """Once the deadline has passed, the next product is not even started."""
    with patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run:
        with pytest.raises(ProcessorExecuteError, match="exceeded the time limit"):
            processor_instance._clip_and_convert_to_cog(
                ["/vsicurl/https://example/MNT.tif"],
                str(tmp_path / "dtm.tif"),
                (-72.0, 45.98, -71.98, 46.0),
                _deadline(-1.0),
            )

    mock_run.assert_not_called()


@pytest.mark.unit
def test_timeout_error_is_french_by_default(processor_instance, tmp_path):
    """Callers get the timeout message in French unless they ask otherwise."""
    with (
        agri_i18n.use_locale("fr"),
        patch(
            "processes.quebec_lidar_fetch.subprocess.run",
            side_effect=subprocess.TimeoutExpired("gdalwarp", 1.0),
        ),
    ):
        with pytest.raises(ProcessorExecuteError, match="limite de temps de 570"):
            processor_instance._clip_and_convert_to_cog(
                ["/vsicurl/https://example/MNT.tif"],
                str(tmp_path / "dtm.tif"),
                (-72.0, 45.98, -71.98, 46.0),
                _deadline(),
            )


@pytest.mark.unit
def test_clip_keeps_values_within_source_range(processor_instance, tmp_path):
    """Real gdalwarp on a 0/100 step raster, clipped to an off-grid extent:
    neither the COG nor any overview may leave the source range."""
    source = tmp_path / "step.tif"
    data = np.zeros((200, 200), dtype="float32")
    data[:, 100:] = 100.0
    with rasterio.open(
        source,
        "w",
        driver="GTiff",
        height=200,
        width=200,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(-72.0, 46.0, 1e-4, 1e-4),
        nodata=-9999,
    ) as dst:
        dst.write(data, 1)
    output = tmp_path / "clipped.tif"

    processor_instance._clip_and_convert_to_cog(
        [str(source)],
        str(output),
        (-71.99873, 45.98127, -71.98127, 45.99873),
        _deadline(),
    )

    with rasterio.open(output) as src:
        levels = [src.read(1, masked=True)]
        overview_count = len(src.overviews(1))
    for level in range(overview_count):
        with rasterio.open(output, overview_level=level) as overview:
            levels.append(overview.read(1, masked=True))
    for band in levels:
        assert band.min() >= 0.0
        assert band.max() <= 100.0


# ---------------------------------------------------------------------------
# LidarFetchProcessor input validation tests
# ---------------------------------------------------------------------------


@pytest.mark.mocked
@pytest.mark.parametrize(
    ("env_var", "value"),
    [
        ("FARM_GEOMETRY_COLUMN", "geom-1"),
        ("FARM_GEOMETRY_COLUMN", "t.geom"),
        ("FARM_ID_COLUMN", "gid-1"),
        ("FARM_TABLE_NAME", "farms;drop"),
    ],
)
def test_get_geometry_from_db_rejects_unsafe_identifiers(
    mock_db_connection, monkeypatch, env_var, value
):
    """Farm table/column names outside their allowed pattern are never queried."""
    monkeypatch.setenv(env_var, value)
    with patch(
        "processes.quebec_lidar_fetch.psycopg.connect",
        return_value=mock_db_connection,
    ):
        with pytest.raises(
            ProcessorExecuteError, match="Could not retrieve the farm geometry"
        ):
            LidarFetchProcessor._get_geometry_from_db(1)

    mock_db_connection.cursor.return_value.execute.assert_not_called()


@pytest.mark.unit
def test_execute_requires_geometry_or_id(processor_instance):
    """Both geometry and farm_id missing raises ProcessorExecuteError."""
    with pytest.raises(ProcessorExecuteError, match="farm_geometry.*farm_id"):
        processor_instance.execute({})


@pytest.mark.unit
def test_execute_rejects_both_geometry_and_id(processor_instance, sample_farm_geometry):
    """Providing both farm_geometry and farm_id raises ProcessorExecuteError."""
    with pytest.raises(ProcessorExecuteError, match="only one"):
        processor_instance.execute(
            {"farm_geometry": sample_farm_geometry, "farm_id": 1}
        )


@pytest.mark.unit
def test_execute_rejects_non_positive_farm_id(processor_instance):
    """A non-positive farm_id raises ProcessorExecuteError."""
    with pytest.raises(ProcessorExecuteError, match="positive integer"):
        processor_instance.execute({"farm_id": 0})


@pytest.mark.unit
def test_execute_rejects_unknown_products(processor_instance, sample_farm_geometry):
    """Unknown product names raise ProcessorExecuteError."""
    with pytest.raises(ProcessorExecuteError, match="Unknown product"):
        processor_instance.execute(
            {"farm_geometry": sample_farm_geometry, "products": ["dsm"]}
        )


@pytest.mark.unit
def test_execute_area_limit_exceeded(processor_instance, sample_farm_geometry_large):
    """Farm area exceeding MAX_FARM_AREA_KM2 raises ProcessorExecuteError."""
    with pytest.raises(ProcessorExecuteError, match="exceeds maximum"):
        processor_instance.execute(
            {"farm_geometry": sample_farm_geometry_large, "products": ["dtm"]}
        )


@pytest.mark.unit
def test_execute_no_tiles_found(processor_instance, sample_farm_geometry):
    """Empty tile index result raises ProcessorExecuteError."""
    with patch(
        "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls", return_value={}
    ):
        with pytest.raises(ProcessorExecuteError, match="No LiDAR tiles found"):
            processor_instance.execute(
                {"farm_geometry": sample_farm_geometry, "products": ["dtm"]}
            )


@pytest.mark.unit
def test_execute_no_dtm_tiles_for_aspect_raises(
    processor_instance, sample_farm_geometry
):
    """Aspect is requested but no DTM tiles are found (even though other
    requested products do have tiles) — raises a clear, specific error."""
    tile_urls = {"slope": ["https://example.com/Pentes_31H05NE.tif"]}
    with patch(
        "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
        return_value=tile_urls,
    ):
        with pytest.raises(ProcessorExecuteError, match="DTM"):
            processor_instance.execute(
                {
                    "farm_geometry": sample_farm_geometry,
                    "products": ["slope", "aspect"],
                }
            )


def _fake_gdalwarp(cmd, **kwargs):
    """subprocess.run stand-in that actually writes the output COG file, so
    the on-disk cache check in _get_or_build_cog behaves realistically
    across repeated execute() calls."""
    output_path = cmd[-1]
    with open(output_path, "wb") as f:
        f.write(b"fake")
    return MagicMock(returncode=0, stderr="")


def _fake_compute_aspect(dtm_path, output_path, deadline):
    """_compute_aspect_cog stand-in that writes its output, like gdaldem."""
    with open(output_path, "wb") as f:
        f.write(b"fake")


@pytest.mark.mocked
def test_execute_default_products_excludes_aspect(
    processor_instance, sample_farm_geometry, tmp_path
):
    """Omitting 'products' must not silently include aspect — it's
    opt-in only, matching the documented schema default. Verified by
    running execute() to completion (not just checking fetch_products),
    since aspect's absence from fetch_products doesn't by itself prove
    it wasn't computed via some other path."""
    processor_instance.output_dir = str(tmp_path)

    tile_urls = {
        "dtm": ["https://example.com/MNT_31H05NE.tif"],
        "chm": ["https://example.com/MHC_31H05NE.tif"],
        "hillshade": ["https://example.com/MNT_Ombre_31H05NE.tif"],
        "slope": ["https://example.com/Pentes_31H05NE.tif"],
    }

    mock_band = np.ma.masked_array([1.5])

    mock_rasterio_ds = MagicMock()
    mock_rasterio_ds.__enter__ = MagicMock(return_value=mock_rasterio_ds)
    mock_rasterio_ds.__exit__ = MagicMock(return_value=False)
    mock_rasterio_ds.dtypes = ("float32",)
    mock_rasterio_ds.height = 2
    mock_rasterio_ds.width = 2
    mock_rasterio_ds.read.return_value = mock_band
    mock_rasterio_ds.nodata = -9999

    with (
        patch(
            "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
            return_value=tile_urls,
        ),
        patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run,
        patch(
            "processes.quebec_lidar_fetch.rasterio.open", return_value=mock_rasterio_ds
        ),
        patch.object(processor_instance, "_compute_aspect_cog") as mock_compute_aspect,
        patch.object(
            processor_instance,
            "_slope_statistics",
            return_value={"mean_degrees": 1.5, "mean_percent": 2.6},
        ),
        patch.object(processor_instance, "_post_to_stac_api", return_value=True),
        patch.object(processor_instance, "_ensure_collection_exists"),
    ):
        mock_run.side_effect = _fake_gdalwarp

        mimetype, result = processor_instance.execute(
            {"farm_geometry": sample_farm_geometry}
        )

    mock_compute_aspect.assert_not_called()
    assert "aspect" not in result["assets"]
    assert "aspect" not in result["products"]
    assert set(result["products"]) == {"dtm", "chm", "hillshade", "slope"}


# ---------------------------------------------------------------------------
# LidarFetchProcessor mocked end-to-end test
# ---------------------------------------------------------------------------


@pytest.mark.mocked
def test_execute_success_with_geometry(
    processor_instance, sample_farm_geometry, tmp_path
):
    """Full execute() flow with all external calls mocked."""
    processor_instance.output_dir = str(tmp_path)

    fake_cog = tmp_path / "lidar_dtm_geom_abc123.tif"
    fake_cog.write_bytes(b"fake")  # rasterio.open is mocked below

    tile_urls = {"dtm": ["https://example.com/MNT_31H05NE.tif"]}

    mock_band = np.ma.masked_array([1.5])

    mock_rasterio_ds = MagicMock()
    mock_rasterio_ds.__enter__ = MagicMock(return_value=mock_rasterio_ds)
    mock_rasterio_ds.__exit__ = MagicMock(return_value=False)
    mock_rasterio_ds.bounds = MagicMock(left=-71.5, bottom=45.5, right=-71.4, top=45.6)
    mock_rasterio_ds.dtypes = ("float32",)
    mock_rasterio_ds.height = 2
    mock_rasterio_ds.width = 2
    mock_rasterio_ds.read.return_value = mock_band
    mock_rasterio_ds.nodata = -9999

    with (
        patch(
            "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
            return_value=tile_urls,
        ),
        patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run,
        patch(
            "processes.quebec_lidar_fetch.rasterio.open", return_value=mock_rasterio_ds
        ),
        patch.object(processor_instance, "_post_to_stac_api", return_value=True),
        patch.object(processor_instance, "_ensure_collection_exists"),
    ):
        mock_run.side_effect = _fake_gdalwarp

        mimetype, result = processor_instance.execute(
            {"farm_geometry": sample_farm_geometry, "products": ["dtm"]}
        )

    assert mimetype == "application/json"
    assert "dtm" in result["products"]
    assert len(result["stac_items"]) == 1
    assert "dtm" in result["assets"]
    assert result["bbox"] == list((-71.5, 45.5, -71.4, 45.6))


@pytest.mark.mocked
def test_execute_success_with_farm_id(processor_instance, mock_db_connection, tmp_path):
    """execute() resolves geometry from PostGIS when farm_id is supplied."""
    processor_instance.output_dir = str(tmp_path)

    tile_urls = {"slope": ["https://example.com/Pentes_31H05NE.tif"]}

    mock_band = np.ma.masked_array([1.5])

    mock_rasterio_ds = MagicMock()
    mock_rasterio_ds.__enter__ = MagicMock(return_value=mock_rasterio_ds)
    mock_rasterio_ds.__exit__ = MagicMock(return_value=False)
    mock_rasterio_ds.bounds = MagicMock(left=-71.5, bottom=45.5, right=-71.4, top=45.6)
    mock_rasterio_ds.dtypes = ("float32",)
    mock_rasterio_ds.height = 2
    mock_rasterio_ds.width = 2
    mock_rasterio_ds.read.return_value = mock_band
    mock_rasterio_ds.nodata = -9999

    with (
        patch(
            "processes.quebec_lidar_fetch.psycopg.connect",
            return_value=mock_db_connection,
        ),
        patch(
            "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
            return_value=tile_urls,
        ),
        patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run,
        patch(
            "processes.quebec_lidar_fetch.rasterio.open", return_value=mock_rasterio_ds
        ),
        patch.object(
            processor_instance,
            "_slope_statistics",
            return_value={"mean_degrees": 1.5, "mean_percent": 2.6},
        ),
        patch.object(processor_instance, "_post_to_stac_api", return_value=True),
        patch.object(processor_instance, "_ensure_collection_exists"),
    ):
        mock_run.side_effect = _fake_gdalwarp

        mimetype, result = processor_instance.execute(
            {"farm_id": 4, "products": ["slope"]}
        )

    assert mimetype == "application/json"
    assert "slope" in result["products"]
    assert len(result["stac_items"]) == 1
    assert result["slope"] == {"mean_degrees": 1.5, "mean_percent": 2.6}


@pytest.mark.mocked
def test_execute_aspect_only_fetches_dtm_as_dependency(
    processor_instance, sample_farm_geometry, tmp_path
):
    """Requesting only 'aspect' fetches DTM internally (aspect is derived
    from it) but DTM is excluded from the output since the caller didn't
    ask for it."""
    processor_instance.output_dir = str(tmp_path)

    tile_urls = {"dtm": ["https://example.com/MNT_31H05NE.tif"]}

    mock_band = np.ma.masked_array([1.5])

    mock_rasterio_ds = MagicMock()
    mock_rasterio_ds.__enter__ = MagicMock(return_value=mock_rasterio_ds)
    mock_rasterio_ds.__exit__ = MagicMock(return_value=False)
    mock_rasterio_ds.dtypes = ("float32",)
    mock_rasterio_ds.height = 2
    mock_rasterio_ds.width = 2
    mock_rasterio_ds.read.return_value = mock_band
    mock_rasterio_ds.nodata = -9999

    with (
        patch(
            "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
            return_value=tile_urls,
        ) as mock_get_tile_urls,
        patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run,
        patch(
            "processes.quebec_lidar_fetch.rasterio.open", return_value=mock_rasterio_ds
        ),
        patch.object(
            processor_instance,
            "_compute_aspect_cog",
            side_effect=_fake_compute_aspect,
        ),
        patch.object(
            processor_instance,
            "_aspect_statistics",
            return_value={"mean_degrees": 187.5},
        ),
        patch.object(processor_instance, "_post_to_stac_api", return_value=True),
        patch.object(processor_instance, "_ensure_collection_exists"),
    ):
        mock_run.side_effect = _fake_gdalwarp

        mimetype, result = processor_instance.execute(
            {"farm_geometry": sample_farm_geometry, "products": ["aspect"]}
        )

    # DTM was fetched as a dependency for aspect derivation...
    assert mock_get_tile_urls.call_args.args[1] == ["dtm"]
    # ...but excluded from the output, since the caller didn't request it.
    assert "dtm" not in result["assets"]
    assert result["products"] == ["aspect"]
    assert "aspect" in result["assets"]
    assert result["aspect"] == {"mean_degrees": 187.5}
    assert len(result["stac_items"]) == 1


@pytest.mark.mocked
def test_execute_dtm_and_aspect_both_explicitly_requested(
    processor_instance, sample_farm_geometry, tmp_path
):
    """When dtm is explicitly requested alongside aspect (not just fetched
    as aspect's dependency), it must still appear in the output — the
    'dependency-only, skip the asset' logic must not swallow an explicit
    request just because dtm also happens to be aspect's source product."""
    processor_instance.output_dir = str(tmp_path)

    tile_urls = {"dtm": ["https://example.com/MNT_31H05NE.tif"]}

    mock_rasterio_ds = MagicMock()
    mock_rasterio_ds.__enter__ = MagicMock(return_value=mock_rasterio_ds)
    mock_rasterio_ds.__exit__ = MagicMock(return_value=False)
    mock_rasterio_ds.dtypes = ("float32",)
    mock_rasterio_ds.height = 2
    mock_rasterio_ds.width = 2
    mock_band = np.ma.masked_array([312.4])
    mock_rasterio_ds.read.return_value = mock_band
    mock_rasterio_ds.nodata = -9999

    with (
        patch(
            "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
            return_value=tile_urls,
        ) as mock_get_tile_urls,
        patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run,
        patch(
            "processes.quebec_lidar_fetch.rasterio.open", return_value=mock_rasterio_ds
        ),
        patch.object(
            processor_instance,
            "_compute_aspect_cog",
            side_effect=_fake_compute_aspect,
        ),
        patch.object(
            processor_instance,
            "_aspect_statistics",
            return_value={"mean_degrees": 187.5},
        ),
        patch.object(processor_instance, "_post_to_stac_api", return_value=True),
        patch.object(processor_instance, "_ensure_collection_exists"),
    ):
        mock_run.side_effect = _fake_gdalwarp

        mimetype, result = processor_instance.execute(
            {"farm_geometry": sample_farm_geometry, "products": ["dtm", "aspect"]}
        )

    # dtm fetched once, no duplication in fetch_products
    assert mock_get_tile_urls.call_args.args[1] == ["dtm"]
    # both explicitly-requested products appear in the output
    assert "dtm" in result["assets"]
    assert "aspect" in result["assets"]
    assert set(result["products"]) == {"dtm", "aspect"}
    assert len(result["stac_items"]) == 2


@pytest.mark.mocked
def test_execute_gdal_failure_raises(
    processor_instance, sample_farm_geometry, tmp_path
):
    """ProcessorExecuteError is raised when gdalwarp returns non-zero exit code."""
    processor_instance.output_dir = str(tmp_path)

    tile_urls = {"dtm": ["https://example.com/MNT_31H05NE.tif"]}

    with (
        patch(
            "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
            return_value=tile_urls,
        ),
        patch("processes.quebec_lidar_fetch.subprocess.run") as mock_run,
        patch.object(processor_instance, "_ensure_collection_exists"),
    ):
        mock_run.return_value = MagicMock(returncode=1, stderr="gdalwarp: some error")

        with pytest.raises(
            ProcessorExecuteError,
            match="Could not clip and convert the LiDAR raster",
        ) as excinfo:
            processor_instance.execute(
                {"farm_geometry": sample_farm_geometry, "products": ["dtm"]}
            )

    assert "gdalwarp: some error" not in str(
        excinfo.value
    ), "gdalwarp stderr must stay in the logs, not reach the caller"


@pytest.mark.mocked
def test_execute_timeout_caches_and_publishes_nothing(
    processor_instance, sample_farm_geometry, tmp_path
):
    """A product that runs out of time is neither cached nor published, and
    gdalwarp is bounded by the request budget, below gunicorn's 600 s."""
    processor_instance.output_dir = str(tmp_path)
    tile_urls = {"slope": ["https://example.com/Pentes_31H05NE.tif"]}

    with (
        patch(
            "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
            return_value=tile_urls,
        ),
        patch(
            "processes.quebec_lidar_fetch.subprocess.run",
            side_effect=subprocess.TimeoutExpired("gdalwarp", 570.0),
        ) as mock_run,
        patch.object(processor_instance, "_post_to_stac_api") as mock_post,
        patch.object(processor_instance, "_ensure_collection_exists"),
    ):
        with pytest.raises(ProcessorExecuteError, match="exceeded the time limit"):
            processor_instance.execute(
                {"farm_geometry": sample_farm_geometry, "products": ["slope"]}
            )

    timeout = mock_run.call_args.kwargs["timeout"]
    assert 0 < timeout <= LidarFetchProcessor.PROCESS_TIME_BUDGET_SECONDS < 600
    mock_post.assert_not_called()
    entries = os.listdir(tmp_path)
    assert len(entries) == 1
    assert entries[0].startswith("lidar_slope_")
    assert entries[0].endswith(".tif.lock")


# ---------------------------------------------------------------------------
# STAC publish caching tests (marker written after a successful publish;
# skips republishing on a warm COG cache; retries after a failed publish;
# invalidated when the COG is rebuilt)
# ---------------------------------------------------------------------------


@pytest.mark.mocked
def test_execute_second_call_skips_stac_publish_on_warm_cache(
    processor_instance, sample_farm_geometry, tmp_path
):
    """A second call against an already-cached COG must not re-publish the
    STAC item — this is the warm-cache latency the hotfix targets."""
    processor_instance.output_dir = str(tmp_path)

    tile_urls = {"dtm": ["https://example.com/MNT_31H05NE.tif"]}

    mock_band = np.ma.masked_array([1.5])

    mock_rasterio_ds = MagicMock()
    mock_rasterio_ds.__enter__ = MagicMock(return_value=mock_rasterio_ds)
    mock_rasterio_ds.__exit__ = MagicMock(return_value=False)
    mock_rasterio_ds.dtypes = ("float32",)
    mock_rasterio_ds.height = 2
    mock_rasterio_ds.width = 2
    mock_rasterio_ds.read.return_value = mock_band
    mock_rasterio_ds.nodata = -9999

    with (
        patch(
            "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
            return_value=tile_urls,
        ),
        patch(
            "processes.quebec_lidar_fetch.subprocess.run", side_effect=_fake_gdalwarp
        ),
        patch(
            "processes.quebec_lidar_fetch.rasterio.open", return_value=mock_rasterio_ds
        ),
        patch.object(
            processor_instance, "_post_to_stac_api", return_value=True
        ) as mock_post,
        patch.object(processor_instance, "_ensure_collection_exists"),
    ):
        processor_instance.execute(
            {"farm_geometry": sample_farm_geometry, "products": ["dtm"]}
        )
        assert mock_post.call_count == 1

        mimetype, result = processor_instance.execute(
            {"farm_geometry": sample_farm_geometry, "products": ["dtm"]}
        )

    assert mock_post.call_count == 1  # not called again on the warm-cache run
    assert "dtm" in result["assets"]
    assert len(result["stac_items"]) == 1


@pytest.mark.mocked
def test_execute_retries_stac_publish_after_previous_failure(
    processor_instance, sample_farm_geometry, tmp_path
):
    """If _post_to_stac_api fails, no marker is written, so a later call —
    even with a warm COG cache — retries the publish instead of the item
    staying unpublished forever."""
    processor_instance.output_dir = str(tmp_path)

    tile_urls = {"dtm": ["https://example.com/MNT_31H05NE.tif"]}

    mock_band = np.ma.masked_array([1.5])

    mock_rasterio_ds = MagicMock()
    mock_rasterio_ds.__enter__ = MagicMock(return_value=mock_rasterio_ds)
    mock_rasterio_ds.__exit__ = MagicMock(return_value=False)
    mock_rasterio_ds.dtypes = ("float32",)
    mock_rasterio_ds.height = 2
    mock_rasterio_ds.width = 2
    mock_rasterio_ds.read.return_value = mock_band
    mock_rasterio_ds.nodata = -9999

    with (
        patch(
            "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
            return_value=tile_urls,
        ),
        patch(
            "processes.quebec_lidar_fetch.subprocess.run", side_effect=_fake_gdalwarp
        ),
        patch(
            "processes.quebec_lidar_fetch.rasterio.open", return_value=mock_rasterio_ds
        ),
        patch.object(
            processor_instance, "_post_to_stac_api", return_value=False
        ) as mock_post,
        patch.object(processor_instance, "_ensure_collection_exists"),
    ):
        processor_instance.execute(
            {"farm_geometry": sample_farm_geometry, "products": ["dtm"]}
        )
        assert mock_post.call_count == 1

        processor_instance.execute(
            {"farm_geometry": sample_farm_geometry, "products": ["dtm"]}
        )

    assert mock_post.call_count == 2  # retried since no marker was written


@pytest.mark.unit
def test_get_or_build_cog_invalidates_stale_marker_on_rebuild(
    processor_instance, tmp_path
):
    """Rebuilding a COG (cache miss) must delete any leftover STAC marker
    from a previous version of the raster, so a stale item isn't served."""
    cog_path = str(tmp_path / "lidar_dtm_test.tif")
    marker_path = cog_path + ".stac.json"

    with open(marker_path, "w") as f:
        json.dump({"id": "stale"}, f)

    build_called = []

    def fake_build(output_path):
        build_called.append(True)
        with open(output_path, "wb") as f:
            f.write(b"fake")

    processor_instance._get_or_build_cog(cog_path, "dtm", fake_build)

    assert build_called == [True]
    assert not os.path.exists(marker_path)


@pytest.mark.unit
def test_get_or_build_cog_exposes_the_cog_only_once_complete(
    processor_instance, tmp_path
):
    """An interrupted build must never leave a file at cog_path, or the next
    call would serve it as a cache hit. The temporary name must not end in
    .tif either, or raster-api's /collections would list it mid-write."""
    cog_path = str(tmp_path / "lidar_dtm_test.tif")
    seen = {}

    def fake_build(output_path):
        seen["output_path"] = output_path
        seen["cog_existed_during_build"] = os.path.exists(cog_path)
        with open(output_path, "wb") as f:
            f.write(b"complete")

    processor_instance._get_or_build_cog(cog_path, "dtm", fake_build)

    assert seen["output_path"] != cog_path
    assert not seen["output_path"].endswith(".tif")
    assert seen["cog_existed_during_build"] is False
    with open(cog_path, "rb") as f:
        assert f.read() == b"complete"
    assert sorted(os.listdir(tmp_path)) == [
        "lidar_dtm_test.tif",
        "lidar_dtm_test.tif.lock",
    ]


@pytest.mark.unit
def test_get_or_build_cog_removes_partial_file_on_failure(processor_instance, tmp_path):
    """A failed build leaves neither the COG nor its temporary file behind."""
    cog_path = str(tmp_path / "lidar_dtm_test.tif")

    def failing_build(output_path):
        with open(output_path, "wb") as f:
            f.write(b"trunc")
        raise ProcessorExecuteError("gdalwarp failed")

    with pytest.raises(ProcessorExecuteError):
        processor_instance._get_or_build_cog(cog_path, "dtm", failing_build)

    assert os.listdir(tmp_path) == ["lidar_dtm_test.tif.lock"]


@pytest.mark.unit
def test_get_or_build_cog_with_real_gdalwarp_yields_a_cog(processor_instance, tmp_path):
    """GDAL picks the format from -of COG, not from the .partial extension."""
    source = tmp_path / "source.tif"
    _write_test_raster(str(source), [[1.0, 2.0], [3.0, 4.0]])
    cog_path = str(tmp_path / "lidar_dtm_test.tif")

    processor_instance._get_or_build_cog(
        cog_path,
        "dtm",
        lambda output_path: processor_instance._clip_and_convert_to_cog(
            [str(source)], output_path, (-72.0, 45.98, -71.98, 46.0), _deadline()
        ),
    )

    with rasterio.open(cog_path) as src:
        assert src.driver == "GTiff"
        assert src.read(1).tolist() == [[1.0, 2.0], [3.0, 4.0]]
    assert sorted(os.listdir(tmp_path)) == [
        "lidar_dtm_test.tif",
        "lidar_dtm_test.tif.lock",
        "source.tif",
    ]


@pytest.mark.unit
def test_worker_killed_mid_write_leaves_no_cog_and_next_call_rebuilds(
    processor_instance, tmp_path
):
    """gunicorn SIGKILLs a worker past its timeout, so no finally block runs.
    The truncated output must stay under the temporary name, and the next
    call must rebuild a valid COG instead of serving the truncated one."""
    source = tmp_path / "source.tif"
    _write_test_raster(str(source), [[1.0, 2.0], [3.0, 4.0]])
    bbox = (-72.0, 45.98, -71.98, 46.0)
    reference = tmp_path / "reference.tif"
    processor_instance._clip_and_convert_to_cog(
        [str(source)], str(reference), bbox, _deadline()
    )
    truncated_bytes = reference.read_bytes()[: reference.stat().st_size // 2]
    reference.unlink()

    output_dir = tmp_path / "out"
    output_dir.mkdir()
    cog_path = str(output_dir / "lidar_dtm_test.tif")

    context = multiprocessing.get_context("fork")
    writing = context.Event()

    def build_until_killed(output_path):
        with open(output_path, "wb") as f:
            f.write(truncated_bytes)
            f.flush()
            writing.set()
            time.sleep(60)

    worker = context.Process(
        target=processor_instance._get_or_build_cog,
        args=(cog_path, "dtm", build_until_killed),
    )
    worker.start()
    try:
        assert writing.wait(timeout=10), "worker never started writing"
        os.kill(worker.pid, signal.SIGKILL)
        worker.join(timeout=10)
    finally:
        if worker.is_alive():
            worker.kill()

    assert worker.exitcode == -signal.SIGKILL
    assert sorted(os.listdir(output_dir)) == [
        "lidar_dtm_test.tif.lock",
        "lidar_dtm_test.tif.partial",
    ]

    processor_instance._get_or_build_cog(
        cog_path,
        "dtm",
        lambda output_path: processor_instance._clip_and_convert_to_cog(
            [str(source)], output_path, bbox, _deadline()
        ),
    )

    with rasterio.open(cog_path) as src:
        assert src.read(1).tolist() == [[1.0, 2.0], [3.0, 4.0]]
    assert sorted(os.listdir(output_dir)) == [
        "lidar_dtm_test.tif",
        "lidar_dtm_test.tif.lock",
    ]


@pytest.mark.unit
def test_get_or_build_cog_overwrites_a_leftover_partial_file(
    processor_instance, tmp_path
):
    """A partial file left by a killed worker must not block the next build."""
    cog_path = str(tmp_path / "lidar_dtm_test.tif")
    with open(f"{cog_path}.partial", "wb") as f:
        f.write(b"stale")

    def fake_build(output_path):
        with open(output_path, "wb") as f:
            f.write(b"fresh")

    processor_instance._get_or_build_cog(cog_path, "dtm", fake_build)

    with open(cog_path, "rb") as f:
        assert f.read() == b"fresh"
    assert sorted(os.listdir(tmp_path)) == [
        "lidar_dtm_test.tif",
        "lidar_dtm_test.tif.lock",
    ]


@pytest.mark.unit
def test_get_or_build_cog_keeps_marker_on_cache_hit(processor_instance, tmp_path):
    """A COG cache hit (no rebuild) must leave an existing marker intact."""
    cog_path = str(tmp_path / "lidar_dtm_test.tif")
    marker_path = cog_path + ".stac.json"
    with open(cog_path, "wb") as f:
        f.write(b"fake")
    with open(marker_path, "w") as f:
        json.dump({"id": "cached"}, f)

    build_called = []
    processor_instance._get_or_build_cog(
        cog_path, "dtm", lambda output_path: build_called.append(True)
    )

    assert build_called == []
    assert os.path.exists(marker_path)
    assert not os.path.exists(f"{cog_path}.lock")


BUILD_SECONDS = 1.0


def _build_concurrently(
    processor: LidarFetchProcessor, cog_paths: list[str], runs_log: str
) -> list[dict[str, float]]:
    """Run _get_or_build_cog once per cog_path in forked children started
    together, with a slow builder that logs each build it runs."""
    context = multiprocessing.get_context("fork")
    start_together = context.Barrier(len(cog_paths))

    def slow_logging_build(output_path: str) -> None:
        started = time.time()
        time.sleep(BUILD_SECONDS)
        with open(output_path, "wb") as f:
            f.write(b"built")
        with open(runs_log, "a") as log:
            log.write(json.dumps({"start": started, "end": time.time()}) + "\n")

    def run(cog_path: str) -> None:
        start_together.wait(timeout=30)
        processor._get_or_build_cog(cog_path, "dtm", slow_logging_build)

    children = [context.Process(target=run, args=(path,)) for path in cog_paths]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(timeout=60)
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                child.join()
    assert [child.exitcode for child in children] == [0] * len(children)
    with open(runs_log) as log:
        runs = [json.loads(line) for line in log]
    return sorted(runs, key=lambda entry: entry["start"])


@pytest.mark.unit
def test_concurrent_builds_of_the_same_cog_build_once(
    processor_instance: LidarFetchProcessor, tmp_path: Path
) -> None:
    """A sync request and an async job (or two workers) racing on one COG:
    one builds it, the other waits and reuses it."""
    cog_path = str(tmp_path / "lidar_dtm_test.tif")

    runs = _build_concurrently(
        processor_instance, [cog_path, cog_path], str(tmp_path / "runs.jsonl")
    )

    assert len(runs) == 1
    with open(cog_path, "rb") as f:
        assert f.read() == b"built"
    assert not os.path.exists(f"{cog_path}.partial")


@pytest.mark.unit
def test_concurrent_builds_of_different_cogs_overlap(
    processor_instance: LidarFetchProcessor, tmp_path: Path
) -> None:
    first, second = _build_concurrently(
        processor_instance,
        [str(tmp_path / "lidar_dtm_a.tif"), str(tmp_path / "lidar_dtm_b.tif")],
        str(tmp_path / "runs.jsonl"),
    )

    assert second["start"] < first["end"]


@pytest.mark.unit
def test_write_and_load_stac_marker_round_trip(processor_instance, tmp_path):
    """A written marker can be read back as the same STAC item dict."""
    marker_path = str(tmp_path / "lidar_dtm_test.tif.stac.json")
    stac_item = {"id": "lidar_dtm_test", "type": "Feature", "stac_version": "1.1.0"}

    processor_instance._write_stac_marker(marker_path, stac_item)
    loaded = processor_instance._load_cached_stac_item(marker_path)

    assert loaded == stac_item


@pytest.mark.unit
def test_load_cached_stac_item_ignores_a_marker_from_an_older_stac_version(
    processor_instance, tmp_path
):
    """A 1.0.0 marker describes an item in the legacy shape; it must be
    republished, not served."""
    marker_path = str(tmp_path / "lidar_dtm_legacy.tif.stac.json")
    processor_instance._write_stac_marker(
        marker_path, {"id": "legacy", "type": "Feature", "stac_version": "1.0.0"}
    )

    assert processor_instance._load_cached_stac_item(marker_path) is None


@pytest.mark.unit
def test_ensure_collection_exists_posts_a_stac_1_1_collection(processor_instance):
    """The collection is created at STAC 1.1.0 with a non-deprecated license."""
    mock_get_response = MagicMock(status_code=404)
    mock_post_response = MagicMock(status_code=201)

    with (
        patch("requests.get", return_value=mock_get_response),
        patch("requests.post", return_value=mock_post_response) as mock_post,
    ):
        processor_instance._ensure_collection_exists()

    body = mock_post.call_args.kwargs["json"]
    assert body["stac_version"] == "1.1.0"
    assert body["license"] == "CC-BY-4.0"


@pytest.mark.mocked
def test_execute_republishes_when_marker_is_from_an_older_stac_version(
    processor_instance, sample_farm_geometry, tmp_path
):
    """A legacy marker with a matching asset set still describes a 1.0.0 item,
    so a warm-cache call must republish it rather than serve it."""
    processor_instance.output_dir = str(tmp_path)

    tile_urls = {"dtm": ["https://example.com/MNT_31H05NE.tif"]}

    mock_band = np.ma.masked_array([1.5])

    mock_rasterio_ds = MagicMock()
    mock_rasterio_ds.__enter__ = MagicMock(return_value=mock_rasterio_ds)
    mock_rasterio_ds.__exit__ = MagicMock(return_value=False)
    mock_rasterio_ds.dtypes = ("float32",)
    mock_rasterio_ds.height = 2
    mock_rasterio_ds.width = 2
    mock_rasterio_ds.read.return_value = mock_band
    mock_rasterio_ds.nodata = -9999

    with (
        patch(
            "processes.quebec_lidar_fetch.LidarTileIndex.get_tile_urls",
            return_value=tile_urls,
        ),
        patch(
            "processes.quebec_lidar_fetch.subprocess.run", side_effect=_fake_gdalwarp
        ),
        patch(
            "processes.quebec_lidar_fetch.rasterio.open", return_value=mock_rasterio_ds
        ),
        patch.object(
            processor_instance, "_post_to_stac_api", return_value=True
        ) as mock_post,
        patch.object(processor_instance, "_ensure_collection_exists"),
    ):
        data = {"farm_geometry": sample_farm_geometry, "products": ["dtm"]}
        processor_instance.execute(data)
        assert mock_post.call_count == 1

        published = mock_post.call_args_list[0].args[0]
        legacy_marker = next(
            str(path)
            for path in tmp_path.glob("*.stac.json")
            if json.loads(path.read_text())["id"] == published["id"]
        )
        processor_instance._write_stac_marker(
            legacy_marker, {**published, "stac_version": "1.0.0"}
        )

        processor_instance.execute(data)

    assert mock_post.call_count == 2
    assert mock_post.call_args[0][0]["stac_version"] == "1.1.0"
    with open(legacy_marker) as f:
        assert json.load(f)["stac_version"] == "1.1.0"


@pytest.mark.unit
def test_load_cached_stac_item_missing_returns_none(processor_instance, tmp_path):
    """No marker file means no cached item — must not raise."""
    marker_path = str(tmp_path / "does_not_exist.stac.json")
    assert processor_instance._load_cached_stac_item(marker_path) is None


@pytest.mark.unit
def test_create_stac_item_writes_marker_only_on_publish_success(
    processor_instance, tmp_path
):
    """A successful publish leaves a marker behind for future cache hits."""
    marker_path = str(tmp_path / "lidar_dtm_test.tif.stac.json")

    with patch.object(processor_instance, "_post_to_stac_api", return_value=True):
        processor_instance._create_stac_item(
            item_id="lidar_dtm_test",
            geometry={"type": "Point", "coordinates": [0, 0]},
            bbox=(0, 0, 1, 1),
            product="dtm",
            asset={"href": "x"},
            cog_path="x.tif",
            marker_path=marker_path,
        )

    assert os.path.exists(marker_path)


@pytest.mark.unit
def test_create_stac_item_no_marker_on_publish_failure(processor_instance, tmp_path):
    """A failed publish must not leave a marker — otherwise the item would
    never get (re)published."""
    marker_path = str(tmp_path / "lidar_dtm_test.tif.stac.json")

    with patch.object(processor_instance, "_post_to_stac_api", return_value=False):
        processor_instance._create_stac_item(
            item_id="lidar_dtm_test",
            geometry={"type": "Point", "coordinates": [0, 0]},
            bbox=(0, 0, 1, 1),
            product="dtm",
            asset={"href": "x"},
            cog_path="x.tif",
            marker_path=marker_path,
        )

    assert not os.path.exists(marker_path)


# ---------------------------------------------------------------------------
# Product metadata helper tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_product_title_and_description_defined_for_aspect():
    """aspect has the same title/description coverage as the other products."""
    assert LidarFetchProcessor._get_product_title("aspect") != "ASPECT"
    assert "DTM" in LidarFetchProcessor._get_product_description("aspect")


# ---------------------------------------------------------------------------
# Public asset href tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_create_stac_item_publishes_absolute_hrefs(monkeypatch):
    """Every asset href in a published item must be an absolute public URL."""
    monkeypatch.setenv("HOST_PROTOCOL", "https")
    monkeypatch.setenv("HOST_URL", "agri-sdss.duckdns.org")

    processor = LidarFetchProcessor.__new__(LidarFetchProcessor)
    asset = {
        "href": "https://agri-sdss.duckdns.org/cog/lidar_dtm_geom_abc123.tif",
        "type": "image/tiff; application=geotiff; profile=cloud-optimized",
        "roles": ["data"],
        "title": "Digital Terrain Model (DTM)",
        "bands": [{"nodata": -9999, "unit": "m", "statistics": {"mean": 147.3}}],
    }

    with patch.object(LidarFetchProcessor, "_post_to_stac_api", return_value=False):
        item = processor._create_stac_item(
            item_id="lidar_dtm_geom_abc123",
            geometry={
                "type": "Polygon",
                "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]],
            },
            bbox=(0.0, 0.0, 1.0, 1.0),
            product="dtm",
            asset=asset,
            cog_path="/data/lidar_dtm_geom_abc123.tif",
            marker_path="/data/lidar_dtm_geom_abc123.tif.stac.json",
        )

    assert set(item["assets"]) == {"dtm", "preview", "tilejson"}
    for key, published in item["assets"].items():
        assert published["href"].startswith("https://agri-sdss.duckdns.org/"), key
    assert item["assets"]["preview"]["roles"] == ["overview"]
    assert item["assets"]["tilejson"]["roles"] == ["tiles"]
    assert "/cog/preview.png?url=" in item["assets"]["preview"]["href"]
    assert "/tilejson.json?url=" in item["assets"]["tilejson"]["href"]
    assert item["assets"]["preview"]["type"] == "image/png"
    assert item["assets"]["tilejson"]["type"] == "application/json"
    assert "rescale" not in item["assets"]["preview"]["href"]
    assert item["stac_version"] == "1.1.0"
    assert item["stac_extensions"] == [
        "https://stac-extensions.github.io/projection/v2.0.0/schema.json"
    ]
    assert item["properties"]["proj:code"] == "EPSG:4326"
    assert item["properties"]["agri_sdss:product"] == "dtm"
    assert item["properties"]["agri_sdss:source"] == "MRNF Quebec open data"
    assert not any(key.startswith("lidar:") for key in item["properties"])
    assert "proj:epsg" not in item["properties"]


@pytest.mark.unit
def test_add_product_asset_href_is_public(tmp_path, monkeypatch):
    """The data asset href is the public COG URL, not the container path."""
    monkeypatch.setenv("HOST_PROTOCOL", "https")
    monkeypatch.setenv("HOST_URL", "agri-sdss.duckdns.org")

    cog_path = tmp_path / "lidar_dtm_geom_abc123.tif"
    _write_test_raster(str(cog_path), [[1.0, 2.0], [3.0, 4.0]])

    processor = LidarFetchProcessor.__new__(LidarFetchProcessor)
    assets: dict = {}
    stac_items: list = []

    with patch.object(LidarFetchProcessor, "_post_to_stac_api", return_value=False):
        processor._add_product_asset(
            assets=assets,
            stac_items=stac_items,
            summaries={},
            product="dtm",
            cog_path=str(cog_path),
            geometry_geojson={
                "type": "Polygon",
                "coordinates": [
                    [[-72.0, 46.0], [-71.9, 46.0], [-71.9, 45.9], [-72.0, 46.0]]
                ],
            },
            bbox=(-72.0, 45.9, -71.9, 46.0),
            farm_identifier="geom_abc123",
        )

    assert assets["dtm"]["href"] == (
        "https://agri-sdss.duckdns.org/cog/lidar_dtm_geom_abc123.tif"
    )


@pytest.mark.unit
def test_preview_asset_carries_the_raster_value_range(tmp_path, monkeypatch):
    """A float product's preview must be rescaled, or it renders blank."""
    monkeypatch.setenv("HOST_PROTOCOL", "https")
    monkeypatch.setenv("HOST_URL", "agri-sdss.duckdns.org")

    cog_path = tmp_path / "lidar_dtm_geom_abc123.tif"
    _write_test_raster(str(cog_path), [[10.0, 20.0], [30.0, 40.0]])

    processor = LidarFetchProcessor.__new__(LidarFetchProcessor)

    with patch.object(LidarFetchProcessor, "_post_to_stac_api", return_value=False):
        item = processor._create_stac_item(
            item_id="lidar_dtm_geom_abc123",
            geometry={
                "type": "Polygon",
                "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]],
            },
            bbox=(0.0, 0.0, 1.0, 1.0),
            product="dtm",
            asset={"href": "x"},
            cog_path=str(cog_path),
            marker_path=str(cog_path) + ".stac.json",
        )

    assert "&rescale=10.0,40.0" in item["assets"]["preview"]["href"]
    assert "&rescale=10.0,40.0" in item["assets"]["tilejson"]["href"]


@pytest.mark.unit
def test_preview_rescale_is_none_for_an_unreadable_file():
    """A missing COG must not break publishing; the preview goes unrescaled."""
    assert LidarFetchProcessor._preview_rescale("/nonexistent/x.tif") is None


@pytest.mark.unit
def test_preview_rescale_is_none_for_a_flat_raster(tmp_path):
    """A constant band gives no usable range; rio-tiler would divide by zero."""
    cog_path = tmp_path / "flat.tif"
    _write_test_raster(str(cog_path), [[5.0, 5.0], [5.0, 5.0]])

    assert LidarFetchProcessor._preview_rescale(str(cog_path)) is None


@pytest.mark.unit
def test_preview_rescale_is_none_when_values_are_not_finite(tmp_path):
    """Unmasked NaN must not reach the href as rescale=nan,nan."""
    cog_path = tmp_path / "nan.tif"
    _write_test_raster(
        str(cog_path), [[float("nan"), float("nan")], [float("nan"), float("nan")]]
    )

    assert LidarFetchProcessor._preview_rescale(str(cog_path)) is None


@pytest.mark.unit
def test_preview_rescale_ignores_unmasked_nan(tmp_path):
    """NaN sits outside the nodata mask; the range must come from real pixels."""
    cog_path = tmp_path / "partial_nan.tif"
    _write_test_raster(str(cog_path), [[float("nan"), 20.0], [30.0, float("nan")]])

    assert LidarFetchProcessor._preview_rescale(str(cog_path)) == "20.0,30.0"


@pytest.mark.unit
def test_stale_marker_without_render_assets_is_republished(tmp_path, monkeypatch):
    """A marker written before the raster-api assets existed carries only the
    product key — and the broken href of that era. Trusting it would leave the
    item unfixed forever, so it must not count as a cache hit."""
    monkeypatch.setenv("HOST_PROTOCOL", "https")
    monkeypatch.setenv("HOST_URL", "agri-sdss.duckdns.org")

    cog_path = tmp_path / "lidar_dtm_geom_abc123.tif"
    _write_test_raster(str(cog_path), [[10.0, 20.0], [30.0, 40.0]])
    marker_path = str(cog_path) + ".stac.json"
    with open(marker_path, "w") as f:
        json.dump(
            {"id": "lidar_dtm_geom_abc123", "assets": {"dtm": {"href": "/data/x.tif"}}},
            f,
        )

    processor = LidarFetchProcessor.__new__(LidarFetchProcessor)
    assets: dict = {}
    stac_items: list = []

    with patch.object(LidarFetchProcessor, "_post_to_stac_api", return_value=True):
        processor._add_product_asset(
            assets=assets,
            stac_items=stac_items,
            summaries={},
            product="dtm",
            cog_path=str(cog_path),
            geometry_geojson={
                "type": "Polygon",
                "coordinates": [
                    [[-72.0, 46.0], [-71.9, 46.0], [-71.9, 45.9], [-72.0, 46.0]]
                ],
            },
            bbox=(-72.0, 45.9, -71.9, 46.0),
            farm_identifier="geom_abc123",
        )

    assert set(stac_items[0]["assets"]) == {"dtm", "preview", "tilejson"}
    assert stac_items[0]["assets"]["dtm"]["href"] == (
        "https://agri-sdss.duckdns.org/cog/lidar_dtm_geom_abc123.tif"
    )


@pytest.mark.unit
def test_current_marker_is_a_cache_hit(tmp_path, monkeypatch):
    """A marker holding exactly what a publish leaves behind is still trusted."""
    monkeypatch.setenv("HOST_URL", "agri-sdss.duckdns.org")

    cog_path = tmp_path / "lidar_dtm_geom_abc123.tif"
    _write_test_raster(str(cog_path), [[10.0, 20.0], [30.0, 40.0]])
    marker_path = str(cog_path) + ".stac.json"
    cached = {
        "id": "lidar_dtm_geom_abc123",
        "stac_version": "1.1.0",
        "assets": {"dtm": {}, "preview": {}, "tilejson": {}},
    }
    with open(marker_path, "w") as f:
        json.dump(cached, f)

    processor = LidarFetchProcessor.__new__(LidarFetchProcessor)
    stac_items: list = []

    with patch.object(LidarFetchProcessor, "_post_to_stac_api") as mock_post:
        processor._add_product_asset(
            assets={},
            stac_items=stac_items,
            summaries={},
            product="dtm",
            cog_path=str(cog_path),
            geometry_geojson={
                "type": "Polygon",
                "coordinates": [
                    [[-72.0, 46.0], [-71.9, 46.0], [-71.9, 45.9], [-72.0, 46.0]]
                ],
            },
            bbox=(-72.0, 45.9, -71.9, 46.0),
            farm_identifier="geom_abc123",
        )

    mock_post.assert_not_called()
    assert stac_items == [cached]


@pytest.mark.mocked
def test_publishing_enabled_posts_the_item(
    processor_instance: LidarFetchProcessor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("STAC_PUBLISH_ENABLED", raising=False)
    monkeypatch.setenv("STAC_API_URL", "http://stac.test")

    with (
        patch("requests.get", return_value=MagicMock(status_code=200)),
        patch("requests.post", return_value=MagicMock(status_code=201)) as mock_post,
    ):
        published = processor_instance._post_to_stac_api({"id": "lidar_dtm_1"})

    assert published is True
    mock_post.assert_called_once()
    assert mock_post.call_args.args[0] == (
        "http://stac.test/collections/lidar_quebec/items"
    )


@pytest.mark.mocked
def test_publishing_disabled_skips_the_stac_api(
    processor_instance: LidarFetchProcessor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STAC_PUBLISH_ENABLED", "false")

    with (
        patch("requests.get") as mock_get,
        patch("requests.post") as mock_post,
        patch("requests.put") as mock_put,
    ):
        published = processor_instance._post_to_stac_api({"id": "lidar_dtm_1"})

    assert published is False
    mock_get.assert_not_called()
    mock_post.assert_not_called()
    mock_put.assert_not_called()


_OTHER_METADATA: dict = {**PROCESS_METADATA, "id": "zz-other-process"}


class _OtherCollectionProcessor(LidarFetchProcessor):
    STAC_COLLECTION_ID = "zz_other_collection"
    STAC_COLLECTION_TITLE = "Other title"
    STAC_COLLECTION_DESCRIPTION = "Other description"
    STAC_PROJ_CODE = "EPSG:32198"
    ITEM_ID_PREFIX = "zz_other"
    PROCESS_METADATA_DEF = _OTHER_METADATA


@pytest.fixture
def _reset_collection_flags():
    LidarFetchProcessor._collection_checked = False
    if "_collection_checked" in _OtherCollectionProcessor.__dict__:
        del _OtherCollectionProcessor._collection_checked
    yield
    LidarFetchProcessor._collection_checked = False
    if "_collection_checked" in _OtherCollectionProcessor.__dict__:
        del _OtherCollectionProcessor._collection_checked


@pytest.mark.mocked
def test_subclass_checks_its_own_collection_after_parent_checked(
    _reset_collection_flags,
):
    """A subclass must not inherit lidar_quebec's checked flag."""
    LidarFetchProcessor._collection_checked = True
    processor = _OtherCollectionProcessor.__new__(_OtherCollectionProcessor)

    with (
        patch("requests.get", return_value=MagicMock(status_code=404)) as mock_get,
        patch("requests.post", return_value=MagicMock(status_code=201)) as mock_post,
    ):
        processor._ensure_collection_exists()

    assert mock_get.call_args.args[0].endswith("/collections/zz_other_collection")
    body = mock_post.call_args.kwargs["json"]
    assert body["id"] == "zz_other_collection"
    assert body["title"] == "Other title"
    assert body["description"] == "Other description"
    assert _OtherCollectionProcessor.__dict__["_collection_checked"] is True


@pytest.mark.mocked
def test_subclass_check_leaves_parent_flag_unset(_reset_collection_flags):
    processor = _OtherCollectionProcessor.__new__(_OtherCollectionProcessor)

    with patch("requests.get", return_value=MagicMock(status_code=200)):
        processor._ensure_collection_exists()

    assert _OtherCollectionProcessor.__dict__["_collection_checked"] is True
    assert LidarFetchProcessor._collection_checked is False


@pytest.mark.mocked
def test_create_stac_item_uses_subclass_proj_code_and_extra_properties():
    processor = _OtherCollectionProcessor.__new__(_OtherCollectionProcessor)
    asset = {"href": "https://example.org/cog/x.tif", "roles": ["data"]}

    with (
        patch.object(LidarFetchProcessor, "_post_to_stac_api", return_value=False),
        patch.object(LidarFetchProcessor, "_preview_rescale", return_value=None),
    ):
        item = processor._create_stac_item(
            item_id="x",
            geometry={"type": "Point", "coordinates": [0, 0]},
            bbox=(0.0, 0.0, 0.0, 0.0),
            product="ls",
            asset=asset,
            cog_path="/data/x.tif",
            marker_path="/data/x.tif.stac.json",
            extra_properties={"agri_sdss:sheets": ["31H03SE"]},
        )

    assert item["properties"]["proj:code"] == "EPSG:32198"
    assert item["properties"]["agri_sdss:sheets"] == ["31H03SE"]


@pytest.mark.mocked
def test_create_stac_item_extra_properties_never_override_common_ones():
    processor = _OtherCollectionProcessor.__new__(_OtherCollectionProcessor)

    with (
        patch.object(LidarFetchProcessor, "_post_to_stac_api", return_value=False),
        patch.object(LidarFetchProcessor, "_preview_rescale", return_value=None),
    ):
        item = processor._create_stac_item(
            item_id="x",
            geometry={"type": "Point", "coordinates": [0, 0]},
            bbox=(0.0, 0.0, 0.0, 0.0),
            product="ls",
            asset={"href": "https://example.org/cog/x.tif", "roles": ["data"]},
            cog_path="/data/x.tif",
            marker_path="/data/x.tif.stac.json",
            extra_properties={"proj:code": "EPSG:4326", "agri_sdss:product": "y"},
        )

    assert item["properties"]["proj:code"] == "EPSG:32198"
    assert item["properties"]["agri_sdss:product"] == "ls"


@pytest.mark.unit
def test_subclass_metadata_hook_reaches_pygeoapi():
    processor = _OtherCollectionProcessor({"name": "zz-other-process"})

    assert processor.metadata["id"] == "zz-other-process"


@pytest.mark.mocked
def test_add_product_asset_uses_subclass_item_id_prefix(tmp_path):
    processor = _OtherCollectionProcessor({"name": "zz-other-process"})
    cog_path = str(tmp_path / "dtm.tif")
    _write_test_raster(cog_path, [[1.0, 2.0], [3.0, 4.0]], nodata=-9999)

    with patch.object(
        LidarFetchProcessor, "_create_stac_item", return_value={"id": "x"}
    ) as mock_create:
        processor._add_product_asset(
            assets={},
            stac_items=[],
            summaries={},
            product="dtm",
            cog_path=cog_path,
            geometry_geojson={"type": "Point", "coordinates": [0, 0]},
            bbox=(0.0, 0.0, 1.0, 1.0),
            farm_identifier="farm_7",
        )

    assert mock_create.call_args.kwargs["item_id"] == "zz_other_dtm_farm_7"


@pytest.mark.unit
def test_lidar_fetch_hook_defaults_are_unchanged():
    assert LidarFetchProcessor.STAC_COLLECTION_ID == "lidar_quebec"
    assert LidarFetchProcessor.STAC_PROJ_CODE == "EPSG:4326"
    assert LidarFetchProcessor.ITEM_ID_PREFIX == "lidar"
    assert LidarFetchProcessor.PROCESS_METADATA_DEF is PROCESS_METADATA
    assert LidarFetchProcessor.STAC_COLLECTION_TITLE == "Quebec LiDAR Derived Products"
    assert LidarFetchProcessor.STAC_COLLECTION_DESCRIPTION == (
        "LiDAR-derived raster products (DTM, CHM, hillshade, slope) "
        "from the Quebec MRNF open data portal, clipped to individual "
        "farm extents."
    )

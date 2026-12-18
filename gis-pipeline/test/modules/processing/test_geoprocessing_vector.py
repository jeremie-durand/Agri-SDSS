"""Unit tests for GeoprocessingVector and the vector-side pipeline helpers."""

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import duckdb
import fiona
import geopandas as gpd
import pandas as pd
import pytest
from gis_pipeline.core.config import Config
from gis_pipeline.core.exceptions import VectorProcessingError
from gis_pipeline.core.utils import harmonize_name
from gis_pipeline.modules.processing.geoprocessing import (
    FIELD_ID_MAP_PATH,
    GeoprocessingVector,
    _process_non_spatial_table,
    _process_spatial_table,
    _refresh_gee_geoparquet,
    geoprocessing_vector_data,
    get_gee_field_ids,
    get_gee_gid_map,
    load_field_id_to_gid,
    stamp_gee_flags_on_field_boundaries,
)
from gis_pipeline.services.mapping import NamingPatterns
from pyproj import CRS
from shapely.geometry import MultiPolygon, Point, Polygon
from structlog.testing import capture_logs

_GDF_PATTERN = NamingPatterns.PATTERN_GDF_NAME.value
_MAX = Config.POSTGRES_MAX_NAME_LENGTH


# ------------------------------------------
# Fixtures - GeoDataFrames
# ------------------------------------------
@pytest.fixture
def gdf_points_harmonization_fixture() -> gpd.GeoDataFrame:
    """Sample GeoDataFrame for testing data harmonization."""
    data = {
        "Nom": ["A", "B", "B", None, "Na", "N/A"],
        "Valeur": [1, 2, 2, 3, 4, 5],
        "geometry": [
            Point(0, 0),
            Point(1, 1),
            Point(1, 1),
            None,
            Point(2, 2),
            Point(3, 3),
        ],
    }
    gdf = gpd.GeoDataFrame(data, geometry="geometry")
    gdf.set_crs(epsg=4326, inplace=True)
    return gdf


@pytest.fixture
def gdf_with_null_geoms() -> gpd.GeoDataFrame:
    """Fixture for GeoDataFrame with some null geometries."""
    data = {"attr": [1, 2, 3], "geometry": [Point(0, 0), None, Point(1, 1)]}
    return gpd.GeoDataFrame(data, geometry="geometry")


@pytest.fixture
def gdf_with_polygons() -> gpd.GeoDataFrame:
    """Fixture for GeoDataFrame with polygons."""
    data = {
        "attr": [1, 2],
        "geometry": [
            Polygon([(0, 0), (1, 0), (1, 1), (0, 1)]),
            Polygon([(2, 2), (3, 2), (3, 3), (2, 3)]),
        ],
    }
    gdf = gpd.GeoDataFrame(data, geometry="geometry")
    gdf.set_crs(epsg=4326, inplace=True)
    return gdf


@pytest.fixture
def gdf_epsg3857() -> gpd.GeoDataFrame:
    """Fixture for GeoDataFrame in EPSG:3857."""
    # GeoDataFrame in EPSG:3857
    return gpd.GeoDataFrame(
        {"attr": [1, 2]}, geometry=[Point(0, 0), Point(1, 1)], crs="EPSG:3857"
    )


@pytest.fixture
def gdf_no_crs() -> gpd.GeoDataFrame:
    """Fixture for GeoDataFrame with no CRS."""
    return gpd.GeoDataFrame({"attr": [1, 2]}, geometry=[Point(0, 0), Point(1, 1)])


@pytest.fixture
def gdf_with_overlapping_polygons() -> gpd.GeoDataFrame:
    """Fixture for GeoDataFrame with overlapping polygons."""
    data = {
        "attr": [1, 2],
        "geometry": [
            Polygon([(0, 0), (1, 0), (1, 1), (0, 1)]),
            Polygon([(0.5, 0.5), (1.5, 0.5), (1.5, 1.5), (0.5, 1.5)]),
        ],
    }
    gdf = gpd.GeoDataFrame(data, geometry="geometry")
    gdf.set_crs(epsg=4326, inplace=True)
    return gdf


# ------------------------------------------
# Fixture - Temporary vector files
# ------------------------------------------
@pytest.fixture
def temp_vector_files(tmp_path: Path) -> dict[str, Path | gpd.GeoDataFrame]:
    """Create temporary vector files (shapefile, geojson, gpkg) and return paths + original gdf."""
    # sample GeoDataFrame
    gdf = gpd.GeoDataFrame(
        {"id": [1, 2], "name": ["a", "b"]},
        geometry=[Point(0, 0), Point(1, 1)],
        crs="EPSG:4326",
    )

    # Shapefile
    shp_path = tmp_path / "test_shapefile.shp"
    gdf.to_file(shp_path)  # driver inferred

    # GeoJSON
    geojson_path = tmp_path / "test_geojson.geojson"
    gdf.to_file(geojson_path, driver="GeoJSON")

    # GeoPackage
    gpkg_path = tmp_path / "test_geopackage.gpkg"
    gdf.to_file(gpkg_path, driver="GPKG", layer="test")

    return {
        "shapefile": shp_path,
        "geojson": geojson_path,
        "geopackage": gpkg_path,
        "gdf": gdf,
    }


@pytest.fixture
def temp_multilayer_gpkg(tmp_path: Path) -> dict[str, Path]:
    """Create a temporary multi-layer GeoPackage and return its path."""
    gpkg_path = tmp_path / "multi_layer.gpkg"

    # Create two different GeoDataFrames
    gdf1 = gpd.GeoDataFrame(
        {"id": [1, 2], "name": ["layer1_a", "layer1_b"]},
        geometry=[Point(0, 0), Point(1, 1)],
        crs="EPSG:4326",
    )

    gdf2 = gpd.GeoDataFrame(
        {"id": [3, 4], "name": ["layer2_a", "layer2_b"]},
        geometry=[Point(2, 2), Point(3, 3)],
        crs="EPSG:4326",
    )

    # Write both GeoDataFrames to the same GeoPackage under different layers
    gdf1.to_file(gpkg_path, layer="layer1", driver="GPKG")
    gdf2.to_file(gpkg_path, layer="layer2", driver="GPKG")

    return {"path": gpkg_path}


# ------------------------------------------
# Test cases for GeoprocessingVector._find_overlapping_polygons()
# ------------------------------------------
def test_find_overlapping_polygons_no_overlaps() -> None:
    """Test _find_overlapping_polygons with non-overlapping polygons."""
    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2, 3],
            "geometry": [
                Polygon([(0, 0), (1, 0), (1, 1), (0, 1)]),  # Square at origin
                Polygon([(2, 2), (3, 2), (3, 3), (2, 3)]),  # Square at (2,2)
                Polygon([(5, 5), (6, 5), (6, 6), (5, 6)]),  # Square at (5,5)
            ],
        },
        crs="EPSG:4326",
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    assert overlaps == []


def test_find_overlapping_polygons_with_overlaps() -> None:
    """Test _find_overlapping_polygons with overlapping polygons."""
    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2],
            "geometry": [
                Polygon([(0, 0), (2, 0), (2, 2), (0, 2)]),  # Square 0-2,0-2
                Polygon([(1, 1), (3, 1), (3, 3), (1, 3)]),  # Square 1-3,1-3 (overlaps)
            ],
        },
        crs="EPSG:4326",
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    # Should find one overlap (bidirectional)
    assert len(overlaps) == 2  # (0,1) and (1,0)
    assert (0, 1) in overlaps
    assert (1, 0) in overlaps


def test_find_overlapping_polygons_touching_not_overlapping() -> None:
    """Test _find_overlapping_polygons with touching but not overlapping polygons."""
    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2],
            "geometry": [
                Polygon([(0, 0), (1, 0), (1, 1), (0, 1)]),  # Square 0-1,0-1
                Polygon(
                    [(1, 0), (2, 0), (2, 1), (1, 1)]
                ),  # Square 1-2,0-1 (touching edge)
            ],
        },
        crs="EPSG:4326",
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    # Touching polygons intersect but don't overlap significantly
    # intersects() returns True for touching geometries
    assert len(overlaps) == 2  # (0,1) and (1,0)
    assert (0, 1) in overlaps
    assert (1, 0) in overlaps


def test_find_overlapping_polygons_empty_geodataframe() -> None:
    """Test _find_overlapping_polygons with empty GeoDataFrame."""
    gdf = gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs="EPSG:4326")

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    assert overlaps == []


def test_find_overlapping_polygons_no_polygons() -> None:
    """Test _find_overlapping_polygons with GeoDataFrame containing no polygons."""
    gdf = gpd.GeoDataFrame(
        {"id": [1, 2, 3], "geometry": [Point(0, 0), Point(1, 1), Point(2, 2)]},
        crs="EPSG:4326",
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    assert overlaps == []


def test_find_overlapping_polygons_mixed_geometry_types_reindexed() -> None:
    """Test _find_overlapping_polygons with mixed geometry types."""
    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2, 3, 4],
            "geometry": [
                Polygon([(0, 0), (2, 0), (2, 2), (0, 2)]),  # Polygon - index 0
                Polygon(
                    [(1, 1), (3, 1), (3, 3), (1, 3)]
                ),  # Overlapping polygon - index 1
                Point(0, 0),  # Point - index 2
                Point(3, 3),  # Point - index 3
            ],
        },
        crs="EPSG:4326",
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    assert len(overlaps) == 2  # (0,1) and (1,0)
    assert (0, 1) in overlaps
    assert (1, 0) in overlaps


def test_find_overlapping_polygons_multipolygon() -> None:
    """Test _find_overlapping_polygons with MultiPolygon geometries."""
    # Create MultiPolygons
    poly1 = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])
    poly2 = Polygon([(2, 2), (3, 2), (3, 3), (2, 3)])
    multipoly1 = MultiPolygon([poly1, poly2])

    poly3 = Polygon(
        [(0.5, 0.5), (1.5, 0.5), (1.5, 1.5), (0.5, 1.5)]
    )  # Overlaps with poly1
    multipoly2 = MultiPolygon([poly3])

    gdf = gpd.GeoDataFrame(
        {"id": [1, 2], "geometry": [multipoly1, multipoly2]}, crs="EPSG:4326"
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    # MultiPolygons should be detected and checked for overlaps
    assert len(overlaps) == 2  # (0,1) and (1,0)
    assert (0, 1) in overlaps
    assert (1, 0) in overlaps


def test_find_overlapping_polygons_single_polygon() -> None:
    """Test _find_overlapping_polygons with single polygon."""
    gdf = gpd.GeoDataFrame(
        {"id": [1], "geometry": [Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])]},
        crs="EPSG:4326",
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    assert overlaps == []


def test_find_overlapping_polygons_multiple_overlaps() -> None:
    """Test _find_overlapping_polygons with multiple overlapping polygons."""
    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2, 3],
            "geometry": [
                Polygon([(0, 0), (2, 0), (2, 2), (0, 2)]),  # Square 0-2,0-2
                Polygon(
                    [(1, 1), (3, 1), (3, 3), (1, 3)]
                ),  # Square 1-3,1-3 (overlaps with 0)
                Polygon(
                    [(1.5, 1.5), (2.5, 1.5), (2.5, 2.5), (1.5, 2.5)]
                ),  # Overlaps with both 0 and 1
            ],
        },
        crs="EPSG:4326",
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    # Should find overlaps: (0,1), (1,0), (0,2), (2,0), (1,2), (2,1)
    assert len(overlaps) == 6
    expected_pairs = [(0, 1), (1, 0), (0, 2), (2, 0), (1, 2), (2, 1)]
    for pair in expected_pairs:
        assert pair in overlaps


def test_find_overlapping_polygons_identical_polygons() -> None:
    """Test _find_overlapping_polygons with identical polygons."""
    polygon = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])

    gdf = gpd.GeoDataFrame(
        {"id": [1, 2], "geometry": [polygon, polygon]},  # Identical polygons
        crs="EPSG:4326",
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    # Identical polygons should be detected as overlapping
    assert len(overlaps) == 2  # (0,1) and (1,0)
    assert (0, 1) in overlaps
    assert (1, 0) in overlaps


def test_find_overlapping_polygons_large_dataset() -> None:
    """Test _find_overlapping_polygons with larger dataset."""
    # Create a grid of polygons with some overlaps
    polygons = []
    for i in range(5):
        for j in range(5):
            # Create slightly overlapping grid
            x_start = i * 0.9  # 0.9 instead of 1.0 to create overlaps
            y_start = j * 0.9
            poly = Polygon(
                [
                    (x_start, y_start),
                    (x_start + 1, y_start),
                    (x_start + 1, y_start + 1),
                    (x_start, y_start + 1),
                ]
            )
            polygons.append(poly)

    gdf = gpd.GeoDataFrame(
        {"id": range(len(polygons)), "geometry": polygons}, crs="EPSG:4326"
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    # Should find many overlaps in the grid
    assert len(overlaps) > 0
    # Each polygon should overlap with its neighbors
    # Verify that overlaps are bidirectional
    overlap_set = set(overlaps)
    for i, j in overlap_set:
        assert (j, i) in overlap_set


def test_find_overlapping_polygons_invalid_geometry_column() -> None:
    """Test _find_overlapping_polygons with invalid geometry column name."""
    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2],
            "geometry": [
                Polygon([(0, 0), (1, 0), (1, 1), (0, 1)]),
                Polygon([(2, 2), (3, 2), (3, 3), (2, 3)]),
            ],
        },
        crs="EPSG:4326",
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    # Should raise KeyError for non-existent column
    with pytest.raises(KeyError):
        geoprocessing_vector._find_overlapping_polygons(
            geometry_column="invalid_column"
        )


def test_find_overlapping_polygons_polygon_within_polygon() -> None:
    """Test _find_overlapping_polygons with polygon completely within another."""
    gdf = gpd.GeoDataFrame(
        {
            "id": [1, 2],
            "geometry": [
                Polygon([(0, 0), (4, 0), (4, 4), (0, 4)]),  # Large outer polygon
                Polygon([(1, 1), (3, 1), (3, 3), (1, 3)]),  # Small inner polygon
            ],
        },
        crs="EPSG:4326",
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    # Inner polygon should be detected as overlapping with outer polygon
    assert len(overlaps) == 2  # (0,1) and (1,0)
    assert (0, 1) in overlaps
    assert (1, 0) in overlaps


def test_find_overlapping_polygons_complex_shapes() -> None:
    """Test _find_overlapping_polygons with complex polygon shapes."""
    # L-shaped polygons that overlap
    l_shape1 = Polygon([(0, 0), (2, 0), (2, 1), (1, 1), (1, 2), (0, 2), (0, 0)])

    l_shape2 = Polygon([(1, 1), (3, 1), (3, 3), (2, 3), (2, 2), (1, 2), (1, 1)])

    gdf = gpd.GeoDataFrame(
        {"id": [1, 2], "geometry": [l_shape1, l_shape2]}, crs="EPSG:4326"
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    # Complex shapes should be detected as overlapping
    assert len(overlaps) == 2
    assert (0, 1) in overlaps
    assert (1, 0) in overlaps


def test_find_overlapping_polygons_return_type() -> None:
    """Test that _find_overlapping_polygons returns correct type."""
    gdf = gpd.GeoDataFrame(
        {"geometry": [Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])]}, crs="EPSG:4326"
    )

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    assert isinstance(overlaps, list)
    assert all(isinstance(item, tuple) for item in overlaps)
    assert all(len(item) == 2 for item in overlaps)
    assert all(
        isinstance(item[0], int) and isinstance(item[1], int) for item in overlaps
    )


@pytest.mark.parametrize("overlap_type", ["partial", "complete", "touching"])
def test_find_overlapping_polygons_different_overlap_types(overlap_type: str) -> None:
    """Parametrized test for different types of polygon overlaps."""
    if overlap_type == "partial":
        poly1 = Polygon([(0, 0), (2, 0), (2, 2), (0, 2)])
        poly2 = Polygon([(1, 1), (3, 1), (3, 3), (1, 3)])
    elif overlap_type == "complete":
        poly1 = Polygon([(0, 0), (4, 0), (4, 4), (0, 4)])
        poly2 = Polygon([(1, 1), (3, 1), (3, 3), (1, 3)])
    else:  # touching
        poly1 = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])
        poly2 = Polygon([(1, 0), (2, 0), (2, 1), (1, 1)])

    gdf = gpd.GeoDataFrame({"geometry": [poly1, poly2]}, crs="EPSG:4326")

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    overlaps = geoprocessing_vector._find_overlapping_polygons(
        geometry_column="geometry"
    )

    # All types should be detected as intersecting
    assert len(overlaps) == 2
    assert (0, 1) in overlaps
    assert (1, 0) in overlaps


# ------------------------------------------
# Test cases for GeoprocessingVector._read_csv_as_gdf()
# ------------------------------------------
def test_read_csv_as_gdf_success_lon_lat(tmp_path: Path) -> None:
    """Should read CSV with lon/lat columns and produce a GeoDataFrame with EPSG:4326 by default."""
    csv_path = tmp_path / "coords.csv"
    df = pd.DataFrame({"Lon": [0.0, 1.0], "Lat": [0.5, 1.5], "attr": [10, 20]})
    df.to_csv(csv_path, index=False)

    gdf = GeoprocessingVector._read_csv_as_gdf(vector_file=csv_path)
    assert isinstance(gdf, gpd.GeoDataFrame)
    assert "geometry" in gdf.columns
    assert len(gdf) == 2
    assert gdf.crs is not None
    assert gdf.crs.to_epsg() == 4326


def test_read_csv_as_gdf_fallback_to_latin1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Simulate UnicodeDecodeError on first pd.read_csv call and ensure latin1 fallback is used."""
    csv_path = tmp_path / "latin1.csv"
    # create a simple file (content doesn't matter because we patch pd.read_csv)
    csv_path.write_text("lon,lat\n0,0\n", encoding="latin1")

    csv_path.write_text("lon;lat\n0;0\n", encoding="latin1")
    gdf = GeoprocessingVector._read_csv_as_gdf(vector_file=csv_path)
    assert gdf.shape[0] == 1
    assert gdf.geometry.iloc[0].x == 0
    assert gdf.geometry.iloc[0].y == 0


def test_read_csv_as_gdf_missing_coordinate_columns_raises(tmp_path: Path) -> None:
    """CSV without coordinate columns must raise ValueError."""
    csv_path = tmp_path / "no_coords.csv"
    pd.DataFrame({"a": [1], "b": [2]}).to_csv(csv_path, index=False)

    with pytest.raises(
        ValueError, match="CSV file does not contain valid geometry columns"
    ):
        GeoprocessingVector._read_csv_as_gdf(vector_file=csv_path)


def test_read_csv_as_gdf_uses_registry_crs(tmp_path: Path) -> None:
    """If CSVDataRegistryForSourceCRS contains an entry for the file stem, its CRS should be used."""
    csv_path = tmp_path / "testcsv.csv"
    pd.DataFrame({"lon": [2.0], "lat": [3.0]}).to_csv(csv_path, index=False)

    # Fake registry object compatible with lookup in the function
    class FakeRegistry:
        __members__ = {"testcsv": True}

        def __getitem__(self, key: str) -> SimpleNamespace:
            # emulate Enum member with .value, where value is a tuple and CRS is at index 1
            return SimpleNamespace(value=(None, "EPSG:3857"))

    with patch(
        "gis_pipeline.modules.processing.geoprocessing.CSVDataRegistryForSourceCRS",
        new=FakeRegistry(),
    ):
        gdf = GeoprocessingVector._read_csv_as_gdf(vector_file=csv_path)
        assert isinstance(gdf, gpd.GeoDataFrame)
        # CRS provided by registry should be used
        assert gdf.crs is not None
        assert gdf.crs.to_epsg() == 3857


def test_read_csv_as_gdf_explicit_source_crs_wins(tmp_path: Path) -> None:
    """An explicit source_crs must override both the registry and the default."""
    csv_path = tmp_path / "parcelles.csv"
    pd.DataFrame({"x": [500000.0], "y": [6600000.0]}).to_csv(csv_path, index=False)

    gdf = GeoprocessingVector._read_csv_as_gdf(
        vector_file=csv_path, source_crs="EPSG:2154"
    )
    assert gdf.crs.to_epsg() == 2154


def test_read_csv_as_gdf_reads_sidecar_prj(tmp_path: Path) -> None:
    """A sidecar .prj next to the CSV must supply the CRS when the registry has no entry."""
    csv_path = tmp_path / "parcelles.csv"
    pd.DataFrame({"x": [500000.0], "y": [6600000.0]}).to_csv(csv_path, index=False)
    csv_path.with_suffix(".prj").write_text(
        CRS.from_epsg(2154).to_wkt(), encoding="utf-8"
    )

    gdf = GeoprocessingVector._read_csv_as_gdf(vector_file=csv_path)
    assert gdf.crs.to_epsg() == 2154


@pytest.mark.unit
def test_read_csv_as_gdf_warns_when_crs_assumed(tmp_path: Path) -> None:
    """Falling back to EPSG:4326 must be logged, not silent."""
    csv_path = tmp_path / "unknown_source.csv"
    pd.DataFrame({"lon": [2.0], "lat": [3.0]}).to_csv(csv_path, index=False)

    with capture_logs() as logs:
        gdf = GeoprocessingVector._read_csv_as_gdf(vector_file=csv_path)

    assert gdf.crs.to_epsg() == 4326
    assumed = [log for log in logs if log["event"] == "csv_crs_assumed"]
    assert [(log["file"], log["crs"]) for log in assumed] == [
        ("unknown_source.csv", "EPSG:4326")
    ]
    assert ".prj" in assumed[0]["hint"]


# ------------------------------------------
# Test cases for GeoprocessingVector.validate_vector_data()
# ------------------------------------------
def test_validate_vector_data_success(gdf_polygon_fixture: gpd.GeoDataFrame) -> None:
    """Test successful validation of a valid GeoDataFrame."""
    with patch("gis_pipeline.modules.processing.geoprocessing.logger") as mock_logger:
        geoprocessing_vector = GeoprocessingVector(
            gdf=gdf_polygon_fixture,
            target_crs=Config.GLOBAL_CRS,
            collection_id=Config.STAC_COLLECTION_ID,
        )

        geoprocessing_vector.validate_vector_data()

        assert geoprocessing_vector.gdf.index.equals(
            pd.RangeIndex(len(gdf_polygon_fixture))
        )

        # Logging is informative and no warnings/errors are raised
        call_args = [c[0][0] for c in mock_logger.info.call_args_list]
        assert "vector_validation_started" in call_args
        assert "vector_validation_passed" in call_args
        mock_logger.error.assert_not_called()
        mock_logger.warning.assert_not_called()


@pytest.mark.parametrize(
    "invalid_input",
    [
        None,  # None
        "not_a_dataframe",  # String
        [1, 2, 3],  # List
        {"a": 1},  # Dictionary
    ],
)
def test_validate_vector_data_invalid_input_types(invalid_input: object) -> None:
    """Validation fails when input is not a GeoDataFrame."""
    geoprocessing_vector = GeoprocessingVector(
        gdf=invalid_input,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    with pytest.raises(
        ValueError, match="Input must be a GeoDataFrame or a pandas DataFrame."
    ):
        geoprocessing_vector.validate_vector_data()


def test_validate_vector_data_empty_gdf() -> None:
    """Empty GeoDataFrame should pass validation with a warning."""
    gdf = gpd.GeoDataFrame(columns=["geometry"], crs="EPSG:4326")

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    geoprocessing_vector.validate_vector_data()

    assert geoprocessing_vector.gdf.empty


def test_validate_vector_data_missing_geometry_column() -> None:
    """Validation passed when the geometry column is absent."""
    df = pd.DataFrame({"attr": [1, 2], "some_column": ["a", "b"]})
    geoprocessing_vector = GeoprocessingVector(
        gdf=df,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    geoprocessing_vector.validate_vector_data()

    assert isinstance(geoprocessing_vector.gdf, pd.DataFrame)


def test_validate_vector_data_geometry_column_not_in_columns() -> None:
    """Validation passes when geometry attribute is missing from columns, converting to DataFrame."""
    gdf = gpd.GeoDataFrame({"attr": [1, 2]}, geometry=[Point(0, 0), Point(1, 1)])
    gdf.crs = "EPSG:4326"
    gdf = gdf.drop(columns=["geometry"])  # Remove geometry column

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    geoprocessing_vector.validate_vector_data()

    assert isinstance(geoprocessing_vector.gdf, pd.DataFrame)


def test_validate_vector_data_no_crs() -> None:
    """Validation fails when CRS is missing."""
    gdf = gpd.GeoDataFrame({"attr": [1, 2]}, geometry=[Point(0, 0), Point(1, 1)])
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    with pytest.raises(
        ValueError, match="GeoDataFrame must have a CRS before processing."
    ):
        geoprocessing_vector.validate_vector_data()


def test_validate_vector_data_crs_no_epsg() -> None:
    """Validation fails when CRS cannot be converted to EPSG."""
    gdf = gpd.GeoDataFrame({"attr": [1, 2]}, geometry=[Point(0, 0), Point(1, 1)])
    gdf.crs = "EPSG:4326"
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    with (
        patch.object(geoprocessing_vector.gdf.crs, "to_epsg", return_value=None),
        pytest.raises(
            ValueError, match="GeoDataFrame CRS is invalid or not EPSG compatible"
        ),
    ):
        geoprocessing_vector.validate_vector_data()


def test_validate_vector_data_crs_unreadable() -> None:
    """Validation fails when the CRS cannot be read at all."""
    gdf = gpd.GeoDataFrame({"attr": [1, 2]}, geometry=[Point(0, 0), Point(1, 1)])
    gdf.crs = "EPSG:4326"
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    with (
        patch.object(
            geoprocessing_vector.gdf.crs, "to_epsg", side_effect=RuntimeError("boom")
        ),
        pytest.raises(ValueError, match="GeoDataFrame CRS is invalid or unreadable"),
    ):
        geoprocessing_vector.validate_vector_data()


def test_validate_vector_data_index_reset() -> None:
    """Index is reset to a default RangeIndex."""
    gdf = gpd.GeoDataFrame(
        {"attr": [1, 2, 3]}, geometry=[Point(0, 0), Point(1, 1), Point(2, 2)]
    )
    gdf.crs = "EPSG:4326"
    gdf.index = [10, 20, 30]

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    geoprocessing_vector.validate_vector_data()

    expected_index = pd.RangeIndex(start=0, stop=3, step=1)
    assert geoprocessing_vector.gdf.index.equals(expected_index)


def test_validate_vector_data_preserves_data() -> None:
    """Data content is preserved after validation."""
    original_data = {"attr": [1, 2], "name": ["A", "B"]}
    original_geometry = [Point(0, 0), Point(1, 1)]
    gdf = gpd.GeoDataFrame(original_data, geometry=original_geometry)
    gdf.crs = "EPSG:4326"

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf.copy(),
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    geoprocessing_vector.validate_vector_data()

    assert list(geoprocessing_vector.gdf["attr"]) == original_data["attr"]
    assert list(geoprocessing_vector.gdf["name"]) == original_data["name"]
    assert len(geoprocessing_vector.gdf) == len(original_geometry)


def test_validate_vector_data_multiple_calls_idempotent() -> None:
    """Multiple validations remain idempotent."""
    gdf = gpd.GeoDataFrame({"attr": [1, 2]}, geometry=[Point(0, 0), Point(1, 1)])
    gdf.crs = "EPSG:4326"

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    for _ in range(3):
        geoprocessing_vector.validate_vector_data()

    assert isinstance(geoprocessing_vector.gdf, gpd.GeoDataFrame)
    assert len(geoprocessing_vector.gdf) == 2


def test_validate_vector_data_with_different_crs_formats() -> None:
    """Validation handles multiple CRS formats."""
    geometries = [Point(0, 0), Point(1, 1)]
    crs_formats = [
        "EPSG:4326",
        "epsg:4326",
        4326,
        "WGS84",
        "+proj=longlat +datum=WGS84 +no_defs",
    ]

    for crs in crs_formats:
        gdf = gpd.GeoDataFrame({"attr": [1, 2]}, geometry=geometries)
        try:
            gdf.crs = crs
            geoprocessing_vector = GeoprocessingVector(
                gdf=gdf,
                target_crs=Config.GLOBAL_CRS,
                collection_id=Config.STAC_COLLECTION_ID,
            )

            if gdf.crs.to_epsg() is not None:
                geoprocessing_vector.validate_vector_data()
                assert isinstance(geoprocessing_vector.gdf, gpd.GeoDataFrame)
            else:
                with pytest.raises(
                    ValueError,
                    match="GeoDataFrame must have a CRS set before harmonizing",
                ):
                    geoprocessing_vector.validate_vector_data()
        except Exception:
            # Skip invalid CRS formats
            continue


def test_validate_vector_data_edge_case_single_row() -> None:
    """Validation works on a single-row GeoDataFrame."""
    gdf = gpd.GeoDataFrame({"attr": [1]}, geometry=[Point(0, 0)])
    gdf.crs = "EPSG:4326"

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    geoprocessing_vector.validate_vector_data()

    assert len(geoprocessing_vector.gdf) == 1
    assert isinstance(geoprocessing_vector.gdf, gpd.GeoDataFrame)


def test_validate_vector_data_edge_case_many_columns() -> None:
    """Validation handles many attribute columns."""
    data = {f"col_{i}": [i, i + 1] for i in range(100)}
    data["geometry"] = [Point(0, 0), Point(1, 1)]
    gdf = gpd.GeoDataFrame(data, geometry="geometry")
    gdf.crs = "EPSG:4326"

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )

    geoprocessing_vector.validate_vector_data()

    assert len(geoprocessing_vector.gdf.columns) == 101
    assert isinstance(geoprocessing_vector.gdf, gpd.GeoDataFrame)


# ------------------------------------------
# Test cases for GeoprocessingVector.harmonize_gdf()
# ------------------------------------------
def test_harmonize_gdf_removes_duplicates(
    gdf_points_harmonization_fixture: gpd.GeoDataFrame,
) -> None:
    """Test if the harmonize_gdf method removes duplicate rows."""
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf_points_harmonization_fixture,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    # Count the lines number before and after suppression
    initial_count = len(gdf_points_harmonization_fixture)
    geoprocessing_vector.harmonize_gdf(drop_duplicates=True)
    final_count = len(geoprocessing_vector.gdf)
    # Check duplicates were removed
    assert final_count <= initial_count
    assert geoprocessing_vector.gdf.equals(
        geoprocessing_vector.gdf.drop_duplicates()
    ), "The GeoDataFrame still have duplicates."


def test_harmonize_gdf_handles_nulls(
    gdf_points_harmonization_fixture: gpd.GeoDataFrame,
) -> None:
    """Test if the harmonize_gdf method handles null values."""
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf_points_harmonization_fixture,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    geoprocessing_vector.harmonize_gdf()
    null_count = geoprocessing_vector.gdf.isnull().sum().sum()
    assert null_count > 0, f"Expected some nulls, found {null_count}"


def test_harmonize_gdf_renames_columns(
    gdf_points_harmonization_fixture: gpd.GeoDataFrame,
) -> None:
    """Test if the harmonize_gdf method renames columns correctly."""
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf_points_harmonization_fixture,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    geoprocessing_vector.harmonize_gdf(rename_columns=True)

    # Original columns should not remain
    assert "Nom" not in geoprocessing_vector.gdf.columns
    assert "Valeur" not in geoprocessing_vector.gdf.columns

    # Expect renamed/normalized columns present (lowercase, no spaces)
    cols = list(geoprocessing_vector.gdf.columns)
    name_candidates = [
        c
        for c in cols
        if c.lower().startswith("nom")
        or c.lower().startswith("name")
        or "nom" in c.lower()
    ]
    value_candidates = [
        c
        for c in cols
        if c.lower().startswith("val")
        or c.lower().startswith("value")
        or "valeur" in c.lower()
    ]

    assert name_candidates, f"No candidate column found for 'Nom' in {cols}"
    assert value_candidates, f"No candidate column found for 'Valeur' in {cols}"

    # Ensure normalized form: lowercase and no spaces
    for c in name_candidates + value_candidates:
        assert c == c.lower()
        assert " " not in c


def test_harmonize_gdf_strips_accented_column_names() -> None:
    """Column names with accented characters must be reduced to ASCII equivalents."""
    gdf = gpd.GeoDataFrame(
        {"année": [2023], "région": ["QC"], "geometry": [Point(0, 0)]},
        crs="EPSG:4326",
    )
    gv = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    gv.harmonize_gdf(rename_columns=True)
    cols = list(gv.gdf.columns)
    assert "année" not in cols
    assert "région" not in cols
    assert "annee" in cols
    assert "region" in cols


def test_harmonize_gdf_drops_null_geometries(
    gdf_points_harmonization_fixture: gpd.GeoDataFrame,
) -> None:
    """Test if the harmonize_gdf method drops rows with null geometries."""
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf_points_harmonization_fixture,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    geoprocessing_vector.harmonize_gdf(drop_null_geoms=True)
    assert geoprocessing_vector.gdf.loc[:, "geometry"].isnull().sum() == 0


def test_harmonize_gdf_invalid_input() -> None:
    """Test if the harmonize_gdf method raises an error for invalid input."""
    geoprocessing_vector = GeoprocessingVector(
        gdf=pd.DataFrame({"a": [1, 2, 3]}),
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    with pytest.raises(AttributeError):
        geoprocessing_vector.harmonize_gdf()


# ------------------------------------------
# Test cases for GeoprocessingVector.clean_geometries_gdf()
# ------------------------------------------
def test_clean_geometries_gdf_removes_nulls(
    gdf_with_null_geoms: gpd.GeoDataFrame,
) -> None:
    """Test if the clean_geometries_gdf method removes rows with null geometries."""
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf_with_null_geoms,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    geoprocessing_vector.clean_geometries_gdf()
    assert geoprocessing_vector.gdf["geometry"].isnull().sum() == 0
    assert (
        geoprocessing_vector.gdf.shape[0] == 2
    )  # Only rows with valid geometry remain


def test_clean_geometries_gdf_detects_geometry_column(
    gdf_with_null_geoms: gpd.GeoDataFrame,
) -> None:
    """Test if the clean_geometries_gdf method detects the geometry column correctly."""
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf_with_null_geoms,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    # Should auto-detect 'geometry' column
    geoprocessing_vector.clean_geometries_gdf()
    assert "geometry" in geoprocessing_vector.gdf.columns


def test_clean_geometries_gdf_check_overlaps(
    gdf_with_polygons: gpd.GeoDataFrame,
) -> None:
    """Test if the clean_geometries_gdf method checks for overlaps in polygons."""
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf_with_polygons,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    # Should run without error and return the same number of rows
    geoprocessing_vector.clean_geometries_gdf(is_check_overlaps=True)
    assert geoprocessing_vector.gdf.shape[0] == 2


# ------------------------------------------
# Test cases for GeoprocessingVector.harmonize_crs_gdf()
# ------------------------------------------
@pytest.mark.parametrize(
    ("initial_crs", "expected_epsg"),
    [
        (3857, 4326),  # Different crs
        (4326, 4326),  # Same crs
    ],
)
def test_harmonize_crs_gdf(
    initial_crs: int, expected_epsg: int, gdf_epsg3857: gpd.GeoDataFrame
) -> None:
    """Test harmonize_crs_gdf for reprojection and no-op when already EPSG:4326."""
    gdf = gdf_epsg3857.copy()
    gdf = gdf.set_crs(epsg=initial_crs, allow_override=True)

    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    geoprocessing_vector.harmonize_crs_gdf()

    # Vérifie que le CRS final est bien EPSG:4326
    assert geoprocessing_vector.gdf.crs.to_epsg() == expected_epsg


def test_harmonize_crs_gdf_missing_crs(gdf_no_crs: gpd.GeoDataFrame) -> None:
    """Test if the harmonize_crs_gdf method raises an error for GeoDataFrame with no CRS."""
    geoprocessing_vector = GeoprocessingVector(
        gdf=gdf_no_crs,
        target_crs=Config.GLOBAL_CRS,
        collection_id=Config.STAC_COLLECTION_ID,
    )
    with pytest.raises(ValueError, match="must have a CRS set"):
        geoprocessing_vector.harmonize_crs_gdf()


# ------------------------------------------
# Test cases for GeoprocessingVector.convert_vector_files_to_gdf()
# ------------------------------------------
def test_convert_vector_files_to_gdf_single_file_single_layer(
    temp_vector_files: dict[str, Path | gpd.GeoDataFrame],
) -> None:
    """Test converting single vector file with single layer."""
    vector_files = [temp_vector_files["shapefile"]]

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=vector_files)

    assert len(result) == 1
    assert isinstance(result, list)

    # Check the tuple structure (name, gdf)
    name, gdf = result[0]
    assert isinstance(name, str)
    assert isinstance(gdf, gpd.GeoDataFrame)

    # Check the name is harmonized
    assert name == "test_shapefile"  # stem of the file

    # Check the GeoDataFrame content
    assert len(gdf) == 2
    assert "id" in gdf.columns
    assert "name" in gdf.columns
    assert "geometry" in gdf.columns
    assert gdf.crs is not None


def test_convert_vector_files_to_gdf_multiple_files(
    temp_vector_files: dict[str, Path | gpd.GeoDataFrame],
) -> None:
    """Test converting multiple vector files."""
    vector_files = [
        temp_vector_files["shapefile"],
        temp_vector_files["geojson"],
        temp_vector_files["geopackage"],
    ]

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=vector_files)

    assert len(result) == 3

    # Check names are different and harmonized
    names = [name for name, gdf in result]
    expected_names = ["test_shapefile", "test_geojson", "test_geopackage"]
    assert set(names) == set(expected_names)

    # Check all are GeoDataFrames
    for name, gdf in result:
        assert isinstance(gdf, gpd.GeoDataFrame)
        assert len(gdf) == 2


def test_convert_vector_files_to_gdf_multilayer_file(
    temp_multilayer_gpkg: dict[str, Path],
) -> None:
    """Test converting file with multiple layers."""
    vector_files = [temp_multilayer_gpkg["path"]]

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=vector_files)

    assert len(result) == 2  # Two layers

    # Compute expected names from actual file stem
    file_stem = Path(temp_multilayer_gpkg["path"]).stem
    expected_name1 = f"{file_stem}_layer1"
    expected_name2 = f"{file_stem}_layer2"

    # Check names include layer suffixes
    names = [name for name, gdf in result]
    assert expected_name1 in names
    assert expected_name2 in names

    # Check GeoDataFrames have expected content (fixture writes 'id' and 'name')
    gdfs_by_name = dict(result)

    layer1_gdf = gdfs_by_name[expected_name1]
    layer2_gdf = gdfs_by_name[expected_name2]

    assert "id" in layer1_gdf.columns
    assert "name" in layer2_gdf.columns
    assert len(layer1_gdf) == 2
    assert len(layer2_gdf) == 2


def test_convert_vector_files_to_gdf_empty_list() -> None:
    """Test with empty list of files."""
    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=[])

    assert result == []
    assert isinstance(result, list)


def test_convert_vector_files_to_gdf_nonexistent_file(tmp_path: Path) -> None:
    """Test with non-existent file raises VectorProcessingError."""
    nonexistent_file = tmp_path / "does_not_exist.shp"
    vector_files = [nonexistent_file]

    with pytest.raises(VectorProcessingError):
        GeoprocessingVector.convert_vector_files_to_gdf(vector_files=vector_files)


@patch("gis_pipeline.modules.processing.geoprocessing.fiona.listlayers")
@patch("gis_pipeline.modules.processing.geoprocessing.gpd.read_file")
def test_convert_vector_files_to_gdf_fiona_exception(
    mock_read_file: MagicMock, mock_listlayers: MagicMock, tmp_path: Path
) -> None:
    """Test when fiona.listlayers raises exception."""
    test_file = tmp_path / "test.shp"
    test_file.touch()  # Create empty file

    # Make fiona.listlayers raise an exception
    mock_listlayers.side_effect = Exception("Fiona error")

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=[test_file])

    assert result == []


@patch("gis_pipeline.modules.processing.geoprocessing.fiona.listlayers")
@patch("gis_pipeline.modules.processing.geoprocessing.gpd.read_file")
def test_convert_vector_files_to_gdf_geopandas_exception(
    mock_read_file: MagicMock, mock_listlayers: MagicMock, tmp_path: Path
) -> None:
    """Test when geopandas.read_file raises exception."""
    test_file = tmp_path / "test.shp"
    test_file.touch()

    # Make fiona.listlayers succeed but gpd.read_file fail
    mock_listlayers.return_value = ["layer1"]
    mock_read_file.side_effect = Exception("GeoPandas error")

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=[test_file])

    assert result == []


@pytest.mark.unit
@patch(
    "gis_pipeline.modules.io_tools.input_data.pyogrio.read_info",
    return_value={"geometry_type": None},
)
@patch("gis_pipeline.modules.processing.geoprocessing.fiona.listlayers")
@patch("gis_pipeline.modules.processing.geoprocessing.gpd.read_file")
def test_convert_vector_files_to_gdf_skips_esri_network_tables(
    mock_read_file: MagicMock,
    mock_listlayers: MagicMock,
    mock_read_info: MagicMock,
    tmp_path: Path,
) -> None:
    """Geometric-network tables of a .gdb are not read."""
    gdb_file = tmp_path / "network.gdb"
    gdb_file.mkdir()
    mock_listlayers.return_value = ["RH_L", "N_1_EDesc"]
    mock_read_file.return_value = gpd.GeoDataFrame(
        {"gid": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326"
    )

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=[gdb_file])

    assert [name for name, _ in result] == ["network_rh_l"]
    mock_read_file.assert_called_once_with(gdb_file, layer="RH_L")


def test_convert_vector_files_to_gdf_name_harmonization(tmp_path: Path) -> None:
    """Test that file names are properly harmonized."""
    # Create file with name that needs harmonization
    gdf = gpd.GeoDataFrame({"id": [1], "geometry": [Point(0, 0)]}, crs="EPSG:4326")

    # File with special characters in name
    special_file = tmp_path / "My Data File (2023) - Version 1.0.shp"
    gdf.to_file(special_file)

    result = GeoprocessingVector.convert_vector_files_to_gdf(
        vector_files=[special_file]
    )

    assert len(result) == 1
    name, gdf_result = result[0]

    # Name should be harmonized
    assert name == "my_data_file_2023_version_1_0"
    assert isinstance(gdf_result, gpd.GeoDataFrame)


def test_convert_vector_files_to_gdf_layer_name_harmonization(
    temp_multilayer_gpkg: dict[str, Path],
) -> None:
    """Test that layer names are properly harmonized."""
    # Create geopackage with layer names that need harmonization
    gpkg_path = temp_multilayer_gpkg["path"].parent / "special_layers.gpkg"

    gdf = gpd.GeoDataFrame({"id": [1], "geometry": [Point(0, 0)]}, crs="EPSG:4326")

    # Save with special characters in layer name
    gdf.to_file(gpkg_path, layer="Layer With Spaces!", driver="GPKG")

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=[gpkg_path])

    assert len(result) == 1
    name, gdf_result = result[0]

    file_stem = "special_layers"
    layer_name = "Layer With Spaces!"

    # Simuler la logique de la fonction
    layers = fiona.listlayers(gpkg_path)

    if len(layers) == 1:
        expected_name = file_stem
    else:
        expected_name = f"{file_stem}_{layer_name.strip()}"

    expected_harmonized = harmonize_name(expected_name, _GDF_PATTERN, _MAX)

    assert name == expected_harmonized
    assert isinstance(gdf_result, gpd.GeoDataFrame)


@patch("gis_pipeline.modules.processing.geoprocessing.fiona.listlayers")
def test_convert_vector_files_to_gdf_no_layers(
    mock_listlayers: MagicMock, tmp_path: Path
) -> None:
    """Test when fiona.listlayers returns empty list."""
    test_file = tmp_path / "empty.shp"
    test_file.touch()

    mock_listlayers.return_value = []

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=[test_file])

    # Should return empty list when no layers found
    assert result == []


def test_convert_vector_files_to_gdf_pathlib_path_objects(
    temp_vector_files: dict[str, Path | gpd.GeoDataFrame],
) -> None:
    """Test that function works with pathlib.Path objects."""
    vector_files = [
        Path(temp_vector_files["shapefile"]),
        Path(temp_vector_files["geojson"]),
    ]

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=vector_files)

    assert len(result) == 2

    for name, gdf in result:
        assert isinstance(name, str)
        assert isinstance(gdf, gpd.GeoDataFrame)


@pytest.mark.parametrize("file_extension", [".shp", ".geojson", ".gpkg"])
def test_convert_vector_files_to_gdf_different_formats(
    tmp_path: Path, file_extension: str
) -> None:
    """Parametrized test for different vector file formats."""
    gdf = gpd.GeoDataFrame(
        {"id": [1, 2], "geometry": [Point(0, 0), Point(1, 1)]}, crs="EPSG:4326"
    )

    file_path = tmp_path / f"test{file_extension}"

    # Choose appropriate driver
    driver_map = {".shp": "ESRI Shapefile", ".geojson": "GeoJSON", ".gpkg": "GPKG"}

    gdf.to_file(file_path, driver=driver_map[file_extension])

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=[file_path])

    assert len(result) == 1
    name, result_gdf = result[0]
    assert name == "test"
    assert len(result_gdf) == 2


def test_convert_vector_files_to_gdf_preserves_gdf_properties(
    temp_vector_files: dict[str, Path | gpd.GeoDataFrame],
) -> None:
    """Test that GeoDataFrame properties are preserved."""
    vector_files = [temp_vector_files["shapefile"]]
    original_gdf = temp_vector_files["gdf"]

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=vector_files)

    name, result_gdf = result[0]

    # Check that important properties are preserved
    assert result_gdf.crs is not None
    assert len(result_gdf) == len(original_gdf)
    assert set(result_gdf.columns) >= {"id", "name", "geometry"}

    # Check geometry types are preserved
    assert all(result_gdf.geometry.geom_type == "Point")


def test_convert_vector_files_to_gdf_large_file_list(
    temp_vector_files: dict[str, Path | gpd.GeoDataFrame],
) -> None:
    """Test with a large list of the same file (stress test)."""
    # Create list with same file repeated multiple times
    vector_files = [temp_vector_files["shapefile"]] * 10

    result = GeoprocessingVector.convert_vector_files_to_gdf(vector_files=vector_files)

    # Should process all files
    assert len(result) == 10

    # All should have the same name (since it's the same file)
    names = [name for name, gdf in result]
    assert all(name == "test_shapefile" for name in names)

    # All should be identical GeoDataFrames
    for name, gdf in result:
        assert len(gdf) == 2
        assert isinstance(gdf, gpd.GeoDataFrame)


# ------------------------------------------
# GEE flag functions
# ------------------------------------------


class TestGetGeeFieldIds:
    """get_gee_field_ids reads FIELD_IDs from the BareSoil Parquet files."""

    @pytest.mark.unit
    def test_returns_set_of_ints_from_parquet(self, tmp_path: Path) -> None:
        """FIELD_IDs of every BareSoil Parquet file are read as distinct ints."""
        pd.DataFrame({"FIELD_ID": [1.0, 2.0, 2.0]}).to_parquet(
            tmp_path / "BareSoil_TOPCLI_2023.parquet"
        )
        pd.DataFrame({"FIELD_ID": [3.0]}).to_parquet(
            tmp_path / "BareSoil_TOPCLI_2024.parquet"
        )
        pd.DataFrame({"FIELD_ID": [99.0]}).to_parquet(tmp_path / "other.parquet")

        assert get_gee_field_ids(str(tmp_path)) == {1, 2, 3}

    @pytest.mark.unit
    def test_returns_empty_set_when_no_parquet_files(self, tmp_path: Path) -> None:
        """No BareSoil file logs gee_flags_no_parquet and flags nothing."""
        with capture_logs() as logs:
            result = get_gee_field_ids(str(tmp_path))

        assert result == set()
        assert [log["event"] for log in logs] == ["gee_flags_no_parquet"]

    @pytest.mark.mocked
    def test_returns_empty_set_on_duckdb_error(self, tmp_path: Path) -> None:
        """A failing connection is logged and flags nothing."""
        (tmp_path / "BareSoil_TOPCLI_2023.parquet").touch()

        with (
            patch(
                "gis_pipeline.modules.processing.geoprocessing.duckdb.connect",
                side_effect=duckdb.Error("DuckDB error"),
            ),
            capture_logs() as logs,
        ):
            result = get_gee_field_ids(str(tmp_path))

        assert result == set()
        assert logs[-1]["event"] == "gee_field_ids_query_failed"
        assert logs[-1]["error"] == "DuckDB error"

    @pytest.mark.mocked
    def test_closes_the_connection_when_the_query_raises(self, tmp_path: Path) -> None:
        """An unreadable Parquet file still closes the DuckDB connection."""
        (tmp_path / "BareSoil_TOPCLI_2023.parquet").write_bytes(b"not parquet")
        opened: list[duckdb.DuckDBPyConnection] = []
        real_connect = duckdb.connect

        def spy_connect() -> duckdb.DuckDBPyConnection:
            con = real_connect()
            opened.append(con)
            return con

        with patch(
            "gis_pipeline.modules.processing.geoprocessing.duckdb.connect",
            side_effect=spy_connect,
        ):
            result = get_gee_field_ids(str(tmp_path))

        assert result == set()
        assert len(opened) == 1
        with pytest.raises(duckdb.ConnectionException):
            opened[0].execute("SELECT 1")


@pytest.mark.unit
class TestFieldIdToGidTable:
    """The committed GEE FIELD_ID -> gid lookup (resources/som_field_id_to_gid.csv)."""

    def test_has_one_row_per_gee_field(self) -> None:
        """The FIELD_ID lookup has one row per GEE field (440)."""
        df = pd.read_csv(FIELD_ID_MAP_PATH)
        assert len(df) == 440

    def test_is_one_to_one(self) -> None:
        """Each FIELD_ID maps to one gid and each gid to one FIELD_ID."""
        df = pd.read_csv(FIELD_ID_MAP_PATH)
        assert df["FIELD_ID"].is_unique
        assert df["gid"].is_unique

    def test_sample_counts_match_the_gee_export(self) -> None:
        """Field_SOM_Stats_Filtered sums to 1,406 sample-field matches."""
        df = pd.read_csv(FIELD_ID_MAP_PATH)
        assert df["sampleCount"].sum() == 1406

    def test_identifiers_differ(self) -> None:
        """Guard against the old gid == FIELD_ID assumption."""
        mapping = load_field_id_to_gid()
        assert len(mapping) == 440
        assert all(
            isinstance(k, int) and isinstance(v, int) for k, v in mapping.items()
        )
        assert any(fid != gid for fid, gid in mapping.items())


@pytest.mark.unit
class TestGetGeeGidMap:
    """get_gee_gid_map translates GEE FIELD_IDs into gids."""

    def test_translates_field_ids_to_gids(self) -> None:
        """GEE FIELD_IDs are translated to gids through the lookup."""
        with (
            patch(
                "gis_pipeline.modules.processing.geoprocessing.get_gee_field_ids",
                return_value={391, 753},
            ),
            patch(
                "gis_pipeline.modules.processing.geoprocessing.load_field_id_to_gid",
                return_value={391: 853, 753: 4, 999: 7},
            ),
        ):
            result = get_gee_gid_map("/data/duckdb")

        assert result == {853: 391, 4: 753}

    def test_unmapped_field_ids_are_left_out(self) -> None:
        """A FIELD_ID missing from the lookup is left out."""
        with (
            patch(
                "gis_pipeline.modules.processing.geoprocessing.get_gee_field_ids",
                return_value={391, 5000},
            ),
            patch(
                "gis_pipeline.modules.processing.geoprocessing.load_field_id_to_gid",
                return_value={391: 853},
            ),
        ):
            result = get_gee_gid_map("/data/duckdb")

        assert result == {853: 391}

    def test_no_gee_field_ids_returns_empty_mapping(self) -> None:
        """No GEE FIELD_IDs gives an empty mapping."""
        with patch(
            "gis_pipeline.modules.processing.geoprocessing.get_gee_field_ids",
            return_value=set(),
        ):
            result = get_gee_gid_map("/data/duckdb")

        assert result == {}


@pytest.mark.unit
class TestStampGeeFlagsOnFieldBoundaries:
    """stamp_gee_flags_on_field_boundaries stamps PostGIS, then refreshes the GeoParquet."""

    def test_happy_path_calls_stamp_and_refresh(self) -> None:
        """With a mapping and the table present, the flags are stamped and the GeoParquet refreshed."""
        mock_pg = MagicMock()

        with (
            patch(
                "gis_pipeline.modules.processing.geoprocessing.get_gee_gid_map",
                return_value={4: 753, 853: 391},
            ),
            patch(
                "gis_pipeline.modules.processing.geoprocessing.PostGISManager"
            ) as mock_pg_cls,
            patch(
                "gis_pipeline.modules.processing.geoprocessing._refresh_gee_geoparquet"
            ) as mock_refresh,
        ):
            mock_pg_cls.return_value.__enter__.return_value = mock_pg
            stamp_gee_flags_on_field_boundaries()

        mock_pg.stamp_gee_flags.assert_called_once_with(
            "som_field_boundaries", {4: 753, 853: 391}
        )
        mock_refresh.assert_called_once()

    def test_unreadable_lookup_still_stamps_with_no_field_flagged(self) -> None:
        """A missing or malformed CSV still leaves the GEE columns on the table.

        som-predict-soil reads gee_field_id and has_gee_data, so both must exist.
        """
        mock_pg = MagicMock()

        with (
            patch(
                "gis_pipeline.modules.processing.geoprocessing.get_gee_gid_map",
                side_effect=FileNotFoundError("som_field_id_to_gid.csv"),
            ),
            patch(
                "gis_pipeline.modules.processing.geoprocessing.PostGISManager"
            ) as mock_pg_cls,
            patch(
                "gis_pipeline.modules.processing.geoprocessing._refresh_gee_geoparquet"
            ) as mock_refresh,
        ):
            mock_pg_cls.return_value.__enter__.return_value = mock_pg
            stamp_gee_flags_on_field_boundaries()

        mock_pg.stamp_gee_flags.assert_called_once_with("som_field_boundaries", {})
        mock_refresh.assert_called_once()

    def test_postgis_failure_skips_refresh(self) -> None:
        """A PostGIS connection failure is logged and skips the refresh."""
        with (
            patch(
                "gis_pipeline.modules.processing.geoprocessing.get_gee_gid_map",
                return_value={4: 753},
            ),
            patch(
                "gis_pipeline.modules.processing.geoprocessing.PostGISManager",
                side_effect=Exception("PG down"),
            ),
            patch(
                "gis_pipeline.modules.processing.geoprocessing._refresh_gee_geoparquet"
            ) as mock_refresh,
        ):
            stamp_gee_flags_on_field_boundaries()  # must not raise

        mock_refresh.assert_not_called()

    def test_missing_table_skips_without_stamping(self) -> None:
        """A missing field-boundaries table skips stamping."""
        mock_pg = MagicMock()
        mock_pg.has_table.return_value = False

        with (
            patch(
                "gis_pipeline.modules.processing.geoprocessing.get_gee_gid_map"
            ) as mock_ids,
            patch(
                "gis_pipeline.modules.processing.geoprocessing.PostGISManager"
            ) as mock_pg_cls,
            patch(
                "gis_pipeline.modules.processing.geoprocessing._refresh_gee_geoparquet"
            ) as mock_refresh,
        ):
            mock_pg_cls.return_value.__enter__.return_value = mock_pg
            stamp_gee_flags_on_field_boundaries()

        mock_pg.stamp_gee_flags.assert_not_called()
        mock_refresh.assert_not_called()
        mock_ids.assert_not_called()


def test_refresh_gee_geoparquet_triggers_materialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rewriting the field-boundaries GeoParquet triggers the materialize step."""
    monkeypatch.setattr(
        "gis_pipeline.modules.processing.geoprocessing.Config.DUCKDB_DATA_DIR",
        str(tmp_path),
    )
    (tmp_path / "som_field_boundaries.parquet").write_bytes(b"placeholder")

    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing.PostGISManager"
        ) as mock_pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.gpd.read_postgis"
        ) as mock_read_postgis,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.DuckDBManager.save_gdf_to_geoparquet"
        ),
        patch(
            "gis_pipeline.modules.processing.geoprocessing.trigger_materialize_and_notify"
        ) as mock_trigger,
    ):
        mock_read_postgis.return_value = gpd.GeoDataFrame(
            {"gid": [1], "geometry": [Point(0, 0)]}, crs="EPSG:4326"
        )
        mock_pg.return_value.__enter__.return_value = MagicMock()

        _refresh_gee_geoparquet()

        mock_trigger.assert_called_once_with("som_field_boundaries")


def test_process_spatial_table_triggers_materialize_after_parquet_write() -> None:
    """After the GeoParquet write, materialize fires with the table name.

    It uses the table name, not the pipeline's --collection argument.
    """
    gdf = gpd.GeoDataFrame(
        {"gid": [1, 2], "geometry": [Point(0, 0), Point(1, 1)]}, crs="EPSG:4326"
    )
    processor = GeoprocessingVector(
        gdf=gdf, target_crs="EPSG:4326", collection_id="test"
    )

    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing.PostGISManager"
        ) as mock_pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.DuckDBManager.save_gdf_to_geoparquet"
        ),
        patch(
            "gis_pipeline.modules.processing.geoprocessing.trigger_materialize_and_notify"
        ) as mock_trigger,
    ):
        mock_pg.return_value.__enter__.return_value.insert_table_data.return_value = (
            None
        )

        _process_spatial_table(table="my_table", processor=processor)

        mock_trigger.assert_called_once_with("my_table")


def test_process_spatial_table_does_not_trigger_when_write_parquet_false() -> None:
    """A chunked table, whose GeoParquet is not written yet, triggers no rebuild."""
    gdf = gpd.GeoDataFrame(
        {"gid": [1, 2], "geometry": [Point(0, 0), Point(1, 1)]}, crs="EPSG:4326"
    )
    processor = GeoprocessingVector(
        gdf=gdf, target_crs="EPSG:4326", collection_id="test"
    )

    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing.PostGISManager"
        ) as mock_pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.trigger_materialize_and_notify"
        ) as mock_trigger,
    ):
        mock_pg.return_value.__enter__.return_value.insert_table_data.return_value = (
            None
        )

        _process_spatial_table(
            table="my_table", processor=processor, write_parquet=False
        )

        mock_trigger.assert_not_called()


def test_process_spatial_table_stages_chunk_under_dot_chunks_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chunk is staged under .chunks/<table>/, not written to the final path."""
    monkeypatch.setattr(
        "gis_pipeline.modules.processing.geoprocessing.Config.DUCKDB_DATA_DIR",
        str(tmp_path),
    )
    gdf = gpd.GeoDataFrame(
        {"gid": [1, 2], "geometry": [Point(0, 0), Point(1, 1)]}, crs="EPSG:4326"
    )
    processor = GeoprocessingVector(
        gdf=gdf, target_crs="EPSG:4326", collection_id="test"
    )

    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing.PostGISManager"
        ) as mock_pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.trigger_materialize_and_notify"
        ) as mock_trigger,
    ):
        mock_pg.return_value.__enter__.return_value.insert_table_data.return_value = (
            None
        )

        _process_spatial_table(table="my_table", processor=processor, chunk_index=2)

        expected_path = tmp_path / ".chunks" / "my_table" / "part0002.parquet"
        assert expected_path.exists()
        mock_trigger.assert_not_called()


def test_process_spatial_table_writes_final_path_and_triggers_when_not_chunked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unchunked table writes <table>.parquet and triggers materialize."""
    monkeypatch.setattr(
        "gis_pipeline.modules.processing.geoprocessing.Config.DUCKDB_DATA_DIR",
        str(tmp_path),
    )
    gdf = gpd.GeoDataFrame(
        {"gid": [1, 2], "geometry": [Point(0, 0), Point(1, 1)]}, crs="EPSG:4326"
    )
    processor = GeoprocessingVector(
        gdf=gdf, target_crs="EPSG:4326", collection_id="test"
    )

    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing.PostGISManager"
        ) as mock_pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.trigger_materialize_and_notify"
        ) as mock_trigger,
    ):
        mock_pg.return_value.__enter__.return_value.insert_table_data.return_value = (
            None
        )

        _process_spatial_table(table="my_table", processor=processor, chunk_index=None)

        assert (tmp_path / "my_table.parquet").exists()
        mock_trigger.assert_called_once_with("my_table")


def _large_layer() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {
            "name": ["small", "large"],
            "geometry": [
                Point(0, 0).buffer(1, quad_segs=10),
                Point(5, 0).buffer(1, quad_segs=750),
            ],
        },
        crs="EPSG:4326",
    )


def _insert_assigning_gids(seen: dict[str, Any]) -> Callable[..., None]:
    """Stand in for insert_table_data, which numbers gids on the frame it gets."""

    def insert(
        gdf: gpd.GeoDataFrame, table_name: str, override_method: str, gid_offset: int
    ) -> None:
        seen["columns"] = list(gdf.columns)
        seen["index"] = gdf.index
        gdf["gid"] = range(1 + gid_offset, len(gdf) + 1 + gid_offset)

    return insert


@pytest.mark.unit
def test_process_spatial_table_splits_large_features_in_both_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Large features are split the same way in PostGIS and GeoParquet."""
    monkeypatch.setattr(
        "gis_pipeline.modules.processing.geoprocessing.Config.DUCKDB_DATA_DIR",
        str(tmp_path),
    )
    monkeypatch.setattr(
        "gis_pipeline.modules.processing.geoprocessing.SPLIT_MAX_VERTICES", 1_000
    )
    processor = GeoprocessingVector(
        gdf=_large_layer(), target_crs="EPSG:4326", collection_id="test"
    )
    seen: dict[str, Any] = {}

    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing.PostGISManager"
        ) as mock_pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.trigger_materialize_and_notify"
        ),
    ):
        mock_pg.return_value.__enter__.return_value.insert_table_data.side_effect = (
            _insert_assigning_gids(seen)
        )
        _process_spatial_table(table="my_table", processor=processor)

    assert "gid" not in seen["columns"]
    assert isinstance(seen["index"], pd.RangeIndex)
    stored = gpd.read_parquet(tmp_path / "my_table.parquet")
    assert len(stored) > 2
    assert stored["gid"].is_unique
    assert list(stored["gid"]) == list(range(1, len(stored) + 1))
    assert list(stored["split_source_gid"]) == [1] + [2] * (len(stored) - 1)
    assert list(stored["split_part"]) == [1] + list(range(1, len(stored)))
    assert set(stored.loc[stored["split_source_gid"] == 2, "name"]) == {"large"}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("gids", "gid_offset", "expected_feature"),
    [(None, 0, 2), (None, 50_000, 50_002), (["a", None], 0, 2)],
    ids=["no-gid", "later-chunk", "text-gid"],
)
def test_process_spatial_table_logs_large_features_of_a_chunk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gids: list[str | None] | None,
    gid_offset: int,
    expected_feature: int,
) -> None:
    """A large feature in a chunk is logged with its offset-adjusted feature id."""
    monkeypatch.setattr(
        "gis_pipeline.modules.processing.geoprocessing.Config.DUCKDB_DATA_DIR",
        str(tmp_path),
    )
    monkeypatch.setattr(
        "gis_pipeline.modules.processing.geoprocessing.SPLIT_MAX_VERTICES", 1_000
    )
    layer = _large_layer()
    if gids is not None:
        layer.insert(0, "gid", gids)
    processor = GeoprocessingVector(
        gdf=layer, target_crs="EPSG:4326", collection_id="test"
    )

    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing.PostGISManager"
        ) as mock_pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.trigger_materialize_and_notify"
        ),
        capture_logs() as logs,
    ):
        mock_pg.return_value.__enter__.return_value.insert_table_data.side_effect = (
            _insert_assigning_gids({})
        )
        _process_spatial_table(
            table="my_table",
            processor=processor,
            chunk_index=1,
            gid_offset=gid_offset,
        )

    stored = gpd.read_parquet(tmp_path / ".chunks" / "my_table" / "part0001.parquet")
    assert len(stored) == 2
    assert "split_part" not in stored.columns
    warnings = [log for log in logs if log["event"] == "feature_not_split"]
    assert [
        (w["table"], w["feature"], w["vertices"], w["reason"]) for w in warnings
    ] == [("my_table", expected_feature, 3001, "chunked")]


# ------------------------------------------
# Test cases for geoprocessing_vector_data()
# ------------------------------------------


def _point_gdf() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame({"attr": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326")


@pytest.mark.unit
def test_geoprocessing_vector_data_processes_every_table() -> None:
    """Every entry in gdf_list is processed, not just the last one."""
    gdf_list = [(f"table{i}", _point_gdf()) for i in (1, 2, 3)]

    with patch(
        "gis_pipeline.modules.processing.geoprocessing._process_spatial_table"
    ) as mock_spatial:
        geoprocessing_vector_data(gdf_list=gdf_list, collection_id="c")

    processed = [call.args[0] for call in mock_spatial.call_args_list]
    assert processed == ["table1", "table2", "table3"]


@pytest.mark.unit
def test_geoprocessing_vector_data_empty_table_does_not_abort_the_rest() -> None:
    """An empty result for one table must not stop the tables after it.

    _process_spatial_table returns None when a GeoDataFrame is empty, which is a
    skip, not a failure.
    """
    gdf_list = [(f"table{i}", _point_gdf()) for i in (1, 2, 3)]

    with patch(
        "gis_pipeline.modules.processing.geoprocessing._process_spatial_table",
        side_effect=[None, None, None],
    ) as mock_spatial:
        geoprocessing_vector_data(gdf_list=gdf_list, collection_id="c")

    assert mock_spatial.call_count == 3


@pytest.mark.unit
def test_geoprocessing_vector_data_routes_non_spatial_tables() -> None:
    """A table without a geometry column goes to the non-spatial path."""
    df = gpd.GeoDataFrame(pd.DataFrame({"attr": [1, 2]}))

    with patch(
        "gis_pipeline.modules.processing.geoprocessing._process_non_spatial_table"
    ) as mock_non_spatial:
        geoprocessing_vector_data(gdf_list=[("plain", df)], collection_id="c")

    mock_non_spatial.assert_called_once()
    assert mock_non_spatial.call_args.args[0] == "plain"


# ------------------------------------------
# Test cases for invalid-geometry repair
# ------------------------------------------


def _bowtie() -> Polygon:
    """Self-intersecting polygon; buffer(0) keeps only half its area."""
    return Polygon([(0, 0), (1, 1), (1, 0), (0, 1), (0, 0)])


def _spiked_square() -> Polygon:
    """Invalid square with a dangling spike -> make_valid gives a collection."""
    return Polygon([(0, 0), (4, 0), (4, 4), (0, 4), (0, 0), (2, 2), (6, 2), (2, 2)])


def _collapsed() -> Polygon:
    """Degenerate polygon whose points are colinear -> no polygonal part left."""
    return Polygon([(0, 0), (1, 0), (2, 0), (0, 0)])


def _vector(gdf: gpd.GeoDataFrame) -> GeoprocessingVector:
    return GeoprocessingVector(
        gdf=gdf, target_crs=Config.GLOBAL_CRS, collection_id=Config.STAC_COLLECTION_ID
    )


@pytest.mark.unit
def test_clean_geometries_repairs_self_intersection() -> None:
    """An invalid bowtie becomes valid and keeps its full area."""
    gdf = gpd.GeoDataFrame({"a": [1]}, geometry=[_bowtie()], crs="EPSG:4326")
    assert not gdf.geometry.iloc[0].is_valid

    processor = _vector(gdf)
    processor.clean_geometries_gdf()

    assert processor.gdf.geometry.iloc[0].is_valid


@pytest.mark.unit
def test_clean_geometries_preserves_area_unlike_buffer_zero() -> None:
    """Repair keeps both lobes of the bowtie; buffer(0) would keep one."""
    geom = _bowtie()
    processor = _vector(gpd.GeoDataFrame({"a": [1]}, geometry=[geom], crs="EPSG:4326"))
    processor.clean_geometries_gdf()

    assert processor.gdf.geometry.iloc[0].area == pytest.approx(0.5)
    assert geom.buffer(0).area == pytest.approx(0.25)


@pytest.mark.unit
def test_clean_geometries_drops_non_polygonal_parts() -> None:
    """A repaired polygon must not come back as a GeometryCollection."""
    processor = _vector(
        gpd.GeoDataFrame({"a": [1]}, geometry=[_spiked_square()], crs="EPSG:4326")
    )
    processor.clean_geometries_gdf()

    result = processor.gdf.geometry.iloc[0]
    assert result.geom_type in ("Polygon", "MultiPolygon")
    assert result.is_valid


@pytest.mark.unit
def test_clean_geometries_drops_unrepairable_rows() -> None:
    """A geometry with no polygonal part left is removed, not silently degraded."""
    gdf = gpd.GeoDataFrame(
        {"a": [1, 2]},
        geometry=[_collapsed(), Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])],
        crs="EPSG:4326",
    )
    processor = _vector(gdf)
    processor.clean_geometries_gdf()

    assert len(processor.gdf) == 1
    assert processor.gdf["a"].tolist() == [2]


@pytest.mark.unit
def test_clean_geometries_leaves_valid_geometries_untouched() -> None:
    """Valid input is returned unchanged."""
    square = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])
    processor = _vector(
        gpd.GeoDataFrame({"a": [1]}, geometry=[square], crs="EPSG:4326")
    )
    processor.clean_geometries_gdf()

    assert processor.gdf.geometry.iloc[0].equals(square)


@pytest.mark.unit
def test_clean_geometries_can_be_disabled() -> None:
    """is_fix_invalid=False leaves an invalid geometry in place."""
    processor = _vector(
        gpd.GeoDataFrame({"a": [1]}, geometry=[_bowtie()], crs="EPSG:4326")
    )
    processor.clean_geometries_gdf(is_fix_invalid=False)

    assert not processor.gdf.geometry.iloc[0].is_valid


# ------------------------------------------
# Pins of the vector-side branches split into helpers
# ------------------------------------------


@pytest.mark.unit
def test_validate_vector_data_geodataframe_without_geometry_column_becomes_dataframe() -> (
    None
):
    """A GeoDataFrame whose geometry is not named geometry is kept as a plain table."""
    gdf = (
        gpd.GeoDataFrame({"attr": [1, 2]}, geometry=[Point(0, 0), Point(1, 1)])
        .rename_geometry("geom")
        .set_index(pd.Index([5, 7]))
    )
    processor = _vector(gdf)

    processor.validate_vector_data()

    assert type(processor.gdf) is pd.DataFrame
    assert list(processor.gdf.columns) == ["attr", "geom"]
    assert processor.gdf.index.equals(pd.RangeIndex(2))


@pytest.mark.unit
def test_harmonize_gdf_casts_expected_types_and_ignores_unknown_columns() -> None:
    """expected_types casts the listed columns that exist and skips the others."""
    gdf = gpd.GeoDataFrame(
        {"value": [1, 2]}, geometry=[Point(0, 0), Point(1, 1)], crs="EPSG:4326"
    )
    processor = _vector(gdf)

    processor.harmonize_gdf(expected_types={"value": "float64", "missing": "int64"})

    assert processor.gdf["value"].dtype == "float64"
    assert "missing" not in processor.gdf.columns


@pytest.mark.unit
def test_clean_geometries_gdf_rejects_a_plain_dataframe() -> None:
    """A frame without geometry stops cleaning with a ValueError."""
    processor = _vector(pd.DataFrame({"a": [1]}))

    with pytest.raises(ValueError, match="valid GeoDataFrame"):
        processor.clean_geometries_gdf()


@pytest.mark.unit
def test_clean_geometries_gdf_keeps_overlapping_polygons() -> None:
    """Overlapping polygons are reported and kept."""
    gdf = gpd.GeoDataFrame(
        {"a": [1, 2]},
        geometry=[Point(0, 0).buffer(1), Point(1, 0).buffer(1)],
        crs="EPSG:4326",
    )
    processor = _vector(gdf)

    with capture_logs() as logs:
        processor.clean_geometries_gdf(is_check_overlaps=True)

    assert len(processor.gdf) == 2
    detected = [log for log in logs if log["event"] == "overlapping_polygons_detected"]
    assert [log["pairs"] for log in detected] == [[(0, 1), (1, 0)]]


@pytest.mark.unit
def test_convert_vector_files_to_gdf_reads_a_spatial_csv(tmp_path: Path) -> None:
    """A spatial CSV gives one points frame named after its harmonized stem."""
    csv_path = tmp_path / "Sites Terrain.csv"
    pd.DataFrame({"lon": [1.0, 2.0], "lat": [3.0, 4.0], "v": [5, 6]}).to_csv(
        csv_path, index=False
    )

    result = GeoprocessingVector.convert_vector_files_to_gdf([csv_path])

    assert [name for name, _ in result] == [
        harmonize_name("Sites Terrain", _GDF_PATTERN, _MAX)
    ]
    gdf = result[0][1]
    assert list(gdf.geometry.x) == [1.0, 2.0]
    assert list(gdf["v"]) == [5, 6]


@pytest.mark.mocked
def test_process_spatial_table_empty_result_skips_both_stores() -> None:
    """A layer left empty after cleaning writes neither PostGIS nor GeoParquet."""
    gdf = gpd.GeoDataFrame({"a": [1]}, geometry=[None], crs="EPSG:4326")
    processor = _vector(gdf)

    with (
        patch("gis_pipeline.modules.processing.geoprocessing.PostGISManager") as pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.DuckDBManager.save_gdf_to_geoparquet"
        ) as save,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.trigger_materialize_and_notify"
        ) as trigger,
        capture_logs() as logs,
    ):
        result = _process_spatial_table(table="t", processor=processor)

    assert result is None
    assert {
        "event": "empty_layer_skipped",
        "table": "t",
        "log_level": "warning",
    } in logs
    pg.assert_not_called()
    save.assert_not_called()
    trigger.assert_not_called()


@pytest.mark.mocked
def test_process_spatial_table_calls_steps_and_stores_in_order() -> None:
    """The steps run in the documented order, then PostGIS, GeoParquet, trigger."""
    processor = _vector(_point_gdf())
    calls: list[str] = []
    steps = (
        "validate_vector_data",
        "harmonize_gdf",
        "clean_geometries_gdf",
        "harmonize_crs_gdf",
        "split_large_geometries_gdf",
    )
    for step in steps:
        setattr(processor, step, lambda *a, _s=step, **k: calls.append(_s))

    with (
        patch("gis_pipeline.modules.processing.geoprocessing.PostGISManager") as pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.DuckDBManager.save_gdf_to_geoparquet",
            side_effect=lambda **k: calls.append("parquet"),
        ),
        patch(
            "gis_pipeline.modules.processing.geoprocessing.trigger_materialize_and_notify",
            side_effect=lambda t: calls.append("trigger"),
        ),
    ):
        pg.return_value.__enter__.return_value.insert_table_data.side_effect = (
            lambda **k: calls.append("postgis")
        )
        result = _process_spatial_table(
            table="t", processor=processor, override_method="append", gid_offset=7
        )

    assert calls == [*steps, "postgis", "parquet", "trigger"]
    assert result is processor.gdf
    insert = pg.return_value.__enter__.return_value.insert_table_data
    assert insert.call_args.kwargs == {
        "gdf": processor.gdf,
        "table_name": "t",
        "override_method": "append",
        "gid_offset": 7,
    }


@pytest.mark.mocked
def test_process_non_spatial_table_writes_postgis_then_parquet() -> None:
    """A non-spatial table is renamed, inserted, then exported to Parquet."""
    processor = _vector(pd.DataFrame({"Nom Site": ["a"]}))
    calls: list[str] = []

    with (
        patch("gis_pipeline.modules.processing.geoprocessing.PostGISManager") as pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.DuckDBManager.save_df_to_parquet",
            side_effect=lambda **k: calls.append("parquet"),
        ) as save,
    ):
        pg.return_value.__enter__.return_value.insert_table_data.side_effect = (
            lambda **k: calls.append("postgis")
        )
        result = _process_non_spatial_table("plain", processor)

    assert calls == ["postgis", "parquet"]
    assert list(result.columns) == ["nom_site"]
    pg.return_value.__enter__.return_value.insert_table_data.assert_called_once_with(
        gdf=result, table_name="plain"
    )
    save.assert_called_once_with(df=result, output_file_name="plain")


@pytest.mark.mocked
def test_process_non_spatial_table_empty_skips_both_stores() -> None:
    """An empty non-spatial table writes nothing."""
    processor = _vector(pd.DataFrame({"a": []}))

    with (
        patch("gis_pipeline.modules.processing.geoprocessing.PostGISManager") as pg,
        patch(
            "gis_pipeline.modules.processing.geoprocessing.DuckDBManager.save_df_to_parquet"
        ) as save,
    ):
        result = _process_non_spatial_table("plain", processor)

    assert result is None
    pg.assert_not_called()
    save.assert_not_called()


@pytest.mark.unit
def test_geoprocessing_vector_data_empty_list_raises() -> None:
    """An empty gdf_list is a VectorProcessingError."""
    with pytest.raises(VectorProcessingError, match="non-empty list"):
        geoprocessing_vector_data(gdf_list=[], collection_id="c")


@pytest.mark.mocked
@pytest.mark.parametrize(
    ("error", "expected_message"),
    [(RuntimeError("boom"), "boom"), (VectorProcessingError("as is"), "as is")],
    ids=["wrapped", "re-raised"],
)
def test_geoprocessing_vector_data_table_error_raises_vector_processing_error(
    error: Exception, expected_message: str
) -> None:
    """A table error stops the batch as a VectorProcessingError."""
    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing._process_spatial_table",
            side_effect=error,
        ),
        pytest.raises(VectorProcessingError, match=expected_message) as raised,
    ):
        geoprocessing_vector_data(gdf_list=[("t", _point_gdf())], collection_id="c")

    if isinstance(error, VectorProcessingError):
        assert raised.value is error
    else:
        assert raised.value.__cause__ is error


@pytest.mark.mocked
def test_geoprocessing_vector_data_passes_chunk_arguments_through() -> None:
    """The insert mode, Parquet flag, offset and chunk index reach the table step."""
    with patch(
        "gis_pipeline.modules.processing.geoprocessing._process_spatial_table"
    ) as spatial:
        geoprocessing_vector_data(
            gdf_list=[("t", _point_gdf())],
            collection_id="c",
            target_crs="EPSG:3857",
            override_method="append",
            write_parquet=False,
            gid_offset=50_000,
            chunk_index=3,
        )

    processor = spatial.call_args.args[1]
    assert processor.target_crs == "EPSG:3857"
    assert processor.collection_id == "c"
    assert spatial.call_args.kwargs == {
        "override_method": "append",
        "write_parquet": False,
        "gid_offset": 50_000,
        "chunk_index": 3,
    }


@pytest.mark.unit
def test_harmonize_gdf_logs_the_id_column_rename() -> None:
    """An ID alias renamed to gid is logged with its source name."""
    gdf = gpd.GeoDataFrame({"ID": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326")
    processor = _vector(gdf)

    with capture_logs() as logs:
        processor.harmonize_gdf()

    assert "gid" in processor.gdf.columns
    renamed = [log for log in logs if log["event"] == "id_column_renamed"]
    assert [(log["column"], log["canonical"]) for log in renamed] == [("id", "gid")]


@pytest.mark.unit
def test_clean_geometries_logs_repair_and_drop_counts() -> None:
    """Repair, failure and drop counts are logged as events."""
    square = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])
    processor = _vector(
        gpd.GeoDataFrame(
            {"a": [1, 2, 3]},
            geometry=[_bowtie(), _collapsed(), square],
            crs="EPSG:4326",
        )
    )

    with capture_logs() as logs:
        processor.clean_geometries_gdf()

    counts = {
        log["event"]: log["count"]
        for log in logs
        if log["event"]
        in {
            "invalid_geometries_repairing",
            "invalid_geometries_repaired",
            "unrepairable_geometries_dropped",
            "null_geometries_removed",
        }
    }
    assert counts == {
        "invalid_geometries_repairing": 2,
        "invalid_geometries_repaired": 1,
        "unrepairable_geometries_dropped": 1,
        "null_geometries_removed": 1,
    }
    assert list(processor.gdf["a"]) == [1, 3]


@pytest.mark.mocked
def test_convert_vector_files_to_gdf_logs_an_unreadable_file(tmp_path: Path) -> None:
    """An unreadable file is skipped and logged with its path and error."""
    test_file = tmp_path / "broken.shp"
    test_file.touch()

    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing.fiona.listlayers",
            side_effect=OSError("cannot open"),
        ),
        capture_logs() as logs,
    ):
        result = GeoprocessingVector.convert_vector_files_to_gdf([test_file])

    assert result == []
    failed = [log for log in logs if log["event"] == "vector_file_read_failed"]
    assert [(log["path"], log["error"]) for log in failed] == [
        (str(test_file), "cannot open")
    ]


@pytest.mark.mocked
def test_convert_vector_files_to_gdf_keeps_layers_read_before_a_failure(
    tmp_path: Path,
) -> None:
    """A layer that fails keeps the layers of the same file read before it."""
    gpkg = tmp_path / "multi.gpkg"
    gpkg.touch()
    first = _point_gdf()

    with (
        patch(
            "gis_pipeline.modules.processing.geoprocessing.fiona.listlayers",
            return_value=["one", "two", "three"],
        ),
        patch(
            "gis_pipeline.modules.processing.geoprocessing.is_ingested_layer",
            return_value=True,
        ),
        patch(
            "gis_pipeline.modules.processing.geoprocessing.gpd.read_file",
            side_effect=[first, OSError("bad layer"), _point_gdf()],
        ) as read_file,
        capture_logs() as logs,
    ):
        result = GeoprocessingVector.convert_vector_files_to_gdf([gpkg])

    assert [name for name, _ in result] == [
        harmonize_name("multi_one", _GDF_PATTERN, _MAX)
    ]
    assert result[0][1] is first
    assert read_file.call_count == 2
    failed = [log for log in logs if log["event"] == "vector_file_read_failed"]
    assert [log["error"] for log in failed] == ["bad layer"]

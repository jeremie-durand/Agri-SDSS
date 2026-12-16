import geopandas as gpd
import numpy as np
import pytest
from affine import Affine
from hyperspectral.parcel_stats import (
    NO_PARCEL,
    label_grid,
    parcel_statistics,
    shrink_parcels,
)
from shapely.geometry import Polygon, box

CELL_DEG = 0.0005
WEST, NORTH = -73.0, 45.6
SHAPE = (60, 60)
TRANSFORM = Affine(CELL_DEG, 0.0, WEST, 0.0, -CELL_DEG, NORTH)


def cells(row: int, col: int, rows: int, cols: int) -> Polygon:
    """Polygon whose edges follow the grid, `rows` x `cols` cells."""
    west, north = WEST + col * CELL_DEG, NORTH - row * CELL_DEG
    return box(west, north - rows * CELL_DEG, west + cols * CELL_DEG, north)


@pytest.fixture
def parcels() -> gpd.GeoDataFrame:
    """Five fields: large, 2 x 2 cells, one cell, 5 x 5, and one off the grid.

    At 45.6 N a cell is about 39 m wide and 56 m tall, so a 30 m inner buffer
    removes the outer ring of pixel centres.
    """
    return gpd.GeoDataFrame(
        {"idanpar": [1, 2, 3, 4, 5]},
        geometry=[
            cells(10, 10, 20, 20),
            cells(40, 10, 2, 2),
            cells(40, 20, 1, 1),
            cells(40, 30, 5, 5),
            cells(80, 10, 20, 20),
        ],
        crs="EPSG:4326",
    )


@pytest.mark.unit
def test_edge_pixels_are_left_out(parcels: gpd.GeoDataFrame) -> None:
    without_buffer = label_grid(shrink_parcels(parcels, 0.0), TRANSFORM, SHAPE)
    with_buffer = label_grid(shrink_parcels(parcels, 30.0), TRANSFORM, SHAPE)

    assert (without_buffer == 0).sum() == 400
    assert (with_buffer == 0).sum() == 18 * 18
    assert without_buffer[10, 15] == 0
    assert with_buffer[10, 15] == NO_PARCEL
    assert with_buffer[11, 15] == 0


@pytest.mark.unit
def test_statistics_use_usable_pixels_and_count_exclusions(
    parcels: gpd.GeoDataFrame,
) -> None:
    _, cols = np.indices(SHAPE)
    usable = np.ones(SHAPE, dtype=bool)
    usable[40:45, 30:35] = False
    usable[11, 11:21] = False
    column_index = cols.astype(float)
    feature = np.where(cols == 11, np.nan, 1.0)

    stats = parcel_statistics(
        parcels,
        TRANSFORM,
        {"col": column_index, "feature": feature},
        usable,
    )

    pure = column_index[11:29, 11:29][usable[11:29, 11:29]]
    assert list(stats.table.index) == [0]
    row = stats.table.loc[0]
    assert row["n_pixels"] == 18 * 18 - 10 == pure.size
    assert row["col_mean"] == pytest.approx(pure.mean())
    assert row["col_std"] == pytest.approx(pure.std())
    assert row["feature_mean"] == 1.0
    assert row["feature_std"] == 0.0
    assert stats.excluded == {
        "empty_after_buffer": 1,
        "outside_grid": 1,
        "too_few_pixels": 1,
        "masked": 1,
    }


@pytest.mark.unit
def test_min_pixels_drops_a_parcel_with_too_few_valid_pixels(
    parcels: gpd.GeoDataFrame,
) -> None:
    usable = np.zeros(SHAPE, dtype=bool)
    usable[11, 11:13] = True

    stats = parcel_statistics(parcels, TRANSFORM, {}, usable, min_pixels=3)

    assert stats.table.empty
    assert stats.excluded["masked"] == 2


@pytest.mark.unit
def test_parcels_without_crs_are_refused(parcels: gpd.GeoDataFrame) -> None:
    with pytest.raises(ValueError, match="CRS"):
        shrink_parcels(parcels.set_crs(None, allow_override=True), 30.0)


@pytest.mark.unit
def test_estimator_map_of_another_shape_is_refused(
    parcels: gpd.GeoDataFrame,
) -> None:
    usable = np.ones(SHAPE, dtype=bool)

    with pytest.raises(ValueError, match="do not match"):
        parcel_statistics(parcels, TRANSFORM, {"cai": np.zeros((5, 5))}, usable)

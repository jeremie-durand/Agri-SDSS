"""Per-parcel statistics from pure pixels of a reflectance window.

Parcels are shrunk by an inner buffer in their local UTM zone, so a pixel
counts only if its centre lies inside the shrunken polygon, away from the
mixed pixels on field edges. Statistics come from `numpy.bincount` over a
label grid, which stays fast for thousands of parcels.
"""

from dataclasses import dataclass, field

import geopandas as gpd
import numpy as np
import pandas as pd
from affine import Affine
from rasterio.features import rasterize
from rasterio.transform import array_bounds
from shapely.geometry import box

DEFAULT_INNER_BUFFER_M = 30.0
DEFAULT_MIN_PIXELS = 3
NO_PARCEL = -1
EXCLUSION_REASONS: tuple[str, ...] = (
    "empty_after_buffer",
    "outside_grid",
    "too_few_pixels",
    "masked",
)


@dataclass
class ParcelStatistics:
    """Statistics of the parcels kept, and counts of those left out.

    Attributes:
        table: One row per kept parcel, indexed by its row position in the
            parcel frame: `n_pixels`, then `<estimator>_mean` and
            `<estimator>_std` for each estimator.
        excluded: Parcels left out, by reason: shrunk to nothing by the
            buffer (`empty_after_buffer`), off the window grid
            (`outside_grid`), fewer pixel centres inside than the minimum
            (`too_few_pixels`), or enough centres but fewer valid non-green
            pixels than the minimum (`masked`: cloud, outside the swath or
            green canopy). The counts add up to the parcels not kept.
    """

    table: pd.DataFrame
    excluded: dict[str, int] = field(default_factory=dict)


def shrink_parcels(parcels: gpd.GeoDataFrame, inner_buffer_m: float) -> gpd.GeoSeries:
    """Shrink each parcel by `inner_buffer_m` metres, in the parcels' CRS.

    Raises:
        ValueError: The parcels have no CRS, or the buffer is negative.
    """
    if parcels.crs is None:
        raise ValueError("Parcels have no CRS")
    if inner_buffer_m < 0:
        raise ValueError(f"Inner buffer must be >= 0 m: {inner_buffer_m}")
    metric = parcels.to_crs(parcels.estimate_utm_crs())
    return metric.geometry.buffer(-inner_buffer_m).to_crs(parcels.crs)


def label_grid(
    shrunk: gpd.GeoSeries, transform: Affine, shape: tuple[int, int]
) -> np.ndarray:
    """Label each grid cell with the position of the parcel holding its centre.

    Cells outside every parcel get `NO_PARCEL`. Where shrunken parcels
    overlap, the later one wins.
    """
    shapes = [
        (geometry, position)
        for position, geometry in enumerate(shrunk)
        if geometry is not None and not geometry.is_empty
    ]
    if not shapes:
        return np.full(shape, NO_PARCEL, dtype=np.int32)
    return rasterize(
        shapes,
        out_shape=shape,
        transform=transform,
        fill=NO_PARCEL,
        all_touched=False,
        dtype="int32",
    )


def _mean_std(
    labels: np.ndarray, values: np.ndarray, n_parcels: int
) -> tuple[np.ndarray, np.ndarray]:
    """Mean and population std per label of the finite values."""
    finite = np.isfinite(values)
    labels, values = labels[finite], values[finite].astype(float)
    count = np.bincount(labels, minlength=n_parcels)
    total = np.bincount(labels, weights=values, minlength=n_parcels)
    squares = np.bincount(labels, weights=values**2, minlength=n_parcels)
    with np.errstate(divide="ignore", invalid="ignore"):
        mean = total / count
        variance = np.clip(squares / count - mean**2, 0.0, None)
    return mean, np.sqrt(variance)


def _grid_bounds(
    transform: Affine, shape: tuple[int, int]
) -> tuple[float, float, float, float]:
    """South, west, north and east edges of the grid."""
    west, south, east, north = array_bounds(shape[0], shape[1], transform)
    return south, west, north, east


def validate_inputs(
    shape: tuple[int, int],
    estimators: dict[str, np.ndarray],
    usable: np.ndarray,
    min_pixels: int,
) -> None:
    """Reject estimator maps or a mask that do not match the grid."""
    if min_pixels < 1:
        raise ValueError(f"Minimum pixel count must be >= 1: {min_pixels}")
    if usable.shape != shape:
        raise ValueError(f"Usable mask has shape {usable.shape}, grid {shape}")
    wrong = [name for name, values in estimators.items() if values.shape != shape]
    if wrong:
        raise ValueError(f"Estimator maps do not match the grid {shape}: {wrong}")


def parcel_statistics(
    parcels: gpd.GeoDataFrame,
    transform: Affine,
    estimators: dict[str, np.ndarray],
    usable: np.ndarray,
    inner_buffer_m: float = DEFAULT_INNER_BUFFER_M,
    min_pixels: int = DEFAULT_MIN_PIXELS,
) -> ParcelStatistics:
    """Statistics of every estimator over each parcel's pure pixels.

    Args:
        parcels: Parcel polygons, in the CRS of the grid (EPSG:4326).
        transform: Affine transform of the grid.
        estimators: Per-pixel maps by name, each of the grid's shape. A NaN
            value is left out of that estimator only (for example a band
            position where the pixel has no feature).
        usable: Valid, non-green pixels, of the grid's shape.
        inner_buffer_m: Inward buffer before labelling, in metres.
        min_pixels: Fewest usable pixels for a parcel to be kept.

    Raises:
        ValueError: The inputs do not match the grid, or see
            `shrink_parcels`.
    """
    shape = usable.shape
    validate_inputs(shape, estimators, usable, min_pixels)
    shrunk = shrink_parcels(parcels, inner_buffer_m)
    labels = label_grid(shrunk, transform, shape)
    n_parcels = len(parcels)
    inside = labels != NO_PARCEL
    centres = np.bincount(labels[inside], minlength=n_parcels)
    kept_pixels = inside & usable
    n_pixels = np.bincount(labels[kept_pixels], minlength=n_parcels)
    empty = (shrunk.is_empty | shrunk.isna()).to_numpy()
    south, west, north, east = _grid_bounds(transform, shape)
    outside = ~empty & ~shrunk.intersects(box(west, south, east, north)).to_numpy()
    keep = n_pixels >= min_pixels
    columns: dict[str, np.ndarray] = {"n_pixels": n_pixels}
    for name, values in estimators.items():
        mean, std = _mean_std(labels[kept_pixels], values[kept_pixels], n_parcels)
        columns[f"{name}_mean"], columns[f"{name}_std"] = mean, std
    table = pd.DataFrame(columns).loc[keep]
    excluded = {
        "empty_after_buffer": int(empty.sum()),
        "outside_grid": int(outside.sum()),
        "too_few_pixels": int((~empty & ~outside & (centres < min_pixels)).sum()),
        "masked": int((~keep & (centres >= min_pixels)).sum()),
    }
    return ParcelStatistics(table=table, excluded=excluded)

"""Read an orthorectified, quality-masked reflectance window from an EMIT scene.

EMIT L2A files store reflectance in sensor geometry (downtrack × crosstrack ×
bands). The `location/glt_x` and `location/glt_y` lookup tables map each cell
of a regular EPSG:4326 grid to a sensor pixel (1-based, 0 = no pixel). Only
the sensor rows and columns that the requested window needs are read.
"""

import logging
import math
from dataclasses import dataclass
from pathlib import Path

import h5py
import numpy as np
from affine import Affine

logger = logging.getLogger(__name__)

BBox = tuple[float, float, float, float]
FILL_THRESHOLD = -9000.0
CLOUD_FLAG_BANDS: frozenset[str] = frozenset(
    {"Cloud Flag", "Cirrus Flag", "Dilated Cloud Flag", "SpecTf-Cloud Flag"}
)


@dataclass(frozen=True)
class GridWindow:
    """Rows and columns of the orthorectified grid covering a bbox."""

    row_start: int
    row_stop: int
    col_start: int
    col_stop: int


@dataclass
class ReflectanceWindow:
    """Reflectance on a regular EPSG:4326 grid around a set of parcels.

    Attributes:
        cube: Reflectance, shape (rows, cols, bands); NaN where no clear
            sensor pixel exists.
        wavelengths: Band centres in nm, for the kept (good) bands.
        fwhm: Band full width at half maximum in nm, for the kept bands.
        transform: Affine transform of the window grid (EPSG:4326).
        cloudy_pixels: Number of grid cells masked as cloud.
    """

    cube: np.ndarray
    wavelengths: np.ndarray
    fwhm: np.ndarray
    transform: Affine
    cloudy_pixels: int


def _geotransform(handle: h5py.File) -> tuple[float, float, float, float]:
    x0, dx, _, y0, _, dy = np.asarray(handle.attrs["geotransform"], dtype=float)
    return x0, dx, y0, dy


def grid_window(
    bbox: BBox, geotransform: tuple[float, float, float, float], shape: tuple[int, int]
) -> GridWindow | None:
    """Return the grid rows and columns covering `bbox`, or None if disjoint."""
    west, south, east, north = bbox
    x0, dx, y0, dy = geotransform
    rows, cols = shape
    col_start = max(math.floor((west - x0) / dx), 0)
    col_stop = min(math.ceil((east - x0) / dx), cols)
    row_start = max(math.floor((north - y0) / dy), 0)
    row_stop = min(math.ceil((south - y0) / dy), rows)
    if col_start >= col_stop or row_start >= row_stop:
        return None
    return GridWindow(row_start, row_stop, col_start, col_stop)


def _sensor_index(
    handle: h5py.File, window: GridWindow
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """Return the valid-cell mask and 0-based sensor rows and columns."""
    rows = slice(window.row_start, window.row_stop)
    cols = slice(window.col_start, window.col_stop)
    glt_x = handle["location/glt_x"][rows, cols]
    glt_y = handle["location/glt_y"][rows, cols]
    valid = (glt_x > 0) & (glt_y > 0)
    if not valid.any():
        return None
    return valid, glt_y - 1, glt_x - 1


def _scatter(
    source: np.ndarray,
    valid: np.ndarray,
    sensor_rows: np.ndarray,
    sensor_cols: np.ndarray,
    origin: tuple[int, int],
) -> np.ndarray:
    """Place sensor pixels read from a slab onto the window grid."""
    out = np.full((*valid.shape, source.shape[-1]), np.nan, dtype=np.float32)
    out[valid] = source[
        sensor_rows[valid] - origin[0], sensor_cols[valid] - origin[1], :
    ]
    return out


def _read_slab(
    dataset: h5py.Dataset,
    sensor_rows: np.ndarray,
    sensor_cols: np.ndarray,
    valid: np.ndarray,
    bands: np.ndarray,
) -> tuple[np.ndarray, tuple[int, int]]:
    row_min, row_max = sensor_rows[valid].min(), sensor_rows[valid].max()
    col_min, col_max = sensor_cols[valid].min(), sensor_cols[valid].max()
    slab = dataset[row_min : row_max + 1, col_min : col_max + 1, bands]
    return slab, (int(row_min), int(col_min))


def _cloud_flag_indices(mask_handle: h5py.File, mask_name: str) -> np.ndarray:
    """Return the band indices of every cloud flag, in increasing order.

    Raises:
        ValueError: The mask file lacks one of the expected cloud flags.
    """
    names = [
        name.decode() if isinstance(name, bytes) else str(name)
        for name in mask_handle["sensor_band_parameters/mask_bands"][:]
    ]
    missing = sorted(CLOUD_FLAG_BANDS - set(names))
    if missing:
        raise ValueError(f"Mask file {mask_name} lacks cloud flag bands: {missing}")
    return np.array(
        [i for i, name in enumerate(names) if name in CLOUD_FLAG_BANDS], dtype=int
    )


def _cloud_mask(
    mask_path: Path,
    valid: np.ndarray,
    sensor_rows: np.ndarray,
    sensor_cols: np.ndarray,
) -> np.ndarray:
    """Return True where any cloud flag is set on the window grid."""
    with h5py.File(mask_path, "r") as handle:
        flags = _cloud_flag_indices(handle, mask_path.name)
        slab, origin = _read_slab(
            handle["mask"], sensor_rows, sensor_cols, valid, flags
        )
    on_grid = _scatter(slab, valid, sensor_rows, sensor_cols, origin)
    return np.nan_to_num(on_grid, nan=0.0).max(axis=-1) >= 1


def read_window(
    reflectance_path: Path, mask_path: Path, bbox: BBox
) -> ReflectanceWindow | None:
    """Read the orthorectified, masked reflectance covering `bbox`.

    Args:
        reflectance_path: EMIT L2A RFL NetCDF file.
        mask_path: Matching EMIT L2A MASK NetCDF file.
        bbox: (west, south, east, north) in EPSG:4326.

    Returns:
        The window, or None when the bbox misses the scene footprint.
    """
    with h5py.File(reflectance_path, "r") as handle:
        x0, dx, y0, dy = _geotransform(handle)
        window = grid_window(bbox, (x0, dx, y0, dy), handle["location/glt_x"].shape)
        index = _sensor_index(handle, window) if window is not None else None
        if window is None or index is None:
            logger.info(
                "Bbox %s misses the footprint of %s", bbox, reflectance_path.name
            )
            return None
        valid, sensor_rows, sensor_cols = index
        good = handle["sensor_band_parameters/good_wavelengths"][:] == 1
        bands = np.flatnonzero(good)
        wavelengths = handle["sensor_band_parameters/wavelengths"][:][good]
        fwhm = handle["sensor_band_parameters/fwhm"][:][good]
        slab, origin = _read_slab(
            handle["reflectance"], sensor_rows, sensor_cols, valid, bands
        )
    cube = _scatter(slab, valid, sensor_rows, sensor_cols, origin)
    cube[cube < FILL_THRESHOLD] = np.nan
    cloudy = _cloud_mask(mask_path, valid, sensor_rows, sensor_cols)
    cube[cloudy] = np.nan
    transform = Affine(
        dx, 0.0, x0 + window.col_start * dx, 0.0, dy, y0 + window.row_start * dy
    )
    return ReflectanceWindow(
        cube=cube,
        wavelengths=np.asarray(wavelengths, dtype=np.float32),
        fwhm=np.asarray(fwhm, dtype=np.float32),
        transform=transform,
        cloudy_pixels=int(cloudy.sum()),
    )

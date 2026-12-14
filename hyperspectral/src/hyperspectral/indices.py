"""Narrowband spectral indices on reflectance cubes.

Every function takes reflectance with bands on the last axis and the band
centres in nm, and propagates NaN pixels.
"""

import numpy as np

MAX_BAND_OFFSET_NM = 20.0
GREEN_MNDVI705_THRESHOLD = 0.3
CAI_WAVELENGTHS_NM: tuple[float, float, float] = (2031.0, 2101.0, 2211.0)


def nearest_band(
    wavelengths: np.ndarray, target_nm: float, max_offset_nm: float = MAX_BAND_OFFSET_NM
) -> int:
    """Return the index of the band whose centre is nearest `target_nm`.

    Raises:
        ValueError: No band lies within `max_offset_nm` of the target, for
            example because the product dropped it as unusable.
    """
    offsets = np.abs(np.asarray(wavelengths, dtype=float) - target_nm)
    index = int(np.argmin(offsets))
    if offsets[index] > max_offset_nm:
        raise ValueError(
            f"No band within {max_offset_nm} nm of {target_nm} nm "
            f"(nearest: {wavelengths[index]} nm)"
        )
    return index


def check_band_axis(cube: np.ndarray, wavelengths: np.ndarray) -> None:
    """Raise ValueError unless the cube's last axis matches the band centres."""
    if np.shape(cube)[-1] != len(wavelengths):
        raise ValueError(
            f"Cube has {np.shape(cube)[-1]} bands, wavelengths has {len(wavelengths)}"
        )


def band(cube: np.ndarray, wavelengths: np.ndarray, target_nm: float) -> np.ndarray:
    """Return reflectance at the band nearest `target_nm`.

    Raises:
        ValueError: The cube's band axis does not match `wavelengths`, or no
            band lies near the target.
    """
    check_band_axis(cube, wavelengths)
    return cube[..., nearest_band(wavelengths, target_nm)]


def mndvi705(cube: np.ndarray, wavelengths: np.ndarray) -> np.ndarray:
    """Modified red-edge NDVI (Sims & Gamon 2002).

    mNDVI705 = (R750 - R705) / (R750 + R705 - 2 * R445); NaN where the
    denominator is zero.
    """
    r445, r705, r750 = (band(cube, wavelengths, nm) for nm in (445.0, 705.0, 750.0))
    denominator = r750 + r705 - 2.0 * r445
    with np.errstate(divide="ignore", invalid="ignore"):
        index = (r750 - r705) / denominator
    return np.where(denominator == 0, np.nan, index)


def cai(cube: np.ndarray, wavelengths: np.ndarray) -> np.ndarray:
    """Cellulose Absorption Index (Daughtry 2001).

    CAI = 100 * (0.5 * (R2031 + R2211) - R2101); positive where cellulose and
    lignin absorb near 2101 nm.
    """
    r2031, r2101, r2211 = (band(cube, wavelengths, nm) for nm in CAI_WAVELENGTHS_NM)
    return 100.0 * (0.5 * (r2031 + r2211) - r2101)


def green_vegetation(
    mndvi: np.ndarray, threshold: float = GREEN_MNDVI705_THRESHOLD
) -> np.ndarray:
    """Flag pixels whose mNDVI705 exceeds `threshold`; NaN pixels are not flagged."""
    return np.nan_to_num(mndvi, nan=-np.inf) > threshold

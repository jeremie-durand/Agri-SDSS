"""Continuum removal, absorption band parameters and Spectral Feature Fitting.

The cellulose and lignin absorption near 2101 nm is analysed between the
2031 nm and 2211 nm shoulders, the same wavelengths as the CAI. Functions
take reflectance or its continuum-removed form, with bands on the last axis,
and return NaN for a pixel with any NaN in the window.
"""

from dataclasses import dataclass

import numpy as np
from hyperspectral.indices import check_band_axis, nearest_band

LEFT_SHOULDER_NM = 2031.0
RIGHT_SHOULDER_NM = 2211.0
MIN_FEATURE_DEPTH = 0.005


@dataclass
class ContinuumRemoved:
    """Continuum-removed reflectance over an absorption window.

    Attributes:
        values: Reflectance divided by the straight-line continuum, shape
            (..., window bands); 1 on the continuum, below 1 in absorption.
        wavelengths: Band centres of the window in nm.
    """

    values: np.ndarray
    wavelengths: np.ndarray


@dataclass
class BandParameters:
    """Absorption band parameters (Horgan et al. 2014), one value per pixel."""

    min_nm: np.ndarray
    depth: np.ndarray
    area: np.ndarray
    asymmetry: np.ndarray


@dataclass
class FeatureFit:
    """Spectral Feature Fitting result, one value per pixel."""

    scale: np.ndarray
    rms: np.ndarray


def remove_continuum(
    cube: np.ndarray,
    wavelengths: np.ndarray,
    left_nm: float = LEFT_SHOULDER_NM,
    right_nm: float = RIGHT_SHOULDER_NM,
) -> ContinuumRemoved:
    """Divide reflectance by the straight line joining the two shoulders.

    Raises:
        ValueError: The shoulders are not in increasing order.
    """
    check_band_axis(cube, wavelengths)
    left = nearest_band(wavelengths, left_nm)
    right = nearest_band(wavelengths, right_nm)
    if left >= right:
        raise ValueError(f"Left shoulder {left_nm} nm must be below {right_nm} nm")
    window_nm = np.asarray(wavelengths[left : right + 1], dtype=float)
    window = np.asarray(cube[..., left : right + 1], dtype=float)
    fraction = (window_nm - window_nm[0]) / (window_nm[-1] - window_nm[0])
    continuum = window[..., :1] + (window[..., -1:] - window[..., :1]) * fraction
    with np.errstate(divide="ignore", invalid="ignore"):
        values = window / continuum
    values = np.where(continuum > 0, values, np.nan)
    return ContinuumRemoved(values=values, wavelengths=window_nm)


def _segment_areas(absorption: np.ndarray, window_nm: np.ndarray) -> np.ndarray:
    """Trapezoid area of each band-to-band segment, shape (pixels, bands - 1)."""
    return 0.5 * (absorption[:, :-1] + absorption[:, 1:]) * np.diff(window_nm)


def _vertex_offset(safe: np.ndarray, minimum: np.ndarray) -> np.ndarray:
    """Return the parabola vertex offset from the lowest band, in band steps.

    The parabola runs through the lowest band and its two neighbours, assumed
    evenly spaced; the offset lies within ±0.5. A minimum on a window edge has
    no neighbour on one side and keeps offset 0.
    """
    inner = np.clip(minimum, 1, safe.shape[1] - 2)
    rows = np.arange(len(safe))
    before, at, after = (safe[rows, inner + step] for step in (-1, 0, 1))
    curvature = before - 2.0 * at + after
    with np.errstate(divide="ignore", invalid="ignore"):
        offset = np.where(curvature > 0, 0.5 * (before - after) / curvature, 0.0)
    return np.where(inner == minimum, offset, 0.0)


def _left_area(
    segments: np.ndarray, minimum: np.ndarray, offset: np.ndarray
) -> np.ndarray:
    """Return the absorption area left of the refined minimum.

    The area up to the lowest band is moved by the fraction `offset` of the
    segment on the side the vertex lies.
    """
    rows = np.arange(len(segments))
    cumulative = np.concatenate([np.zeros((len(segments), 1)), segments.cumsum(1)], 1)
    up_to_band = cumulative[rows, minimum]
    right_segment = segments[rows, np.minimum(minimum, segments.shape[1] - 1)]
    left_segment = segments[rows, np.maximum(minimum - 1, 0)]
    return up_to_band + np.where(
        offset > 0, offset * right_segment, offset * left_segment
    )


def band_parameters(removed: ContinuumRemoved) -> BandParameters:
    """Minimum position, depth, area and asymmetry of the absorption.

    The minimum position is refined below the band step by a parabola through
    the lowest band and its two neighbours. Asymmetry is (right area - left
    area) / total area, split at that refined position, on the absorption
    clipped at zero. Position and asymmetry are NaN when the depth is below
    `MIN_FEATURE_DEPTH`, where the minimum is noise rather than a feature.
    """
    shape = removed.values.shape[:-1]
    window_nm = removed.wavelengths
    values = removed.values.reshape(-1, removed.values.shape[-1])
    valid = ~np.isnan(values).any(axis=1)
    safe = np.where(valid[:, None], values, 1.0)
    minimum = np.argmin(safe, axis=1)
    absorption = 1.0 - safe
    area = _segment_areas(absorption, window_nm).sum(axis=1)
    segments = _segment_areas(np.clip(absorption, 0.0, None), window_nm)
    offset = _vertex_offset(safe, minimum)
    left_area = _left_area(segments, minimum, offset)
    total = segments.sum(axis=1)
    depth = 1.0 - safe[np.arange(len(safe)), minimum]
    has_feature = depth >= MIN_FEATURE_DEPTH
    with np.errstate(divide="ignore", invalid="ignore"):
        asymmetry = np.where(has_feature, (total - 2.0 * left_area) / total, np.nan)
    step_nm = np.gradient(window_nm)[minimum]
    min_nm = np.where(has_feature, window_nm[minimum] + offset * step_nm, np.nan)

    def finish(array: np.ndarray) -> np.ndarray:
        return np.where(valid, array, np.nan).reshape(shape)

    return BandParameters(
        min_nm=finish(min_nm),
        depth=finish(depth),
        area=finish(area),
        asymmetry=finish(asymmetry),
    )


def feature_fit(removed: ContinuumRemoved, reference: np.ndarray) -> FeatureFit:
    """Fit each pixel's absorption to a reference absorption (SFF).

    Least squares of D_pixel = k * D_reference + c over the window, with
    D = 1 - continuum-removed reflectance. The scale k indicates abundance and
    the RMS error measures how well the shapes match.

    Args:
        removed: Continuum-removed pixels.
        reference: Continuum-removed reference spectrum over the same window.

    Raises:
        ValueError: The reference has another length, non-finite values or no
            absorption.
    """
    reference_depth = 1.0 - np.asarray(reference, dtype=float)
    if not np.isfinite(reference_depth).all():
        raise ValueError("Reference spectrum has non-finite values")
    if reference_depth.shape != removed.values.shape[-1:]:
        raise ValueError(
            f"Reference has {reference_depth.size} bands, window has "
            f"{removed.values.shape[-1]}"
        )
    centred_reference = reference_depth - reference_depth.mean()
    variance = float((centred_reference**2).sum())
    if variance == 0.0:
        raise ValueError("Reference spectrum has no absorption feature")
    depth = 1.0 - removed.values
    centred = depth - depth.mean(axis=-1, keepdims=True)
    scale = (centred * centred_reference).sum(axis=-1) / variance
    residual = centred - scale[..., None] * centred_reference
    rms = np.sqrt((residual**2).mean(axis=-1))
    return FeatureFit(scale=scale, rms=rms)

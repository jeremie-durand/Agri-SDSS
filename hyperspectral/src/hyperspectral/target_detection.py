"""Matched filter score for the residue target.

MF(x) = (x - mu)^T C^-1 (t - mu) / ((t - mu)^T C^-1 (t - mu)), with mu and C
the mean and covariance of the background pixels in MNF space, where C is
well conditioned. The target scores 1 and the background mean 0.
"""

from dataclasses import dataclass

import numpy as np
from hyperspectral.reference_library import RESIDUE, ReferenceLibrary
from hyperspectral.unmixing import EndmemberLabels, Mnf

DEFAULT_RESIDUE_REFERENCE = "Grass_Golden_Dry_GDS480"
MIN_TARGET_DISTANCE = 1e-12
MF_COMPONENTS = 12


@dataclass
class Target:
    """Target spectrum and where it comes from (endmember or library ID)."""

    spectrum: np.ndarray
    source: str


def select_target(
    endmembers: np.ndarray,
    labels: EndmemberLabels,
    library: ReferenceLibrary,
    fallback: str = DEFAULT_RESIDUE_REFERENCE,
) -> Target:
    """Pick the residue endmember nearest its reference, or a library residue.

    The library spectrum `fallback`, dry grass as the proxy closest to cereal
    straw, is used when no endmember is labelled residue.

    Raises:
        ValueError: The fallback is not a residue spectrum of the library.
    """
    if labels.residue:
        best = min(labels.residue, key=lambda i: labels.angles[i])
        return Target(spectrum=np.asarray(endmembers[best]), source=f"endmember {best}")
    for spectrum, name, cls in zip(
        library.spectra, library.names, library.classes, strict=True
    ):
        if name == fallback and cls == RESIDUE:
            return Target(spectrum=spectrum, source=name)
    raise ValueError(f"Library has no residue spectrum {fallback!r}")


def matched_filter(
    pixels: np.ndarray,
    background: np.ndarray,
    target: np.ndarray,
    transform: Mnf,
    n_components: int | None = None,
) -> np.ndarray:
    """Matched filter score of each pixel for the target spectrum.

    Args:
        pixels: Reflectance, shape (..., bands); a pixel with any NaN band
            scores NaN.
        background: NaN-free reflectance of the background pixels (valid
            non-green), shape (pixels, bands).
        target: Target reflectance, shape (bands,).
        transform: MNF transform fitted on the scene.
        n_components: MNF components used; the transform's selection by
            default.

    Raises:
        ValueError: The background or target has a non-finite value, the
            background has fewer pixels than components, or the target's
            squared Mahalanobis distance to the background mean is below
            `MIN_TARGET_DISTANCE`.
    """
    if not np.isfinite(background).all():
        raise ValueError("Background pixels must be finite: leave out NaN pixels")
    if not np.isfinite(target).all():
        raise ValueError("Target spectrum must be finite")
    background_scores = transform.transform(background, n_components)
    if len(background_scores) <= background_scores.shape[1]:
        raise ValueError(
            f"Matched filter needs more than {background_scores.shape[1]} "
            f"background pixels, got {len(background_scores)}"
        )
    mean = background_scores.mean(axis=0)
    covariance = np.atleast_2d(np.cov(background_scores, rowvar=False))
    offset = transform.transform(target, n_components) - mean
    weights = np.linalg.solve(covariance, offset)
    norm = float(offset @ weights)
    if norm < MIN_TARGET_DISTANCE:
        raise ValueError("Target is indistinguishable from the background mean")
    return (transform.transform(pixels, n_components) - mean) @ (weights / norm)

"""Every residue estimator over one reflectance window.

Basic estimators (CAI, band parameters, SFF) work pixel by pixel; advanced
ones (FCLS fraction, matched filter) need the scene's MNF transform and VCA
endmembers, fitted on its valid non-green pixels.
"""

from dataclasses import dataclass, field

import numpy as np
from hyperspectral.absorption import band_parameters, feature_fit, remove_continuum
from hyperspectral.indices import (
    GREEN_MNDVI705_THRESHOLD,
    cai,
    green_vegetation,
    mndvi705,
)
from hyperspectral.reference_library import ReferenceLibrary
from hyperspectral.target_detection import (
    DEFAULT_RESIDUE_REFERENCE,
    MF_COMPONENTS,
    matched_filter,
    select_target,
)
from hyperspectral.unmixing import (
    DEFAULT_ENDMEMBERS,
    MAX_LABEL_ANGLE_RAD,
    EndmemberLabels,
    Mnf,
    fcls,
    label_endmembers,
    mnf,
    residue_fraction,
    vca,
)

ESTIMATORS: tuple[str, ...] = (
    "cai",
    "band_depth",
    "band_area",
    "band_min_nm",
    "band_asymmetry",
    "sff_scale",
    "sff_rms",
    "residue_fraction",
    "mf_score",
)


class InsufficientPixelsError(ValueError):
    """A window has too few valid non-green pixels to fit MNF and VCA."""


@dataclass
class AnalysisSettings:
    """Tunable thresholds of the scene analysis."""

    green_threshold: float = GREEN_MNDVI705_THRESHOLD
    n_endmembers: int = DEFAULT_ENDMEMBERS
    max_angle: float = MAX_LABEL_ANGLE_RAD
    sff_reference: str = DEFAULT_RESIDUE_REFERENCE
    mf_components: int = MF_COMPONENTS


@dataclass
class SceneEstimates:
    """Per-pixel estimator maps of one window.

    Attributes:
        maps: One (rows, columns) map per name of `ESTIMATORS`; NaN where a
            pixel is invalid, and for advanced estimators where it is green.
        usable: Valid, non-green pixels.
        endmembers: Endmember reflectance, shape (endmembers, bands).
        labels: Library labels of the scene's endmembers.
        n_components: MNF components kept.
        notes: Lines for the run report (unknown endmembers, no residue).
    """

    maps: dict[str, np.ndarray]
    usable: np.ndarray
    endmembers: np.ndarray
    labels: EndmemberLabels
    n_components: int
    notes: list[str] = field(default_factory=list)


def library_spectrum(library: ReferenceLibrary, name: str) -> np.ndarray:
    """Return one reference spectrum by library ID.

    Raises:
        ValueError: The library has no spectrum of that name.
    """
    if name not in library.names:
        raise ValueError(f"Library has no spectrum {name!r}")
    return library.spectra[library.names.index(name)]


def basic_estimates(
    cube: np.ndarray,
    wavelengths: np.ndarray,
    library: ReferenceLibrary,
    sff_reference: str = DEFAULT_RESIDUE_REFERENCE,
) -> dict[str, np.ndarray]:
    """CAI, band parameters and SFF maps of a cube."""
    removed = remove_continuum(cube, wavelengths)
    reference = remove_continuum(
        library_spectrum(library, sff_reference)[None, :], wavelengths
    ).values[0]
    params = band_parameters(removed)
    fit = feature_fit(removed, reference)
    return {
        "cai": cai(cube, wavelengths),
        "band_depth": params.depth,
        "band_area": params.area,
        "band_min_nm": params.min_nm,
        "band_asymmetry": params.asymmetry,
        "sff_scale": fit.scale,
        "sff_rms": fit.rms,
    }


def _scatter(usable: np.ndarray, values: np.ndarray) -> np.ndarray:
    full = np.full(usable.shape, np.nan)
    full[usable] = values
    return full


def extract_endmembers(
    pixels: np.ndarray, transform: Mnf, n_endmembers: int
) -> np.ndarray:
    """Return the VCA endmembers of `pixels`, in reflectance.

    VCA runs on the MNF scores, widened to `n_endmembers - 1` components
    when the transform keeps fewer, since VCA needs that many.

    Args:
        pixels: Reflectance, shape (pixels, bands).
        transform: MNF fitted on the same scene.
        n_endmembers: Endmember count.

    Returns:
        Endmember spectra, shape (n_endmembers, bands).
    """
    count = max(transform.n_components, n_endmembers - 1)
    indices = vca(transform.transform(pixels, count), n_endmembers)
    return np.asarray(pixels[indices], dtype=float)


def analyse_window(
    cube: np.ndarray,
    wavelengths: np.ndarray,
    library: ReferenceLibrary,
    settings: AnalysisSettings | None = None,
) -> SceneEstimates:
    """Compute every estimator map of a reflectance window.

    Args:
        cube: Reflectance, shape (rows, columns, bands); NaN where invalid.
        wavelengths: Band centres in nm.
        library: Reference spectra aligned to the same bands.
        settings: Thresholds; the module defaults when omitted.

    Raises:
        InsufficientPixelsError: Too few valid non-green pixels, or too few
            neighbouring pairs of them, for MNF and VCA (a cloudy or green
            window).
    """
    settings = settings if settings is not None else AnalysisSettings()
    green = green_vegetation(mndvi705(cube, wavelengths), settings.green_threshold)
    usable = np.isfinite(cube).all(axis=-1) & ~green
    n_usable = int(usable.sum())
    if n_usable <= max(cube.shape[-1], settings.n_endmembers):
        raise InsufficientPixelsError(
            f"too few valid non-green pixels: {n_usable} for {cube.shape[-1]} bands"
        )
    maps = basic_estimates(cube, wavelengths, library, settings.sff_reference)
    try:
        transform = mnf(cube, mask=usable)
    except np.linalg.LinAlgError:
        raise
    except ValueError as exc:
        raise InsufficientPixelsError(str(exc)) from exc
    pixels = cube[usable]
    endmembers = extract_endmembers(pixels, transform, settings.n_endmembers)
    labels = label_endmembers(endmembers, library, settings.max_angle)
    if labels.residue:
        fractions = residue_fraction(fcls(pixels, endmembers), labels)
        maps["residue_fraction"] = _scatter(usable, fractions)
    else:
        maps["residue_fraction"] = np.full(usable.shape, np.nan)
    target = select_target(endmembers, labels, library)
    scores = matched_filter(
        pixels, pixels, target.spectrum, transform, settings.mf_components
    )
    maps["mf_score"] = _scatter(usable, scores)
    notes = [*labels.report(), f"matched filter target: {target.source}"]
    return SceneEstimates(
        maps=maps,
        usable=usable,
        endmembers=endmembers,
        labels=labels,
        n_components=transform.n_components,
        notes=notes,
    )

"""USGS splib07 reference spectra resampled to the EMIT bands.

`scripts/build_usgs_reference.py` writes the committed CSV; this module
resamples spectra and loads that CSV aligned to a scene's kept bands.
"""

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

LIBRARY_CSV = Path(__file__).parent / "resources" / "usgs_splib07_emit.csv"
RESIDUE = "residue"
CLASSES: tuple[str, ...] = (RESIDUE, "soil", "green")
FWHM_TO_SIGMA = 1.0 / (2.0 * np.sqrt(2.0 * np.log(2.0)))
MIN_RESPONSE_COVERAGE = 0.5
BAND_MATCH_TOLERANCE_NM = 0.5
DENSE_STEP_NM = 1.0
MAX_GAP_NM = 80.0


@dataclass
class ReferenceLibrary:
    """Reference spectra aligned to a set of bands.

    Attributes:
        spectra: Reflectance, shape (spectra, bands).
        names: USGS library ID of each spectrum.
        classes: Class of each spectrum, one of `CLASSES`.
        wavelengths: Band centres in nm.
    """

    spectra: np.ndarray
    names: list[str]
    classes: list[str]
    wavelengths: np.ndarray

    def of_class(self, name: str) -> np.ndarray:
        """Return the spectra of one class, shape (spectra, bands).

        Raises:
            ValueError: The library has no spectrum of that class.
        """
        rows = [i for i, cls in enumerate(self.classes) if cls == name]
        if not rows:
            raise ValueError(f"No reference spectrum of class {name!r}")
        return self.spectra[rows]


def densify(
    source_nm: np.ndarray,
    source_values: np.ndarray,
    step_nm: float = DENSE_STEP_NM,
    max_gap_nm: float = MAX_GAP_NM,
) -> tuple[np.ndarray, np.ndarray]:
    """Interpolate a spectrum linearly onto a regular grid.

    Library spectra are sampled more coarsely than the EMIT FWHM in places
    and have channels removed as noisy. The grid spans the valid samples;
    a grid point between two valid samples farther apart than `max_gap_nm`
    stays NaN, while a grid point on a measured sample keeps its value.

    Raises:
        ValueError: The spectrum has fewer than two valid samples.
    """
    source_nm = np.asarray(source_nm, dtype=float)
    valid = np.isfinite(source_values)
    known_nm = source_nm[valid]
    if known_nm.size < 2:
        raise ValueError("Spectrum has fewer than two valid samples")
    order = np.argsort(known_nm)
    known_nm, known_values = known_nm[order], np.asarray(source_values)[valid][order]
    grid = np.arange(np.ceil(known_nm[0]), np.floor(known_nm[-1]) + step_nm, step_nm)
    values = np.interp(grid, known_nm, known_values)
    upper = np.clip(np.searchsorted(known_nm, grid), 1, known_nm.size - 1)
    gap = known_nm[upper] - known_nm[upper - 1]
    measured = np.isclose(grid[:, None], known_nm[None, :], atol=1e-6).any(axis=1)
    return grid, np.where((gap > max_gap_nm) & ~measured, np.nan, values)


def resample_gaussian(
    source_nm: np.ndarray,
    source_values: np.ndarray,
    centres_nm: np.ndarray,
    fwhm_nm: np.ndarray,
) -> np.ndarray:
    """Resample a spectrum to bands with Gaussian spectral responses.

    Each band is the response-weighted mean of the source samples, which
    must be in ascending wavelength order. A band whose response falls less
    than `MIN_RESPONSE_COVERAGE` on valid samples (relative to full
    coverage) is NaN, so gaps in the source never become made-up values.

    Raises:
        ValueError: The source arrays differ in length.
    """
    source_nm = np.asarray(source_nm, dtype=float)
    source_values = np.asarray(source_values, dtype=float)
    if source_nm.shape != source_values.shape:
        raise ValueError(
            f"Source has {source_nm.size} wavelengths and {source_values.size} values"
        )
    sigma = np.asarray(fwhm_nm, dtype=float)[:, None] * FWHM_TO_SIGMA
    centres = np.asarray(centres_nm, dtype=float)[:, None]
    response = np.exp(-0.5 * ((source_nm[None, :] - centres) / sigma) ** 2)
    step_nm = np.gradient(source_nm)
    valid = np.isfinite(source_values)
    weights = response * step_nm * valid
    covered = weights.sum(axis=1)
    full = sigma[:, 0] * np.sqrt(2.0 * np.pi)
    values = np.where(valid, source_values, 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        resampled = (weights * values).sum(axis=1) / covered
    return np.where(covered >= MIN_RESPONSE_COVERAGE * full, resampled, np.nan)


def _split_column(column: str) -> tuple[str, str]:
    cls, _, name = column.partition(":")
    if cls not in CLASSES or not name:
        raise ValueError(f"Library column {column!r} is not '<class>:<library id>'")
    return cls, name


def validate_columns(columns: list[str]) -> list[str]:
    """Return the spectrum columns of a library CSV header.

    Raises:
        ValueError: A band column is missing, there is no spectrum column, a
            spectrum column is duplicated (pandas suffixes it with ``.1``), or
            one is not ``<class>:<library id>``.
    """
    missing = [c for c in ("wavelength_nm", "fwhm_nm") if c not in columns]
    if missing:
        raise ValueError(f"Library CSV lacks columns {missing}")
    spectra = [c for c in columns if c not in ("wavelength_nm", "fwhm_nm")]
    if not spectra:
        raise ValueError("Library CSV has no spectrum column")
    duplicated = [c for c in spectra if c.rpartition(".")[0] in spectra]
    if duplicated:
        raise ValueError(f"Library CSV repeats spectrum columns: {duplicated}")
    for column in spectra:
        _split_column(column)
    return spectra


def load_reference_library(
    wavelengths: np.ndarray, path: Path = LIBRARY_CSV
) -> ReferenceLibrary:
    """Load the reference spectra at the given band centres.

    Args:
        wavelengths: Band centres of the scene's kept bands, in nm.
        path: Library CSV with `wavelength_nm`, `fwhm_nm` and one
            `<class>:<library id>` column per spectrum.

    Raises:
        ValueError: The header is malformed (see `validate_columns`), a band
            has no library row within `BAND_MATCH_TOLERANCE_NM`, or a matched
            band has a missing value.
    """
    table = pd.read_csv(path, comment="#")
    columns = validate_columns(list(table.columns))
    library_nm = table["wavelength_nm"].to_numpy(dtype=float)
    offsets = np.abs(library_nm[None, :] - np.asarray(wavelengths)[:, None])
    rows = offsets.argmin(axis=1)
    unmatched = offsets[np.arange(len(rows)), rows] > BAND_MATCH_TOLERANCE_NM
    if unmatched.any():
        raise ValueError(
            f"No library band for {np.asarray(wavelengths)[unmatched][:5]} nm"
        )
    classes, names = zip(*(_split_column(c) for c in columns), strict=True)
    spectra = table[columns].to_numpy(dtype=float)[rows].T
    incomplete = [c for c, row in zip(columns, spectra) if not np.isfinite(row).all()]
    if incomplete:
        raise ValueError(
            f"Library has missing values at the requested bands: {incomplete}"
        )
    return ReferenceLibrary(
        spectra=spectra,
        names=list(names),
        classes=list(classes),
        wavelengths=library_nm[rows],
    )

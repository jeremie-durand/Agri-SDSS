"""Synthetic spectra shared by the analysis tests."""

from collections.abc import Callable

import numpy as np
import pytest

EMIT_LIKE_STEP_NM = 7.4

SpectrumFactory = Callable[..., np.ndarray]


@pytest.fixture
def wavelengths() -> np.ndarray:
    """Band centres from 381 to ~2493 nm at an EMIT-like 7.4 nm step."""
    return np.arange(381.0, 2500.0, EMIT_LIKE_STEP_NM)


@pytest.fixture
def make_spectrum(wavelengths: np.ndarray) -> SpectrumFactory:
    """Build a linear baseline with an optional Gaussian absorption.

    The absorption multiplies the baseline by (1 - depth * gaussian), so the
    continuum-removed depth at the centre equals `depth` when the shoulders
    sit on the baseline.
    """

    def factory(
        depth: float = 0.0,
        center_nm: float = 2101.0,
        sigma_nm: float = 25.0,
        base: float = 0.2,
        slope_per_nm: float = 5e-5,
    ) -> np.ndarray:
        baseline = base + slope_per_nm * (wavelengths - wavelengths[0])
        dip = depth * np.exp(-0.5 * ((wavelengths - center_nm) / sigma_nm) ** 2)
        return baseline * (1.0 - dip)

    return factory


@pytest.fixture
def green_spectrum(wavelengths: np.ndarray) -> np.ndarray:
    """Green canopy: dark in blue and red, bright beyond the red edge."""
    spectrum = np.full_like(wavelengths, 0.3)
    spectrum[wavelengths < 700] = 0.05
    edge = (wavelengths >= 700) & (wavelengths < 740)
    spectrum[edge] = 0.05 + (wavelengths[edge] - 700) / 40 * 0.4
    spectrum[(wavelengths >= 740) & (wavelengths < 1300)] = 0.45
    return spectrum


@pytest.fixture
def endmember_spectra(wavelengths: np.ndarray) -> np.ndarray:
    """Residue-, soil- and green-like spectra, shape (3, bands)."""

    def gaussian(centre_nm: float, sigma_nm: float) -> np.ndarray:
        return np.exp(-0.5 * ((wavelengths - centre_nm) / sigma_nm) ** 2)

    residue = 0.3 + 0.1 * gaussian(1600, 300) - 0.08 * gaussian(2101, 30)
    soil = 0.15 + 6e-5 * (wavelengths - wavelengths[0])
    green = 0.05 + 0.4 * (wavelengths > 720) * gaussian(1000, 400)
    return np.stack([residue, soil, green])


@pytest.fixture
def mixture_cube(endmember_spectra: np.ndarray) -> np.ndarray:
    """Linear mixtures of the three spectra plus noise, shape (100, 100, bands).

    Abundances are constant over 10 x 10 blocks, so neighbouring pixels differ
    mostly by noise; the first three blocks of row 0 are pure endmembers.
    """
    rng = np.random.default_rng(1)
    abundances = rng.dirichlet([0.5, 0.5, 0.5], size=(10, 10))
    abundances[0, :3] = np.eye(3)
    blocks = abundances @ endmember_spectra
    cube = np.repeat(np.repeat(blocks, 10, axis=0), 10, axis=1)
    return cube + rng.normal(0.0, 0.002, cube.shape)

from unittest.mock import patch

import numpy as np
import pytest
from hyperspectral.reference_library import ReferenceLibrary
from hyperspectral.scene_analysis import (
    ESTIMATORS,
    AnalysisSettings,
    InsufficientPixelsError,
    analyse_window,
    extract_endmembers,
    library_spectrum,
)
from hyperspectral.unmixing import mnf


@pytest.fixture
def library(endmember_spectra: np.ndarray, wavelengths: np.ndarray) -> ReferenceLibrary:
    return ReferenceLibrary(
        spectra=endmember_spectra,
        names=["Grass_Golden_Dry_GDS480", "clay", "grass"],
        classes=["residue", "soil", "green"],
        wavelengths=wavelengths,
    )


@pytest.mark.unit
def test_every_estimator_is_mapped(
    mixture_cube: np.ndarray, wavelengths: np.ndarray, library: ReferenceLibrary
) -> None:
    cube = mixture_cube.copy()
    cube[50, 50, 10] = np.nan

    estimates = analyse_window(
        cube, wavelengths, library, AnalysisSettings(n_endmembers=3)
    )

    assert set(estimates.maps) == set(ESTIMATORS)
    assert all(m.shape == cube.shape[:2] for m in estimates.maps.values())
    assert not estimates.usable[50, 50]
    assert np.isnan(estimates.maps["mf_score"][50, 50])
    assert estimates.labels.residue
    assert estimates.endmembers.shape == (3, cube.shape[-1])
    assert estimates.n_components >= 2
    residue_block = estimates.maps["residue_fraction"][:10, :10]
    soil_block = estimates.maps["residue_fraction"][:10, 10:20]
    assert np.nanmean(residue_block) == pytest.approx(1.0, abs=0.05)
    assert np.nanmean(soil_block) == pytest.approx(0.0, abs=0.05)
    assert np.nanmean(estimates.maps["cai"][:10, :10]) > 1.0


@pytest.mark.unit
def test_green_pixels_get_no_advanced_estimate(
    mixture_cube: np.ndarray, wavelengths: np.ndarray, library: ReferenceLibrary
) -> None:
    estimates = analyse_window(
        mixture_cube, wavelengths, library, AnalysisSettings(n_endmembers=3)
    )

    green_block = (slice(0, 10), slice(20, 30))
    assert not estimates.usable[green_block].any()
    assert np.isnan(estimates.maps["residue_fraction"][green_block]).all()
    assert np.isfinite(estimates.maps["cai"][green_block]).all()


@pytest.mark.unit
def test_scene_without_residue_endmember_has_no_fraction(
    mixture_cube: np.ndarray, wavelengths: np.ndarray, library: ReferenceLibrary
) -> None:
    estimates = analyse_window(
        mixture_cube,
        wavelengths,
        library,
        AnalysisSettings(n_endmembers=3, max_angle=0.0),
    )

    assert np.isnan(estimates.maps["residue_fraction"]).all()
    assert any("no endmember labelled residue" in n for n in estimates.notes)
    assert np.isfinite(estimates.maps["mf_score"][estimates.usable]).all()


@pytest.mark.unit
def test_unknown_library_spectrum_is_refused(library: ReferenceLibrary) -> None:
    with pytest.raises(ValueError, match="Cellulose"):
        library_spectrum(library, "Cellulose")


@pytest.mark.unit
def test_cloudy_window_raises_insufficient_pixels(
    mixture_cube: np.ndarray, wavelengths: np.ndarray, library: ReferenceLibrary
) -> None:
    cube = mixture_cube.copy()
    cube[5:, :] = np.nan

    with pytest.raises(InsufficientPixelsError, match="too few"):
        analyse_window(cube, wavelengths, library, AnalysisSettings(n_endmembers=3))


@pytest.mark.unit
def test_scattered_pixels_raise_insufficient_pixels(
    mixture_cube: np.ndarray, wavelengths: np.ndarray, library: ReferenceLibrary
) -> None:
    rows, cols = np.indices(mixture_cube.shape[:2])
    cube = mixture_cube.copy()
    cube[(rows + cols) % 2 == 1] = np.nan

    with pytest.raises(InsufficientPixelsError, match="pixel pairs"):
        analyse_window(
            cube, wavelengths, library, AnalysisSettings(green_threshold=1.0)
        )


@pytest.mark.mocked
def test_numerical_failure_is_not_taken_for_too_few_pixels(
    mixture_cube: np.ndarray, wavelengths: np.ndarray, library: ReferenceLibrary
) -> None:
    with (
        patch(
            "hyperspectral.scene_analysis.mnf",
            side_effect=np.linalg.LinAlgError("not positive definite"),
        ),
        pytest.raises(np.linalg.LinAlgError),
    ):
        analyse_window(
            mixture_cube, wavelengths, library, AnalysisSettings(n_endmembers=3)
        )


@pytest.mark.mocked
def test_matched_filter_uses_the_configured_mnf_components(
    mixture_cube: np.ndarray, wavelengths: np.ndarray, library: ReferenceLibrary
) -> None:
    with patch(
        "hyperspectral.scene_analysis.matched_filter",
        side_effect=lambda pixels, *_: np.zeros(len(pixels)),
    ) as mf:
        analyse_window(
            mixture_cube,
            wavelengths,
            library,
            AnalysisSettings(n_endmembers=3, mf_components=4),
        )

    assert mf.call_args.args[-1] == 4


@pytest.mark.unit
def test_defaults_are_the_tuned_values() -> None:
    assert AnalysisSettings() == AnalysisSettings(
        green_threshold=0.3, n_endmembers=6, max_angle=0.15, mf_components=12
    )


@pytest.mark.unit
def test_extract_endmembers_returns_scene_pixels(mixture_cube: np.ndarray) -> None:
    pixels = mixture_cube.reshape(-1, mixture_cube.shape[-1])
    transform = mnf(mixture_cube)

    endmembers = extract_endmembers(pixels, transform, 3)

    assert endmembers.shape == (3, mixture_cube.shape[-1])
    for spectrum in endmembers:
        assert np.any(np.all(pixels == spectrum, axis=1))


@pytest.mark.unit
def test_extract_endmembers_widens_a_narrow_transform(
    mixture_cube: np.ndarray,
) -> None:
    pixels = mixture_cube.reshape(-1, mixture_cube.shape[-1])
    transform = mnf(mixture_cube, min_eigenvalue=np.inf)

    endmembers = extract_endmembers(pixels, transform, 3)

    assert endmembers.shape == (3, mixture_cube.shape[-1])

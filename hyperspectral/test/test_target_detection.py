import numpy as np
import pytest
from hyperspectral.reference_library import ReferenceLibrary
from hyperspectral.target_detection import matched_filter, select_target
from hyperspectral.unmixing import Mnf, label_endmembers, mnf


@pytest.fixture
def transform(mixture_cube: np.ndarray) -> Mnf:
    return mnf(mixture_cube)


@pytest.fixture
def background(mixture_cube: np.ndarray) -> np.ndarray:
    return mixture_cube.reshape(-1, mixture_cube.shape[-1])


@pytest.fixture
def library(endmember_spectra: np.ndarray, wavelengths: np.ndarray) -> ReferenceLibrary:
    return ReferenceLibrary(
        spectra=endmember_spectra,
        names=["Grass_Golden_Dry_GDS480", "clay", "grass"],
        classes=["residue", "soil", "green"],
        wavelengths=wavelengths,
    )


@pytest.mark.unit
def test_target_scores_one_and_background_mean_zero(
    transform: Mnf, background: np.ndarray, endmember_spectra: np.ndarray
) -> None:
    target = endmember_spectra[0]
    mean = background.mean(axis=0)
    pixels = np.stack([target, mean, 0.5 * target + 0.5 * mean])

    scores = matched_filter(pixels, background, target, transform)

    assert scores[0] == pytest.approx(1.0, abs=0.01)
    assert scores[1] == pytest.approx(0.0, abs=0.01)
    assert scores[2] == pytest.approx(0.5, abs=0.01)


@pytest.mark.unit
def test_matched_filter_scores_a_cube_and_propagates_nan(
    transform: Mnf,
    background: np.ndarray,
    mixture_cube: np.ndarray,
    endmember_spectra: np.ndarray,
) -> None:
    cube = mixture_cube.copy()
    cube[0, 0, 3] = np.nan

    scores = matched_filter(cube, background, endmember_spectra[0], transform)

    assert scores.shape == cube.shape[:2]
    assert np.isnan(scores[0, 0])
    assert np.nanmean(scores[:10, :10]) == pytest.approx(1.0, abs=0.05)


@pytest.mark.unit
def test_target_equal_to_background_mean_is_refused(
    transform: Mnf, background: np.ndarray
) -> None:
    with pytest.raises(ValueError, match="background mean"):
        matched_filter(background[:2], background, background.mean(0), transform)


@pytest.mark.unit
def test_nan_in_background_is_refused(
    transform: Mnf, background: np.ndarray, endmember_spectra: np.ndarray
) -> None:
    tainted = background.copy()
    tainted[5, 9] = np.nan

    with pytest.raises(ValueError, match="finite"):
        matched_filter(background[:2], tainted, endmember_spectra[0], transform)


@pytest.mark.unit
def test_nan_in_target_is_refused(
    transform: Mnf, background: np.ndarray, endmember_spectra: np.ndarray
) -> None:
    target = endmember_spectra[0].copy()
    target[3] = np.nan

    with pytest.raises(ValueError, match="Target spectrum"):
        matched_filter(background[:2], background, target, transform)


@pytest.mark.unit
def test_background_needs_more_pixels_than_components(
    transform: Mnf, background: np.ndarray, endmember_spectra: np.ndarray
) -> None:
    with pytest.raises(ValueError, match="background pixels"):
        matched_filter(background[:2], background[:2], endmember_spectra[0], transform)


@pytest.mark.unit
def test_residue_endmember_is_the_target(
    endmember_spectra: np.ndarray, library: ReferenceLibrary
) -> None:
    endmembers = endmember_spectra[::-1] * 0.9
    labels = label_endmembers(endmembers, library)

    target = select_target(endmembers, labels, library)

    assert target.source == "endmember 2"
    np.testing.assert_array_equal(target.spectrum, endmembers[2])


@pytest.mark.unit
def test_library_residue_is_the_target_without_residue_endmember(
    endmember_spectra: np.ndarray, library: ReferenceLibrary
) -> None:
    endmembers = endmember_spectra[1:]
    labels = label_endmembers(endmembers, library)

    target = select_target(endmembers, labels, library)

    assert target.source == "Grass_Golden_Dry_GDS480"
    np.testing.assert_array_equal(target.spectrum, endmember_spectra[0])
    with pytest.raises(ValueError, match="no residue spectrum"):
        select_target(endmembers, labels, library, fallback="Cellulose")
    with pytest.raises(ValueError, match="no residue spectrum"):
        select_target(endmembers, labels, library, fallback="clay")

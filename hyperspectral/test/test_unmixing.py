import numpy as np
import pytest
from hyperspectral.reference_library import ReferenceLibrary
from hyperspectral.unmixing import (
    UNKNOWN,
    class_angle,
    fcls,
    label_endmembers,
    mnf,
    residue_fraction,
    spectral_angle,
    vca,
)

from hyperspectral import unmixing

CLASS_ORDER = ["residue", "soil", "green"]


@pytest.fixture
def library(endmember_spectra: np.ndarray, wavelengths: np.ndarray) -> ReferenceLibrary:
    return ReferenceLibrary(
        spectra=endmember_spectra,
        names=["dry-straw", "clay", "grass"],
        classes=CLASS_ORDER,
        wavelengths=wavelengths,
    )


@pytest.mark.unit
def test_mnf_keeps_the_signal_components(mixture_cube: np.ndarray) -> None:
    transform = mnf(mixture_cube)

    assert transform.n_components == 2
    assert np.all(np.diff(transform.eigenvalues) <= 0)
    assert transform.eigenvalues[-1] == pytest.approx(1.0, abs=0.3)


@pytest.mark.unit
def test_mnf_leaves_out_masked_and_nan_pixels(mixture_cube: np.ndarray) -> None:
    cube = mixture_cube.copy()
    cube[50:, :, 7] = np.nan
    mask = np.ones(cube.shape[:2], dtype=bool)
    mask[:, 50:] = False

    transform = mnf(cube, mask=mask)

    np.testing.assert_allclose(
        transform.mean, mixture_cube[:50, :50].reshape(-1, cube.shape[-1]).mean(0)
    )


@pytest.mark.unit
def test_mnf_needs_neighbouring_pixel_pairs(mixture_cube: np.ndarray) -> None:
    rows, cols = np.indices(mixture_cube.shape[:2])
    checkerboard = (rows + cols) % 2 == 0

    with pytest.raises(ValueError, match="pixel pairs"):
        mnf(mixture_cube, mask=checkerboard)


@pytest.mark.unit
def test_transform_by_blocks_matches_one_pass(
    mixture_cube: np.ndarray, monkeypatch: pytest.MonkeyPatch
) -> None:
    transform = mnf(mixture_cube)
    pixels = mixture_cube.reshape(-1, mixture_cube.shape[-1])
    expected = (pixels - transform.mean) @ transform.vectors[:, :2]
    monkeypatch.setattr(unmixing, "PIXEL_BLOCK", 999)

    scores = transform.transform(mixture_cube.astype(np.float32))

    assert scores.shape == (*mixture_cube.shape[:2], 2)
    np.testing.assert_allclose(scores.reshape(-1, 2), expected, atol=1e-3)


@pytest.mark.unit
def test_mnf_needs_more_pixels_than_bands(mixture_cube: np.ndarray) -> None:
    with pytest.raises(ValueError, match="usable pixels"):
        mnf(mixture_cube[:5, :5])


@pytest.mark.unit
def test_vca_recovers_the_pure_pixels(
    mixture_cube: np.ndarray, endmember_spectra: np.ndarray
) -> None:
    pixels = mixture_cube.reshape(-1, mixture_cube.shape[-1])
    scores = mnf(mixture_cube).transform(pixels, 2)

    indices = vca(scores, n_endmembers=3)

    angles = spectral_angle(pixels[indices], endmember_spectra)
    assert np.all(angles.min(axis=1) < 0.05)
    assert sorted(angles.argmin(axis=1)) == [0, 1, 2]
    np.testing.assert_array_equal(indices, vca(scores, n_endmembers=3))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("shape", "n_endmembers", "message"),
    [
        ((50, 2), 5, "components"),
        ((3, 4), 5, "pixels"),
        ((50, 4), 1, "at least 2"),
    ],
)
def test_vca_refuses_too_little_data(
    shape: tuple[int, int], n_endmembers: int, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        vca(np.zeros(shape), n_endmembers=n_endmembers)


@pytest.mark.unit
def test_vca_refuses_nan_scores() -> None:
    scores = np.random.default_rng(0).normal(size=(50, 2))
    scores[7, 1] = np.nan

    with pytest.raises(ValueError, match="finite"):
        vca(scores, n_endmembers=3)


@pytest.mark.unit
def test_spectral_angle_ignores_brightness_and_propagates_nan() -> None:
    spectra = np.array([[2.0, 0.0], [0.0, 1.0], [np.nan, 1.0]])

    angles = spectral_angle(spectra, np.array([[1.0, 0.0]]))

    assert angles[0, 0] == pytest.approx(0.0)
    assert angles[1, 0] == pytest.approx(np.pi / 2)
    assert np.isnan(angles[2, 0])


@pytest.mark.unit
def test_endmember_matching_residue_is_labelled_residue(
    endmember_spectra: np.ndarray, library: ReferenceLibrary
) -> None:
    labels = label_endmembers(endmember_spectra * 0.9, library)

    assert labels.labels == CLASS_ORDER
    assert labels.residue == [0]
    assert labels.report() == []


@pytest.mark.unit
def test_distant_endmember_is_unknown_and_reported(
    wavelengths: np.ndarray, endmember_spectra: np.ndarray, library: ReferenceLibrary
) -> None:
    water_like = np.where(wavelengths < 600, 0.1, 0.005)

    labels = label_endmembers(np.stack([endmember_spectra[0], water_like]), library)

    assert labels.labels == ["residue", UNKNOWN]
    assert labels.references[1] in library.names
    assert labels.angles[1] > labels.max_angle
    assert len(labels.report()) == 1
    assert labels.report()[0].startswith("endmember 1 unknown")


@pytest.mark.unit
def test_scene_without_residue_endmember_is_reported(
    endmember_spectra: np.ndarray, library: ReferenceLibrary
) -> None:
    labels = label_endmembers(endmember_spectra[1:], library)
    fractions = fcls(endmember_spectra[1:], endmember_spectra[1:])

    assert labels.residue == []
    assert "no endmember labelled residue" in labels.report()[-1]
    with pytest.raises(ValueError, match="residue"):
        residue_fraction(fractions, labels)


@pytest.mark.unit
def test_class_angle_map_thresholds_residue_pixels(
    mixture_cube: np.ndarray, library: ReferenceLibrary
) -> None:
    angles = class_angle(mixture_cube, library, "residue")

    assert angles.shape == mixture_cube.shape[:2]
    assert np.all(angles[:10, :10] < 0.1)
    assert np.all(angles[:10, 20:30] > 0.1)


@pytest.mark.unit
def test_fcls_fractions_respect_the_constraints(
    mixture_cube: np.ndarray, endmember_spectra: np.ndarray
) -> None:
    pixels = mixture_cube.reshape(-1, mixture_cube.shape[-1])[::37]

    fractions = fcls(pixels, endmember_spectra)

    assert np.all((fractions >= 0.0) & (fractions <= 1.0 + 1e-6))
    np.testing.assert_allclose(fractions.sum(axis=1), 1.0, atol=1e-6)


@pytest.mark.unit
def test_fcls_sums_to_one_outside_the_simplex(
    wavelengths: np.ndarray, endmember_spectra: np.ndarray
) -> None:
    off_model = endmember_spectra[1] + 0.05 * np.sin(wavelengths / 40.0)
    pixels = np.stack([0.5 * endmember_spectra[0], off_model, 1.5 * off_model])

    fractions = fcls(pixels, endmember_spectra)

    assert np.all(fractions >= 0.0)
    np.testing.assert_allclose(fractions.sum(axis=1), 1.0, atol=1e-6)


@pytest.mark.unit
def test_known_mixture_gives_its_residue_fraction(
    endmember_spectra: np.ndarray, library: ReferenceLibrary
) -> None:
    mix = 0.6 * endmember_spectra[0] + 0.4 * endmember_spectra[1]
    pixels = np.stack([mix, np.full_like(mix, np.nan)])
    labels = label_endmembers(endmember_spectra, library)

    fractions = residue_fraction(fcls(pixels, endmember_spectra), labels)

    assert fractions[0] == pytest.approx(0.6, abs=0.01)
    assert np.isnan(fractions[1])

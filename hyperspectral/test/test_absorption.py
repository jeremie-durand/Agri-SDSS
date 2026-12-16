from collections.abc import Callable

import numpy as np
import pytest
from hyperspectral.absorption import (
    _vertex_offset,
    band_parameters,
    feature_fit,
    remove_continuum,
)
from hyperspectral.indices import nearest_band

SpectrumFactory = Callable[..., np.ndarray]


@pytest.fixture
def centre_nm(wavelengths: np.ndarray) -> float:
    """The band centre nearest 2101 nm, so a dip's minimum falls on a band."""
    return float(wavelengths[nearest_band(wavelengths, 2101.0)])


@pytest.mark.unit
def test_linear_spectrum_has_no_absorption(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory
) -> None:
    removed = remove_continuum(make_spectrum(depth=0.0), wavelengths)
    params = band_parameters(removed)

    np.testing.assert_allclose(removed.values, 1.0)
    assert params.depth == pytest.approx(0.0, abs=1e-12)
    assert params.area == pytest.approx(0.0, abs=1e-9)
    assert np.isnan(params.asymmetry)
    assert np.isnan(params.min_nm)


@pytest.mark.unit
def test_window_spans_the_two_shoulders(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory
) -> None:
    removed = remove_continuum(make_spectrum(), wavelengths)

    assert removed.wavelengths[0] == pytest.approx(2031.0, abs=3.7)
    assert removed.wavelengths[-1] == pytest.approx(2211.0, abs=3.7)
    assert removed.values.shape == removed.wavelengths.shape


@pytest.mark.unit
def test_known_absorption_depth_and_position(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory, centre_nm: float
) -> None:
    spectrum = make_spectrum(depth=0.2, center_nm=centre_nm, sigma_nm=15.0)

    params = band_parameters(remove_continuum(spectrum, wavelengths))

    assert params.depth == pytest.approx(0.2, abs=0.005)
    assert params.min_nm == pytest.approx(centre_nm, abs=0.5)
    assert params.area == pytest.approx(0.2 * 15.0 * np.sqrt(2 * np.pi), rel=0.01)


@pytest.mark.unit
def test_minimum_between_two_bands_is_refined(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory, centre_nm: float
) -> None:
    off_grid_nm = centre_nm + 3.0
    spectrum = make_spectrum(depth=0.2, center_nm=off_grid_nm, sigma_nm=15.0)

    params = band_parameters(remove_continuum(spectrum, wavelengths))

    assert params.min_nm == pytest.approx(off_grid_nm, abs=1.0)


@pytest.mark.unit
def test_symmetric_absorption_has_zero_asymmetry(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory, centre_nm: float
) -> None:
    spectrum = make_spectrum(depth=0.2, center_nm=centre_nm, sigma_nm=15.0)

    params = band_parameters(remove_continuum(spectrum, wavelengths))

    assert params.asymmetry == pytest.approx(0.0, abs=0.01)


@pytest.mark.unit
def test_absorption_tailing_to_the_right_is_positive(
    wavelengths: np.ndarray, centre_nm: float
) -> None:
    sigma = np.where(wavelengths < centre_nm, 8.0, 30.0)
    dip = 0.2 * np.exp(-0.5 * ((wavelengths - centre_nm) / sigma) ** 2)
    spectrum = 0.3 * (1.0 - dip)

    params = band_parameters(remove_continuum(spectrum, wavelengths))

    assert params.asymmetry > 0.2


@pytest.mark.unit
def test_parameters_on_a_cube_keep_shape_and_nan(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory
) -> None:
    cube = np.stack([make_spectrum(depth=0.2), np.full_like(wavelengths, np.nan)])
    cube = cube.reshape(2, 1, -1)

    params = band_parameters(remove_continuum(cube, wavelengths))

    assert params.depth.shape == (2, 1)
    assert params.depth[0, 0] > 0.1
    assert all(
        np.isnan(value[1, 0])
        for value in (params.depth, params.area, params.min_nm, params.asymmetry)
    )


@pytest.mark.unit
def test_feature_fit_of_half_depth_feature(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory, centre_nm: float
) -> None:
    reference = remove_continuum(
        make_spectrum(depth=0.2, center_nm=centre_nm, sigma_nm=15.0), wavelengths
    )
    pixel = remove_continuum(
        make_spectrum(depth=0.1, center_nm=centre_nm, sigma_nm=15.0), wavelengths
    )

    fit = feature_fit(pixel, reference.values)

    assert fit.scale == pytest.approx(0.5, abs=0.01)
    assert fit.rms < 0.001


@pytest.mark.unit
def test_shifted_feature_fits_worse(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory, centre_nm: float
) -> None:
    reference = remove_continuum(
        make_spectrum(depth=0.2, center_nm=centre_nm, sigma_nm=15.0), wavelengths
    )
    pixels = remove_continuum(
        np.stack(
            [
                make_spectrum(depth=0.1, center_nm=centre_nm, sigma_nm=15.0),
                make_spectrum(depth=0.1, center_nm=centre_nm + 40.0, sigma_nm=15.0),
            ]
        ),
        wavelengths,
    )

    fit = feature_fit(pixels, reference.values)

    assert fit.rms[0] < 0.001
    assert fit.rms[1] > 0.005


@pytest.mark.unit
def test_feature_fit_rejects_a_flat_or_mismatched_reference(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory
) -> None:
    pixel = remove_continuum(make_spectrum(depth=0.1), wavelengths)

    with pytest.raises(ValueError, match="no absorption"):
        feature_fit(pixel, np.ones_like(pixel.values))
    with pytest.raises(ValueError, match="bands"):
        feature_fit(pixel, np.ones(3))


@pytest.mark.unit
def test_remove_continuum_rejects_reversed_shoulders(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory
) -> None:
    with pytest.raises(ValueError, match="shoulder"):
        remove_continuum(make_spectrum(), wavelengths, left_nm=2211.0, right_nm=2031.0)


@pytest.mark.unit
def test_feature_fit_propagates_nan_pixels(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory
) -> None:
    reference = remove_continuum(make_spectrum(depth=0.2), wavelengths)
    cube = np.stack([make_spectrum(depth=0.1), np.full_like(wavelengths, np.nan)])

    fit = feature_fit(remove_continuum(cube, wavelengths), reference.values)

    assert fit.scale[0] == pytest.approx(0.5, abs=0.02)
    assert np.isnan(fit.scale[1]) and np.isnan(fit.rms[1])


@pytest.mark.unit
def test_feature_fit_rejects_a_reference_with_nan(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory
) -> None:
    pixel = remove_continuum(make_spectrum(depth=0.1), wavelengths)
    reference = remove_continuum(make_spectrum(depth=0.2), wavelengths).values.copy()
    reference[3] = np.nan

    with pytest.raises(ValueError, match="non-finite"):
        feature_fit(pixel, reference)


@pytest.mark.unit
def test_remove_continuum_rejects_a_band_count_mismatch(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory
) -> None:
    with pytest.raises(ValueError, match="bands"):
        remove_continuum(make_spectrum()[:-1], wavelengths)


@pytest.mark.unit
def test_symmetric_absorption_between_bands_has_zero_asymmetry(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory, centre_nm: float
) -> None:
    spectrum = make_spectrum(depth=0.2, center_nm=centre_nm + 3.0, sigma_nm=15.0)

    params = band_parameters(remove_continuum(spectrum, wavelengths))

    assert params.asymmetry == pytest.approx(0.0, abs=0.01)


@pytest.mark.unit
@pytest.mark.parametrize(("depth", "has_feature"), [(0.003, False), (0.01, True)])
def test_shallow_dip_has_no_position_or_asymmetry(
    wavelengths: np.ndarray,
    make_spectrum: SpectrumFactory,
    centre_nm: float,
    depth: float,
    has_feature: bool,
) -> None:
    spectrum = make_spectrum(depth=depth, center_nm=centre_nm, sigma_nm=15.0)

    params = band_parameters(remove_continuum(spectrum, wavelengths))

    assert np.isfinite(params.depth) and np.isfinite(params.area)
    assert np.isfinite(params.min_nm) == has_feature
    assert np.isfinite(params.asymmetry) == has_feature


@pytest.mark.unit
def test_minimum_on_a_window_edge_is_not_refined() -> None:
    safe = np.array([[0.8, 0.9, 1.0], [1.0, 0.9, 0.8], [1.0, 0.8, 0.9]])

    offsets = _vertex_offset(safe, np.argmin(safe, axis=1))

    assert offsets[0] == 0.0 and offsets[1] == 0.0
    assert offsets[2] == pytest.approx(1 / 6)

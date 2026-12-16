from collections.abc import Callable

import numpy as np
import pytest
from hyperspectral.indices import (
    band,
    cai,
    green_vegetation,
    mndvi705,
    nearest_band,
)

SpectrumFactory = Callable[..., np.ndarray]


@pytest.mark.unit
def test_nearest_band_picks_closest_centre(wavelengths: np.ndarray) -> None:
    index = nearest_band(wavelengths, 2101.0)

    assert abs(wavelengths[index] - 2101.0) <= 3.7


@pytest.mark.unit
def test_nearest_band_rejects_a_missing_region(wavelengths: np.ndarray) -> None:
    kept = wavelengths[(wavelengths < 1327) | (wavelengths > 1432)]

    with pytest.raises(ValueError, match="1380"):
        nearest_band(kept, 1380.0)


@pytest.mark.unit
def test_cai_is_positive_for_a_2101_nm_absorption(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory
) -> None:
    residue = make_spectrum(depth=0.15)

    assert cai(residue, wavelengths) > 0


@pytest.mark.unit
def test_cai_is_zero_for_a_flat_spectrum(wavelengths: np.ndarray) -> None:
    flat = np.full_like(wavelengths, 0.25)

    assert cai(flat, wavelengths) == pytest.approx(0.0)


@pytest.mark.unit
def test_cai_works_on_a_cube_and_propagates_nan(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory
) -> None:
    cube = np.stack([make_spectrum(depth=0.15), np.full_like(wavelengths, np.nan)])
    cube = cube.reshape(1, 2, -1)

    values = cai(cube, wavelengths)

    assert values.shape == (1, 2)
    assert values[0, 0] > 0
    assert np.isnan(values[0, 1])


@pytest.mark.unit
def test_green_pixel_is_flagged_and_residue_is_not(
    wavelengths: np.ndarray, make_spectrum: SpectrumFactory, green_spectrum: np.ndarray
) -> None:
    cube = np.stack([green_spectrum, make_spectrum(depth=0.15)])

    index = mndvi705(cube, wavelengths)

    assert index[0] > 0.6
    assert index[1] < 0.3
    np.testing.assert_array_equal(green_vegetation(index), [True, False])


@pytest.mark.unit
def test_green_flag_ignores_nan_and_honours_threshold() -> None:
    index = np.array([np.nan, 0.25, 0.35])

    np.testing.assert_array_equal(green_vegetation(index), [False, False, True])
    np.testing.assert_array_equal(
        green_vegetation(index, threshold=0.2), [False, True, True]
    )


@pytest.mark.unit
def test_mndvi705_is_nan_on_a_zero_denominator(wavelengths: np.ndarray) -> None:
    spectrum = np.zeros_like(wavelengths)

    assert np.isnan(mndvi705(spectrum, wavelengths))


@pytest.mark.unit
def test_band_returns_the_nearest_band_value(wavelengths: np.ndarray) -> None:
    spectrum = wavelengths / 1000.0

    assert band(spectrum, wavelengths, 750.0) == pytest.approx(0.75, abs=0.004)


@pytest.mark.unit
def test_cai_exact_value(wavelengths: np.ndarray) -> None:
    spectrum = np.full_like(wavelengths, 0.30)
    spectrum[nearest_band(wavelengths, 2101.0)] = 0.25

    assert cai(spectrum, wavelengths) == pytest.approx(5.0)


@pytest.mark.unit
def test_mndvi705_exact_value(wavelengths: np.ndarray) -> None:
    spectrum = np.full_like(wavelengths, 0.30)
    for target_nm, value in ((445.0, 0.05), (705.0, 0.10), (750.0, 0.50)):
        spectrum[nearest_band(wavelengths, target_nm)] = value

    assert mndvi705(spectrum, wavelengths) == pytest.approx(0.8)


@pytest.mark.unit
def test_band_rejects_a_band_count_mismatch(wavelengths: np.ndarray) -> None:
    with pytest.raises(ValueError, match="bands"):
        band(np.zeros(len(wavelengths) - 1), wavelengths, 750.0)

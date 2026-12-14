from pathlib import Path

import numpy as np
import pytest
from hyperspectral.indices import cai
from hyperspectral.reference_library import (
    CLASSES,
    LIBRARY_CSV,
    densify,
    load_reference_library,
    resample_gaussian,
)


@pytest.fixture
def library_nm() -> np.ndarray:
    lines = [line for line in LIBRARY_CSV.read_text().splitlines() if line[0] != "#"]
    return np.array([float(line.split(",")[0]) for line in lines[1:]])


@pytest.mark.unit
def test_committed_library_covers_every_class(library_nm: np.ndarray) -> None:
    library = load_reference_library(library_nm[(library_nm < 1320)])

    assert set(library.classes) == set(CLASSES)
    assert len(library.names) == len(library.classes) == library.spectra.shape[0]


@pytest.mark.unit
def test_library_aligns_to_a_band_subset(library_nm: np.ndarray) -> None:
    kept = library_nm[(library_nm < 1327) | (library_nm > 2000)][::3]

    library = load_reference_library(kept)

    assert library.spectra.shape[1] == kept.size
    np.testing.assert_allclose(library.wavelengths, kept)


@pytest.mark.unit
def test_residue_references_show_the_cellulose_absorption(
    library_nm: np.ndarray,
) -> None:
    library = load_reference_library(library_nm[library_nm < 2420])
    residue_cai = cai(library.of_class("residue"), library.wavelengths)
    soil_cai = cai(library.of_class("soil"), library.wavelengths)

    assert (residue_cai > 0).all()
    assert (soil_cai < 0).all()


@pytest.mark.unit
def test_band_missing_from_the_library_raises(library_nm: np.ndarray) -> None:
    with pytest.raises(ValueError, match="No library band"):
        load_reference_library(np.array([library_nm[0], library_nm[0] + 3.0]))


@pytest.mark.unit
def test_unknown_class_raises(library_nm: np.ndarray) -> None:
    library = load_reference_library(library_nm[:5])

    with pytest.raises(ValueError, match="water"):
        library.of_class("water")


@pytest.mark.unit
def test_malformed_column_raises(tmp_path: Path) -> None:
    path = tmp_path / "library.csv"
    path.write_text("wavelength_nm,fwhm_nm,rock:Basalt\n500,8,0.1\n")

    with pytest.raises(ValueError, match="rock:Basalt"):
        load_reference_library(np.array([500.0]), path)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("header", "message"),
    [
        ("wavelength_nm,soil:Mud", "fwhm_nm"),
        ("wavelength_nm,fwhm_nm", "no spectrum"),
        ("wavelength_nm,fwhm_nm,soil:Mud,soil:Mud", "repeats"),
    ],
)
def test_malformed_header_raises(tmp_path: Path, header: str, message: str) -> None:
    path = tmp_path / "library.csv"
    width = header.count(",") + 1
    path.write_text(f"{header}\n" + ",".join(["500"] * width) + "\n")

    with pytest.raises(ValueError, match=message):
        load_reference_library(np.array([500.0]), path)


@pytest.mark.unit
def test_missing_value_at_a_requested_band_raises(tmp_path: Path) -> None:
    path = tmp_path / "library.csv"
    path.write_text("wavelength_nm,fwhm_nm,soil:Mud\n500,8,0.1\n510,8,nan\n")

    assert load_reference_library(np.array([500.0]), path).spectra[0, 0] == 0.1
    with pytest.raises(ValueError, match="soil:Mud"):
        load_reference_library(np.array([500.0, 510.0]), path)


@pytest.mark.unit
def test_resampling_a_flat_spectrum_keeps_its_level() -> None:
    source_nm = np.arange(400.0, 2501.0)
    centres = np.array([500.0, 1500.0, 2400.0])

    resampled = resample_gaussian(
        source_nm, np.full_like(source_nm, 0.3), centres, np.full(3, 8.5)
    )

    np.testing.assert_allclose(resampled, 0.3)


@pytest.mark.unit
def test_resampling_averages_a_linear_spectrum_at_the_centre() -> None:
    source_nm = np.arange(400.0, 2501.0)

    resampled = resample_gaussian(
        source_nm, source_nm / 1000.0, np.array([1000.0]), np.array([10.0])
    )

    assert resampled[0] == pytest.approx(1.0, abs=1e-6)


@pytest.mark.unit
def test_resampling_width_follows_the_fwhm() -> None:
    source_nm = np.arange(400.0, 2501.0)
    centre, fwhm = 1500.0, 20.0

    resampled = resample_gaussian(
        source_nm, (source_nm - centre) ** 2, np.array([centre]), np.array([fwhm])
    )

    assert resampled[0] == pytest.approx((fwhm / 2.3548) ** 2, rel=0.01)


@pytest.mark.unit
def test_resampling_applies_a_coverage_threshold() -> None:
    source_nm = np.arange(400.0, 2501.0)
    sigma = 20.0 / 2.3548
    values = np.full_like(source_nm, 0.3)
    values[source_nm > 1000.0 + sigma] = np.nan
    centres = np.array([1000.0, 1000.0 + 2 * sigma])

    resampled = resample_gaussian(source_nm, values, centres, np.full(2, 20.0))

    assert resampled[0] == pytest.approx(0.3)
    assert np.isnan(resampled[1])


@pytest.mark.unit
def test_resampling_without_source_coverage_is_nan() -> None:
    source_nm = np.arange(400.0, 1000.0)
    values = np.full_like(source_nm, 0.3)
    values[(source_nm > 580) & (source_nm < 620)] = np.nan

    resampled = resample_gaussian(
        source_nm, values, np.array([500.0, 600.0, 1200.0]), np.full(3, 8.5)
    )

    assert resampled[0] == pytest.approx(0.3)
    assert np.isnan(resampled[1:]).all()


@pytest.mark.unit
def test_resampling_rejects_mismatched_source() -> None:
    with pytest.raises(ValueError, match="wavelengths"):
        resample_gaussian(np.arange(3.0), np.arange(4.0), np.array([1.0]), np.ones(1))


@pytest.mark.unit
def test_densify_fills_small_gaps_and_keeps_large_ones() -> None:
    source_nm = np.array([400.0, 420.0, 440.0, 600.0, 620.0])
    values = np.array([0.1, np.nan, 0.3, 0.5, 0.5])

    grid, dense = densify(source_nm, values, step_nm=10.0, max_gap_nm=80.0)

    np.testing.assert_allclose(grid, np.arange(400.0, 621.0, 10.0))
    assert dense[grid == 420.0][0] == pytest.approx(0.2)
    assert np.isnan(dense[(grid > 440) & (grid < 600)]).all()
    assert dense[grid == 440.0][0] == pytest.approx(0.3)
    assert dense[grid == 600.0][0] == pytest.approx(0.5)
    assert dense[grid == 610.0][0] == pytest.approx(0.5)


@pytest.mark.unit
def test_densify_needs_two_valid_samples() -> None:
    with pytest.raises(ValueError, match="two valid"):
        densify(np.array([400.0, 410.0]), np.array([0.1, np.nan]))

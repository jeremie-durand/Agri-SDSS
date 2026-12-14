import numpy as np
import pandas as pd
import pytest
from hyperspectral.validation import ESTIMATOR_COLUMNS, crop_test, estimator_correlation


@pytest.fixture
def results() -> pd.DataFrame:
    """Corn parcels high in residue, soybean low, and two rare crops."""
    rng = np.random.default_rng(3)
    crops = ["Maïs-grain"] * 20 + ["Soya"] * 20 + ["Orge"] * 3 + ["Avoine"] * 2
    residue = np.concatenate(
        [rng.uniform(0.6, 0.9, 20), rng.uniform(0.05, 0.3, 20), rng.uniform(0, 1, 5)]
    )
    return pd.DataFrame(
        {
            "crop": crops,
            "residue_fraction_mean": residue,
            "cai_mean": 10 * residue + rng.normal(0, 0.5, residue.size),
            "sff_scale_mean": residue**2,
            "mf_score_mean": -residue,
        }
    )


@pytest.mark.unit
def test_correlation_matrix_of_the_four_estimators(results: pd.DataFrame) -> None:
    matrix = estimator_correlation(results)

    assert matrix.shape == (4, 4)
    assert list(matrix.columns) == list(ESTIMATOR_COLUMNS)
    np.testing.assert_allclose(np.diag(matrix), 1.0)
    assert matrix.loc["residue_fraction_mean", "sff_scale_mean"] == pytest.approx(1.0)
    assert matrix.loc["residue_fraction_mean", "mf_score_mean"] == pytest.approx(-1.0)


@pytest.mark.unit
def test_correlation_needs_every_estimator(results: pd.DataFrame) -> None:
    with pytest.raises(ValueError, match="mf_score_mean"):
        estimator_correlation(results.drop(columns="mf_score_mean"))


@pytest.mark.unit
def test_well_separated_crops_differ_and_rare_crops_are_listed(
    results: pd.DataFrame,
) -> None:
    test = crop_test(results)

    assert test.p_value < 0.001
    assert test.parcels == {"Maïs-grain": 20, "Soya": 20}
    assert test.excluded == {"Orge": 3, "Avoine": 2}


@pytest.mark.unit
def test_parcels_without_crop_or_value_are_left_out(results: pd.DataFrame) -> None:
    results.loc[0, "crop"] = None
    results.loc[1, "crop"] = " "
    results.loc[2, "residue_fraction_mean"] = np.nan

    test = crop_test(results)

    assert test.parcels["Maïs-grain"] == 17


@pytest.mark.unit
def test_single_crop_gives_no_test(results: pd.DataFrame) -> None:
    test = crop_test(results[results["crop"] == "Soya"])

    assert np.isnan(test.statistic)
    assert np.isnan(test.p_value)
    assert test.parcels == {"Soya": 20}


@pytest.mark.unit
def test_crop_test_needs_its_columns(results: pd.DataFrame) -> None:
    with pytest.raises(ValueError, match="crop"):
        crop_test(results.drop(columns="crop"))


@pytest.mark.unit
def test_results_of_two_scenes_are_refused(results: pd.DataFrame) -> None:
    results["granule_id"] = ["a"] * 30 + ["b"] * 15

    with pytest.raises(ValueError, match="one scene"):
        crop_test(results)
    with pytest.raises(ValueError, match="one scene"):
        estimator_correlation(results)
    crop_test(results[results["granule_id"] == "a"])

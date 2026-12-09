"""Unit tests for SOM ML backend."""

import numpy as np
import pandas as pd
import pytest
from processes.som_backend.som_ml_backend import (
    SOMMLBackend,
    _FeatureTransform,
    parse_soil_list,
)
from sklearn.preprocessing import StandardScaler


@pytest.mark.unit
class TestParseSoilList:
    def test_single_type(self):
        assert parse_soil_list("[TILL Bon]") == ["TILL Bon"]

    def test_multiple_types(self):
        result = parse_soil_list("[SABLE Mauvais, LIMON Mauvais]")
        assert result == ["SABLE Mauvais", "LIMON Mauvais"]

    def test_empty_string(self):
        assert parse_soil_list("[]") == []

    def test_non_string_input(self):
        result = parse_soil_list(None)
        assert isinstance(result, list)


@pytest.mark.unit
class TestSOMMLBackendRun:
    def _make_df(self, n_fields: int = 20, n_images_per_field: int = 5) -> pd.DataFrame:
        """Build a minimal synthetic feature DataFrame.

        Uses 5 images per field so that inner-train steps accumulate >= 30 rows by step 2,
        satisfying the MIN_INNER_TRAIN_ROWS threshold in the Jadid algorithm.
        """
        rng = np.random.default_rng(42)
        rows = []
        for field_id in range(n_fields):
            for i in range(n_images_per_field):
                row: dict = {
                    "FIELD_ID": float(field_id),
                    "Image_ID": f"2019_0{500 + i}",
                    "mean_SOM": float(rng.uniform(2.0, 12.0)),
                    "soilTypes": "[TILL Bon]",
                }
                for col in [
                    "BI_mean",
                    "CI_mean",
                    "NDMI_mean",
                    "OMI_mean",
                    "RI_mean",
                    "SI_mean",
                    "EVI_mean",
                    "SAVI_mean",
                    "NDVI_mean",
                    "BSI_mean",
                    "CAI_mean",
                    "BI_stdDev",
                    "CI_stdDev",
                    "NDMI_stdDev",
                    "OMI_stdDev",
                    "RI_stdDev",
                    "SI_stdDev",
                    "EVI_stdDev",
                    "SAVI_stdDev",
                    "NDVI_stdDev",
                    "BSI_stdDev",
                    "CAI_stdDev",
                ]:
                    row[col] = float(rng.uniform(-1.0, 1.0))
                rows.append(row)
        return pd.DataFrame(rows)

    def test_run_returns_predictions_and_metrics(self):
        df = self._make_df()
        result = SOMMLBackend().run(df, scenarios=["S1_spec_soil"])
        assert "predictions" in result
        assert "metrics" in result
        assert len(result["predictions"]) > 0
        assert len(result["metrics"]) == 1

    def test_prediction_row_has_required_keys(self):
        df = self._make_df()
        result = SOMMLBackend().run(df, scenarios=["S1_spec_soil"])
        pred = result["predictions"][0]
        for key in (
            "FIELD_ID",
            "Image_ID",
            "y_true_lin",
            "y_pred_lin",
            "y_true_log",
            "y_pred_log",
            "algo",
            "scenario",
        ):
            assert key in pred, f"Missing key: {key}"

    def test_metrics_row_has_required_keys(self):
        df = self._make_df()
        result = SOMMLBackend().run(df, scenarios=["S1_spec_soil"])
        metric = result["metrics"][0]
        for key in (
            "scenario",
            "algo",
            "n_images_used",
            "RMSE_log",
            "MAE_log",
            "R2_log",
            "RMSE_lin",
            "MAE_lin",
            "R2_lin",
        ):
            assert key in metric, f"Missing key: {key}"

    def test_n_images_used_is_positive_integer(self):
        df = self._make_df()
        result = SOMMLBackend().run(df, scenarios=["S1_spec_soil"])
        n = result["metrics"][0]["n_images_used"]
        assert isinstance(n, int)
        assert n >= 1

    def test_missing_required_columns_raises(self):
        df = pd.DataFrame({"FIELD_ID": [1], "Image_ID": ["2019_0501"]})
        with pytest.raises(ValueError, match="Missing required columns"):
            SOMMLBackend().run(df)

    def test_unknown_scenario_skipped(self):
        df = self._make_df()
        result = SOMMLBackend().run(df, scenarios=["S1_spec_soil", "invalid_scenario"])
        scenarios_returned = [m["scenario"] for m in result["metrics"]]
        assert "invalid_scenario" not in scenarios_returned


@pytest.mark.unit
class TestSOMMLBackendPreprocess:
    def _make_df(self, n_fields: int = 20, n_images_per_field: int = 5) -> pd.DataFrame:
        rng = np.random.default_rng(42)
        rows = []
        for field_id in range(n_fields):
            for i in range(n_images_per_field):
                row: dict = {
                    "FIELD_ID": float(field_id),
                    "Image_ID": f"2019_0{500 + i}",
                    "mean_SOM": float(rng.uniform(2.0, 12.0)),
                    "soilTypes": "[TILL Bon]",
                }
                for col in [
                    "BI_mean",
                    "CI_mean",
                    "NDMI_mean",
                    "OMI_mean",
                    "RI_mean",
                    "SI_mean",
                    "EVI_mean",
                    "SAVI_mean",
                    "NDVI_mean",
                    "BSI_mean",
                    "CAI_mean",
                    "BI_stdDev",
                    "CI_stdDev",
                    "NDMI_stdDev",
                    "OMI_stdDev",
                    "RI_stdDev",
                    "SI_stdDev",
                    "EVI_stdDev",
                    "SAVI_stdDev",
                    "NDVI_stdDev",
                    "BSI_stdDev",
                    "CAI_stdDev",
                ]:
                    row[col] = float(rng.uniform(-1.0, 1.0))
                rows.append(row)
        return pd.DataFrame(rows)

    def test_preprocess_returns_data_mlb_and_bounds(self):
        df = self._make_df()
        data, mlb, bounds = SOMMLBackend()._preprocess(df)
        assert "log_SOM" in data.columns
        assert "TILL Bon" in data.columns  # one-hot column from soilTypes
        assert isinstance(bounds, tuple) and len(bounds) == 2
        assert bounds[0] < bounds[1]
        assert "TILL Bon" in mlb.classes_.tolist()

    def test_preprocess_drops_missing_mean_som(self):
        df = self._make_df(n_fields=2)
        df.loc[0, "mean_SOM"] = None
        data, _, _ = SOMMLBackend()._preprocess(df)
        assert data["mean_SOM"].isna().sum() == 0

    def test_preprocess_for_predict_matches_training_encoding(self):
        """A field's rows, encoded via preprocess_for_predict using the
        training pool's fitted mlb/bounds, must produce the same one-hot
        columns as the training data itself (transform, not fit_transform)."""
        df = self._make_df()
        backend = SOMMLBackend()
        data, mlb, bounds = backend._preprocess(df)

        one_field_raw = df[df["FIELD_ID"] == 0.0]
        predicted = backend.preprocess_for_predict(one_field_raw, mlb, bounds)

        assert "log_SOM" in predicted.columns
        assert "TILL Bon" in predicted.columns
        assert len(predicted) == len(one_field_raw)

    def test_preprocess_for_predict_uses_passed_in_bounds_not_recomputed(self):
        """The whole point of the fit/transform split: prediction-time rows
        must be filtered using the TRAINING pool's bounds, not bounds
        recomputed on the (possibly tiny) prediction-time subset. Pass in
        artificially narrow bounds and confirm a row that would pass the
        training pool's own natural quantiles gets filtered out anyway,
        proving the passed-in bounds are actually what's used."""
        df = self._make_df()
        backend = SOMMLBackend()
        _, mlb, natural_bounds = backend._preprocess(df)

        one_field_raw = df[df["FIELD_ID"] == 0.0]
        # Sanity check: this field's rows pass the training pool's own
        # natural bounds (the split shouldn't filter them under normal use).
        under_natural_bounds = backend.preprocess_for_predict(
            one_field_raw, mlb, natural_bounds
        )
        assert len(under_natural_bounds) == len(one_field_raw)

        # Artificially narrow bounds that exclude every row's log_SOM value.
        import numpy as np

        log_som_values = np.log10(one_field_raw["mean_SOM"])
        impossible_bounds = (
            float(log_som_values.min()) - 10.0,
            float(log_som_values.min()) - 5.0,
        )
        under_narrow_bounds = backend.preprocess_for_predict(
            one_field_raw, mlb, impossible_bounds
        )
        assert under_narrow_bounds.empty

    def test_preprocess_for_predict_filters_missing_mean_som(self):
        df = self._make_df(n_fields=1)
        df.loc[0, "mean_SOM"] = None
        backend = SOMMLBackend()
        _, mlb, bounds = backend._preprocess(self._make_df())
        predicted = backend.preprocess_for_predict(df, mlb, bounds)
        assert len(predicted) == len(df) - 1

    def test_preprocess_for_predict_empty_input_returns_empty(self):
        backend = SOMMLBackend()
        _, mlb, bounds = backend._preprocess(self._make_df())
        empty = self._make_df(n_fields=0)
        result = backend.preprocess_for_predict(empty, mlb, bounds)
        assert result.empty


# Recorded from _run_scenario before it was split into helpers; see
# test_run_scenario_output_is_pinned.
_PINNED_SCENARIO_OUTPUT: dict[str, dict] = {
    "noise": {
        "summary": {
            "n_images_used": 4,
            "val_r2": -0.34585725674746315,
            "MAE_log": 0.15446324471099943,
            "RMSE_log": 0.18342401192306884,
            "R2_log": 0.08966370640903865,
            "MAE_lin": 2.306522425180881,
            "RMSE_lin": 2.6282464555829796,
            "R2_lin": 0.06788314482788982,
        },
        "selected_features": [
            "BI_mean",
            "CI_mean",
            "NDMI_mean",
            "OMI_mean",
            "RI_mean",
            "SI_mean",
            "EVI_mean",
            "SAVI_mean",
            "NDVI_mean",
            "BSI_mean",
        ],
        "smearing_factor": 1.1531308328433383,
        "production_metrics": {
            "MAE_log": 0.189079430408382,
            "RMSE_log": 0.22140528300488677,
            "R2_log": -0.31215067362016535,
            "MAE_lin": 2.7809242076367147,
            "RMSE_lin": 3.2953803142697846,
            "R2_lin": -0.39754746621314196,
            "n_rows": 84,
            "n_fields": 20,
            "n_folds": 5,
        },
        "preds": [
            (0, 0.8940897138987887),
            (1, 0.838873221036107),
            (2, 0.834121935428822),
            (3, 0.8127582269517006),
            (4, 0.7700793810962359),
            (5, 0.8402958681180499),
            (6, 0.7259610988059731),
            (7, 0.8453774313940494),
            (8, 0.8349474793564365),
            (9, 0.8666332223882314),
            (10, 0.8096435428890127),
            (11, 0.824798880356739),
            (12, 0.7862705818587296),
            (13, 0.7849009100676699),
            (14, 0.8797682242993823),
            (15, 0.8340531378987578),
            (16, 0.7825693100495303),
            (17, 0.7464673550287276),
            (18, 0.7990885068819132),
            (19, 0.7668512152888435),
        ],
        "cv_checksum": 3983.8062962877975,
        "prod_pred": [0.8931361849026821, 0.7655487965646616, 0.7265510312968867],
    },
    "ndvi": {
        "summary": {
            "n_images_used": 4,
            "val_r2": 0.9793018920731473,
            "MAE_log": 0.02244193114637334,
            "RMSE_log": 0.02964561106404982,
            "R2_log": 0.9603633543517822,
            "MAE_lin": 0.26782077295295564,
            "RMSE_lin": 0.33957163586837114,
            "R2_lin": 0.9737957390118066,
        },
        "selected_features": ["EVI_mean", "NDVI_mean"],
        "smearing_factor": 1.0005539506761643,
        "production_metrics": {
            "MAE_log": 0.021761362823264255,
            "RMSE_log": 0.029045143293430286,
            "R2_log": 0.9700883838558293,
            "MAE_lin": 0.28907558439655545,
            "RMSE_lin": 0.35115210989526874,
            "R2_lin": 0.9799274158990364,
            "n_rows": 84,
            "n_fields": 20,
            "n_folds": 5,
        },
        "preds": [
            (0, 0.8410017133282728),
            (1, 0.7243292582869959),
            (2, 0.9545961729667924),
            (3, 0.8842261342042025),
            (4, 0.9387818680959928),
            (5, 0.5245679417849967),
            (6, 0.8348143060918731),
            (7, 0.7030011344239953),
            (8, 0.9904470068620423),
            (9, 0.6265388511291048),
            (10, 0.5931988066934926),
            (11, 0.7042184010772655),
            (12, 0.7969707015599312),
            (13, 0.6873979393792495),
            (14, 0.6753275900093108),
            (15, 0.8334216153949667),
            (16, 0.8085186868045067),
            (17, 0.6903228895327211),
            (18, 0.5246977111797854),
            (19, 1.0345256052791052),
        ],
        "cv_checksum": 4134.288738881609,
        "prod_pred": [0.8521688664385744, 0.9183286305626036, 0.6247530393067493],
    },
}


@pytest.mark.unit
class TestRunScenarioProductionArtifacts:
    def _make_df(
        self,
        n_fields: int = 20,
        n_images_per_field: int = 5,
        som_follows_ndvi: bool = False,
    ) -> pd.DataFrame:
        """Random rows; with som_follows_ndvi, mean_SOM tracks NDVI_mean.

        Pure noise makes LassoCV keep no feature (its fallback path); the NDVI
        signal makes it select a real subset.
        """
        rng = np.random.default_rng(42)
        rows = []
        for field_id in range(n_fields):
            for i in range(n_images_per_field):
                row: dict = {
                    "FIELD_ID": float(field_id),
                    "Image_ID": f"2019_0{500 + i}",
                    "mean_SOM": float(rng.uniform(2.0, 12.0)),
                    "soilTypes": "[TILL Bon]",
                }
                for col in [
                    "BI_mean",
                    "CI_mean",
                    "NDMI_mean",
                    "OMI_mean",
                    "RI_mean",
                    "SI_mean",
                    "EVI_mean",
                    "SAVI_mean",
                    "NDVI_mean",
                    "BSI_mean",
                    "CAI_mean",
                    "BI_stdDev",
                    "CI_stdDev",
                    "NDMI_stdDev",
                    "OMI_stdDev",
                    "RI_stdDev",
                    "SI_stdDev",
                    "EVI_stdDev",
                    "SAVI_stdDev",
                    "NDVI_stdDev",
                    "BSI_stdDev",
                    "CAI_stdDev",
                ]:
                    row[col] = float(rng.uniform(-1.0, 1.0))
                if som_follows_ndvi:
                    row["mean_SOM"] = (
                        7.0 + 4.0 * row["NDVI_mean"] + 0.1 * (row["mean_SOM"] - 7.0)
                    )
                rows.append(row)
        return pd.DataFrame(rows)

    def test_run_scenario_returns_three_tuple_with_artifacts(self):
        backend = SOMMLBackend()
        df = self._make_df()
        data, _, _ = backend._preprocess(df)
        unique_fields = data["FIELD_ID"].unique()
        rng = np.random.default_rng(0)
        test_fields = rng.choice(unique_fields, size=4, replace=False)
        train_fields = np.setdiff1d(unique_fields, test_fields)
        train_data = data[data["FIELD_ID"].isin(train_fields)].copy()
        test_data = data[data["FIELD_ID"].isin(test_fields)].copy()
        feats = [
            "BI_mean",
            "CI_mean",
            "NDMI_mean",
            "OMI_mean",
            "RI_mean",
            "SI_mean",
            "EVI_mean",
            "SAVI_mean",
            "NDVI_mean",
            "BSI_mean",
            "CAI_mean",
            "TILL Bon",
        ]

        summary, preds, artifacts = backend._run_scenario(
            train_data, test_data, feats, "S1_spec_soil"
        )

        for key in (
            "scaler",
            "selected_features",
            "feat_idx",
            "col_means",
            "rf_production",
            "smearing_factor",
            "n_test_fields",
        ):
            assert key in artifacts, f"Missing artifact: {key}"
        assert artifacts["n_test_fields"] == len(test_fields)

    def _scenario_artifacts(self, n_test_fields: int = 1) -> tuple[dict, pd.DataFrame]:
        backend = SOMMLBackend()
        data, _mlb, _bounds = backend._preprocess(self._make_df())
        test_fields = sorted(data["FIELD_ID"].unique())[:n_test_fields]
        train_data = data[~data["FIELD_ID"].isin(test_fields)].copy()
        test_data = data[data["FIELD_ID"].isin(test_fields)].copy()
        feats = [
            "BI_mean",
            "CI_mean",
            "NDMI_mean",
            "OMI_mean",
            "RI_mean",
            "SI_mean",
            "EVI_mean",
            "SAVI_mean",
            "NDVI_mean",
            "BSI_mean",
            "CAI_mean",
            "TILL Bon",
        ]
        _summary, _preds, artifacts = backend._run_scenario(
            train_data, test_data, feats, "S1_spec_soil"
        )
        return artifacts, data

    @pytest.mark.parametrize("case", ["noise", "ndvi"])
    def test_run_scenario_output_is_pinned(self, case: str):
        """_run_scenario is deterministic (RANDOM_STATE, n_jobs=1): pin its output.

        Values recorded from the code before _run_scenario was split into
        helpers. "noise" takes the LassoCV fallback (no non-zero coefficient);
        "ndvi" selects a real feature subset. A refactor must leave them
        unchanged; a deliberate change to the algorithm, or a
        scikit-learn/numpy bump that moves them, means re-recording them here
        and bumping BUNDLE_FORMAT_VERSION if cached bundles become wrong to
        serve.
        """
        expected = _PINNED_SCENARIO_OUTPUT[case]
        backend = SOMMLBackend()
        data, _mlb, _bounds = backend._preprocess(
            self._make_df(som_follows_ndvi=case == "ndvi")
        )
        test_fields = sorted(data["FIELD_ID"].unique())[:4]
        train_data = data[~data["FIELD_ID"].isin(test_fields)].copy()
        test_data = data[data["FIELD_ID"].isin(test_fields)].copy()
        feats = [
            "BI_mean",
            "CI_mean",
            "NDMI_mean",
            "OMI_mean",
            "RI_mean",
            "SI_mean",
            "EVI_mean",
            "SAVI_mean",
            "NDVI_mean",
            "BSI_mean",
            "CAI_mean",
            "TILL Bon",
        ]

        summary, preds, artifacts = backend._run_scenario(
            train_data, test_data, feats, "S1_spec_soil"
        )

        assert (summary.pop("scenario"), summary.pop("algo")) == (
            "S1_spec_soil",
            "RandomForest",
        )
        assert summary == pytest.approx(expected["summary"], rel=1e-9)
        assert [p["row_id"] for p in preds] == [r for r, _ in expected["preds"]]
        assert [p["y_pred_log"] for p in preds] == pytest.approx(
            [y for _, y in expected["preds"]], rel=1e-9
        )
        assert artifacts["selected_features"] == expected["selected_features"]
        assert artifacts["smearing_factor"] == pytest.approx(
            expected["smearing_factor"], rel=1e-9
        )
        production_metrics = dict(artifacts["production_metrics"])
        assert production_metrics.pop("estimate") == "grouped_cv"
        assert production_metrics == pytest.approx(
            expected["production_metrics"], rel=1e-9
        )
        # Weighted by sorted key position, so values keyed to the wrong row move it.
        cv_items = sorted(artifacts["cv_predictions"].items())
        assert len(cv_items) == 100
        assert sum((i + 1) * v for i, (_key, v) in enumerate(cv_items)) == (
            pytest.approx(expected["cv_checksum"], rel=1e-9)
        )
        assert artifacts["rf_production"].predict(
            artifacts["_x_production"][:3]
        ).tolist() == pytest.approx(expected["prod_pred"], rel=1e-9)

    def test_no_fold_model_sees_a_field_it_predicts(self):
        """Each fold's model is trained only on fields outside that fold.

        A served prediction never comes from a RandomForest that saw any
        image of the predicted field. Feature and image selection are shared
        across folds, so this does not cover them.
        """
        artifacts, data = self._scenario_artifacts()
        folds = artifacts["_cv_folds"]

        assert len(folds) == 5
        for fold in folds:
            assert fold["held_out"]
            assert fold["held_out"].isdisjoint(fold["trained_on"])
        held_out_fields = set().union(*(fold["held_out"] for fold in folds))
        assert held_out_fields == {int(f) for f in data["FIELD_ID"].unique()}

    def test_every_labelled_row_has_a_cv_prediction(self):
        """Rows dropped by the image filter must be covered too, otherwise the
        serving path falls back to rf_production, which saw the field."""
        artifacts, data = self._scenario_artifacts()
        expected_keys = {
            (int(row["FIELD_ID"]), str(row["Image_ID"]))
            for _idx, row in data.iterrows()
        }

        assert set(artifacts["cv_predictions"]) == expected_keys
        assert all(np.isfinite(v) for v in artifacts["cv_predictions"].values())

    def test_production_model_has_no_out_of_bag_scoring(self):
        artifacts, _data = self._scenario_artifacts()
        assert artifacts["rf_production"].oob_score is False
        assert artifacts["production_metrics"]["estimate"] == "grouped_cv"

    def test_production_smearing_factor_is_not_degenerate(self):
        """The smearing factor must come from cross-validated residuals.

        Computed from in-sample RandomForest predictions the residuals
        collapse toward zero and the factor toward 1.0, which silently
        disables the retransformation-bias correction it exists to apply.
        """
        artifacts, _data = self._scenario_artifacts()

        rf = artifacts["rf_production"]
        in_sample_resid = artifacts["_y_production"] - rf.predict(
            artifacts["_x_production"]
        )
        in_sample_factor = float(np.mean(10.0**in_sample_resid))

        # In-sample residuals are near zero, so their factor sits on 1.0.
        assert in_sample_factor == pytest.approx(1.0, abs=0.05)
        assert artifacts["smearing_factor"] != pytest.approx(in_sample_factor, abs=1e-9)

    def test_grouped_cv_rejects_a_single_field(self):
        artifacts, data = self._scenario_artifacts()
        one_field = data[data["FIELD_ID"] == data["FIELD_ID"].iloc[0]]
        with pytest.raises(ValueError, match="at least two fields"):
            SOMMLBackend._grouped_cv_predictions(
                one_field,
                one_field,
                _FeatureTransform(
                    ["BI_mean", "CI_mean"],
                    one_field[["BI_mean", "CI_mean"]].mean(),
                    StandardScaler().fit(one_field[["BI_mean", "CI_mean"]].values),
                    [0, 1],
                ),
            )

    def test_production_model_trained_on_test_data_plus_good_train_images(self):
        """The production model's training set must be exactly train_final
        (the noise-filtered 'good' images from train_data) plus every row of
        test_data (unconditionally) — not the full unfiltered train_data,
        and not missing any test_data rows. Verified by capturing the actual
        row count RandomForestRegressor.fit() was called with, not just by
        smoke-testing that predict() runs."""
        from unittest.mock import patch as mock_patch

        from sklearn.ensemble import RandomForestRegressor

        backend = SOMMLBackend()
        df = self._make_df()
        data, _, _ = backend._preprocess(df)
        unique_fields = data["FIELD_ID"].unique()
        rng = np.random.default_rng(0)
        test_fields = rng.choice(unique_fields, size=4, replace=False)
        train_fields = np.setdiff1d(unique_fields, test_fields)
        train_data = data[data["FIELD_ID"].isin(train_fields)].copy()
        test_data = data[data["FIELD_ID"].isin(test_fields)].copy()
        feats = [
            "BI_mean",
            "CI_mean",
            "NDMI_mean",
            "OMI_mean",
            "RI_mean",
            "SI_mean",
            "EVI_mean",
            "SAVI_mean",
            "NDVI_mean",
            "BSI_mean",
            "CAI_mean",
            "TILL Bon",
        ]

        fit_call_row_counts: list[int] = []
        original_fit = RandomForestRegressor.fit

        def spy_fit(self_rf, X, y, *args, **kwargs):
            fit_call_row_counts.append(len(X))
            return original_fit(self_rf, X, y, *args, **kwargs)

        with mock_patch.object(RandomForestRegressor, "fit", spy_fit):
            _, _, artifacts = backend._run_scenario(
                train_data, test_data, feats, "S1_spec_soil"
            )

        # _run_scenario fits several RandomForestRegressor instances during
        # the progressive image-selection passes (rf_base, n_estimators=50)
        # plus the two final n_estimators=200 fits (rf_final for evaluation,
        # rf_production for serving) — the production fit is the LAST call.
        final_production_row_count = fit_call_row_counts[-1]

        # Reconstruct train_final exactly as _run_scenario does, to compute
        # the expected row count independently of the implementation.
        # artifacts doesn't expose train_final directly, so derive the
        # expected count from what we can observe: the production set must
        # be strictly larger than test_data alone (it includes train rows
        # too) and must be smaller than train_data-plus-test_data UNLESS the
        # image-quality filter kept every single train image (verify the
        # filter actually dropped something in this fixture, so the
        # assertion below is a genuine, non-vacuous check).
        unfiltered_composition = len(train_data) + len(test_data)
        assert final_production_row_count > len(test_data), (
            "production model's training set must include train rows too, "
            "not just test_data"
        )
        assert final_production_row_count <= unfiltered_composition, (
            "production model's training set must not exceed train_data + "
            "test_data combined"
        )
        assert final_production_row_count < unfiltered_composition, (
            "production model was trained on the full unfiltered train_data "
            "plus test_data — the image-quality filter (train_final) was not "
            "applied. Expected fewer rows than train_data + test_data."
        )

        # Smoke check retained: the fitted model can actually predict.
        X_test_scaled = artifacts["scaler"].transform(
            test_data[feats].fillna(artifacts["col_means"]).values
        )[:, artifacts["feat_idx"]]
        preds = artifacts["rf_production"].predict(X_test_scaled)
        assert len(preds) == len(test_data)

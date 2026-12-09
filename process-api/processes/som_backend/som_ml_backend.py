# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2026 Hamed Etezadi
# SPDX-FileCopyrightText: 2026 Jérémie Durand
"""SOM image-level ML backend.

Wraps the RandomForest SOM prediction pipeline (originally machine_learning_image_level.py
by Hamed Etezadi, updated to Jadid-30Jan2026 algorithm) as a callable class. Accepts a
pre-loaded feature DataFrame and returns JSON-serialisable prediction and metric dicts.
"""

from __future__ import annotations

import logging
import warnings
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.exceptions import ConvergenceWarning
from sklearn.linear_model import Lasso, LassoCV
from sklearn.metrics import (
    mean_absolute_error,
    r2_score,
    root_mean_squared_error,
)
from sklearn.model_selection import GroupKFold, GroupShuffleSplit
from sklearn.preprocessing import MultiLabelBinarizer, StandardScaler

logger = logging.getLogger(__name__)

warnings.filterwarnings("ignore", category=ConvergenceWarning)
warnings.filterwarnings("ignore", category=UserWarning, module="sklearn")

RANDOM_STATE = 42
TEST_FIELD_RATIO = 0.2
DROP_THRESHOLD = 0.01
MIN_INNER_TRAIN_ROWS = 30
MIN_IMAGE_ROWS = 10
CV_FOLDS = 5

BARESAIL_GLOB = "BareSoil_TOPCLI_*.parquet"

SPECTRAL_MEANS = [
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
]
SPECTRAL_STDS = [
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
]
TOPO_COLS = ["elevation_mean", "slope_mean", "aspect_mean"]
CLIM_COLS = ["BIO1_mean", "BIO12_mean"]
BASE_COLS = ["FIELD_ID", "Image_ID", "mean_SOM", "soilTypes"]


def parse_soil_list(s: Any) -> list[str]:
    """Parse a soil type string like '[TILL Bon, SABLE Mauvais]' into a list."""
    s = str(s).strip("[]").replace("'", "")
    return [t.strip() for t in s.split(",") if t.strip()]


@dataclass(frozen=True)
class _FeatureTransform:
    """The scaling and feature subset fitted on inner-train, shared by every model."""

    independent_vars: list[str]
    col_means: pd.Series
    scaler: StandardScaler
    feat_idx: list[int]

    def features(self, frame: pd.DataFrame) -> np.ndarray:
        """Return frame's rows mean-filled, scaled and cut to the selected features."""
        values = frame[self.independent_vars].fillna(self.col_means).values
        return self.scaler.transform(values)[:, self.feat_idx]


@dataclass(frozen=True)
class _InnerFit:
    """What _run_scenario fits on the inner split of train_data."""

    transform: _FeatureTransform
    selected_features: list[str]
    lasso_alpha: float
    train_df: pd.DataFrame
    X_val: np.ndarray
    y_val: np.ndarray


class SOMMLBackend:
    """RandomForest SOM image-level prediction pipeline (Jadid-30Jan2026 algorithm)."""

    def _preprocess(
        self, data_df: pd.DataFrame
    ) -> tuple[pd.DataFrame, MultiLabelBinarizer, tuple[float, float]]:
        """Clean, filter outliers, and one-hot encode soil types.

        Call this exactly once, on the full training pool, at training time
        only. It FITS the MultiLabelBinarizer and COMPUTES the outlier
        bounds from whatever data is passed in — calling it again on a
        prediction-time subset would refit the encoder and recompute the
        bounds from that (possibly tiny) subset, silently reintroducing
        train/predict skew. Use preprocess_for_predict() for prediction-time
        rows instead — it takes this method's fitted mlb/bounds as arguments
        and only ever transforms with them, never refits.

        Returns the processed DataFrame, the fitted MultiLabelBinarizer
        (needed to encode soilTypes identically at prediction time), and the
        log_SOM outlier bounds (lo, hi) used for filtering (needed to apply
        the same filter to prediction-time rows).
        """
        data = data_df.dropna(subset=["mean_SOM"]).copy()

        log_som = np.log10(data["mean_SOM"])
        q1, q3 = log_som.quantile(0.25), log_som.quantile(0.75)
        iqr = q3 - q1
        lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        data = data[(log_som >= lo) & (log_som <= hi)].copy()
        data["log_SOM"] = np.log10(data["mean_SOM"])

        data["soilTypes_parsed"] = data["soilTypes"].apply(parse_soil_list)
        mlb = MultiLabelBinarizer()
        soil_features = mlb.fit_transform(data["soilTypes_parsed"])
        soil_feature_names = mlb.classes_.tolist()
        soil_df = pd.DataFrame(
            soil_features, columns=soil_feature_names, index=data.index
        )
        data = pd.concat([data, soil_df], axis=1)
        return data, mlb, (float(lo), float(hi))

    def preprocess_for_predict(
        self,
        field_raw_df: pd.DataFrame,
        mlb: MultiLabelBinarizer,
        log_som_bounds: tuple[float, float],
    ) -> pd.DataFrame:
        """Apply the same cleaning/filtering/encoding as training, using
        already-fitted artifacts (transform, not fit) so prediction-time
        rows are processed identically to how the training pool was.

        `mlb` and `log_som_bounds` must come from a prior call to
        _preprocess() on the full training pool — never compute them fresh
        here. Doing so would defeat the entire purpose of this split: a
        prediction-time subset's own quantiles are not a valid outlier
        boundary, and refitting the encoder could produce different/missing
        one-hot columns than what the trained model expects.
        """
        if field_raw_df.empty:
            return field_raw_df
        data = field_raw_df.dropna(subset=["mean_SOM"]).copy()
        if data.empty:
            return data
        data["log_SOM"] = np.log10(data["mean_SOM"])
        lo, hi = log_som_bounds
        data = data[(data["log_SOM"] >= lo) & (data["log_SOM"] <= hi)].copy()
        if data.empty:
            return data
        data["soilTypes_parsed"] = data["soilTypes"].apply(parse_soil_list)
        soil_features = mlb.transform(data["soilTypes_parsed"])
        soil_df = pd.DataFrame(
            soil_features, columns=mlb.classes_.tolist(), index=data.index
        )
        data = pd.concat([data, soil_df], axis=1)
        return data

    def run(
        self,
        data_df: pd.DataFrame,
        scenarios: list[str] | None = None,
        show_plots: bool = False,
        target_field_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        """Run the full SOM prediction pipeline on the supplied feature DataFrame.

        Args:
            data_df: DataFrame with ALL available training data (all GEE fields).
            scenarios: Scenario keys to run. Defaults to all three.
            show_plots: Unused (kept for API compatibility).
            target_field_ids: If provided, these field IDs become the test set and
                all other fields are used for training. Enables predictions for
                specific user-selected farms. If None, a random 20% split is used.

        Returns:
            {"predictions": [...], "metrics": [...], "artifacts": {...},
            "mlb": MultiLabelBinarizer, "log_som_bounds": (lo, hi)}
        """
        if scenarios is None:
            scenarios = ["S1_spec_soil", "S2_spec_soil_topo", "S3_spec_soil_topo_clim"]

        missing_base = [c for c in BASE_COLS if c not in data_df.columns]
        if missing_base:
            raise ValueError(f"Missing required columns: {missing_base}")

        missing_spectral = [
            c for c in SPECTRAL_MEANS + SPECTRAL_STDS if c not in data_df.columns
        ]
        if missing_spectral:
            raise ValueError(f"Missing spectral columns: {missing_spectral}")

        data, mlb, log_som_bounds = self._preprocess(data_df)
        soil_feature_names = mlb.classes_.tolist()

        spectral_cols = SPECTRAL_MEANS + SPECTRAL_STDS
        present_topo = [c for c in TOPO_COLS if c in data.columns]
        present_clim = [c for c in CLIM_COLS if c in data.columns]

        scenario_features: dict[str, list[str]] = {
            "S1_spec_soil": spectral_cols + soil_feature_names,
            "S2_spec_soil_topo": spectral_cols + soil_feature_names + present_topo,
            "S3_spec_soil_topo_clim": spectral_cols
            + soil_feature_names
            + present_topo
            + present_clim,
        }

        unique_fields = data["FIELD_ID"].unique()
        if target_field_ids:
            target_as_float = [float(fid) for fid in target_field_ids]
            test_fields = np.array(
                [fid for fid in target_as_float if fid in unique_fields]
            )
            if len(test_fields) == 0:
                raise ValueError(
                    f"None of the requested field IDs {target_field_ids} have GEE data."
                )
            train_fields = np.setdiff1d(unique_fields, test_fields)
        else:
            rng = np.random.default_rng(RANDOM_STATE)
            n_test = max(1, int(TEST_FIELD_RATIO * len(unique_fields)))
            test_fields = rng.choice(unique_fields, size=n_test, replace=False)
            train_fields = np.setdiff1d(unique_fields, test_fields)

        train_data = data[data["FIELD_ID"].isin(train_fields)].copy()
        test_data = data[data["FIELD_ID"].isin(test_fields)].copy()

        all_summaries: list[dict[str, Any]] = []
        all_preds: list[dict[str, Any]] = []
        all_artifacts: dict[str, Any] = {}

        for scenario_tag in scenarios:
            if scenario_tag not in scenario_features:
                logger.warning("Unknown scenario %s — skipping.", scenario_tag)
                continue
            feats = [c for c in scenario_features[scenario_tag] if c in data.columns]
            if len(feats) < 2:
                logger.warning(
                    "Scenario %s has too few features — skipping.", scenario_tag
                )
                continue

            try:
                summary, preds, artifacts = self._run_scenario(
                    train_data, test_data, feats, scenario_tag
                )
                all_summaries.append(summary)
                all_preds.extend(preds)
                all_artifacts[scenario_tag] = artifacts
            except Exception as exc:
                logger.error("Scenario %s failed: %s", scenario_tag, exc, exc_info=True)

        return {
            "predictions": all_preds,
            "metrics": all_summaries,
            "artifacts": all_artifacts,
            "mlb": mlb,
            "log_som_bounds": log_som_bounds,
        }

    def _run_scenario(
        self,
        train_data: pd.DataFrame,
        test_data: pd.DataFrame,
        independent_vars: list[str],
        scenario_tag: str,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        """Jadid algorithm: inner-split LassoCV FS → GroupKFold image ranking →
        val-based best_i → final RF (rf_final), evaluated once against
        test_data to produce `summary`/`preds`.

        rf_final exists purely to produce an honest held-out evaluation score
        before test_data gets folded into the production training set, so
        `summary`'s metrics describe rf_final's accuracy, not rf_production's
        (see _fit_production_model).

        Returns (summary, preds, artifacts) — artifacts bundles everything
        needed to serve predictions later without retraining: scaler,
        selected_features, feat_idx, col_means, rf_production,
        cv_predictions, smearing_factor (from the cross-validated residuals,
        not rf_final's), production_metrics and n_test_fields.
        """
        inner = self._fit_inner(train_data, independent_vars)
        selected_final_ids, best_val_r2 = self._select_images(inner)
        train_final, rf_final, smearing_factor = self._fit_final_model(
            train_data, selected_final_ids, inner.transform
        )
        summary, preds = self._evaluate_on_test(
            rf_final,
            smearing_factor,
            inner.transform.features(test_data),
            test_data,
            scenario_tag,
            len(selected_final_ids),
            best_val_r2,
        )
        artifacts = self._production_artifacts(
            train_data, test_data, train_final, inner
        )
        return summary, preds, artifacts

    def _fit_inner(
        self, train_data: pd.DataFrame, independent_vars: list[str]
    ) -> _InnerFit:
        """Split train_data by field, then fit the scaler and LASSO on inner-train."""
        col_means = train_data[independent_vars].mean()

        X_train_raw = train_data[independent_vars].fillna(col_means).values
        y_train = train_data["log_SOM"].values
        inner_tr_idx, inner_val_idx = self._inner_split(
            X_train_raw, y_train, train_data["FIELD_ID"].values
        )

        # Scaler fit on inner-train only
        scaler = StandardScaler()
        X_tr_in = scaler.fit_transform(X_train_raw[inner_tr_idx])
        X_val_in = scaler.transform(X_train_raw[inner_val_idx])

        lasso_alpha, selected_features, feat_idx = self._select_features(
            X_tr_in, y_train[inner_tr_idx], independent_vars
        )
        return _InnerFit(
            transform=_FeatureTransform(independent_vars, col_means, scaler, feat_idx),
            selected_features=selected_features,
            lasso_alpha=lasso_alpha,
            train_df=train_data.iloc[inner_tr_idx].reset_index(drop=True),
            X_val=X_val_in[:, feat_idx],
            y_val=y_train[inner_val_idx],
        )

    @staticmethod
    def _inner_split(
        X_train_raw: np.ndarray, y_train: np.ndarray, g_train: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Split train rows by FIELD_ID: 20% inner-val, the rest inner-train.

        With fewer than three fields, every row is both inner-train and
        inner-val (degenerate case).
        """
        if len(np.unique(g_train)) >= 3:
            gss = GroupShuffleSplit(
                n_splits=1, test_size=0.2, random_state=RANDOM_STATE
            )
            return next(gss.split(X_train_raw, y_train, g_train))
        return np.arange(len(X_train_raw)), np.arange(len(X_train_raw))

    @staticmethod
    def _select_features(
        X_tr_in: np.ndarray, y_tr_in: np.ndarray, independent_vars: list[str]
    ) -> tuple[float, list[str], list[int]]:
        """LassoCV feature selection on inner-train only.

        Returns:
            (LassoCV alpha, selected feature names, their column indices).
            With no non-zero coefficient, the ten largest are kept.
        """
        lasso_cv = LassoCV(cv=5, random_state=RANDOM_STATE, max_iter=100000, n_jobs=1)
        lasso_cv.fit(X_tr_in, y_tr_in)
        coef = pd.Series(lasso_cv.coef_, index=independent_vars)
        selected = coef[coef != 0]
        if selected.empty:
            selected = coef.abs().sort_values(ascending=False).head(10)
        selected_features = selected.index.tolist()
        feat_idx = [independent_vars.index(f) for f in selected_features]
        return lasso_cv.alpha_, selected_features, feat_idx

    def _select_images(self, inner: _InnerFit) -> tuple[list[Any], float]:
        """Return the images the final model trains on and their inner-val R².

        Images are ranked, those whose addition drops the inner-val R² are
        removed, and the ranked prefix with the best R² is kept.
        """
        ranked_images = self._rank_images(
            inner.train_df, inner.transform, inner.lasso_alpha
        )

        # Progressive RF on inner-val (no test leakage)
        # n_estimators=50: these fits are for ranking/selection only, not final
        # prediction
        rf_base = RandomForestRegressor(
            n_estimators=50, random_state=RANDOM_STATE, n_jobs=1
        )
        val_results = self._validation_r2_curve(ranked_images, inner, rf_base)
        ranked_good = self._drop_bad_images(ranked_images, val_results)
        val_good_results = self._validation_r2_curve(ranked_good, inner, rf_base)
        best_i, best_val_r2 = self._best_image_count(val_good_results, len(ranked_good))
        return ranked_good.iloc[:best_i]["Image_ID"].tolist(), best_val_r2

    def _rank_images(
        self,
        inner_train_df: pd.DataFrame,
        transform: _FeatureTransform,
        lasso_alpha: float,
    ) -> pd.DataFrame:
        """Rank images by GroupKFold CV RMSE of a fixed-alpha Lasso, best first."""
        lasso_fixed = Lasso(alpha=lasso_alpha, max_iter=100000)
        image_scores: list[dict[str, Any]] = []

        for img_id, df_img in inner_train_df.groupby("Image_ID"):
            if df_img.shape[0] < MIN_IMAGE_ROWS:
                continue
            cv_rmse = self._image_cv_rmse(
                lasso_fixed,
                transform.features(df_img),
                df_img["log_SOM"].values,
                df_img["FIELD_ID"].values,
            )
            image_scores.append(
                {"Image_ID": img_id, "CV_RMSE": cv_rmse, "n": int(df_img.shape[0])}
            )

        if not image_scores:
            # Fallback: use all images unranked (happens with very small datasets)
            image_scores = [
                {"Image_ID": i, "CV_RMSE": 0.0, "n": 0}
                for i in inner_train_df["Image_ID"].unique()
            ]

        return pd.DataFrame(image_scores).sort_values("CV_RMSE").reset_index(drop=True)

    @staticmethod
    def _image_cv_rmse(
        lasso_fixed: Lasso, X_img: np.ndarray, y_img: np.ndarray, g_img: np.ndarray
    ) -> float:
        """Return the mean GroupKFold RMSE of the Lasso on one image's rows."""
        n_splits = max(2, min(3, len(np.unique(g_img))))
        cv_rmse: list[float] = []
        for tr_i, va_i in GroupKFold(n_splits=n_splits).split(
            X_img, y_img, groups=g_img
        ):
            lasso_fixed.fit(X_img[tr_i], y_img[tr_i])
            pred = lasso_fixed.predict(X_img[va_i])
            cv_rmse.append(float(root_mean_squared_error(y_img[va_i], pred)))
        return float(np.mean(cv_rmse))

    @staticmethod
    def _validation_r2_curve(
        ranked: pd.DataFrame, inner: _InnerFit, rf_base: RandomForestRegressor
    ) -> list[dict[str, Any]]:
        """Return the inner-val R² of rf_base trained on each ranked prefix.

        A prefix with fewer than MIN_INNER_TRAIN_ROWS rows is skipped. Each
        entry records the prefix length (Images_Used) and its last image.
        """
        results: list[dict[str, Any]] = []
        for i in range(1, len(ranked) + 1):
            selected_ids = ranked.iloc[:i]["Image_ID"].tolist()
            tr_scn = inner.train_df[inner.train_df["Image_ID"].isin(selected_ids)]
            if tr_scn.shape[0] < MIN_INNER_TRAIN_ROWS:
                continue
            rf_base.fit(inner.transform.features(tr_scn), tr_scn["log_SOM"].values)
            pred_val = rf_base.predict(inner.X_val)
            r2_val = (
                float(r2_score(inner.y_val, pred_val))
                if len(np.unique(inner.y_val)) >= 2
                else float("nan")
            )
            results.append(
                {
                    "Images_Used": i,
                    "R2_val": r2_val,
                    "img_id": ranked.iloc[i - 1]["Image_ID"],
                }
            )
        return results

    @staticmethod
    def _drop_bad_images(
        ranked_images: pd.DataFrame, val_results: list[dict[str, Any]]
    ) -> pd.DataFrame:
        """Remove images whose addition drops the inner-val R².

        An image is bad when its prefix scores more than DROP_THRESHOLD below
        the previous scored prefix. Keeps every image when all of them would
        be removed.
        """
        val_df = pd.DataFrame(val_results).reset_index(drop=True)
        bad_image_ids: set[str] = set()
        for k in range(1, len(val_df)):
            if val_df.loc[k, "R2_val"] < val_df.loc[k - 1, "R2_val"] - DROP_THRESHOLD:
                bad_image_ids.add(str(val_df.loc[k, "img_id"]))

        ranked_good = ranked_images[
            ~ranked_images["Image_ID"].isin(bad_image_ids)
        ].reset_index(drop=True)
        if ranked_good.empty:
            ranked_good = ranked_images.copy()
        return ranked_good

    @staticmethod
    def _best_image_count(
        val_good_results: list[dict[str, Any]], n_good: int
    ) -> tuple[int, float]:
        """Return the prefix length with the best inner-val R², and that R².

        Without any scored prefix, every good image is used and R² is NaN.
        """
        if not val_good_results:
            return n_good, float("nan")
        val_good_df = pd.DataFrame(val_good_results)
        best_idx = val_good_df["R2_val"].idxmax()
        return (
            int(val_good_df.loc[best_idx, "Images_Used"]),
            float(val_good_df.loc[best_idx, "R2_val"]),
        )

    @staticmethod
    def _fit_final_model(
        train_data: pd.DataFrame,
        selected_final_ids: list[Any],
        transform: _FeatureTransform,
    ) -> tuple[pd.DataFrame, RandomForestRegressor, float]:
        """Fit rf_final on the full outer train, selected images only.

        Returns:
            (train_final rows, rf_final, Duan smearing factor from its
            training residuals).
        """
        train_final = train_data[train_data["Image_ID"].isin(selected_final_ids)]
        X_train_final = transform.features(train_final)
        y_train_final = train_final["log_SOM"].values

        rf_final = RandomForestRegressor(
            n_estimators=200, random_state=RANDOM_STATE, n_jobs=1
        )
        rf_final.fit(X_train_final, y_train_final)

        # Duan smearing factor from training residuals
        y_train_pred = rf_final.predict(X_train_final)
        smearing_factor = float(np.mean(10.0 ** (y_train_final - y_train_pred)))
        return train_final, rf_final, smearing_factor

    @staticmethod
    def _evaluate_on_test(
        rf_final: RandomForestRegressor,
        smearing_factor: float,
        X_test_final: np.ndarray,
        test_data: pd.DataFrame,
        scenario_tag: str,
        n_images_used: int,
        best_val_r2: float,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Evaluate rf_final once on the held-out test fields.

        Returns:
            (summary metrics, one prediction row per test row).
        """
        y_test = test_data["log_SOM"].values
        y_test_lin = 10.0**y_test
        y_pred_log = rf_final.predict(X_test_final)
        y_pred_lin = (10.0**y_pred_log) * smearing_factor

        summary = {
            "scenario": scenario_tag,
            "algo": "RandomForest",
            "n_images_used": n_images_used,
            "val_r2": best_val_r2,
            "MAE_log": float(mean_absolute_error(y_test, y_pred_log)),
            "RMSE_log": float(root_mean_squared_error(y_test, y_pred_log)),
            "R2_log": float(r2_score(y_test, y_pred_log)),
            "MAE_lin": float(mean_absolute_error(y_test_lin, y_pred_lin)),
            "RMSE_lin": float(root_mean_squared_error(y_test_lin, y_pred_lin)),
            "R2_lin": float(r2_score(y_test_lin, y_pred_lin)),
        }
        preds = [
            {
                "row_id": int(idx),
                "FIELD_ID": int(row["FIELD_ID"]),
                "Image_ID": str(row["Image_ID"]),
                "y_true_lin": float(10.0 ** row["log_SOM"]),
                "y_pred_lin": float(y_pred_lin[i]),
                "y_true_log": float(row["log_SOM"]),
                "y_pred_log": float(y_pred_log[i]),
                "algo": "RandomForest",
                "scenario": scenario_tag,
            }
            for i, (idx, row) in enumerate(test_data.iterrows())
        ]
        return summary, preds

    def _production_artifacts(
        self,
        train_data: pd.DataFrame,
        test_data: pd.DataFrame,
        train_final: pd.DataFrame,
        inner: _InnerFit,
    ) -> dict[str, Any]:
        """Fit rf_production and return everything needed to serve it."""
        transform = inner.transform
        production_data = pd.concat([train_final, test_data], ignore_index=False)
        rf_production, X_production, y_production = self._fit_production_model(
            production_data, transform
        )

        labelled_data = pd.concat([train_data, test_data], ignore_index=False)
        cv_pred, cv_folds, production_cv_pred, production_smearing_factor = (
            self._production_cv(production_data, labelled_data, y_production, transform)
        )

        return {
            "scaler": transform.scaler,
            "selected_features": inner.selected_features,
            "feat_idx": transform.feat_idx,
            "col_means": transform.col_means,
            "rf_production": rf_production,
            "smearing_factor": production_smearing_factor,
            # Keyed by the row identity the serving path can reconstruct.
            "cv_predictions": {
                (int(row["FIELD_ID"]), str(row["Image_ID"])): float(cv_pred.loc[idx])
                for idx, row in labelled_data.iterrows()
            },
            "production_metrics": self._production_metrics(
                y_production,
                production_cv_pred,
                production_smearing_factor,
                int(production_data["FIELD_ID"].nunique()),
                len(cv_folds),
            ),
            "n_test_fields": int(test_data["FIELD_ID"].nunique()),
            "_x_production": X_production,
            "_y_production": y_production,
            "_cv_folds": cv_folds,
        }

    def _production_cv(
        self,
        production_data: pd.DataFrame,
        labelled_data: pd.DataFrame,
        y_production: np.ndarray,
        transform: _FeatureTransform,
    ) -> tuple[pd.Series, list[dict[str, set[int]]], np.ndarray, float]:
        """Cross-validate by field, and smear from the production rows' residuals.

        Every labelled row of a known field is answered with its field-grouped
        cross-validated prediction (_grouped_cv_predictions) instead of
        rf_production's, whose training saw that field; the fold's
        RandomForest never did. The scaler, LASSO feature subset
        and image selection are shared across folds, so they were fitted with
        the held-out fields that were in train_data.

        Returns:
            (CV prediction per labelled row, the folds, the CV predictions of
            the production rows, the Duan smearing factor of those rows).
        """
        cv_pred, cv_folds = self._grouped_cv_predictions(
            production_data,
            labelled_data,
            transform.independent_vars,
            transform.scaler,
            transform.feat_idx,
            transform.col_means,
        )
        production_cv_pred = cv_pred.loc[production_data.index].to_numpy()
        smearing_factor = float(np.mean(10.0 ** (y_production - production_cv_pred)))
        return cv_pred, cv_folds, production_cv_pred, smearing_factor

    @staticmethod
    def _fit_production_model(
        production_data: pd.DataFrame, transform: _FeatureTransform
    ) -> tuple[RandomForestRegressor, np.ndarray, np.ndarray]:
        """Fit rf_production on train_final plus ALL of test_data.

        rf_production uses the same selected features as rf_final and is
        trained on the same noise-filtered "good" images from train_data,
        plus unconditionally all of test_data's rows — they were never
        subject to the image-quality filter, and are genuine additional
        labeled examples once we're no longer treating them as a strict
        held-out set for this model.
        rf_production answers rows of fields never seen at training time.
        Because it has seen test_data, rf_final's test metrics are not its
        expected accuracy.

        Returns:
            (rf_production, its feature matrix, its log_SOM targets).
        """
        X_production = transform.features(production_data)
        y_production = production_data["log_SOM"].values
        rf_production = RandomForestRegressor(
            n_estimators=200, random_state=RANDOM_STATE, n_jobs=1
        )
        rf_production.fit(X_production, y_production)
        return rf_production, X_production, y_production

    @staticmethod
    def _production_metrics(
        y_production: np.ndarray,
        production_cv_pred: np.ndarray,
        smearing_factor: float,
        n_fields: int,
        n_folds: int,
    ) -> dict[str, Any]:
        """Score the field-grouped CV predictions of the production rows."""
        y_production_lin = 10.0**y_production
        production_cv_pred_lin = (10.0**production_cv_pred) * smearing_factor
        return {
            "MAE_log": float(mean_absolute_error(y_production, production_cv_pred)),
            "RMSE_log": float(
                root_mean_squared_error(y_production, production_cv_pred)
            ),
            "R2_log": float(r2_score(y_production, production_cv_pred)),
            "MAE_lin": float(
                mean_absolute_error(y_production_lin, production_cv_pred_lin)
            ),
            "RMSE_lin": float(
                root_mean_squared_error(y_production_lin, production_cv_pred_lin)
            ),
            "R2_lin": float(r2_score(y_production_lin, production_cv_pred_lin)),
            "n_rows": int(y_production.size),
            "n_fields": n_fields,
            "n_folds": n_folds,
            "estimate": "grouped_cv",
        }

    @staticmethod
    def _grouped_cv_predictions(
        production_data: pd.DataFrame,
        labelled_data: pd.DataFrame,
        independent_vars: list[str],
        scaler: StandardScaler,
        feat_idx: list[int],
        col_means: pd.Series,
    ) -> tuple[pd.Series, list[dict[str, set[int]]]]:
        """Field-grouped cross-validated log-SOM predictions for labelled rows.

        Fields are split into CV_FOLDS groups with GroupKFold on FIELD_ID. For
        each fold, a RandomForest with rf_production's settings is fitted on
        the production_data rows of the other fields, then predicts every
        labelled row of the held-out fields — including images the quality
        filter left out of production_data. No returned value therefore comes
        from a RandomForest that saw any image of its field.

        The preprocessing is not re-fitted per fold: scaler, feat_idx,
        col_means and the image selection come from the whole training split,
        which includes the train_data fields being held out. The estimate is
        therefore field-independent for the RandomForest but not for feature
        and image selection, and may be slightly optimistic.

        Args:
            production_data: Rows rf_production is trained on.
            labelled_data: Every labelled row (train_data and test_data).
            independent_vars: Scenario feature columns, before selection.
            scaler: Scaler fitted on the inner-train split.
            feat_idx: Indices of the LASSO-selected features.
            col_means: Column means used to fill missing values.

        Returns:
            (predictions indexed like labelled_data, one
            {"held_out", "trained_on"} field-set dict per fold).

        Raises:
            ValueError: If fewer than two fields are labelled, or if
                labelled_data has a duplicated row index.
        """

        def features(df: pd.DataFrame) -> np.ndarray:
            return scaler.transform(df[independent_vars].fillna(col_means).values)[
                :, feat_idx
            ]

        if not labelled_data.index.is_unique:
            raise ValueError("Grouped cross-validation needs a unique row index.")
        groups = labelled_data["FIELD_ID"].to_numpy()
        n_splits = min(CV_FOLDS, len(np.unique(groups)))
        if n_splits < 2:
            raise ValueError("Grouped cross-validation needs at least two fields.")

        X_labelled = features(labelled_data)
        cv_pred = np.full(len(labelled_data), np.nan)
        folds: list[dict[str, set[int]]] = []
        for _fit_idx, held_idx in GroupKFold(n_splits=n_splits).split(
            X_labelled, groups=groups
        ):
            held_out = set(groups[held_idx])
            fit_rows = production_data[~production_data["FIELD_ID"].isin(held_out)]
            rf_fold = RandomForestRegressor(
                n_estimators=200, random_state=RANDOM_STATE, n_jobs=1
            )
            rf_fold.fit(features(fit_rows), fit_rows["log_SOM"].values)
            cv_pred[held_idx] = rf_fold.predict(X_labelled[held_idx])
            folds.append(
                {
                    "held_out": {int(f) for f in held_out},
                    "trained_on": {int(f) for f in fit_rows["FIELD_ID"].unique()},
                }
            )
        return pd.Series(cv_pred, index=labelled_data.index), folds

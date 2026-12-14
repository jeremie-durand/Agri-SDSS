"""Agreement between residue estimators, and residue differences by crop.

Spearman correlation, because the estimators have different scales and need
not relate linearly; Kruskal-Wallis, because per-parcel fractions are bounded
and skewed.
"""

from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.stats import kruskal

ESTIMATOR_COLUMNS: tuple[str, ...] = (
    "cai_mean",
    "sff_scale_mean",
    "residue_fraction_mean",
    "mf_score_mean",
)
CROP_COLUMN = "crop"
SCENE_COLUMN = "granule_id"
CROP_TEST_COLUMN = "residue_fraction_mean"
MIN_CROP_PARCELS = 5


@dataclass
class CropTest:
    """Kruskal-Wallis test of one estimator across declared crops.

    Attributes:
        statistic: H statistic; NaN when fewer than two crops are tested.
        p_value: p-value; NaN when fewer than two crops are tested.
        parcels: Parcel count of each crop tested.
        excluded: Parcel count of each crop left out for having fewer than
            the minimum.
    """

    statistic: float
    p_value: float
    parcels: dict[str, int]
    excluded: dict[str, int]


def require_one_scene(frame: pd.DataFrame) -> None:
    """Raise ValueError when the results hold more than one scene.

    A parcel appears once per scene, so pooling scenes would count it twice
    and inflate the test's sample size.
    """
    if SCENE_COLUMN in frame.columns and frame[SCENE_COLUMN].nunique() > 1:
        raise ValueError(
            f"Validation takes one scene; filter on {SCENE_COLUMN} first "
            f"({frame[SCENE_COLUMN].nunique()} scenes given)"
        )


def estimator_correlation(
    frame: pd.DataFrame, columns: tuple[str, ...] = ESTIMATOR_COLUMNS
) -> pd.DataFrame:
    """Spearman correlation matrix of the estimators' parcel means, one scene.

    Each pair uses the parcels where both values are present.

    Raises:
        ValueError: An estimator column is missing, or the frame holds more
            than one scene.
    """
    require_one_scene(frame)
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError(f"Results lack estimator columns {missing}")
    return frame[list(columns)].corr(method="spearman")


def crop_test(
    frame: pd.DataFrame,
    value_column: str = CROP_TEST_COLUMN,
    crop_column: str = CROP_COLUMN,
    min_parcels: int = MIN_CROP_PARCELS,
) -> CropTest:
    """Kruskal-Wallis test of an estimator across declared main crops, one scene.

    Parcels with no declared crop or no value are left out first; then crops
    with fewer than `min_parcels` parcels are left out and listed.

    Raises:
        ValueError: A column is missing, or the frame holds more than one
            scene.
    """
    require_one_scene(frame)
    missing = [c for c in (value_column, crop_column) if c not in frame.columns]
    if missing:
        raise ValueError(f"Results lack columns {missing}")
    crops = frame[crop_column].astype("string").str.strip()
    present = frame[value_column].notna() & crops.notna() & (crops != "")
    counts = crops[present].value_counts()
    tested = counts[counts >= min_parcels]
    groups = [
        frame.loc[present & (crops == crop), value_column].to_numpy(dtype=float)
        for crop in tested.index
    ]
    statistic, p_value = kruskal(*groups) if len(groups) >= 2 else (np.nan, np.nan)
    return CropTest(
        statistic=float(statistic),
        p_value=float(p_value),
        parcels={str(k): int(v) for k, v in tested.items()},
        excluded={str(k): int(v) for k, v in counts[counts < min_parcels].items()},
    )

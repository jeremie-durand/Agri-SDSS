"""Input model and indicator catalogue of the pavics-indicators process."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Literal, Self

from pydantic import Field, field_validator, model_validator

from agri_i18n import _

from ..backend_utils import LocationType, LocationValidatorMixin
from ..climate_backend.models import CMIPModel
from .datasets import get_finch_datasets

CMIP6_DATASET: str = "cmip6_espo_g6_r2"

DatasetKey = Literal[
    "era5_land", "rdrs_v2_1", "casr_v3_2", "nrcanmet_v2022", "cmip6_espo_g6_r2"
]
IndicatorName = Literal[
    "growing_degree_days",
    "corn_heat_units",
    "frost_days",
    "last_spring_frost",
    "frost_free_season_length",
    "growing_season_length",
    "prcptot",
    "wetdays",
]


@dataclass(frozen=True)
class IndicatorSpec:
    """How Finch computes one indicator.

    ``variables`` are the Finch input names (also the dataset variables),
    ``thresh_unit`` is ``None`` when the indicator takes no ``thresh``, and
    ``has_freq`` is ``False`` when Finch returns daily values.
    """

    variables: tuple[str, ...]
    units: str
    thresh_unit: str | None
    has_freq: bool


INDICATORS: dict[str, IndicatorSpec] = {
    "growing_degree_days": IndicatorSpec(("tas",), "K days", "degC", True),
    "corn_heat_units": IndicatorSpec(("tasmin", "tasmax"), "", None, False),
    "frost_days": IndicatorSpec(("tasmin",), "days", "degC", True),
    "last_spring_frost": IndicatorSpec(("tasmin",), "day of year", "degC", True),
    "frost_free_season_length": IndicatorSpec(("tasmin",), "days", "degC", True),
    "growing_season_length": IndicatorSpec(("tas",), "days", "degC", True),
    "prcptot": IndicatorSpec(("pr",), "mm", None, True),
    "wetdays": IndicatorSpec(("pr",), "days", "mm/day", True),
}


class PavicsIndicatorsInput(LocationValidatorMixin):
    """Validated input of the pavics-indicators process."""

    location_type: LocationType = Field(...)
    farm_id: str | None = Field(default=None)
    point: list[float] | None = Field(default=None, min_length=2, max_length=2)
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)
    polygon: dict[str, Any] | None = Field(default=None)
    dataset: DatasetKey = Field(...)
    indicator: IndicatorName = Field(...)
    start_date: str = Field(...)
    end_date: str = Field(...)
    scenario: Literal["ssp245", "ssp370", "ssp585"] | None = Field(default=None)
    model: CMIPModel | None = Field(default=None)
    thresh: float | None = Field(default=None, allow_inf_nan=False)
    freq: Literal["YS", "MS"] | None = Field(default=None)

    @field_validator("start_date", "end_date")
    @classmethod
    def validate_date_format(cls, v: str) -> str:
        """Ensure dates are ISO 8601 (YYYY-MM-DD) strings."""
        try:
            date.fromisoformat(v)
        except ValueError as exc:
            raise ValueError(
                _("Invalid date format (expected YYYY-MM-DD): {value!r}").format(
                    value=v
                )
            ) from exc
        return v

    @model_validator(mode="after")
    def check_period(self) -> Self:
        """Ensure start_date <= end_date, both inside the dataset's range."""
        start = date.fromisoformat(self.start_date)
        end = date.fromisoformat(self.end_date)
        if start > end:
            raise ValueError(
                _("'start_date' ({start}) must be <= 'end_date' ({end})").format(
                    start=self.start_date, end=self.end_date
                )
            )
        dataset = get_finch_datasets().get(self.dataset)
        if start < dataset.start or end > dataset.end:
            raise ValueError(
                _(
                    "The period must lie within the {dataset} range, "
                    "{start} to {end}."
                ).format(
                    dataset=self.dataset,
                    start=dataset.start.isoformat(),
                    end=dataset.end.isoformat(),
                )
            )
        return self

    @model_validator(mode="after")
    def check_cmip6_inputs(self) -> Self:
        """Require scenario and model for CMIP6, and drop them otherwise."""
        if self.dataset == CMIP6_DATASET:
            if self.scenario is None or self.model is None:
                raise ValueError(
                    _(
                        "'scenario' and 'model' are required for the "
                        "cmip6_espo_g6_r2 dataset."
                    )
                )
        else:
            self.scenario = None
            self.model = None
        return self

    @model_validator(mode="after")
    def check_indicator_parameters(self) -> Self:
        """Reject a thresh or freq the indicator does not take."""
        spec = INDICATORS[self.indicator]
        if self.thresh is not None and spec.thresh_unit is None:
            raise ValueError(
                _("The {indicator} indicator takes no 'thresh'.").format(
                    indicator=self.indicator
                )
            )
        if self.freq is not None and not spec.has_freq:
            raise ValueError(
                _("The {indicator} indicator takes no 'freq'.").format(
                    indicator=self.indicator
                )
            )
        return self

"""Input model for the eodag-search process."""

from __future__ import annotations

from datetime import date
from typing import Any, Self

from pydantic import Field, field_validator, model_validator

from agri_i18n import _

from ..backend_utils import LocationType, LocationValidatorMixin

ALLOWED_PROVIDERS: tuple[str, ...] = (
    "planetary_computer",
    "cop_dataspace",
    "earth_search",
)
DEFAULT_PROVIDER: str = "planetary_computer"
DEFAULT_COLLECTION: str = "S2_MSI_L2A"
COLLECTION_PATTERN: str = r"^[A-Za-z0-9_.-]{1,64}$"


class EodagSearchInput(LocationValidatorMixin):
    """Validated input for the eodag-search process."""

    location_type: LocationType
    farm_id: str | None = None
    point: list[float] | None = Field(default=None, min_length=2, max_length=2)
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)
    polygon: dict[str, Any] | None = None
    provider: str = DEFAULT_PROVIDER
    collection: str = Field(default=DEFAULT_COLLECTION, pattern=COLLECTION_PATTERN)
    start_date: date
    end_date: date
    cloud_cover_max: float | None = Field(default=None, ge=0, le=100)
    limit: int = Field(default=10, ge=1, le=50)

    @field_validator("provider")
    @classmethod
    def check_provider_allowed(cls, v: str) -> str:
        """Reject providers outside the public-search allow-list."""
        if v not in ALLOWED_PROVIDERS:
            raise ValueError(
                _("Provider {provider!r} is not allowed. Allowed: {allowed}").format(
                    provider=v, allowed=", ".join(ALLOWED_PROVIDERS)
                )
            )
        return v

    @model_validator(mode="after")
    def check_date_order(self) -> Self:
        """Ensure start_date <= end_date."""
        if self.start_date > self.end_date:
            raise ValueError(
                _("'start_date' ({start}) must be <= 'end_date' ({end})").format(
                    start=self.start_date, end=self.end_date
                )
            )
        return self

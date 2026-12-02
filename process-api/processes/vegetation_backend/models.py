"""Input model for the vegetation-indices process."""

from __future__ import annotations

from datetime import date
from typing import Any, Self

import shapely
from pydantic import BaseModel, Field, field_validator, model_validator
from pyproj import Geod
from shapely.geometry import MultiPolygon, Polygon, shape
from shapely.geometry.base import BaseGeometry

from agri_i18n import _

from ..vegetation_index_utils import INDICES

MAX_AREA_KM2: float = 10.0
MAX_SPAN_DAYS: int = 366
_GEOD: Geod = Geod(ellps="WGS84")


def geodesic_area_m2(geometry: BaseGeometry) -> float:
    """Return the geodesic area of a WGS84 geometry in square metres.

    pyproj sums signed ring areas, so rings are oriented first: otherwise
    parts wound in opposite directions cancel out.
    """
    oriented = shapely.orient_polygons(geometry)
    return abs(_GEOD.geometry_area_perimeter(oriented)[0])


class VegetationIndicesInput(BaseModel):
    """Validated input for the vegetation-indices process."""

    polygon: dict[str, Any]
    start_date: date
    end_date: date
    index: str = "ndvi"
    max_cloud_pct: float = Field(default=10, ge=0, le=100)

    @field_validator("polygon")
    @classmethod
    def check_polygon(cls, v: dict[str, Any]) -> dict[str, Any]:
        """Accept a valid Polygon or MultiPolygon of at most 10 km²."""
        try:
            geometry = shape(v)
        except Exception as exc:
            raise ValueError(
                _("'polygon' must be a GeoJSON Polygon or MultiPolygon.")
            ) from exc
        if not isinstance(geometry, (Polygon, MultiPolygon)) or geometry.is_empty:
            raise ValueError(_("'polygon' must be a GeoJSON Polygon or MultiPolygon."))
        if not geometry.is_valid:
            raise ValueError(_("'polygon' is not a valid geometry."))
        area_km2 = geodesic_area_m2(geometry) / 1_000_000
        if area_km2 > MAX_AREA_KM2:
            raise ValueError(
                _(
                    "Farm area ({area} km²) exceeds maximum allowed ({maximum} km²)"
                ).format(area=f"{area_km2:.1f}", maximum=MAX_AREA_KM2)
            )
        return v

    @field_validator("index")
    @classmethod
    def check_index(cls, v: str) -> str:
        """Reject index names outside the registry."""
        if v not in INDICES:
            raise ValueError(
                _("Index {index!r} is not supported. Allowed: {allowed}").format(
                    index=v, allowed=", ".join(INDICES)
                )
            )
        return v

    @model_validator(mode="after")
    def check_dates(self) -> Self:
        """Ensure start_date <= end_date and a span of at most 366 days."""
        if self.start_date > self.end_date:
            raise ValueError(
                _("'start_date' ({start}) must be <= 'end_date' ({end})").format(
                    start=self.start_date, end=self.end_date
                )
            )
        if (self.end_date - self.start_date).days > MAX_SPAN_DAYS:
            raise ValueError(
                _("The date range must not exceed {days} days.").format(
                    days=MAX_SPAN_DAYS
                )
            )
        return self

    @property
    def geometry(self) -> BaseGeometry:
        """The parcel as a shapely geometry."""
        return shape(self.polygon)

"""Land-use history of a parcel built from STAC items."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class LandUseHistory:
    """Land use of one parcel, year by year."""

    parcel_id: str
    years: list[int] = field(default_factory=list)
    land_uses: list[str] = field(default_factory=list)


def merge_land_use(
    stac_items: list[dict[str, Any]], parcel: dict[str, Any]
) -> LandUseHistory:
    """Produce a LandUseHistory from STAC items and a parcel feature."""
    parcel_id = str(parcel.get("id", "unknown"))
    years: list[int] = []
    land_uses: list[str] = []

    for item in stac_items:
        props: dict[str, Any] = item.get("properties", {})
        if "datetime" in props:
            years.append(datetime.fromisoformat(props["datetime"]).year)
            land_uses.append(props.get("land_use", "unknown"))
    return LandUseHistory(parcel_id=parcel_id, years=years, land_uses=land_uses)

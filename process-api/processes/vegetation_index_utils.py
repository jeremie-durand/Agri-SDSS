"""Named vegetation index expressions with the L2A reflectance offset fix."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

OFFSET_BASELINE: float = 4.0
OFFSET_START: datetime = datetime(2022, 1, 25, tzinfo=timezone.utc)
BOA_OFFSET_DN: int = 1000


@dataclass(frozen=True)
class IndexDefinition:
    """A band-math expression written in reflectance terms."""

    bands: tuple[str, ...]
    expression: str
    rescale: tuple[float, float]
    colormap: str


INDICES: dict[str, IndexDefinition] = {
    "ndvi": IndexDefinition(
        bands=("B04", "B08"),
        expression="(B08-B04)/(B08+B04)",
        rescale=(-1.0, 1.0),
        colormap="rdylgn",
    ),
}


def parse_acquired(value: Any) -> datetime:
    """Return an ISO 8601 acquisition time as an aware UTC datetime."""
    acquired = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if acquired.tzinfo is None:
        return acquired.replace(tzinfo=timezone.utc)
    return acquired.astimezone(timezone.utc)


def read_baseline(value: Any) -> float | None:
    """Return the processing baseline as a float, or None when unreadable.

    EODAG gives ``5.11`` and STAC ``"05.11"``.
    """
    try:
        return float(str(value))
    except ValueError:
        return None


def parse_baseline(value: Any, acquired: datetime) -> float:
    """Return the baseline that decides the offset correction.

    A missing or unreadable value stands for the offset era when the scene
    was acquired on or after 2022-01-25, and for baseline 0 before.
    """
    baseline = read_baseline(value)
    if baseline is not None:
        return baseline
    return OFFSET_BASELINE if acquired >= OFFSET_START else 0.0


def build_expression(index: str, baseline: float) -> str:
    """Return the index expression, removing the L2A offset when it applies."""
    definition = INDICES[index]
    if baseline < OFFSET_BASELINE:
        return definition.expression
    pattern = re.compile(r"\b(" + "|".join(definition.bands) + r")\b")
    return pattern.sub(rf"(\1-{BOA_OFFSET_DN})", definition.expression)

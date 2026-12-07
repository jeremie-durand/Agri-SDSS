"""
PAVICS Indicators OGC API – Processes implementation.

Computes agro-climate indicators with Finch (xclim) on PAVICS for a location,
dataset and period, and returns a GeoJSON Feature with one value per period and
the provenance of every remote step.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ValidationError
from pygeoapi.process.base import BaseProcessor, ProcessorExecuteError

from agri_i18n import _

from .backend_utils import LocationType
from .finch_backend.chain import Bbox, PavicsIndicatorsBackend
from .finch_backend.models import PavicsIndicatorsInput
from .location_utils import resolve_location
from .pavics_indicators_metadata import PROCESS_METADATA

logger = logging.getLogger(__name__)


def location_geometry(
    validated: PavicsIndicatorsInput, bbox: Bbox, polygon: dict[str, Any] | None
) -> dict[str, Any]:
    """Return the requested location as a GeoJSON geometry for the output."""
    if polygon is not None:
        return polygon
    minx, miny, maxx, maxy = bbox
    if validated.location_type == LocationType.POINT:
        return {"type": "Point", "coordinates": [minx, miny]}
    return {
        "type": "Polygon",
        "coordinates": [
            [[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy], [minx, miny]]
        ],
    }


class PavicsIndicatorsProcessor(BaseProcessor):
    """OGC API Process: agro-climate indicators computed by Finch on PAVICS."""

    _backend: PavicsIndicatorsBackend | None = None

    def __init__(self, processor_def: dict[str, Any]) -> None:
        super().__init__(processor_def, PROCESS_METADATA)
        if PavicsIndicatorsProcessor._backend is None:
            PavicsIndicatorsProcessor._backend = PavicsIndicatorsBackend()

    def execute(
        self, data: dict[str, Any], outputs: Any | None = None
    ) -> tuple[str, dict[str, Any]]:
        """Execute the pavics-indicators process.

        Returns:
            ("application/geo+json", {"id": "result", "value": <GeoJSON Feature>}).

        Raises:
            ProcessorExecuteError: On invalid inputs or a remote failure.
        """
        try:
            validated = self._validate_inputs(data)
            bbox, polygon = resolve_location(
                location_type=validated.location_type,
                farm_id=validated.farm_id,
                point=validated.point,
                bbox=validated.bbox,
                polygon=validated.polygon,
            )
            feature = self._backend.compute(  # type: ignore[union-attr]
                validated, bbox, location_geometry(validated, bbox, polygon)
            )
            return "application/geo+json", {"id": "result", "value": feature}
        except ProcessorExecuteError:
            raise
        except Exception as exc:
            logger.error(
                "Unexpected error in PavicsIndicatorsProcessor: %s", exc, exc_info=True
            )
            raise ProcessorExecuteError(
                _("An unexpected error occurred while running this process.")
            ) from exc

    def __repr__(self) -> str:
        return f"<PavicsIndicatorsProcessor> {self.name}"

    @staticmethod
    def _validate_inputs(data: dict[str, Any]) -> PavicsIndicatorsInput:
        """Parse and validate the process inputs with pydantic."""
        try:
            return PavicsIndicatorsInput(**data)
        except ValidationError as exc:
            errors = "; ".join(
                f"{' -> '.join(str(loc) for loc in e['loc'])}: {e['msg']}"
                for e in exc.errors()
            )
            raise ProcessorExecuteError(
                _("Invalid inputs: {errors}").format(errors=errors)
            ) from exc

"""
EODAG product search OGC API – Processes implementation.

Searches Earth observation products on one public-search EODAG provider for a
given area and date range. Returns a GeoJSON FeatureCollection with one
Feature per product.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from pygeoapi.process.base import BaseProcessor, ProcessorExecuteError

from agri_i18n import _

from .bdppad_parcels import ensure_bdppad_parcel
from .eodag_backend import EodagBackend, EodagSearchInput
from .eodag_search_metadata import PROCESS_METADATA
from .location_utils import calc_bbox_from_geojson, resolve_location

logger = logging.getLogger(__name__)


class EodagSearchProcessor(BaseProcessor):
    """OGC API Process: search Earth observation products through EODAG."""

    _backend: EodagBackend | None = None
    _ensure_parcel: Callable[[dict[str, Any]], dict[str, Any]] = staticmethod(
        ensure_bdppad_parcel
    )

    def __init__(self, processor_def: dict[str, Any]) -> None:
        super().__init__(processor_def, PROCESS_METADATA)
        if EodagSearchProcessor._backend is None:
            EodagSearchProcessor._backend = EodagBackend()

    def execute(
        self, data: dict[str, Any], outputs: Any | None = None
    ) -> tuple[str, dict[str, Any]]:
        """Execute the eodag-search process.

        Args:
            data: OGC process input dict.
            outputs: Ignored.

        Returns:
            Tuple of ("application/geo+json",
                {"id": "result", "value": <FeatureCollection>}).

        Raises:
            ProcessorExecuteError: On invalid inputs or backend failure.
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
            if polygon is not None:
                polygon = self._ensure_parcel(polygon)
                bbox = calc_bbox_from_geojson(polygon)
                validated = validated.model_copy(update={"polygon": polygon})
            feature_collection = self._backend.search(  # type: ignore[union-attr]
                validated, bbox, polygon
            )
            return "application/geo+json", {
                "id": "result",
                "value": feature_collection,
            }

        except ProcessorExecuteError:
            raise
        except Exception as exc:
            logger.error(
                "Unexpected error in EodagSearchProcessor: %s", exc, exc_info=True
            )
            raise ProcessorExecuteError(
                _("An unexpected error occurred while running this process.")
            ) from exc

    def __repr__(self) -> str:
        return f"<EodagSearchProcessor> {self.name}"

    @staticmethod
    def _validate_inputs(data: dict[str, Any]) -> EodagSearchInput:
        """Parse and validate all process inputs with pydantic.

        Raises:
            ProcessorExecuteError: On any validation failure.
        """
        try:
            return EodagSearchInput(**data)
        except ValidationError as exc:
            errors = "; ".join(
                f"{' -> '.join(str(loc) for loc in e['loc'])}: {e['msg']}"
                for e in exc.errors()
            )
            raise ProcessorExecuteError(
                _("Invalid inputs: {errors}").format(errors=errors)
            ) from exc

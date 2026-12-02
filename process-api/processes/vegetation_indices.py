"""
Parcel vegetation index series OGC API – Processes implementation.

Computes a vegetation index over one parcel for each clear Planetary Computer
Sentinel-2 L2A scene in a date range. Statistics are computed by the
Planetary Computer data API; nothing is downloaded here.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from pygeoapi.process.base import BaseProcessor, ProcessorExecuteError

from agri_i18n import _

from .bdppad_parcels import ensure_bdppad_parcel
from .eodag_backend import EodagBackend
from .eodag_search import EodagSearchProcessor
from .vegetation_backend import VegetationIndicesInput, VegetationSeriesBackend
from .vegetation_indices_metadata import PROCESS_METADATA

logger = logging.getLogger(__name__)


class VegetationIndicesProcessor(BaseProcessor):
    """OGC API Process: vegetation index series over one parcel."""

    _backend: VegetationSeriesBackend | None = None
    _ensure_parcel: Callable[[dict[str, Any]], dict[str, Any]] = staticmethod(
        ensure_bdppad_parcel
    )

    def __init__(self, processor_def: dict[str, Any]) -> None:
        super().__init__(processor_def, PROCESS_METADATA)
        if VegetationIndicesProcessor._backend is None:
            if EodagSearchProcessor._backend is None:
                EodagSearchProcessor._backend = EodagBackend()
            VegetationIndicesProcessor._backend = VegetationSeriesBackend(
                EodagSearchProcessor._backend
            )

    def execute(
        self, data: dict[str, Any], outputs: Any | None = None
    ) -> tuple[str, dict[str, Any]]:
        """Execute the vegetation-indices process.

        Args:
            data: OGC process input dict.
            outputs: Ignored.

        Returns:
            Tuple of ("application/json", {"id": "result", "value": <series>}).

        Raises:
            ProcessorExecuteError: On invalid inputs or backend failure.
        """
        try:
            validated = self._validate_inputs(data)
            parcel = self._ensure_parcel(validated.polygon)
            stored = validated.model_copy(update={"polygon": parcel})
            series = self._backend.series(stored)  # type: ignore[union-attr]
            return "application/json", {"id": "result", "value": series}

        except ProcessorExecuteError:
            raise
        except Exception as exc:
            logger.error(
                "Unexpected error in VegetationIndicesProcessor: %s",
                exc,
                exc_info=True,
            )
            raise ProcessorExecuteError(
                _("An unexpected error occurred while running this process.")
            ) from exc

    def __repr__(self) -> str:
        return f"<VegetationIndicesProcessor> {self.name}"

    @staticmethod
    def _validate_inputs(data: dict[str, Any]) -> VegetationIndicesInput:
        """Parse and validate all process inputs with pydantic.

        Raises:
            ProcessorExecuteError: On any validation failure.
        """
        try:
            return VegetationIndicesInput(**data)
        except ValidationError as exc:
            errors = "; ".join(
                f"{' -> '.join(str(loc) for loc in e['loc'])}: {e['msg']}"
                for e in exc.errors()
            )
            raise ProcessorExecuteError(
                _("Invalid inputs: {errors}").format(errors=errors)
            ) from exc

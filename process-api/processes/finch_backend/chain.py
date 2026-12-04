"""The pavics-indicators chain: reduce → optional daily mean → indicator on Finch.

Only points and bounding boxes are sent to Finch: a polygon or farm outline is
reduced to its bbox before the chain starts, so no field outline leaves
Agri-SDSS.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
from dataclasses import asdict, dataclass
from typing import Any, Literal

import pandas as pd
from pygeoapi.process.base import ProcessorExecuteError

from agri_i18n import _

from ..cache_utils import TTLCache
from .client import FinchClient, FinchGeoJSON, FinchReference, FinchStepResult
from .datasets import FinchDataset, FinchDatasets, get_finch_datasets
from .models import INDICATORS, IndicatorSpec, PavicsIndicatorsInput

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS: int = 6 * 3600
PROVIDER: str = "pavics-finch"
DEFAULT_FREQ: str = "YS"
COORDINATE_COLUMNS: frozenset[str] = frozenset(
    {
        "lat",
        "lon",
        "rlat",
        "rlon",
        "time",
        "region",
        "geom",
        "geometry",
        "spatial_ref",
        "rotated_pole",
        "crs",
    }
)

Bbox = tuple[float, float, float, float]

_cache: TTLCache[dict[str, Any]] = TTLCache(ttl=CACHE_TTL_SECONDS)


@dataclass(frozen=True)
class Reduction:
    """How the location reaches Finch: a grid point or a bbox average."""

    method: Literal["gridpoint", "bbox_average"]
    lon: float | None = None
    lat: float | None = None
    bbox: Bbox | None = None


def choose_reduction(bbox: Bbox, dataset: FinchDataset) -> Reduction:
    """Pick the Finch reduction before any request (design D2).

    A point, or a box smaller than one grid cell in both directions, is reduced
    with ``subset_gridpoint`` at the box centre; a larger box with
    ``average_polygon`` on the box rectangle. On rotated-pole grids the
    longitude extent is first scaled by the cosine of the latitude, since the
    grid is spaced in rotated (great-circle) degrees.
    """
    minx, miny, maxx, maxy = bbox
    centre_lon, centre_lat = (minx + maxx) / 2, (miny + maxy) / 2
    width = maxx - minx
    if dataset.rotated_pole:
        width *= math.cos(math.radians(centre_lat))
    height = maxy - miny
    if width < dataset.cell_size_deg and height < dataset.cell_size_deg:
        return Reduction("gridpoint", lon=centre_lon, lat=centre_lat)
    return Reduction("bbox_average", bbox=bbox)


def bbox_feature_collection(bbox: Bbox) -> dict[str, Any]:
    """Return the bbox rectangle as the GeoJSON FeatureCollection Finch expects."""
    minx, miny, maxx, maxy = bbox
    ring = [[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy], [minx, miny]]
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {},
                "geometry": {"type": "Polygon", "coordinates": [ring]},
            }
        ],
    }


def parse_indicator_csv(csv_text: str, indicator: str) -> list[dict[str, Any]]:
    """Return one ``{"period_start", "value"}`` row per period of a Finch CSV.

    The value column is the one named after the indicator, else the only
    column that is not a coordinate.

    Raises:
        ProcessorExecuteError: translated, when the CSV has no single value
            column or no ``time`` column.
    """
    frame = pd.read_csv(io.StringIO(csv_text))
    value_columns = (
        [indicator]
        if indicator in frame.columns
        else [c for c in frame.columns if c not in COORDINATE_COLUMNS]
    )
    if "time" not in frame.columns or len(value_columns) != 1:
        logger.warning("Unexpected Finch CSV columns: %s", list(frame.columns))
        raise ProcessorExecuteError(_("The PAVICS indicator result could not be read."))
    rows: list[dict[str, Any]] = []
    for time_value, value in zip(frame["time"], frame[value_columns[0]]):
        rows.append(
            {
                "period_start": str(time_value)[:10],
                "value": None if pd.isna(value) else round(float(value), 4),
            }
        )
    return rows


def _cache_key(validated: PavicsIndicatorsInput, reduction: Reduction) -> str:
    raw = json.dumps(
        {
            "inputs": validated.model_dump(
                mode="json",
                include={
                    "dataset",
                    "indicator",
                    "start_date",
                    "end_date",
                    "scenario",
                    "model",
                    "thresh",
                    "freq",
                },
            ),
            "reduction": asdict(reduction),
        },
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _step_provenance(step: FinchStepResult) -> dict[str, Any]:
    return {
        "process": step.process,
        "status_url": step.status_url,
        "outputs": step.outputs,
    }


class PavicsIndicatorsBackend:
    """Run the pavics-indicators chain on Finch and shape its result."""

    def __init__(
        self,
        client: FinchClient | None = None,
        datasets: FinchDatasets | None = None,
    ) -> None:
        self.client = client or FinchClient()
        self._datasets = datasets

    @property
    def datasets(self) -> FinchDatasets:
        """The dataset registry (loaded on first use)."""
        if self._datasets is None:
            self._datasets = get_finch_datasets()
        return self._datasets

    def compute(
        self,
        validated: PavicsIndicatorsInput,
        bbox: Bbox,
        geometry: dict[str, Any],
    ) -> dict[str, Any]:
        """Return the GeoJSON Feature of one indicator for one location.

        ``bbox`` is the only location data sent to Finch; ``geometry`` is the
        requested location, echoed back in the Feature.

        Raises:
            ProcessorExecuteError: translated validation, Finch or parse error.
        """
        dataset = self.datasets.get(validated.dataset)
        reduction = choose_reduction(bbox, dataset)
        key = _cache_key(validated, reduction)
        properties = _cache.get(key)
        if properties is None:
            properties = self._run_chain(validated, dataset, reduction)
            _cache.set(key, properties)
        return {"type": "Feature", "geometry": geometry, "properties": properties}

    def _run_chain(
        self,
        validated: PavicsIndicatorsInput,
        dataset: FinchDataset,
        reduction: Reduction,
    ) -> dict[str, Any]:
        spec = INDICATORS[validated.indicator]
        url = self.datasets.opendap_url(
            validated.dataset,
            scenario=validated.scenario,
            model=validated.model.value if validated.model else None,
        )
        deadline = self.client.new_deadline()
        steps: list[FinchStepResult] = []

        def reduce(variable: str) -> str:
            step = self._reduce(url, variable, validated, reduction, deadline)
            steps.append(step)
            return step.outputs["output"]

        references: dict[str, str] = {}
        for variable in spec.variables:
            if variable == "tas" and "tas" not in dataset.variables:
                tg = self.client.run_step(
                    "tg",
                    {
                        "tasmin": FinchReference(reduce("tasmin")),
                        "tasmax": FinchReference(reduce("tasmax")),
                    },
                    deadline,
                )
                steps.append(tg)
                references["tas"] = tg.outputs["output"]
            else:
                references[variable] = reduce(variable)

        indicator_step = self.client.run_step(
            validated.indicator,
            self._indicator_inputs(validated, spec, references),
            deadline,
        )
        steps.append(indicator_step)
        values = parse_indicator_csv(
            self.client.download_csv(indicator_step.outputs["output"], deadline),
            validated.indicator,
        )
        return {
            "provider": PROVIDER,
            "dataset": validated.dataset,
            "dataset_title": dataset.title,
            "indicator": validated.indicator,
            "parameters": {
                "thresh": validated.thresh,
                "thresh_unit": (
                    spec.thresh_unit if validated.thresh is not None else None
                ),
                "freq": (validated.freq or DEFAULT_FREQ) if spec.has_freq else None,
                "scenario": validated.scenario,
                "model": validated.model.value if validated.model else None,
            },
            "reduction": reduction.method,
            "temporal_extent": [validated.start_date, validated.end_date],
            "units": spec.units,
            "values": values,
            "provenance": {
                "finch_url": self.client.url,
                "steps": [_step_provenance(step) for step in steps],
            },
        }

    def _reduce(
        self,
        url: str,
        variable: str,
        validated: PavicsIndicatorsInput,
        reduction: Reduction,
        deadline: float,
    ) -> FinchStepResult:
        period = {
            "variable": variable,
            "start_date": validated.start_date,
            "end_date": validated.end_date,
        }
        if reduction.method == "gridpoint":
            return self.client.run_step(
                "subset_gridpoint",
                {
                    "resource": FinchReference(url),
                    "lon": str(reduction.lon),
                    "lat": str(reduction.lat),
                    **period,
                },
                deadline,
            )
        return self.client.run_step(
            "average_polygon",
            {
                "resource": FinchReference(url),
                "shape": FinchGeoJSON(bbox_feature_collection(reduction.bbox)),
                **period,
            },
            deadline,
        )

    @staticmethod
    def _indicator_inputs(
        validated: PavicsIndicatorsInput,
        spec: IndicatorSpec,
        references: dict[str, str],
    ) -> dict[str, Any]:
        inputs: dict[str, Any] = {
            name: FinchReference(href) for name, href in references.items()
        }
        if validated.thresh is not None:
            inputs["thresh"] = f"{validated.thresh} {spec.thresh_unit}"
        if validated.freq is not None:
            inputs["freq"] = validated.freq
        inputs["check_missing"] = "skip"
        inputs["output_format"] = "csv"
        return inputs

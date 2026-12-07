"""Dataset registry of the pavics-indicators process.

Each key resolves to a public PAVICS THREDDS OPeNDAP URL that Finch can open,
plus the dataset's period, variables and grid spacing. ERA5-Land and RDRS v2.1
reuse ``weather_datasets.yaml`` and CMIP6 reuses ``climate_datasets.yaml`` and
the CMIP6 file-name builder, so each path lives in one place.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from ..climate_backend.cmip_backend import (
    CMIPBackend,
)
from ..climate_backend.cmip_backend import (
    _load_dataset_registry as load_climate_registry,
)
from ..weather_backend.pavics_backend import (
    _apply_rolling_dates,
)
from ..weather_backend.pavics_backend import (
    _load_dataset_registry as load_weather_registry,
)

REGISTRY_PATH: Path = (
    Path(__file__).resolve().parents[2] / "config" / "finch_datasets.yaml"
)
OPENDAP_PREFIX: str = "dodsC"


@dataclass(frozen=True)
class FinchDataset:
    """One dataset offered by pavics-indicators."""

    key: str
    title: str
    variables: frozenset[str]
    start: date
    end: date
    cell_size_deg: float
    rotated_pole: bool


class FinchDatasets:
    """Resolve pavics-indicators dataset keys to periods and OPeNDAP URLs."""

    def __init__(
        self,
        config: dict[str, Any],
        weather_registry: dict[str, Any],
        climate_registry: dict[str, Any],
    ) -> None:
        self._thredds_base: str = str(config["thredds_base"]).rstrip("/")
        self._entries: dict[str, dict[str, Any]] = config["datasets"]
        self._weather = weather_registry
        self._climate = climate_registry
        self._cmip = CMIPBackend(
            tds_base_url=self._thredds_base, registry=climate_registry
        )
        self.datasets: dict[str, FinchDataset] = {
            key: self._build(key, entry) for key, entry in self._entries.items()
        }

    def get(self, key: str) -> FinchDataset:
        """Return the dataset registered under ``key``."""
        return self.datasets[key]

    def opendap_url(
        self, key: str, scenario: str | None = None, model: str | None = None
    ) -> str:
        """Return the public OPeNDAP URL of ``key`` (CMIP6: of scenario and model).

        Raises:
            ProcessorExecuteError: translated, when the CMIP6 model does not
                offer the scenario.
        """
        entry = self._entries[key]
        registry = entry.get("registry")
        if registry == "climate":
            dataset_config = self._climate[key]
            model_config = self._cmip._get_model_config(dataset_config, model, scenario)
            return self._cmip._build_opendap_url(
                dataset_config, model_config, model, scenario
            )
        path = (
            self._weather[key]["opendap_path"]
            if registry == "weather"
            else entry["opendap_path"]
        )
        return f"{self._thredds_base}/{OPENDAP_PREFIX}/{path}"

    def _source(self, key: str, entry: dict[str, Any]) -> dict[str, Any]:
        registry = entry.get("registry")
        if registry == "weather":
            return self._weather[key]
        if registry == "climate":
            return self._climate[key]
        if registry is not None:
            raise ValueError(f"unknown registry {registry!r} for dataset {key}")
        return entry

    def _build(self, key: str, entry: dict[str, Any]) -> FinchDataset:
        time_range = self._source(key, entry)["valid_time_range"]
        cell_size = float(entry["cell_size_deg"])
        if cell_size <= 0:
            raise ValueError(f"cell_size_deg of dataset {key} must be positive")
        return FinchDataset(
            key=key,
            title=str(entry["title"]),
            variables=frozenset(entry["variables"]),
            start=date.fromisoformat(str(time_range["start"])),
            end=date.fromisoformat(str(time_range["end"])),
            cell_size_deg=cell_size,
            rotated_pole=bool(entry.get("rotated_pole", False)),
        )


def get_finch_datasets() -> FinchDatasets:
    """Return the registry, reloaded once a day so rolling end dates advance."""
    return load_finch_datasets(date.today())


@functools.lru_cache(maxsize=1)
def load_finch_datasets(today: date) -> FinchDatasets:
    """Load the registry from the shipped YAML files; cached per ``today``."""
    with REGISTRY_PATH.open("r", encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    return FinchDatasets(
        config,
        _apply_rolling_dates(load_weather_registry()),
        load_climate_registry(),
    )

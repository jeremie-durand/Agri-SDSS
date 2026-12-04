"""
Tests for the pavics-indicators processor.

Markers:
  @pytest.mark.unit    — pure Python logic, no I/O
  @pytest.mark.mocked  — the backend is patched, nothing contacted
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from processes.pavics_indicators import (
    PavicsIndicatorsProcessor,
    location_geometry,
)
from processes.pavics_indicators_metadata import PROCESS_METADATA
from pygeoapi.process.base import ProcessorExecuteError

import agri_i18n

PROCESSOR_DEF: dict[str, Any] = {"name": "pavics-indicators"}
FEATURE: dict[str, Any] = {
    "type": "Feature",
    "geometry": {"type": "Point", "coordinates": [-71.9, 45.4]},
    "properties": {"values": [{"period_start": "2020-01-01", "value": 2281.39}]},
}


def _inputs(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "location_type": "point",
        "point": [-71.9, 45.4],
        "dataset": "era5_land",
        "indicator": "growing_degree_days",
        "start_date": "2020-01-01",
        "end_date": "2022-12-31",
    }
    data.update(overrides)
    return data


@pytest.fixture
def backend() -> Iterator[MagicMock]:
    mock = MagicMock()
    mock.compute.return_value = FEATURE
    with patch.object(PavicsIndicatorsProcessor, "_backend", mock):
        yield mock


@pytest.fixture
def processor(backend: MagicMock) -> PavicsIndicatorsProcessor:
    return PavicsIndicatorsProcessor(PROCESSOR_DEF)


@pytest.mark.unit
def test_description_flags_the_process_experimental_until_a_live_run() -> None:
    description = PROCESS_METADATA["description"]
    assert description["en"].startswith("Experimental: ")
    assert description["fr"].startswith("Expérimental : ")


@pytest.mark.unit
def test_description_declares_both_execution_modes() -> None:
    assert PROCESS_METADATA["id"] == "pavics-indicators"
    assert PROCESS_METADATA["jobControlOptions"] == ["sync-execute", "async-execute"]
    assert PROCESS_METADATA["inputs"]["indicator"]["schema"]["enum"] == [
        "growing_degree_days",
        "corn_heat_units",
        "frost_days",
        "last_spring_frost",
        "frost_free_season_length",
        "growing_season_length",
        "prcptot",
        "wetdays",
    ]
    assert PROCESS_METADATA["inputs"]["dataset"]["schema"]["enum"] == [
        "era5_land",
        "rdrs_v2_1",
        "casr_v3_2",
        "nrcanmet_v2022",
        "cmip6_espo_g6_r2",
    ]


@pytest.mark.mocked
def test_happy_path_returns_the_backend_feature(
    processor: PavicsIndicatorsProcessor, backend: MagicMock
) -> None:
    mimetype, output = processor.execute(_inputs())

    assert mimetype == "application/geo+json"
    assert output == {"id": "result", "value": FEATURE}
    validated, bbox, geometry = backend.compute.call_args.args
    assert validated.indicator == "growing_degree_days"
    assert bbox == (-71.9, 45.4, -71.9, 45.4)
    assert geometry == {"type": "Point", "coordinates": [-71.9, 45.4]}


@pytest.mark.mocked
def test_unknown_indicator_is_a_french_400_and_reaches_no_backend(
    processor: PavicsIndicatorsProcessor, backend: MagicMock
) -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        processor.execute(_inputs(indicator="humidex"))

    assert str(exc.value).startswith("Paramètres d'entrée invalides : indicator")
    backend.compute.assert_not_called()


@pytest.mark.mocked
def test_backend_error_is_reraised_as_is(
    processor: PavicsIndicatorsProcessor, backend: MagicMock
) -> None:
    backend.compute.side_effect = ProcessorExecuteError("Finch busy")

    with pytest.raises(ProcessorExecuteError, match="Finch busy"):
        processor.execute(_inputs())


@pytest.mark.mocked
def test_unexpected_backend_failure_is_wrapped(
    processor: PavicsIndicatorsProcessor, backend: MagicMock
) -> None:
    backend.compute.side_effect = RuntimeError("boom")

    with agri_i18n.use_locale("en"), pytest.raises(ProcessorExecuteError) as exc:
        processor.execute(_inputs())

    assert str(exc.value) == "An unexpected error occurred while running this process."


@pytest.mark.unit
def test_bbox_location_is_echoed_as_its_rectangle() -> None:
    validated = MagicMock(location_type="bbox")

    geometry = location_geometry(validated, (-72.0, 45.0, -71.0, 46.0), None)

    assert geometry == {
        "type": "Polygon",
        "coordinates": [
            [[-72.0, 45.0], [-71.0, 45.0], [-71.0, 46.0], [-72.0, 46.0], [-72.0, 45.0]]
        ],
    }


@pytest.mark.unit
def test_polygon_location_is_echoed_unchanged() -> None:
    polygon = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}

    assert location_geometry(MagicMock(), (0, 0, 1, 1), polygon) is polygon

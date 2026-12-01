"""
Tests for the eodag-search OGC API process.

Markers:
  @pytest.mark.unit    — pure Python logic, no I/O
  @pytest.mark.mocked  — backend and database lookups patched
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from processes import eodag_search
from processes.eodag_backend import ALLOWED_PROVIDERS
from processes.eodag_search import EodagSearchProcessor
from processes.eodag_search_metadata import PROCESS_METADATA
from pygeoapi.process.base import ProcessorExecuteError

import agri_i18n

BBOX: list[float] = [-72.1, 45.3, -72.0, 45.4]
POLYGON: dict[str, Any] = {
    "type": "Polygon",
    "coordinates": [[[-72.1, 45.3], [-72.0, 45.3], [-72.0, 45.4], [-72.1, 45.3]]],
}
RESULT: dict[str, Any] = {"type": "FeatureCollection", "features": []}


def _data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "location_type": "bbox",
        "bbox": BBOX,
        "start_date": "2025-07-01",
        "end_date": "2025-07-31",
    }
    data.update(overrides)
    return data


@pytest.fixture
def backend() -> Iterator[MagicMock]:
    mock = MagicMock()
    mock.search.return_value = RESULT
    with patch.object(EodagSearchProcessor, "_backend", mock):
        yield mock


@pytest.fixture
def processor(backend: MagicMock) -> EodagSearchProcessor:
    return EodagSearchProcessor({"name": "eodag-search"})


@pytest.mark.unit
def test_metadata_id_and_job_control_options() -> None:
    assert PROCESS_METADATA["id"] == "eodag-search"
    assert PROCESS_METADATA["jobControlOptions"] == ["sync-execute", "async-execute"]
    assert set(PROCESS_METADATA["title"]) == {"en", "fr"}
    assert set(PROCESS_METADATA["description"]) == {"en", "fr"}


@pytest.mark.unit
def test_metadata_provider_enum_matches_allow_list() -> None:
    schema = PROCESS_METADATA["inputs"]["provider"]["schema"]
    assert tuple(schema["enum"]) == ALLOWED_PROVIDERS


@pytest.mark.mocked
def test_happy_path_returns_geojson(
    processor: EodagSearchProcessor, backend: MagicMock
) -> None:
    mime, output = processor.execute(_data())
    assert mime == "application/geo+json"
    assert output == {"id": "result", "value": RESULT}
    inputs, bbox, polygon = backend.search.call_args.args
    assert inputs.provider == "planetary_computer"
    assert bbox == tuple(BBOX)
    assert polygon is None


@pytest.mark.mocked
def test_bbox_request_never_passes_a_stray_polygon(
    processor: EodagSearchProcessor, backend: MagicMock
) -> None:
    processor.execute(_data(polygon=POLYGON))
    assert backend.search.call_args.args[2] is None


@pytest.mark.mocked
def test_farm_geometry_is_passed_to_the_backend(
    processor: EodagSearchProcessor, backend: MagicMock
) -> None:
    with patch.object(
        eodag_search,
        "resolve_location",
        return_value=((-72.1, 45.3, -72.0, 45.4), POLYGON),
    ):
        processor.execute(_data(location_type="farm_id", farm_id="42", bbox=None))
    assert backend.search.call_args.args[2] == POLYGON


@pytest.mark.mocked
def test_validation_error_is_translated_to_french(
    processor: EodagSearchProcessor, backend: MagicMock
) -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        processor.execute(_data(provider="usgs"))
    message = str(exc.value)
    assert message.startswith("Paramètres d'entrée invalides :")
    assert "Fournisseur 'usgs' non autorisé" in message
    backend.search.assert_not_called()


@pytest.mark.mocked
def test_backend_processor_error_is_reraised(
    processor: EodagSearchProcessor, backend: MagicMock
) -> None:
    backend.search.side_effect = ProcessorExecuteError("provider down")
    with pytest.raises(ProcessorExecuteError, match="^provider down$"):
        processor.execute(_data())


@pytest.mark.mocked
def test_unexpected_backend_failure_is_wrapped(
    processor: EodagSearchProcessor, backend: MagicMock
) -> None:
    backend.search.side_effect = RuntimeError("boom")
    with agri_i18n.use_locale("en"), pytest.raises(ProcessorExecuteError) as exc:
        processor.execute(_data())
    assert str(exc.value) == (
        "An unexpected error occurred while running this process."
    )

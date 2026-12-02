"""
Tests for the vegetation-indices OGC API process.

Markers:
  @pytest.mark.unit    — pure Python logic, no I/O
  @pytest.mark.mocked  — backend patched, nothing contacted
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from processes.bdppad_parcels import ensure_bdppad_parcel
from processes.eodag_search import EodagSearchProcessor
from processes.vegetation_backend import INDICES
from processes.vegetation_indices import VegetationIndicesProcessor
from processes.vegetation_indices_metadata import PROCESS_METADATA
from pygeoapi.process.base import ProcessorExecuteError

import agri_i18n

PARCEL: dict[str, Any] = {
    "type": "Polygon",
    "coordinates": [
        [
            [-71.95, 45.40],
            [-71.94, 45.40],
            [-71.94, 45.407],
            [-71.95, 45.407],
            [-71.95, 45.40],
        ]
    ],
}
STORED_PARCEL: dict[str, Any] = {
    "type": "Polygon",
    "coordinates": [
        [
            [-71.9500001, 45.40],
            [-71.94, 45.40],
            [-71.94, 45.407],
            [-71.9500001, 45.407],
            [-71.9500001, 45.40],
        ]
    ],
}
RESULT: dict[str, Any] = {"index": "ndvi", "scenes": []}
WIRED_PARCEL_CHECK: Any = VegetationIndicesProcessor.__dict__["_ensure_parcel"]


def _data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "polygon": PARCEL,
        "start_date": "2025-04-01",
        "end_date": "2025-10-31",
    }
    data.update(overrides)
    return data


@pytest.fixture(autouse=True)
def parcel_check() -> Iterator[MagicMock]:
    mock = MagicMock(return_value=STORED_PARCEL)
    with patch.object(VegetationIndicesProcessor, "_ensure_parcel", mock):
        yield mock


@pytest.fixture
def backend() -> Iterator[MagicMock]:
    mock = MagicMock()
    mock.series.return_value = RESULT
    with patch.object(VegetationIndicesProcessor, "_backend", mock):
        yield mock


@pytest.fixture
def processor(backend: MagicMock) -> VegetationIndicesProcessor:
    return VegetationIndicesProcessor({"name": "vegetation-indices"})


@pytest.mark.unit
def test_metadata_id_and_job_control_options() -> None:
    assert PROCESS_METADATA["id"] == "vegetation-indices"
    assert PROCESS_METADATA["jobControlOptions"] == ["sync-execute", "async-execute"]
    assert set(PROCESS_METADATA["title"]) == {"en", "fr"}
    assert set(PROCESS_METADATA["description"]) == {"en", "fr"}


@pytest.mark.unit
def test_metadata_index_enum_matches_registry() -> None:
    schema = PROCESS_METADATA["inputs"]["index"]["schema"]
    assert schema["enum"] == list(INDICES)


@pytest.mark.unit
def test_processor_shares_the_eodag_search_backend() -> None:
    eodag = MagicMock()
    with (
        patch.object(VegetationIndicesProcessor, "_backend", None),
        patch.object(EodagSearchProcessor, "_backend", eodag),
    ):
        VegetationIndicesProcessor({"name": "vegetation-indices"})
        assert VegetationIndicesProcessor._backend._eodag is eodag


@pytest.mark.unit
def test_processor_creates_the_shared_eodag_backend_when_missing() -> None:
    with (
        patch.object(VegetationIndicesProcessor, "_backend", None),
        patch.object(EodagSearchProcessor, "_backend", None),
    ):
        VegetationIndicesProcessor({"name": "vegetation-indices"})
        shared = EodagSearchProcessor._backend
        assert shared is not None
        assert VegetationIndicesProcessor._backend._eodag is shared


@pytest.mark.mocked
def test_happy_path_returns_json(
    processor: VegetationIndicesProcessor,
    backend: MagicMock,
    parcel_check: MagicMock,
) -> None:
    mime, output = processor.execute(_data(max_cloud_pct=20))
    assert mime == "application/json"
    assert output == {"id": "result", "value": RESULT}
    inputs = backend.series.call_args.args[0]
    parcel_check.assert_called_once_with(PARCEL)
    assert inputs.polygon == STORED_PARCEL
    assert inputs.max_cloud_pct == 20
    assert inputs.index == "ndvi"


@pytest.mark.mocked
def test_validation_error_is_translated_to_french(
    processor: VegetationIndicesProcessor, backend: MagicMock
) -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        processor.execute(_data(start_date="2025-08-01", end_date="2025-07-01"))
    message = str(exc.value)
    assert message.startswith("Paramètres d'entrée invalides :")
    assert "« start_date » (2025-08-01)" in message
    backend.series.assert_not_called()


@pytest.mark.mocked
def test_missing_polygon_is_invalid(
    processor: VegetationIndicesProcessor, backend: MagicMock
) -> None:
    data = _data()
    del data["polygon"]
    with pytest.raises(ProcessorExecuteError, match="polygon"):
        processor.execute(data)


@pytest.mark.mocked
def test_backend_processor_error_is_reraised(
    processor: VegetationIndicesProcessor, backend: MagicMock
) -> None:
    backend.series.side_effect = ProcessorExecuteError("provider down")
    with pytest.raises(ProcessorExecuteError, match="^provider down$"):
        processor.execute(_data())


@pytest.mark.mocked
def test_unexpected_backend_failure_is_wrapped(
    processor: VegetationIndicesProcessor, backend: MagicMock
) -> None:
    backend.series.side_effect = RuntimeError("boom")
    with agri_i18n.use_locale("en"), pytest.raises(ProcessorExecuteError) as exc:
        processor.execute(_data())
    assert str(exc.value) == (
        "An unexpected error occurred while running this process."
    )


@pytest.mark.unit
def test_processor_checks_parcels_against_bdppad() -> None:
    assert WIRED_PARCEL_CHECK.__func__ is ensure_bdppad_parcel


@pytest.mark.mocked
def test_refused_parcel_never_reaches_the_backend(
    processor: VegetationIndicesProcessor,
    backend: MagicMock,
    parcel_check: MagicMock,
) -> None:
    parcel_check.side_effect = ProcessorExecuteError("refused")
    with pytest.raises(ProcessorExecuteError, match="^refused$"):
        processor.execute(_data())
    backend.series.assert_not_called()


@pytest.mark.mocked
def test_invalid_polygon_is_rejected_before_the_parcel_check(
    processor: VegetationIndicesProcessor,
    backend: MagicMock,
    parcel_check: MagicMock,
) -> None:
    with pytest.raises(ProcessorExecuteError):
        processor.execute(_data(polygon={"type": "Point", "coordinates": [0, 0]}))
    parcel_check.assert_not_called()


@pytest.mark.mocked
@pytest.mark.parametrize(
    ("locale", "expected"),
    [
        ("fr", "parcelles BDPPAD"),
        ("en", "Vegetation indices are computed only for BDPPAD parcels"),
    ],
)
def test_bdppad_refusal_is_translated(
    processor: VegetationIndicesProcessor,
    backend: MagicMock,
    locale: str,
    expected: str,
) -> None:
    with (
        patch.object(
            VegetationIndicesProcessor,
            "_ensure_parcel",
            staticmethod(ensure_bdppad_parcel),
        ),
        patch("processes.bdppad_parcels.psycopg.connect") as connect,
        agri_i18n.use_locale(locale),
        pytest.raises(ProcessorExecuteError) as exc,
    ):
        cursor = connect.return_value.__enter__.return_value.cursor.return_value
        cursor.__enter__.return_value.fetchall.return_value = []
        processor.execute(_data())
    assert expected in str(exc.value)
    backend.series.assert_not_called()

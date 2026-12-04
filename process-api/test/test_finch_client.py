"""
Tests for the Finch WPS 1.0 client of the pavics-indicators process.

Markers:
  @pytest.mark.unit    — pure Python logic, no I/O
  @pytest.mark.mocked  — Finch patched with ``responses``, nothing contacted

The accepted and started documents were recorded from PAVICS Finch on
2026-11-30 and 2026-12-02; the ``synthetic_*`` ones are hand-built in the
PyWPS 4 format while Finch ran no job (design "Recheck and hand-built
fixtures").
"""

from __future__ import annotations

import io
import json
import logging
import os
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
import requests
import responses
from processes.config import FinchConfig
from processes.finch_backend import (
    FinchClient,
    FinchGeoJSON,
    FinchReference,
    FinchStepResult,
    build_execute_xml,
)
from processes.finch_backend import client as client_module
from pygeoapi.process.base import ProcessorExecuteError

import agri_i18n

FIXTURES: Path = Path(__file__).parent / "fixtures" / "finch"
FINCH_URL: str = "https://pavics.ouranos.ca/twitcher/ows/proxy/finch"
STATUS_URL: str = (
    "https://pavics.ouranos.ca/wpsoutputs/finch/"
    "7904763a-ee8b-11f1-a7dd-0242ac120004.xml"
)
ZIP_URL: str = (
    "https://pavics.ouranos.ca/wpsoutputs/finch/"
    "ead01f7a-e4ff-11f1-9bdc-0242ac120004/out-1.zip"
)
LOG_URL: str = (
    "https://pavics.ouranos.ca/wpsoutputs/finch/"
    "ead01f7a-e4ff-11f1-9bdc-0242ac120004/log.txt"
)
WPS: str = "{http://www.opengis.net/wps/1.0.0}"
OWS: str = "{http://www.opengis.net/ows/1.1}"
XLINK_HREF: str = "{http://www.w3.org/1999/xlink}href"
FAILED_FR: str = (
    "Le service de calcul distant de PAVICS (Finch) a échoué. "
    "Veuillez réessayer plus tard."
)
BUSY_FR: str = (
    "Le service de calcul distant de PAVICS (Finch) est occupé. "
    "Veuillez réessayer plus tard."
)
NOT_STARTING_FR: str = (
    "Le service de calcul distant de PAVICS (Finch), exploité par Ouranos, ne "
    "démarre aucun calcul pour le moment. Le problème se situe du côté "
    "d’Ouranos, et non d’Agri-SDSS. Veuillez réessayer plus tard."
)
WALL_NOW: float = 1_800_000_000.0
TIMEOUT_FR: str = (
    "Le service de calcul distant de PAVICS (Finch) n’a pas terminé à temps. "
    "Veuillez réessayer plus tard."
)


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


class FakeClock:
    """Monotonic clock that only moves when the client sleeps."""

    def __init__(self) -> None:
        self.now: float = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def marker(tmp_path: Path) -> Path:
    return tmp_path / ".finch-outage"


@pytest.fixture
def client(clock: FakeClock, marker: Path) -> FinchClient:
    config = FinchConfig(
        FINCH_URL=FINCH_URL,
        FINCH_POLL_SECONDS=3,
        FINCH_TIMEOUT_SECONDS=540,
        FINCH_REQUEST_TIMEOUT_SECONDS=30,
        FINCH_ACCEPT_TIMEOUT_SECONDS=60,
        FINCH_OUTAGE_MARKER=str(marker),
        FINCH_OUTAGE_COOLDOWN_SECONDS=300,
    )
    return FinchClient(
        config, clock=clock, sleep=clock.sleep, wall_clock=lambda: WALL_NOW
    )


def _write_marker(marker: Path, age_seconds: float) -> None:
    marker.touch()
    recorded_at = WALL_NOW - age_seconds
    os.utime(marker, (recorded_at, recorded_at))


def _run(client: FinchClient, deadline: float = 540) -> FinchStepResult:
    return client.run_step(
        "subset_gridpoint",
        {"resource": FinchReference("https://example.org/a.ncml"), "lat": "45.4"},
        deadline,
    )


def _csv_zip(csv_text: str | bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("out-1.csv", csv_text)
        archive.writestr("out-1.metadata.txt", "history: xclim")
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Execute body
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_execute_xml_carries_inputs_and_async_response_form() -> None:
    shape = {"type": "FeatureCollection", "features": []}
    body = build_execute_xml(
        "average_polygon",
        {
            "resource": FinchReference("https://example.org/a.ncml?x=1&y=2"),
            "shape": FinchGeoJSON(shape),
            "variable": ["tasmin", "tasmax"],
            "start_date": "2020-01-01",
        },
    )

    root = ET.fromstring(body)
    assert root.tag == f"{WPS}Execute"
    assert root.findtext(f"{OWS}Identifier") == "average_polygon"
    inputs = [
        (node.findtext(f"{OWS}Identifier"), node) for node in root.iter(f"{WPS}Input")
    ]
    assert [name for name, _ in inputs] == [
        "resource",
        "shape",
        "variable",
        "variable",
        "start_date",
    ]
    reference = inputs[0][1].find(f"{WPS}Reference")
    assert reference.get(XLINK_HREF) == "https://example.org/a.ncml?x=1&y=2"
    complex_data = inputs[1][1].find(f"{WPS}Data/{WPS}ComplexData")
    assert complex_data.get("mimeType") == "application/geo+json"
    assert json.loads(complex_data.text) == shape
    literals = [node.findtext(f"{WPS}Data/{WPS}LiteralData") for _, node in inputs[2:]]
    assert literals == ["tasmin", "tasmax", "2020-01-01"]
    document = root.find(f"{WPS}ResponseForm/{WPS}ResponseDocument")
    assert document.get("storeExecuteResponse") == "true"
    assert document.get("status") == "true"
    assert document.find(f"{WPS}Output").get("asReference") == "true"


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


@pytest.mark.mocked
@responses.activate
def test_step_succeeds_after_polling(client: FinchClient, clock: FakeClock) -> None:
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(STATUS_URL, body=_fixture("started.xml"))
    responses.get(STATUS_URL, body=_fixture("synthetic_succeeded.xml"))

    result = _run(client)

    assert result.process == "subset_gridpoint"
    assert result.status_url == STATUS_URL
    assert result.outputs == {"output": ZIP_URL, "output_log": LOG_URL}
    submit = responses.calls[0].request
    assert submit.url == FINCH_URL
    assert submit.headers["Content-Type"] == "text/xml"
    assert ET.fromstring(submit.body).findtext(f"{OWS}Identifier") == (
        "subset_gridpoint"
    )
    assert clock.sleeps == [3, 3]


@pytest.mark.mocked
@responses.activate
def test_no_authorization_header_is_ever_sent(client: FinchClient) -> None:
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(STATUS_URL, body=_fixture("synthetic_succeeded.xml"))
    responses.get(ZIP_URL, body=_csv_zip("time,gdd\n"))

    result = _run(client)
    client.download_csv(result.outputs["output"], 540)

    assert len(responses.calls) == 3
    for call in responses.calls:
        assert "Authorization" not in call.request.headers


@pytest.mark.mocked
@responses.activate
def test_output_reference_read_from_xlink_href(client: FinchClient) -> None:
    succeeded = _fixture("synthetic_succeeded.xml").replace(
        "<wps:Reference href=", "<wps:Reference xlink:href="
    )
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(STATUS_URL, body=succeeded)

    assert _run(client).outputs["output"] == ZIP_URL


@pytest.mark.mocked
@responses.activate
def test_failed_step_raises_translated_error_and_logs_status_url(
    client: FinchClient, caplog: pytest.LogCaptureFixture
) -> None:
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(STATUS_URL, body=_fixture("synthetic_failed.xml"))

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR
    assert STATUS_URL in caplog.text
    assert "Variable tas not found in dataset" in caplog.text


@pytest.mark.mocked
@responses.activate
def test_exception_report_raises_failure(client: FinchClient) -> None:
    report = (
        _fixture("synthetic_busy.xml")
        .replace("ServerBusy", "InvalidParameterValue")
        .replace(
            "Maximum number of parallel running processes reached. Please try later.",
            "Unknown input lat",
        )
    )
    responses.post(FINCH_URL, body=report, status=400)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_busy_report_raises_busy_error(
    client: FinchClient, caplog: pytest.LogCaptureFixture
) -> None:
    responses.post(FINCH_URL, body=_fixture("synthetic_busy.xml"), status=400)

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == BUSY_FR
    assert "Maximum number of parallel running processes" in caplog.text


@pytest.mark.mocked
@responses.activate
def test_step_queued_past_accept_limit_reports_an_ouranos_outage(
    client: FinchClient,
    clock: FakeClock,
    marker: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(STATUS_URL, body=_fixture("accepted.xml"))

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == NOT_STARTING_FR
    assert clock.now == 60
    assert marker.stat().st_mtime == WALL_NOW
    assert STATUS_URL in caplog.text


@pytest.mark.mocked
@responses.activate
def test_recent_outage_fails_without_contacting_finch(
    client: FinchClient, marker: Path
) -> None:
    _write_marker(marker, age_seconds=299)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == NOT_STARTING_FR
    assert len(responses.calls) == 0
    assert marker.stat().st_mtime == WALL_NOW - 299


@pytest.mark.mocked
@responses.activate
def test_expired_outage_sends_the_step_to_finch(
    client: FinchClient, marker: Path
) -> None:
    _write_marker(marker, age_seconds=300)
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(STATUS_URL, body=_fixture("synthetic_succeeded.xml"))

    result = _run(client)

    assert result.status_url == STATUS_URL
    assert responses.calls[0].request.url == FINCH_URL
    assert not marker.exists()


@pytest.mark.mocked
@responses.activate
def test_started_step_clears_the_outage(client: FinchClient, marker: Path) -> None:
    _write_marker(marker, age_seconds=400)
    started = _fixture("started.xml").replace(
        "25506b94-ecd7-11f1-a7dd-0242ac120004", "7904763a-ee8b-11f1-a7dd-0242ac120004"
    )
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(STATUS_URL, body=started)

    with pytest.raises(ProcessorExecuteError):
        _run(client, deadline=10)

    assert not marker.exists()


@pytest.mark.mocked
@responses.activate
def test_busy_report_records_no_outage(client: FinchClient, marker: Path) -> None:
    responses.post(FINCH_URL, body=_fixture("synthetic_busy.xml"), status=400)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == BUSY_FR
    assert not marker.exists()


@pytest.mark.mocked
@responses.activate
def test_unwritable_marker_still_reports_the_outage(
    clock: FakeClock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = FinchConfig(
        FINCH_URL=FINCH_URL,
        FINCH_OUTAGE_MARKER=str(tmp_path / "missing-dir" / ".finch-outage"),
    )
    client = FinchClient(config, clock=clock, sleep=clock.sleep)
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(STATUS_URL, body=_fixture("accepted.xml"))

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == NOT_STARTING_FR
    assert "Cannot write the Finch outage marker" in caplog.text


@pytest.mark.mocked
@responses.activate
def test_step_stuck_started_runs_until_the_chain_deadline(
    client: FinchClient, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    started = _fixture("started.xml").replace(
        "25506b94-ecd7-11f1-a7dd-0242ac120004", "7904763a-ee8b-11f1-a7dd-0242ac120004"
    )
    responses.post(FINCH_URL, body=started)
    responses.get(STATUS_URL, body=started)

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client, deadline=100)

    assert str(exc.value) == TIMEOUT_FR
    assert clock.now == 100
    assert STATUS_URL in caplog.text


@pytest.mark.mocked
@responses.activate
def test_connection_error_raises_failure(client: FinchClient) -> None:
    responses.post(FINCH_URL, body=requests.ConnectionError("refused"))

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_http_error_without_wps_document_raises_failure(client: FinchClient) -> None:
    responses.post(FINCH_URL, body="<html>Bad gateway</html>", status=502)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_status_location_outside_finch_origin_is_not_followed(
    client: FinchClient,
) -> None:
    foreign = _fixture("accepted.xml").replace(
        "https://pavics.ouranos.ca/wpsoutputs", "http://169.254.169.254/latest"
    )
    responses.post(FINCH_URL, body=foreign)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR
    assert len(responses.calls) == 1


@pytest.mark.mocked
@responses.activate
def test_oversized_status_document_raises_failure(
    client: FinchClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(client_module, "MAX_XML_BYTES", 100)
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR
    assert len(responses.calls) == 1
    assert "larger than 100 bytes" in caplog.text


@pytest.mark.mocked
@responses.activate
def test_request_timeout_at_the_deadline_raises_timeout(
    client: FinchClient, clock: FakeClock
) -> None:
    def cut_off(request: requests.PreparedRequest) -> tuple[int, dict, Exception]:
        clock.now = 10
        return 200, {}, requests.ReadTimeout("read timed out")

    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.add_callback(responses.GET, STATUS_URL, callback=cut_off)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client, deadline=10)

    assert str(exc.value) == TIMEOUT_FR


@pytest.mark.mocked
@responses.activate
def test_request_timeout_before_the_deadline_raises_failure(
    client: FinchClient,
) -> None:
    responses.post(FINCH_URL, body=requests.ReadTimeout("read timed out"))

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_expired_deadline_submits_nothing(client: FinchClient) -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client, deadline=0)

    assert str(exc.value) == TIMEOUT_FR
    assert len(responses.calls) == 0


@pytest.mark.mocked
@responses.activate
def test_request_timeout_never_exceeds_the_remaining_budget(
    client: FinchClient,
) -> None:
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(STATUS_URL, body=_fixture("synthetic_succeeded.xml"))

    _run(client, deadline=10)

    assert responses.calls[0].request.req_kwargs["timeout"] == 10
    assert responses.calls[1].request.req_kwargs["timeout"] == 7


@pytest.mark.mocked
@responses.activate
def test_redirect_on_status_document_is_not_followed(client: FinchClient) -> None:
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(
        STATUS_URL,
        status=302,
        headers={"Location": "http://169.254.169.254/latest/meta-data"},
    )

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR
    assert len(responses.calls) == 2


@pytest.mark.mocked
@responses.activate
def test_execute_response_with_http_error_status_raises_failure(
    client: FinchClient,
) -> None:
    responses.post(FINCH_URL, body=_fixture("accepted.xml"), status=500)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR
    assert len(responses.calls) == 1


@pytest.mark.mocked
@responses.activate
def test_english_locale_message(client: FinchClient) -> None:
    responses.post(FINCH_URL, body=_fixture("synthetic_busy.xml"), status=400)

    with agri_i18n.use_locale("en"), pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == (
        "The PAVICS remote computation service (Finch) is busy. "
        "Please try again later."
    )


# ---------------------------------------------------------------------------
# CSV download
# ---------------------------------------------------------------------------


@pytest.mark.mocked
@responses.activate
def test_download_csv_reads_the_csv_from_the_zip(client: FinchClient) -> None:
    csv_text = (
        "lat,lon,time,region,growing_degree_days\n45.4,-71.9,2020-01-01,0,2281.4\n"
    )
    responses.get(ZIP_URL, body=_csv_zip(csv_text))

    assert client.download_csv(ZIP_URL, 540) == csv_text


@pytest.mark.mocked
@responses.activate
def test_download_csv_rejects_a_non_zip(client: FinchClient) -> None:
    responses.get(ZIP_URL, body=b"not a zip")

    with pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv(ZIP_URL, 540)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_download_csv_rejects_a_zip_without_csv(client: FinchClient) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("out.nc", b"\x89HDF")
    responses.get(ZIP_URL, body=buffer.getvalue())

    with pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv(ZIP_URL, 540)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_download_csv_refuses_a_url_outside_finch_origin(client: FinchClient) -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv("https://example.org/out-1.zip", 540)

    assert str(exc.value) == FAILED_FR
    assert len(responses.calls) == 0


@pytest.mark.mocked
@responses.activate
def test_download_http_error_raises_failure(client: FinchClient) -> None:
    responses.get(ZIP_URL, status=404)

    with pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv(ZIP_URL, 540)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_download_csv_rejects_an_oversized_zip(
    client: FinchClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = _csv_zip("time,gdd\n2020-01-01,1.0\n")
    monkeypatch.setattr(client_module, "MAX_ZIP_BYTES", len(body) - 1)
    responses.get(ZIP_URL, body=body)

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv(ZIP_URL, 540)

    assert str(exc.value) == FAILED_FR
    assert "larger than" in caplog.text


@pytest.mark.mocked
@responses.activate
def test_download_csv_rejects_an_oversized_csv_entry(
    client: FinchClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = _csv_zip("time,gdd\n" + "2020-01-01,1.0\n" * 1000)
    monkeypatch.setattr(client_module, "MAX_ZIP_BYTES", 2000)
    assert len(body) < 2000

    responses.get(ZIP_URL, body=body)

    with pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv(ZIP_URL, 540)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_download_csv_rejects_a_non_utf8_csv(client: FinchClient) -> None:
    responses.get(ZIP_URL, body=_csv_zip(b"time,r\xe9gion\n"))

    with pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv(ZIP_URL, 540)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_download_csv_redirect_is_not_followed(client: FinchClient) -> None:
    responses.get(ZIP_URL, status=302, headers={"Location": "https://example.org/x"})

    with pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv(ZIP_URL, 540)

    assert str(exc.value) == FAILED_FR
    assert len(responses.calls) == 1


@pytest.mark.mocked
@responses.activate
def test_download_csv_past_the_deadline_raises_timeout(client: FinchClient) -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv(ZIP_URL, 0)

    assert str(exc.value) == TIMEOUT_FR
    assert len(responses.calls) == 0


@pytest.mark.mocked
@responses.activate
def test_download_csv_deadline_passing_while_reading_raises_timeout() -> None:
    readings = iter([0.0, 6.0])
    client = FinchClient(
        FinchConfig(FINCH_URL=FINCH_URL), clock=lambda: next(readings, 6.0)
    )
    responses.get(ZIP_URL, body=_csv_zip("time,gdd\n"))

    with pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv(ZIP_URL, 5)

    assert str(exc.value) == TIMEOUT_FR


@pytest.mark.mocked
@responses.activate
def test_stream_error_at_the_deadline_raises_timeout(
    client: FinchClient, clock: FakeClock
) -> None:
    def cut_off(request: requests.PreparedRequest) -> tuple[int, dict, Exception]:
        clock.now = 540
        return 200, {}, requests.ConnectionError("read timed out while streaming")

    responses.add_callback(responses.GET, ZIP_URL, callback=cut_off)

    with pytest.raises(ProcessorExecuteError) as exc:
        client.download_csv(ZIP_URL, 540)

    assert str(exc.value) == TIMEOUT_FR


@pytest.mark.mocked
@responses.activate
def test_success_without_output_reference_raises_failure(client: FinchClient) -> None:
    succeeded = _fixture("synthetic_succeeded.xml").replace(
        "<ows:Identifier>output</ows:Identifier>",
        "<ows:Identifier>ref</ows:Identifier>",
    )
    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.get(STATUS_URL, body=succeeded)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_status_stream_error_at_the_deadline_raises_timeout(
    client: FinchClient, clock: FakeClock
) -> None:
    def cut_off(request: requests.PreparedRequest) -> tuple[int, dict, Exception]:
        clock.now = 540
        return 200, {}, requests.ConnectionError("read timed out while streaming")

    responses.post(FINCH_URL, body=_fixture("accepted.xml"))
    responses.add_callback(responses.GET, STATUS_URL, callback=cut_off)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == TIMEOUT_FR

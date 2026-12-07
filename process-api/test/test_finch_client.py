"""
Tests for the Finch WPS 1.0 client of the pavics-indicators process.

Markers:
  @pytest.mark.unit    — pure Python logic, no I/O
  @pytest.mark.mocked  — Finch patched with ``responses``, nothing contacted

``succeeded.xml`` is a synchronous ``subset_gridpoint`` answer recorded from
PAVICS Finch on 2026-12-04; the ``synthetic_*`` ones are hand-built in the
PyWPS 4 format for the cases that cannot be produced on demand.
"""

from __future__ import annotations

import io
import json
import logging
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
SUBSET_URL: str = (
    "https://pavics.ouranos.ca/wpsoutputs/finch/"
    "f467d894-f02a-11f1-8c12-0242ac120004/day_era5_land_nam_sub.ncml"
)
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
TIMEOUT_FR: str = (
    "Le service de calcul distant de PAVICS (Finch) n’a pas terminé à temps. "
    "Veuillez réessayer plus tard."
)
SUCCEEDED_STATE: str = (
    "<wps:ProcessSucceeded>PyWPS Process growing_degree_days finished"
    "</wps:ProcessSucceeded>"
)


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def _async_answer(state: str) -> str:
    """A synthetic answer in an async state, with a ``statusLocation``."""
    return (
        _fixture("synthetic_succeeded.xml")
        .replace(SUCCEEDED_STATE, f"<wps:{state}>0% Done</wps:{state}>")
        .replace(
            ' version="1.0.0"', f' version="1.0.0" statusLocation="{STATUS_URL}"', 1
        )
    )


class FakeClock:
    """Monotonic clock that only moves when a test moves it."""

    def __init__(self) -> None:
        self.now: float = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def client(clock: FakeClock) -> FinchClient:
    config = FinchConfig(
        FINCH_URL=FINCH_URL,
        FINCH_TIMEOUT_SECONDS=540,
        FINCH_REQUEST_TIMEOUT_SECONDS=30,
    )
    return FinchClient(config, clock=clock)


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
def test_execute_xml_carries_inputs_and_sync_response_form() -> None:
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
    assert document.get("storeExecuteResponse") is None
    assert document.get("status") is None
    output = document.find(f"{WPS}Output")
    assert output.get("asReference") == "true"
    assert output.findtext(f"{OWS}Identifier") == "output"


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


@pytest.mark.mocked
@responses.activate
def test_step_outputs_come_from_the_single_sync_answer(client: FinchClient) -> None:
    responses.post(FINCH_URL, body=_fixture("succeeded.xml"))

    result = _run(client)

    assert result == FinchStepResult("subset_gridpoint", {"output": SUBSET_URL})
    assert len(responses.calls) == 1
    submit = responses.calls[0].request
    assert submit.url == FINCH_URL
    assert submit.headers["Content-Type"] == "text/xml"
    assert ET.fromstring(submit.body).findtext(f"{OWS}Identifier") == (
        "subset_gridpoint"
    )


@pytest.mark.mocked
@responses.activate
def test_every_output_reference_is_kept(client: FinchClient) -> None:
    responses.post(FINCH_URL, body=_fixture("synthetic_succeeded.xml"))

    assert _run(client).outputs == {"output": ZIP_URL, "output_log": LOG_URL}


@pytest.mark.mocked
@responses.activate
def test_no_authorization_header_is_ever_sent(client: FinchClient) -> None:
    responses.post(FINCH_URL, body=_fixture("synthetic_succeeded.xml"))
    responses.get(ZIP_URL, body=_csv_zip("time,gdd\n"))

    result = _run(client)
    client.download_csv(result.outputs["output"], 540)

    assert len(responses.calls) == 2
    for call in responses.calls:
        assert "Authorization" not in call.request.headers


@pytest.mark.mocked
@responses.activate
def test_output_reference_read_from_xlink_href(client: FinchClient) -> None:
    succeeded = _fixture("synthetic_succeeded.xml").replace(
        "<wps:Reference href=", "<wps:Reference xlink:href="
    )
    responses.post(FINCH_URL, body=succeeded)

    assert _run(client).outputs["output"] == ZIP_URL


@pytest.mark.mocked
@responses.activate
def test_success_without_output_reference_raises_failure(client: FinchClient) -> None:
    succeeded = _fixture("synthetic_succeeded.xml").replace(
        "<ows:Identifier>output</ows:Identifier>",
        "<ows:Identifier>ref</ows:Identifier>",
    )
    responses.post(FINCH_URL, body=succeeded)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_output_reference_outside_finch_origin_raises_failure(
    client: FinchClient,
) -> None:
    foreign = _fixture("succeeded.xml").replace(
        "https://pavics.ouranos.ca/wpsoutputs", "http://169.254.169.254/latest"
    )
    responses.post(FINCH_URL, body=foreign)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_failed_step_raises_translated_error_and_logs_process_and_url(
    client: FinchClient, caplog: pytest.LogCaptureFixture
) -> None:
    responses.post(FINCH_URL, body=_fixture("synthetic_failed.xml"))

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR
    assert "Finch step subset_gridpoint failed" in caplog.text
    assert FINCH_URL in caplog.text
    assert "Variable tas not found in dataset" in caplog.text


@pytest.mark.mocked
@responses.activate
@pytest.mark.parametrize(
    "state", ["ProcessAccepted", "ProcessStarted", "ProcessPaused"]
)
def test_async_answer_fails_and_its_status_location_is_never_followed(
    client: FinchClient, caplog: pytest.LogCaptureFixture, state: str
) -> None:
    responses.post(FINCH_URL, body=_async_answer(state))

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR
    assert len(responses.calls) == 1
    assert f"async {state} answer to a sync Execute" in caplog.text


@pytest.mark.mocked
@responses.activate
def test_status_location_on_a_success_is_never_followed(client: FinchClient) -> None:
    succeeded = _fixture("succeeded.xml").replace(
        'statusLocation=""', 'statusLocation="http://169.254.169.254/latest/x.xml"'
    )
    responses.post(FINCH_URL, body=succeeded)

    assert _run(client).outputs == {"output": SUBSET_URL}
    assert len(responses.calls) == 1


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
def test_request_after_a_busy_error_still_reaches_finch(client: FinchClient) -> None:
    responses.post(FINCH_URL, body=_fixture("synthetic_busy.xml"), status=400)
    responses.post(FINCH_URL, body=_fixture("succeeded.xml"))

    with pytest.raises(ProcessorExecuteError):
        _run(client)
    result = _run(client)

    assert result.outputs == {"output": SUBSET_URL}
    assert len(responses.calls) == 2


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
def test_execute_response_with_http_error_status_raises_failure(
    client: FinchClient,
) -> None:
    responses.post(FINCH_URL, body=_fixture("succeeded.xml"), status=500)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR
    assert len(responses.calls) == 1


@pytest.mark.mocked
@responses.activate
def test_oversized_answer_raises_failure(
    client: FinchClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(client_module, "MAX_XML_BYTES", 100)
    responses.post(FINCH_URL, body=_fixture("succeeded.xml"))

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR
    assert "larger than 100 bytes" in caplog.text


@pytest.mark.mocked
@responses.activate
def test_redirect_on_execute_is_not_followed(client: FinchClient) -> None:
    responses.post(
        FINCH_URL,
        status=302,
        headers={"Location": "http://169.254.169.254/latest/meta-data"},
    )

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR
    assert len(responses.calls) == 1


@pytest.mark.mocked
@responses.activate
def test_step_waits_for_its_answer_until_the_chain_deadline(
    client: FinchClient, clock: FakeClock
) -> None:
    clock.now = 100
    responses.post(FINCH_URL, body=_fixture("succeeded.xml"))

    _run(client, deadline=540)

    assert responses.calls[0].request.req_kwargs["timeout"] == (30, 440)


@pytest.mark.mocked
@responses.activate
def test_step_connect_timeout_never_exceeds_the_remaining_budget(
    client: FinchClient,
) -> None:
    responses.post(FINCH_URL, body=_fixture("succeeded.xml"))

    _run(client, deadline=10)

    assert responses.calls[0].request.req_kwargs["timeout"] == (10, 10)


@pytest.mark.mocked
@responses.activate
def test_read_timeout_at_the_deadline_raises_timeout(
    client: FinchClient, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    def cut_off(request: requests.PreparedRequest) -> tuple[int, dict, Exception]:
        clock.now = 10
        return 200, {}, requests.ReadTimeout("read timed out")

    responses.add_callback(responses.POST, FINCH_URL, callback=cut_off)

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client, deadline=10)

    assert str(exc.value) == TIMEOUT_FR
    assert "Finch step subset_gridpoint cut off by the chain deadline" in caplog.text


@pytest.mark.mocked
@responses.activate
def test_read_timeout_before_the_deadline_raises_failure(
    client: FinchClient,
) -> None:
    responses.post(FINCH_URL, body=requests.ReadTimeout("read timed out"))

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == FAILED_FR


@pytest.mark.mocked
@responses.activate
def test_answer_stream_error_at_the_deadline_raises_timeout(
    client: FinchClient, clock: FakeClock
) -> None:
    def cut_off(request: requests.PreparedRequest) -> tuple[int, dict, Exception]:
        clock.now = 540
        return 200, {}, requests.ConnectionError("read timed out while streaming")

    responses.add_callback(responses.POST, FINCH_URL, callback=cut_off)

    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client)

    assert str(exc.value) == TIMEOUT_FR


@pytest.mark.mocked
@responses.activate
def test_expired_deadline_submits_nothing(client: FinchClient) -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        _run(client, deadline=0)

    assert str(exc.value) == TIMEOUT_FR
    assert len(responses.calls) == 0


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
def test_download_csv_keeps_the_request_timeout(client: FinchClient) -> None:
    responses.get(ZIP_URL, body=_csv_zip("time,gdd\n"))

    client.download_csv(ZIP_URL, 540)

    assert responses.calls[0].request.req_kwargs["timeout"] == (30, 30)


@pytest.mark.mocked
@responses.activate
def test_deadline_passing_while_reading_the_answer_raises_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    readings = iter([0.0, 6.0])
    client = FinchClient(
        FinchConfig(FINCH_URL=FINCH_URL), clock=lambda: next(readings, 6.0)
    )
    responses.post(FINCH_URL, body=_fixture("succeeded.xml"))

    with caplog.at_level(logging.WARNING), pytest.raises(ProcessorExecuteError) as exc:
        _run(client, deadline=5)

    assert str(exc.value) == TIMEOUT_FR
    assert "Finch step subset_gridpoint past the chain deadline" in caplog.text

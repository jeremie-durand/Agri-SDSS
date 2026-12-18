"""Tests for the pure helpers and network error handling of ``scripts/smoke_browser_pages.py``.

Run via ``make test-scripts``, which bind-mounts the repo at ``/repo`` and puts
``scripts/`` on the import path.
"""

from __future__ import annotations

import http.client
import json
from collections.abc import Callable

import pytest
import smoke_browser_pages
from smoke_browser_pages import (
    PROBE_ID,
    STAC_WRITE_VARIANTS,
    stac_read_only_probes,
    stac_write_probes,
)

pytestmark = pytest.mark.unit


def operation() -> dict[str, str]:
    return {"summary": "operation"}


def test_every_write_operation_becomes_a_prefixed_probe() -> None:
    spec = {
        "paths": {
            "/collections": {"get": operation(), "post": operation()},
            "/collections/{collection_id}": {
                "get": operation(),
                "put": operation(),
                "patch": operation(),
                "delete": operation(),
            },
            "/collections/{collection_id}/items/{item_id}": {"delete": operation()},
        }
    }

    assert stac_write_probes(spec) == [
        ("POST", "/stac-api/collections"),
        ("DELETE", f"/stac-api/collections/{PROBE_ID}"),
        ("PATCH", f"/stac-api/collections/{PROBE_ID}"),
        ("PUT", f"/stac-api/collections/{PROBE_ID}"),
        ("DELETE", f"/stac-api/collections/{PROBE_ID}/items/{PROBE_ID}"),
    ]


def test_search_post_and_read_methods_are_not_probed() -> None:
    spec = {
        "paths": {
            "/search": {"get": operation(), "post": operation()},
            "/collections": {
                "get": operation(),
                "head": operation(),
                "options": operation(),
                "trace": operation(),
                "parameters": [],
                "summary": "not an operation",
            },
        }
    }

    assert stac_write_probes(spec) == []


def test_post_to_another_search_path_is_probed() -> None:
    spec = {"paths": {"/collections/{collection_id}/search": {"post": operation()}}}

    assert stac_write_probes(spec) == [
        ("POST", f"/stac-api/collections/{PROBE_ID}/search")
    ]


@pytest.mark.parametrize("spec", [{}, {"paths": {}}, {"paths": []}])
def test_spec_without_writes_gives_no_probe(spec: dict) -> None:
    assert stac_write_probes(spec) == []


def serve_spec(monkeypatch: pytest.MonkeyPatch, status: int, body: str) -> None:
    def fake_fetch(path: str, accept: str) -> tuple[int, list[str], str, str]:
        assert path == "/stac-api/api"
        return status, [], "application/json", body

    monkeypatch.setattr(smoke_browser_pages, "fetch", fake_fetch)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, ""),
        (0, ""),
        (200, "<html>not json</html>"),
        (200, "[]"),
        (200, json.dumps({"paths": {"/search": {"post": {}}}})),
    ],
)
def test_unusable_spec_fails_instead_of_probing_nothing(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str
) -> None:
    serve_spec(monkeypatch, status, body)

    probes, failures = stac_read_only_probes()

    assert probes == []
    assert len(failures) == 1
    assert failures[0].startswith("/stac-api/api: ")


def test_usable_spec_gives_derived_probes_then_variants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_spec(monkeypatch, 200, json.dumps({"paths": {"/collections": {"post": {}}}}))

    probes, failures = stac_read_only_probes()

    assert failures == []
    assert probes == [("POST", "/stac-api/collections"), *STAC_WRITE_VARIANTS]


NO_RESPONSE_ERRORS: list[Exception] = [
    TimeoutError("timed out"),
    http.client.RemoteDisconnected("closed"),
    http.client.IncompleteRead(b""),
]


def raise_each(error: Exception) -> Callable[..., None]:
    def raise_error(*args: object, **kwargs: object) -> None:
        raise error

    return raise_error


@pytest.mark.mocked
@pytest.mark.parametrize("error", NO_RESPONSE_ERRORS)
def test_fetch_reports_no_response_as_unreachable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    monkeypatch.setattr(
        smoke_browser_pages.urllib.request, "urlopen", raise_each(error)
    )

    result = smoke_browser_pages.fetch("/aac-identify/?f=json", "application/json")

    assert result == (0, [], "", "")
    assert "/aac-identify/?f=json: no response" in capsys.readouterr().out


@pytest.mark.mocked
@pytest.mark.parametrize("error", NO_RESPONSE_ERRORS)
def test_write_status_reports_no_response_as_unreachable(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr(
        smoke_browser_pages.urllib.request, "urlopen", raise_each(error)
    )

    assert smoke_browser_pages.write_status("POST", "/vector-api/x") == 0


@pytest.mark.mocked
@pytest.mark.parametrize("error", NO_RESPONSE_ERRORS)
def test_redirect_location_reports_no_response_as_unreachable(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr(
        smoke_browser_pages.urllib.request.OpenerDirector, "open", raise_each(error)
    )

    assert smoke_browser_pages.redirect_location("/stac") == (0, "")

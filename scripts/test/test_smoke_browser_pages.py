"""Tests for ``scripts/smoke_browser_pages.py``: helpers, network errors and ``main``.

Run via ``make test-scripts``, which bind-mounts the repo at ``/repo`` and puts
``scripts/`` on the import path.
"""

from __future__ import annotations

import http.client
import json
from collections.abc import Callable
from pathlib import Path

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


EXTERNAL_PAGE = smoke_browser_pages.EXTERNAL_CORS_PAGES[0]
HTML_PAGE = smoke_browser_pages.HTML_PAGES[0]
CORS_PAGE = smoke_browser_pages.CORS_ONLY_PAGES[0]
LANDING_PAGE = smoke_browser_pages.LANDING_PAGES[0]
ITEMS_PAGE = "/vector-api/postgis/collections/public.a/items?limit=5"
STAC_PROBE = ("DELETE", f"/stac-api/collections/{PROBE_ID}")

# One STAC probe, and no items page.
CHECKED_WITHOUT_ITEMS = (
    len(smoke_browser_pages.HTML_PAGES)
    + len(smoke_browser_pages.CORS_ONLY_PAGES)
    + len(smoke_browser_pages.LANDING_PAGES)
    + len(smoke_browser_pages.REDIRECT_PAGES)
    + len(smoke_browser_pages.OPENAPI_SPECS)
    + len(smoke_browser_pages.EXTERNAL_CORS_PAGES)
    + len(smoke_browser_pages.PUBLIC_WRITES)
    + len(smoke_browser_pages.PUBLIC_POSTS)
    + 1
)


class FakeSite:
    """Stands in for home: every page and check passes unless a test says otherwise."""

    def __init__(self) -> None:
        self.statuses: dict[str, int] = {}
        self.content_types: dict[str, str] = {}
        self.failures: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[str, str]] = []
        self.arguments: list[tuple[str, tuple[object, ...]]] = []
        self.items_page: str | None = ITEMS_PAGE
        self.stac_failures: list[str] = []

    def fetch(self, path: str, accept: str) -> tuple[int, list[str], str, str]:
        self.calls.append(("fetch", path))
        self.arguments.append(("fetch", (path, accept)))
        content_type = self.content_types.get(path, accept)
        return self.statuses.get(path, 200), ["*"], content_type, "body"

    def check(self, name: str, path_index: int = 0) -> Callable[..., list[str]]:
        def run(*args: object) -> list[str]:
            path = str(args[path_index])
            self.calls.append((name, path))
            self.arguments.append((name, args))
            failure = self.failures.get((name, path))
            return [failure] if failure else []

        return run


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeSite:
    fake = FakeSite()
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text("caddy", encoding="utf-8")
    monkeypatch.setattr(smoke_browser_pages, "CADDYFILE", str(caddyfile))
    monkeypatch.setattr(smoke_browser_pages, "api_csp", lambda text: {"csp": [text]})
    monkeypatch.setattr(smoke_browser_pages, "fetch", fake.fetch)
    monkeypatch.setattr(
        smoke_browser_pages, "first_collection_items_page", lambda: fake.items_page
    )
    monkeypatch.setattr(
        smoke_browser_pages,
        "stac_read_only_probes",
        lambda: ([STAC_PROBE], fake.stac_failures),
    )
    for name, path_index in (
        ("check_cors", 0),
        ("check_html_page", 0),
        ("check_landing_links", 0),
        ("check_redirect", 0),
        ("check_openapi_spec", 0),
        ("check_read_only", 1),
        ("check_public_post", 0),
    ):
        monkeypatch.setattr(smoke_browser_pages, name, fake.check(name, path_index))
    return fake


@pytest.mark.mocked
def test_main_runs_every_check_and_counts_the_urls(
    site: FakeSite, capsys: pytest.CaptureFixture[str]
) -> None:
    assert smoke_browser_pages.main() == 0

    assert capsys.readouterr().out == f"✓ {CHECKED_WITHOUT_ITEMS + 1} URLs passed\n"
    pages = [*smoke_browser_pages.HTML_PAGES, ITEMS_PAGE]
    expected: list[tuple[str, str]] = []
    for path in pages:
        expected += [("fetch", path), ("check_cors", path), ("check_html_page", path)]
    for path in smoke_browser_pages.CORS_ONLY_PAGES:
        expected += [("fetch", path), ("check_cors", path)]
    for path in smoke_browser_pages.LANDING_PAGES:
        expected += [
            ("fetch", path),
            ("check_cors", path),
            ("check_landing_links", path),
        ]
    expected += [("check_redirect", p) for p in smoke_browser_pages.REDIRECT_PAGES]
    expected += [("check_openapi_spec", p) for p in smoke_browser_pages.OPENAPI_SPECS]
    for path in smoke_browser_pages.EXTERNAL_CORS_PAGES:
        expected += [("fetch", path), ("check_cors", path)]
    expected += [
        ("check_read_only", path)
        for _, path in [*smoke_browser_pages.PUBLIC_WRITES, STAC_PROBE]
    ]
    expected += [("check_public_post", p) for p, _ in smoke_browser_pages.PUBLIC_POSTS]
    assert site.calls == expected
    write_method, write_path = smoke_browser_pages.PUBLIC_WRITES[0]
    for call in [
        ("fetch", (HTML_PAGE, "text/html")),
        ("fetch", (CORS_PAGE, "application/json")),
        ("fetch", (LANDING_PAGE, "application/json")),
        ("fetch", (EXTERNAL_PAGE, "application/json")),
        ("check_cors", (HTML_PAGE, ["*"])),
        ("check_cors", (EXTERNAL_PAGE, ["*"])),
        (
            "check_html_page",
            (
                HTML_PAGE,
                f"{smoke_browser_pages.BASE_URL}{HTML_PAGE}",
                "body",
                {"csp": ["caddy"]},
            ),
        ),
        ("check_landing_links", (LANDING_PAGE, "body")),
        ("check_read_only", (write_method, write_path)),
        ("check_read_only", STAC_PROBE),
        *(("check_public_post", post) for post in smoke_browser_pages.PUBLIC_POSTS),
    ]:
        assert call in site.arguments


@pytest.mark.mocked
def test_main_reports_every_failure_in_check_order(
    site: FakeSite, capsys: pytest.CaptureFixture[str]
) -> None:
    write_path = smoke_browser_pages.PUBLIC_WRITES[0][1]
    post_path = smoke_browser_pages.PUBLIC_POSTS[0][0]
    keys = [
        ("check_cors", HTML_PAGE),
        ("check_html_page", HTML_PAGE),
        ("check_cors", CORS_PAGE),
        ("check_cors", LANDING_PAGE),
        ("check_landing_links", LANDING_PAGE),
        ("check_redirect", smoke_browser_pages.REDIRECT_PAGES[0]),
        ("check_openapi_spec", smoke_browser_pages.OPENAPI_SPECS[0]),
        ("check_cors", EXTERNAL_PAGE),
        ("check_read_only", write_path),
        ("check_public_post", post_path),
    ]
    site.failures = {key: f"{key[0]} {key[1]}" for key in keys}
    site.stac_failures = ["stac spec unreadable"]

    assert smoke_browser_pages.main() == 1

    messages = [site.failures[key] for key in keys]
    messages.insert(-2, "stac spec unreadable")
    assert capsys.readouterr().out.splitlines() == [
        *(f"✗ {message}" for message in messages),
        f"11 failure(s) across {CHECKED_WITHOUT_ITEMS + 1} URLs",
    ]


@pytest.mark.mocked
def test_main_notes_a_missing_items_page(
    site: FakeSite, capsys: pytest.CaptureFixture[str]
) -> None:
    site.items_page = None

    assert smoke_browser_pages.main() == 0

    assert capsys.readouterr().out.splitlines() == [
        "note: no PostGIS collection listed, items page not checked",
        f"✓ {CHECKED_WITHOUT_ITEMS} URLs passed",
    ]


@pytest.mark.mocked
@pytest.mark.parametrize("path", [HTML_PAGE, CORS_PAGE, LANDING_PAGE])
def test_main_reports_a_page_that_is_not_200_and_skips_its_checks(
    site: FakeSite, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    site.statuses[path] = 502

    assert smoke_browser_pages.main() == 1

    assert f"✗ {path}: HTTP 502" in capsys.readouterr().out.splitlines()
    assert [name for name, called in site.calls if called == path] == ["fetch"]


@pytest.mark.mocked
def test_main_reports_a_page_that_is_not_html(
    site: FakeSite, capsys: pytest.CaptureFixture[str]
) -> None:
    site.content_types[HTML_PAGE] = "application/json"

    assert smoke_browser_pages.main() == 1

    assert (
        f"✗ {HTML_PAGE}: expected HTML, got 'application/json'"
        in capsys.readouterr().out.splitlines()
    )
    assert ("check_html_page", HTML_PAGE) not in site.calls


@pytest.mark.mocked
def test_main_only_notes_an_external_page_that_is_not_200(
    site: FakeSite, capsys: pytest.CaptureFixture[str]
) -> None:
    site.statuses[EXTERNAL_PAGE] = 503

    assert smoke_browser_pages.main() == 0

    assert (
        f"note: {EXTERNAL_PAGE} upstream got HTTP 503, not checked"
        in capsys.readouterr().out.splitlines()
    )
    assert ("check_cors", EXTERNAL_PAGE) not in site.calls

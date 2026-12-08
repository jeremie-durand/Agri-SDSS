from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

import pytest
from flask import Flask, Response
from processes.response_format import (
    DefaultJsonFormatMiddleware,
    html_link,
    install_html_link_rule,
)

pytestmark = pytest.mark.unit

JSON_DEFAULT_PATHS: list[str] = [
    "/processes/lidar-flowpath",
    "/processes/lidar-flowpath/",
    "/processes/lidar-flowpath/execution",
    "/processes/lidar-flowpath/execution/",
    "/jobs/abc",
    "/jobs/abc/",
    "/jobs/abc/results",
    "/jobs/abc/results/",
]

NEGOTIATED_PATHS: list[str] = [
    "/",
    "/processes",
    "/processes/",
    "/openapi",
    "/jobs",
    "/jobs/",
    "/jobs/abc/inputs",
    "/jobs/abc/results/extra",
    "/processes/abc/execution/extra",
    "/conformance",
]


def _query_seen(path: str, query: str = "") -> str:
    """Run the middleware and return the query string pygeoapi would get."""
    seen: dict[str, Any] = {}

    def app(
        environ: dict[str, Any], start_response: Callable[..., Any]
    ) -> Iterable[bytes]:
        seen.update(environ)
        return [b""]

    environ: dict[str, Any] = {
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "HTTP_ACCEPT": "text/html,application/xhtml+xml,*/*;q=0.8",
    }
    DefaultJsonFormatMiddleware(app)(environ, lambda *args: None)
    return seen["QUERY_STRING"]


@pytest.mark.parametrize("path", JSON_DEFAULT_PATHS)
def test_process_and_job_routes_default_to_json(path: str):
    assert _query_seen(path) == "f=json"


@pytest.mark.parametrize("path", JSON_DEFAULT_PATHS)
def test_other_parameters_are_kept(path: str):
    assert _query_seen(path, "lang=en") == "lang=en&f=json"


@pytest.mark.parametrize("query", ["f=html", "f=", "lang=en&f=jsonld"])
def test_explicit_format_is_left_alone(query: str):
    assert _query_seen("/processes/lidar-flowpath", query) == query


@pytest.mark.parametrize("path", NEGOTIATED_PATHS)
def test_browsable_routes_keep_negotiation(path: str):
    assert _query_seen(path) == ""


def test_response_comes_from_the_wrapped_app():
    def app(
        environ: dict[str, Any], start_response: Callable[..., Any]
    ) -> Iterable[bytes]:
        start_response("200 OK", [])
        return [b"body"]

    started: list[str] = []
    body = DefaultJsonFormatMiddleware(app)(
        {"PATH_INFO": "/jobs/abc"}, lambda status, headers: started.append(status)
    )

    assert list(body) == [b"body"]
    assert started == ["200 OK"]


SERVER_URL: str = "https://agri.example.org/process-api"
LIST_PAGE: str = f"{SERVER_URL}/processes"
PROCESS_PAGE: str = f"{SERVER_URL}/processes/lidar-flowpath"


@pytest.mark.parametrize(
    ("href", "page", "expected"),
    [
        (
            f"{SERVER_URL}/processes/lidar-flowpath",
            LIST_PAGE,
            f"{SERVER_URL}/processes/lidar-flowpath?f=html",
        ),
        ("./lidar-flowpath", PROCESS_PAGE, "./lidar-flowpath?f=html"),
        ("../processes/x", PROCESS_PAGE, "../processes/x?f=html"),
        ("./abc", f"{SERVER_URL}/jobs/abc", "./abc?f=html"),
        (
            f"{SERVER_URL}/jobs/abc/results?lang=en",
            LIST_PAGE,
            f"{SERVER_URL}/jobs/abc/results?lang=en&amp;f=html",
        ),
        ("./x#inputs", PROCESS_PAGE, "./x?f=html#inputs"),
    ],
)
def test_links_to_json_default_routes_gain_f_html(href: str, page: str, expected: str):
    assert html_link(href, page, SERVER_URL) == expected


@pytest.mark.parametrize(
    "href",
    [
        f"{SERVER_URL}/processes/lidar-flowpath?f=json",
        f"{SERVER_URL}/processes/lidar-flowpath?lang=en&amp;f=jsonld",
        f"{SERVER_URL}/processes/lidar-flowpath?f=",
        "../processes",
        f"{SERVER_URL}/processes?f=html",
        f"{SERVER_URL}/static/css/default.css",
        f"{SERVER_URL}/jobs",
        "https://other.example.org/process-api/processes/x",
        "https://agri.example.org/processes/x",
        "mailto:team@example.org",
        "http://[x",
    ],
)
def test_other_links_are_unchanged(href: str):
    assert html_link(href, PROCESS_PAGE, SERVER_URL) == href


def _linked_app(content_type: str, body: str, **headers: str) -> Flask:
    app = Flask(__name__)

    @app.get("/processes")
    @app.get("/processes/<process_id>")
    def page(process_id: str | None = None) -> Response:
        response = Response(body)
        response.headers["Content-Type"] = content_type
        response.headers.update(headers)
        return response

    install_html_link_rule(app, SERVER_URL)
    return app


def test_html_answer_links_are_rewritten():
    body = (
        f'<a href="{SERVER_URL}/processes/x">X</a>'
        f"<a href='{SERVER_URL}/processes/y?f=json'>Y</a>"
        '<link rel="stylesheet" href="https://cdn.example.org/a.css">'
    )
    app = _linked_app("text/html; charset=utf-8", body)

    served = app.test_client().get("/processes").get_data(as_text=True)

    assert served == (
        f'<a href="{SERVER_URL}/processes/x?f=html">X</a>'
        f"<a href='{SERVER_URL}/processes/y?f=json'>Y</a>"
        '<link rel="stylesheet" href="https://cdn.example.org/a.css">'
    )


@pytest.mark.parametrize(
    ("content_type", "headers"),
    [
        ("application/json", {}),
        ("text/html", {"Content-Encoding": "gzip"}),
    ],
)
def test_other_answers_are_unchanged(content_type: str, headers: dict[str, str]):
    body = f'<a href="{SERVER_URL}/processes/x">X</a>'
    app = _linked_app(content_type, body, **headers)

    assert app.test_client().get("/processes").get_data(as_text=True) == body


def test_relative_links_resolve_against_the_public_page_url():
    body = '<a href="./x">X</a><a href="../processes">All</a>'
    app = _linked_app("text/html", body)

    served = app.test_client().get("/processes/x?lang=en").get_data(as_text=True)

    assert served == '<a href="./x?f=html">X</a><a href="../processes">All</a>'


def test_html_page_with_an_unparsable_href_is_served():
    body = '<script>{"note": "href=\'http://[x\'"}</script><a href="./x">X</a>'
    app = _linked_app("text/html", body)

    response = app.test_client().get("/processes/x")

    assert response.status_code == 200
    assert response.get_data(as_text=True) == body.replace('"./x"', '"./x?f=html"')


def test_passthrough_answer_is_not_read():
    app = Flask(__name__)

    @app.get("/processes")
    def page() -> Response:
        response = Response(
            iter([f'<a href="{SERVER_URL}/processes/x">X</a>'.encode()]),
            content_type="text/html",
            direct_passthrough=True,
        )
        return response

    install_html_link_rule(app, SERVER_URL)

    served = app.test_client().get("/processes").get_data(as_text=True)

    assert served == f'<a href="{SERVER_URL}/processes/x">X</a>'

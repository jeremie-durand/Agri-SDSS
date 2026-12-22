"""Default response format for process and job routes.

pygeoapi takes the format from ``f``, then from ``Accept``, so a browser
(``Accept: text/html``) gets the HTML page of a process description, an
execution, a job or its results. These routes carry machine data, so they
answer JSON unless the request carries an ``f`` parameter; ``?f=html`` still
gives the HTML page. The landing page, the process list and ``/openapi`` keep
pygeoapi's negotiation and stay browsable.

pygeoapi's templates link processes and jobs without ``f``, so the HTML pages
would lead into JSON. ``install_html_link_rule`` adds ``f=html`` to those
links in every HTML answer, so browsing stays HTML.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

from flask import Flask, Response, request

JSON_DEFAULT_PATH: re.Pattern[str] = re.compile(
    r"^/(?:processes/[^/]+(?:/execution)?|jobs/[^/]+(?:/results)?)/?$"
)
HREF: re.Pattern[str] = re.compile(r'(href=)(["\'])(.*?)\2')

WSGIApp = Callable[[dict[str, Any], Callable[..., Any]], Iterable[bytes]]


class DefaultJsonFormatMiddleware:
    """Add ``f=json`` to process and job requests without an ``f`` parameter."""

    def __init__(self, app: WSGIApp) -> None:
        self.app = app

    def __call__(
        self, environ: dict[str, Any], start_response: Callable[..., Any]
    ) -> Iterable[bytes]:
        """Add ``f=json`` when the route needs it, then call the wrapped app."""
        if JSON_DEFAULT_PATH.match(environ.get("PATH_INFO", "")):
            query = environ.get("QUERY_STRING", "")
            if "f" not in parse_qs(query, keep_blank_values=True):
                environ["QUERY_STRING"] = f"{query}&f=json" if query else "f=json"
        return self.app(environ, start_response)


def html_link(href: str, page_url: str, server_url: str) -> str:
    """``href`` with ``f=html`` added when it opens a JSON-default route.

    ``href`` is resolved against ``page_url``; it is changed only when it
    lies under ``server_url``, names a process or job route and has no ``f``.
    """
    try:
        target = urlsplit(urljoin(page_url, html.unescape(href)))
    except ValueError:
        return href
    server = urlsplit(server_url)
    prefix = server.path.rstrip("/")
    if (target.scheme, target.netloc) != (server.scheme, server.netloc):
        return href
    if not target.path.startswith(f"{prefix}/"):
        return href
    if not JSON_DEFAULT_PATH.match(target.path[len(prefix) :]):
        return href
    if "f" in parse_qs(target.query, keep_blank_values=True):
        return href
    base, hash_mark, fragment = href.partition("#")
    separator = "&amp;" if target.query else "?"
    return f"{base}{separator}f=html{hash_mark}{fragment}"


def install_html_link_rule(app: Flask, server_url: str) -> None:
    """Make the HTML pages of ``app`` link process and job routes as HTML."""

    @app.after_request
    def link_html_pages(response: Response) -> Response:
        if (
            response.headers.get("Content-Type", "").startswith("text/html")
            and "Content-Encoding" not in response.headers
            and not response.direct_passthrough
        ):
            page_url = f"{server_url.rstrip('/')}{request.path}"

            def rewrite(match: re.Match[str]) -> str:
                attribute, quote, href = match.groups()
                linked = html_link(href, page_url, server_url)
                return f"{attribute}{quote}{linked}{quote}"

            response.set_data(HREF.sub(rewrite, response.get_data(as_text=True)))
        return response

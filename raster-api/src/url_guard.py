"""Restrict the ``url`` query parameter to files inside the COG folder.

TiTiler hands ``url`` to GDAL as is, on every route group that takes one
(``/cog``, ``/stac``, ``/mosaicjson``, ``/zarr``). This middleware checks it
before any route runs and rewrites it to the resolved local path, so TiTiler
only ever opens a file that exists in the COG folder.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from agri_i18n import _

URL_PARAM = "url"
DEFAULT_COG_DIR = "/data"
COG_ROUTE = "/cog"
PUBLIC_COG_PREFIX = f"{COG_ROUTE}/"
VSI_PREFIX = "/vsi"
RASTER_SUFFIXES = frozenset({".tif", ".tiff"})


class RefusedUrlError(ValueError):
    """The ``url`` value names something other than a COG folder file."""


class MissingFileError(LookupError):
    """The ``url`` value is well formed but no file exists behind it."""


def cog_dir() -> Path:
    """Return the resolved COG folder, from ``RASTER_COG_DIR``."""
    return Path(os.environ.get("RASTER_COG_DIR", DEFAULT_COG_DIR)).resolve()


def public_origin() -> tuple[str, str]:
    """Return the platform's public ``(scheme, host)``, lower-cased."""
    scheme = os.environ.get("HOST_PROTOCOL", "https").lower()
    host = os.environ.get("HOST_URL", "localhost").lower()
    return scheme, host


def _public_cog_name(value: str) -> str:
    """Return the file name of a public ``/cog/<name>`` URL.

    Raises:
        RefusedUrlError: the URL is on another origin or another path, or
            names more than one path segment.
    """
    parts = urlsplit(value)
    if (parts.scheme.lower(), parts.netloc.lower()) != public_origin():
        raise RefusedUrlError(value)
    if parts.query or parts.fragment or not parts.path.startswith(PUBLIC_COG_PREFIX):
        raise RefusedUrlError(value)
    name = unquote(parts.path[len(PUBLIC_COG_PREFIX) :])
    if not name or "/" in name or name in {".", ".."}:
        raise RefusedUrlError(value)
    return name


def _candidate_path(value: str, root: Path) -> Path:
    """Map an accepted ``url`` form onto a filesystem path, still unchecked.

    Raises:
        RefusedUrlError: the value is in none of the accepted forms.
    """
    scheme = urlsplit(value).scheme.lower()
    if scheme == "file":
        parts = urlsplit(value)
        if parts.netloc or parts.query or parts.fragment:
            raise RefusedUrlError(value)
        return Path(unquote(parts.path))
    if scheme:
        return root / _public_cog_name(value)
    if not value.startswith("/") or value.startswith(VSI_PREFIX):
        raise RefusedUrlError(value)
    return Path(value)


def resolve_cog_url(value: str) -> Path:
    """Return the COG folder GeoTIFF a ``url`` value names.

    Accepted forms are ``/data/<file>``, ``file:///data/<file>`` and the
    public ``HOST_PROTOCOL://HOST_URL/cog/<file>``, where ``<file>`` ends in
    ``.tif`` or ``.tiff``. The folder also holds STAC publish markers and
    DuckDB files, which TiTiler must never open.

    Args:
        value: The decoded ``url`` query parameter.

    Returns:
        The resolved path, inside the COG folder, of an existing file.

    Raises:
        RefusedUrlError: the value is in no accepted form, resolves outside
            the COG folder (symlinks included), or is not a GeoTIFF name.
        MissingFileError: the value resolves inside the folder but no file is
            there.
    """
    if not value:
        raise RefusedUrlError(value)
    root = cog_dir()
    try:
        path = _candidate_path(value, root).resolve()
    except (OSError, ValueError) as exc:
        raise RefusedUrlError(value) from exc
    if not path.is_relative_to(root) or path.suffix.lower() not in RASTER_SUFFIXES:
        raise RefusedUrlError(value)
    if not path.is_file():
        raise MissingFileError(value)
    return path


def guarded_query(query: str) -> str | None:
    """Return ``query`` with its ``url`` rewritten to the resolved file path.

    Args:
        query: The raw query string, decoded as latin-1 the way Starlette
            decodes it.

    Returns:
        The rewritten query string, or ``None`` when it has no ``url``.

    Raises:
        RefusedUrlError: ``url`` is repeated or refused.
        MissingFileError: ``url`` names a missing file.
    """
    pairs = parse_qsl(query, keep_blank_values=True)
    values = [value for key, value in pairs if key == URL_PARAM]
    if not values:
        return None
    if len(values) > 1:
        raise RefusedUrlError(URL_PARAM)
    path = str(resolve_cog_url(values[0]))
    return urlencode([(k, path if k == URL_PARAM else v) for k, v in pairs])


async def _send_error(send: Any, status: int, detail: str) -> None:
    """Answer the request with a JSON ``{"detail": ...}`` error."""
    body = json.dumps({"detail": detail}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("latin-1")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class CogUrlGuard:
    """Refuse or rewrite the ``url`` query parameter of every HTTP request.

    Raw ASGI rather than ``BaseHTTPMiddleware``, which would run the app in a
    separate task and lose the locale ``ContextVar`` the messages read.
    """

    def __init__(self, app: Any) -> None:
        """Wrap the downstream ASGI application ``app``."""
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        """Check ``url``, then run ``app`` with the rewritten query string."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        query = (scope.get("query_string") or b"").decode("latin-1")
        try:
            rewritten = guarded_query(query)
        except RefusedUrlError:
            await _send_error(
                send,
                400,
                _("The url parameter must name a single file in the raster folder."),
            )
            return
        except MissingFileError:
            await _send_error(send, 404, _("No raster file was found for this url."))
            return
        if rewritten is not None:
            scope = {**scope, "query_string": rewritten.encode("latin-1")}
        await self.app(scope, receive, send)

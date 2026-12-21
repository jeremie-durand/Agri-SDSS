"""Unit tests for the generic read-failure and unexpected-error answers."""

import logging
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from raster_api.error_handlers import (
    install_error_handlers,
    raster_read_error_handler,
    unexpected_error_handler,
)
from raster_api.main import app as raster_app
from rasterio.errors import RasterioError, RasterioIOError, WindowError

from agri_i18n.middleware import LocaleASGIMiddleware

UNEXPECTED_FR = "Une erreur inattendue s’est produite."
UNEXPECTED_EN = "An unexpected error occurred."
READ_FAILED_FR = "Le fichier raster n’a pas pu être lu."


@pytest.fixture
def failing() -> Iterator[TestClient]:
    """A client on an app wired like raster_api, whose routes raise."""
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/read")
    async def _read() -> None:
        try:
            raise ValueError("/data/x.tif, band 1: IReadBlock failed")
        except ValueError as cause:
            raise RasterioIOError("Read failed.") from cause

    @app.get("/window")
    async def _window() -> None:
        raise WindowError("/data/x.tif window out of range")

    @app.get("/bug")
    async def _bug() -> None:
        raise RuntimeError("secret /data/x.tif detail")

    app.add_middleware(LocaleASGIMiddleware)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.mark.unit
def test_handlers_registered_on_shipped_app() -> None:
    """Each rasterio key and the catch-all use the generic handlers."""
    handlers = raster_app.exception_handlers
    assert handlers[RasterioIOError] is raster_read_error_handler
    assert handlers[RasterioError] is raster_read_error_handler
    assert handlers[Exception] is unexpected_error_handler


@pytest.mark.unit
def test_chained_read_failure_logs_its_cause(
    failing: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """The GDAL cause behind "Read failed." reaches the log, not the client."""
    with caplog.at_level(logging.WARNING, logger="raster_api.error_handlers"):
        resp = failing.get("/read")
    assert resp.status_code == 500
    assert resp.json() == {"detail": READ_FAILED_FR}
    assert "IReadBlock" not in resp.text
    assert "IReadBlock failed" in caplog.text


@pytest.mark.unit
def test_non_io_rasterio_error_is_generic(failing: TestClient) -> None:
    """A rasterio error other than an IO one hides its text too."""
    resp = failing.get("/window")
    assert resp.status_code == 500
    assert resp.json() == {"detail": READ_FAILED_FR}


@pytest.mark.unit
def test_unexpected_error_hides_its_text(failing: TestClient) -> None:
    """Any unmapped exception answers a fixed 500, French by default."""
    resp = failing.get("/bug")
    assert resp.status_code == 500
    assert resp.json() == {"detail": UNEXPECTED_FR}
    assert "secret" not in resp.text


@pytest.mark.unit
@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/bug", {"Accept-Language": "en"}),
        ("/bug?lang=en", {}),
        ("/bug?lang=en&lang=fr", {}),
    ],
)
def test_unexpected_error_follows_client_language(
    failing: TestClient, path: str, headers: dict[str, str]
) -> None:
    """The catch-all negotiates the locale itself, header or ``lang``."""
    resp = failing.get(path, headers=headers)
    assert resp.json() == {"detail": UNEXPECTED_EN}

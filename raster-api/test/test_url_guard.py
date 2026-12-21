"""Unit tests for the url guard: which ``url`` values reach TiTiler, and how.

A probe app echoes the ``url`` it receives, so each test sees exactly what the
guard lets through, wired with the locale middleware the way main.py wires it.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from raster_api.url_guard import CogUrlGuard
from starlette.middleware import Middleware

from agri_i18n.middleware import LocaleASGIMiddleware

REFUSED_FR = "Le paramètre url doit désigner un seul fichier du dossier des rasters."
REFUSED_EN = "The url parameter must name a single file in the raster folder."
MISSING_FR = "Aucun fichier raster ne correspond à cette url."
MISSING_EN = "No raster file was found for this url."


@pytest.fixture
def cog_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A COG folder holding ``x.tif`` and ``x y.tif``, on origin example.org."""
    root = tmp_path / "cogs"
    root.mkdir()
    (root / "x.tif").write_bytes(b"tif")
    (root / "x y.tif").write_bytes(b"tif")
    monkeypatch.setenv("RASTER_COG_DIR", str(root))
    monkeypatch.setenv("HOST_PROTOCOL", "https")
    monkeypatch.setenv("HOST_URL", "example.org")
    return root.resolve()


@pytest.fixture
def probe() -> Iterator[TestClient]:
    """A client on an app that echoes its ``url`` and ``bidx`` parameters."""
    app = FastAPI()

    @app.get("/probe")
    async def _probe(request: Request) -> dict[str, str | None]:
        return {
            "url": request.query_params.get("url"),
            "bidx": request.query_params.get("bidx"),
        }

    app.user_middleware.append(Middleware(CogUrlGuard))
    app.add_middleware(LocaleASGIMiddleware)
    with TestClient(app) as client:
        yield client


# ------------------------------------------
# Accepted forms reach the app as the resolved local path
# ------------------------------------------


@pytest.mark.unit
def test_container_path_passes_resolved(probe: TestClient, cog_root: Path) -> None:
    """A path inside the COG folder reaches the app unchanged in meaning."""
    resp = probe.get("/probe", params={"url": f"{cog_root}/x.tif", "bidx": "1"})
    assert resp.status_code == 200
    assert resp.json() == {"url": str(cog_root / "x.tif"), "bidx": "1"}


@pytest.mark.unit
def test_file_uri_passes_as_path(probe: TestClient, cog_root: Path) -> None:
    """A ``file://`` URI is reduced to its local path."""
    resp = probe.get("/probe", params={"url": (cog_root / "x y.tif").as_uri()})
    assert resp.status_code == 200
    assert resp.json()["url"] == str(cog_root / "x y.tif")


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    ["https://example.org/cog/x.tif", "HTTPS://EXAMPLE.ORG/cog/x.tif"],
)
def test_public_cog_url_maps_to_folder(
    probe: TestClient, cog_root: Path, value: str
) -> None:
    """The public ``/cog/<file>`` URL is read from the COG folder."""
    resp = probe.get("/probe", params={"url": value})
    assert resp.status_code == 200
    assert resp.json()["url"] == str(cog_root / "x.tif")


@pytest.mark.unit
def test_public_cog_url_decodes_name(probe: TestClient, cog_root: Path) -> None:
    """A percent-encoded file name in the public URL is decoded once."""
    resp = probe.get("/probe", params={"url": "https://example.org/cog/x%20y.tif"})
    assert resp.status_code == 200
    assert resp.json()["url"] == str(cog_root / "x y.tif")


@pytest.mark.unit
def test_public_origin_with_port(
    probe: TestClient, cog_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``host:port`` HOST_URL matches only that host and port."""
    monkeypatch.setenv("HOST_URL", "localhost:8443")
    ok = probe.get("/probe", params={"url": "https://localhost:8443/cog/x.tif"})
    other = probe.get("/probe", params={"url": "https://localhost/cog/x.tif"})
    assert ok.status_code == 200
    assert other.status_code == 400


@pytest.mark.unit
def test_request_without_url_is_untouched(probe: TestClient, cog_root: Path) -> None:
    """A request with no ``url`` reaches the app as sent."""
    resp = probe.get("/probe", params={"bidx": "2"})
    assert resp.status_code == 200
    assert resp.json() == {"url": None, "bidx": "2"}


# ------------------------------------------
# Refused forms never reach the app
# ------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        "http://database:5432/",
        "http://stac-api:8081/",
        "https://other.example/cog/x.tif",
        "http://example.org/cog/x.tif",
        "https://example.org/cog/x.tif?x=1",
        "https://example.org/other/x.tif",
        "https://example.org/cog/",
        "https://example.org/cog/..",
        "https://example.org/cog/a%2Fx.tif",
        "s3://bucket/x.tif",
        "/vsicurl/http://example.org/x.tif",
        "/vsis3/bucket/x.tif",
        "file://host/x.tif",
        "/etc/passwd",
        "x.tif",
        "GTIFF_DIR:1:x.tif",
        "https://example.org/cog/x.tif.stac.json",
        "",
    ],
)
def test_refused_values(probe: TestClient, cog_root: Path, value: str) -> None:
    """Other schemes, hosts, paths and GDAL prefixes get a 400."""
    resp = probe.get("/probe", params={"url": value})
    assert resp.status_code == 400
    assert resp.json() == {"detail": REFUSED_FR}


@pytest.mark.unit
def test_traversal_out_of_folder_refused(probe: TestClient, cog_root: Path) -> None:
    """A path that climbs out of the COG folder is refused, even if it exists."""
    outside = cog_root.parent / "outside.tif"
    outside.write_bytes(b"tif")
    resp = probe.get("/probe", params={"url": f"{cog_root}/../outside.tif"})
    assert resp.status_code == 400


@pytest.mark.unit
def test_symlink_out_of_folder_refused(probe: TestClient, cog_root: Path) -> None:
    """A link inside the folder that points outside it is refused."""
    outside = cog_root.parent / "secret.tif"
    outside.write_bytes(b"tif")
    os.symlink(outside, cog_root / "link.tif")
    resp = probe.get("/probe", params={"url": f"{cog_root}/link.tif"})
    assert resp.status_code == 400


@pytest.mark.unit
def test_null_byte_refused(probe: TestClient, cog_root: Path) -> None:
    """A NUL byte in the path is refused instead of crashing the request."""
    resp = probe.get("/probe", params={"url": f"{cog_root}/x.tif\x00.png"})
    assert resp.status_code == 400


@pytest.mark.unit
def test_repeated_url_refused(probe: TestClient, cog_root: Path) -> None:
    """Two ``url`` parameters are refused, whatever the second one holds."""
    resp = probe.get(
        "/probe",
        params=[("url", f"{cog_root}/x.tif"), ("url", "http://database:5432/")],
    )
    assert resp.status_code == 400


@pytest.mark.unit
def test_refused_answer_is_not_cacheable(probe: TestClient, cog_root: Path) -> None:
    """Language-dependent errors carry ``Cache-Control: no-store``."""
    resp = probe.get("/probe", params={"url": "http://database:5432/"})
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["content-type"] == "application/json"


# ------------------------------------------
# Missing files and message language
# ------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("name", ["absent.tif", "deeper/absent.tif"])
def test_missing_file_is_404_without_detail(
    probe: TestClient, cog_root: Path, name: str
) -> None:
    """A missing file gets one generic 404, naming no path."""
    resp = probe.get("/probe", params={"url": f"{cog_root}/{name}"})
    assert resp.status_code == 404
    assert resp.json() == {"detail": MISSING_FR}


@pytest.mark.unit
@pytest.mark.parametrize("name", ["x.tif.stac.json", "x.tif.lock", "duckdb/t.duckdb"])
def test_non_raster_file_in_folder_refused(
    probe: TestClient, cog_root: Path, name: str
) -> None:
    """Other files in the folder are refused like any other form, not 404."""
    target = cog_root / name
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"x")
    resp = probe.get("/probe", params={"url": str(target)})
    assert resp.status_code == 400


@pytest.mark.unit
def test_raster_suffix_is_case_insensitive(probe: TestClient, cog_root: Path) -> None:
    """``.TIF`` and ``.tiff`` names are GeoTIFFs too."""
    (cog_root / "Y.TIF").write_bytes(b"tif")
    (cog_root / "z.tiff").write_bytes(b"tif")
    assert probe.get("/probe", params={"url": f"{cog_root}/Y.TIF"}).status_code == 200
    assert probe.get("/probe", params={"url": f"{cog_root}/z.tiff"}).status_code == 200


@pytest.mark.unit
def test_folder_itself_refused(probe: TestClient, cog_root: Path) -> None:
    """The COG folder is not a GeoTIFF name, so it is refused."""
    resp = probe.get("/probe", params={"url": str(cog_root)})
    assert resp.status_code == 400


@pytest.mark.unit
def test_messages_in_english_on_request(probe: TestClient, cog_root: Path) -> None:
    """``Accept-Language: en`` switches both messages to English."""
    headers = {"Accept-Language": "en"}
    refused = probe.get("/probe", params={"url": "/etc/passwd"}, headers=headers)
    missing = probe.get(
        "/probe", params={"url": f"{cog_root}/absent.tif"}, headers=headers
    )
    assert refused.json() == {"detail": REFUSED_EN}
    assert missing.json() == {"detail": MISSING_EN}

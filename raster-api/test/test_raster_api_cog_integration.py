"""Real integration tests for raster-api COG endpoints.

Uses FastAPI TestClient against the shipped raster_api app, TiTiler plus its
url guard (no HTTP mocking).
All tests operate on a real in-memory GeoTIFF created by the session fixture,
exercising actual rasterio/GDAL rendering and processing.
"""

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from raster_api.main import app as raster_app


@pytest.fixture(scope="session")
def tiler_client() -> Iterator[TestClient]:
    """Session-scoped TestClient backed by the shipped raster_api app."""
    with TestClient(raster_app) as client:
        yield client


# ------------------------------------------
# /cog/info — real rasterio metadata read
# ------------------------------------------


@pytest.mark.integration
def test_real_cog_info_returns_actual_metadata(
    tiler_client: TestClient, tmp_raster_valid_fixture: Path
) -> None:
    """TiTiler reads the fixture GeoTIFF and returns correct raster metadata."""
    resp = tiler_client.get(f"/cog/info?url={tmp_raster_valid_fixture.as_uri()}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["width"] == 10
    assert data["height"] == 10
    assert data["dtype"] == "uint8"


@pytest.mark.integration
def test_real_cog_info_bounds_match_fixture(
    tiler_client: TestClient, tmp_raster_valid_fixture: Path
) -> None:
    """Returned bounds match the fixture COG geographic extent (0–10°, EPSG:4326)."""
    resp = tiler_client.get(f"/cog/info?url={tmp_raster_valid_fixture.as_uri()}")
    assert resp.status_code == 200
    bounds = resp.json()["bounds"]  # [minx, miny, maxx, maxy]
    assert len(bounds) == 4
    assert abs(bounds[0] - 0.0) < 1e-3, f"minx expected ~0.0, got {bounds[0]}"
    assert abs(bounds[1] - 0.0) < 1e-3, f"miny expected ~0.0, got {bounds[1]}"
    assert abs(bounds[2] - 10.0) < 1e-3, f"maxx expected ~10.0, got {bounds[2]}"
    assert abs(bounds[3] - 10.0) < 1e-3, f"maxy expected ~10.0, got {bounds[3]}"


# ------------------------------------------
# /cog/tiles — real GDAL tile rendering
# ------------------------------------------


@pytest.mark.integration
def test_real_cog_tile_returns_png_bytes(
    tiler_client: TestClient, tmp_raster_valid_fixture: Path
) -> None:
    """z=0/x=0/y=0 covers the entire world; TiTiler renders a non-empty PNG."""
    resp = tiler_client.get(
        f"/cog/tiles/WebMercatorQuad/0/0/0.png?url={tmp_raster_valid_fixture.as_uri()}"
    )
    assert resp.status_code == 200
    assert "image" in resp.headers["content-type"]
    assert len(resp.content) > 0


@pytest.mark.integration
def test_real_cog_tile_png_has_valid_header(
    tiler_client: TestClient, tmp_raster_valid_fixture: Path
) -> None:
    """Rendered tile bytes start with the PNG magic byte sequence."""
    resp = tiler_client.get(
        f"/cog/tiles/WebMercatorQuad/0/0/0.png?url={tmp_raster_valid_fixture.as_uri()}"
    )
    assert resp.status_code == 200
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"


# ------------------------------------------
# /cog/statistics — real pixel value computation
# ------------------------------------------


@pytest.mark.integration
def test_real_cog_statistics_returns_all_ones(
    tiler_client: TestClient, tmp_raster_valid_fixture: Path
) -> None:
    """Fixture has all pixels=1; statistics must report min=max=mean=1, std=0."""
    resp = tiler_client.get(f"/cog/statistics?url={tmp_raster_valid_fixture.as_uri()}")
    assert resp.status_code == 200
    data = resp.json()
    assert "b1" in data, "Expected band key 'b1' in statistics response"
    b1 = data["b1"]
    assert b1["min"] == pytest.approx(1.0), f"min expected 1.0, got {b1['min']}"
    assert b1["max"] == pytest.approx(1.0), f"max expected 1.0, got {b1['max']}"
    assert b1["mean"] == pytest.approx(1.0), f"mean expected 1.0, got {b1['mean']}"


# ------------------------------------------
# /cog/point — real pixel sampling
# ------------------------------------------


@pytest.mark.integration
def test_real_cog_point_returns_pixel_value(
    tiler_client: TestClient, tmp_raster_valid_fixture: Path
) -> None:
    """Sampling at lon=5°, lat=5° (centre of fixture) returns the pixel value 1."""
    resp = tiler_client.get(
        f"/cog/point/5.0,5.0?url={tmp_raster_valid_fixture.as_uri()}"
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "values" in data
    assert data["values"] == [1]


# ------------------------------------------
# /cog/validate — COG structure check
# ------------------------------------------


@pytest.mark.integration
def test_real_cog_validate_response_has_cog_field(
    tiler_client: TestClient, tmp_raster_valid_fixture: Path
) -> None:
    """Validate endpoint returns a boolean COG field.

    The value is not asserted: the fixture is a plain GeoTIFF, not necessarily a
    Cloud-Optimized GeoTIFF.
    """
    resp = tiler_client.get(f"/cog/validate?url={tmp_raster_valid_fixture.as_uri()}")
    assert resp.status_code == 200
    data = resp.json()
    # TiTiler 2.x validate returns "COG" (bool) not "is_valid"
    assert "COG" in data
    assert isinstance(data["COG"], bool)


# ------------------------------------------
# url guard in front of TiTiler
# ------------------------------------------


@pytest.mark.integration
def test_public_cog_url_renders_local_file(
    tiler_client: TestClient,
    tmp_raster_valid_fixture: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The public /cog/<file> URL renders from the COG folder, no network read."""
    monkeypatch.setenv("HOST_PROTOCOL", "https")
    monkeypatch.setenv("HOST_URL", "example.org")
    public_url = f"https://example.org/cog/{tmp_raster_valid_fixture.name}"
    resp = tiler_client.get(
        "/cog/tiles/WebMercatorQuad/0/0/0.png", params={"url": public_url}
    )
    assert resp.status_code == 200
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.integration
@pytest.mark.parametrize(
    "path", ["/cog/info", "/stac/info", "/mosaicjson/info", "/zarr/info"]
)
def test_internal_host_url_refused_on_every_group(
    tiler_client: TestClient, path: str
) -> None:
    """An internal host is refused before TiTiler runs, on each route group."""
    resp = tiler_client.get(path, params={"url": "http://database:5432/"})
    assert resp.status_code == 400
    assert resp.json() == {
        "detail": "Le paramètre url doit désigner un seul fichier du dossier des rasters."
    }


@pytest.mark.integration
def test_refused_url_keeps_cors_header(tiler_client: TestClient) -> None:
    """TiTiler's CORS middleware still wraps the guard's answer."""
    resp = tiler_client.get(
        "/cog/info",
        params={"url": "http://database:5432/"},
        headers={"Origin": "https://example.org"},
    )
    assert resp.status_code == 400
    assert "access-control-allow-origin" in resp.headers
    assert resp.headers["cache-control"] == "no-store"


@pytest.mark.integration
def test_missing_file_is_404(
    tiler_client: TestClient, tmp_raster_valid_fixture: Path
) -> None:
    """A missing file in the COG folder is a 404, not a GDAL 500."""
    missing = tmp_raster_valid_fixture.parent / "absent.tif"
    resp = tiler_client.get("/cog/info", params={"url": str(missing)})
    assert resp.status_code == 404
    assert "absent.tif" not in resp.text


# ------------------------------------------
# Read failures answer without GDAL detail
# ------------------------------------------

READ_FAILED_FR = "Le fichier raster n’a pas pu être lu."
READ_FAILED_EN = "The raster file could not be read."


@pytest.fixture
def corrupt_tif(cog_dir_fixture: Path) -> Iterator[Path]:
    """A ``.tif`` in the COG folder that GDAL cannot open."""
    path = cog_dir_fixture / "corrupt.tif"
    path.write_bytes(b"not a tiff")
    yield path
    path.unlink()


@pytest.mark.integration
def test_unreadable_raster_is_generic_500(
    tiler_client: TestClient, corrupt_tif: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A GDAL open failure is a 500 naming neither the file nor GDAL's reason.

    The server log keeps both.
    """
    with caplog.at_level(logging.WARNING, logger="raster_api.error_handlers"):
        resp = tiler_client.get("/cog/info", params={"url": str(corrupt_tif)})
    assert resp.status_code == 500
    assert resp.json() == {"detail": READ_FAILED_FR}
    assert "corrupt" not in resp.text
    assert "corrupt.tif" in caplog.text


@pytest.mark.integration
def test_unreadable_raster_message_in_english(
    tiler_client: TestClient, corrupt_tif: Path
) -> None:
    """``Accept-Language: en`` gives the English read-failure message."""
    resp = tiler_client.get(
        "/cog/tiles/WebMercatorQuad/0/0/0.png",
        params={"url": str(corrupt_tif)},
        headers={"Accept-Language": "en"},
    )
    assert resp.status_code == 500
    assert resp.json() == {"detail": READ_FAILED_EN}


@pytest.mark.integration
def test_tile_outside_bounds_still_404(
    tiler_client: TestClient, tmp_raster_valid_fixture: Path
) -> None:
    """TiTiler's own 404 for a tile outside the raster is unchanged."""
    resp = tiler_client.get(
        "/cog/tiles/WebMercatorQuad/10/0/0.png",
        params={"url": str(tmp_raster_valid_fixture)},
    )
    assert resp.status_code == 404

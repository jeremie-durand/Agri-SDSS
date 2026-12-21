"""Route-contract tests against the real TiTiler-based raster app.

Directory-scanning logic is covered by test_collections_endpoint.py; this
file asserts only the published route surface.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from raster_api.main import app

COG_PATHS = {"/cog/info", "/cog/statistics", "/cog/tiles"}

# The url guard checks only the parameter named "url". Any other query
# parameter whose name looks like a location is one TiTiler only echoes into
# its response without opening it (checked by hand when it was listed here).
GUARDED_URL_PARAM = "url"
LOCATION_NAME_PARTS = ("url", "href", "uri")
ECHOED_URL_PARAMS = {("/cog/stac", "collection_url"), ("/cog/stac", "asset_href")}


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    """Return the raster app's OpenAPI document."""
    return app.openapi()


@pytest.fixture(scope="module")
def client() -> TestClient:
    """Return a TestClient that turns server errors into 500 responses."""
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.unit
def test_cog_paths_are_exposed(spec: dict[str, Any]) -> None:
    """The COG endpoints the frontend calls must be published."""
    missing = COG_PATHS - set(spec["paths"])
    assert not missing, f"missing paths: {sorted(missing)}"


@pytest.mark.unit
def test_custom_collections_route_is_mounted(spec: dict[str, Any]) -> None:
    """collections_router is added on top of stock TiTiler."""
    assert "/collections" in spec["paths"]


@pytest.mark.unit
def test_collections_endpoint_returns_list(client: TestClient) -> None:
    """The custom route answers rather than erroring."""
    resp = client.get("/collections")
    assert resp.status_code == 200
    assert isinstance(resp.json()["collections"], list)


@pytest.mark.unit
def test_cog_info_without_url_is_client_error(client: TestClient) -> None:
    """A missing required parameter is a 422, not a 500."""
    assert client.get("/cog/info").status_code == 422


@pytest.mark.unit
def test_openapi_document_builds(client: TestClient) -> None:
    """A malformed route or response model breaks generation."""
    resp = client.get("/api")
    assert resp.status_code == 200
    assert resp.json()["openapi"].startswith("3.")


def _url_query_params(spec: dict[str, Any]) -> set[tuple[str, str]]:
    """Return every ``(path, name)`` query parameter named like a location."""
    return {
        (path, param["name"])
        for path, operations in spec["paths"].items()
        for operation in operations.values()
        for param in operation.get("parameters", [])
        if param.get("in") == "query"
        and any(part in param["name"].lower() for part in LOCATION_NAME_PARTS)
    }


@pytest.mark.unit
def test_every_url_parameter_is_guarded_or_echoed(spec: dict[str, Any]) -> None:
    """A TiTiler bump that adds another URL-bearing parameter fails here."""
    unchecked = {
        (path, name)
        for path, name in _url_query_params(spec)
        if name != GUARDED_URL_PARAM and (path, name) not in ECHOED_URL_PARAMS
    }
    assert not unchecked, f"url parameters the guard does not check: {unchecked}"


@pytest.mark.unit
def test_echoed_url_parameters_still_exist(spec: dict[str, Any]) -> None:
    """Each echoed-only entry still names a real parameter, so none goes stale."""
    stale = ECHOED_URL_PARAMS - _url_query_params(spec)
    assert not stale, f"stale echoed-only entries: {sorted(stale)}"

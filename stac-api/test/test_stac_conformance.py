"""STAC API conformance of the running app, checked with stac-api-validator.

The app is served in-process with uvicorn and no root path: the deployed
container's ``--root-path /stac-api`` self-links do not resolve on the internal
URL, which would make the validator report false 404s. Each advertised class
is validated on its own, against a fixture collection seeded through the API
and deleted as the pgstac admin afterwards.
"""

import json
import operator
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from stac_api.app import create_app
from stac_api.test.db_utils import admin_credentials_available, admin_delete_collection
from stac_api.test.support import skip_or_fail
from stac_api_validator.validations import QueryConfig, validate_api

SERVER_START_TIMEOUT_S = 30.0
GRID_SIZE = 5
GRID_ROWS = 4
CELL_DEG = 0.01
GRID_ORIGIN = (-73.60, 45.50)

VALIDATOR_CLASSES: dict[str, str] = {
    "core": "core",
    "browseable": "browseable",
    "children": "children",
    "collections": "collections",
    "features": "ogcapi-features",
    "item-search": "item-search",
    "item-search#fields": "item-search#fields",
    "item-search#sort": "item-search#sort",
}
"""Validator class name -> STAC API class URI suffix it validates.

``filter`` is left out: validate_api 0.6.8 ignores that name, and its real
``item-search#filter`` check sends the pre-1.0 CQL2 ``between`` form
(``[property, [low, high]]``), which pgSTAC answers with a 500 that surfaces as
a connection error, not as a validator error that could be listed below.
``item-search#query`` is checked by test_query_extension_comparisons instead:
the validator always sends startsWith/endsWith/contains/in, which
stac-fastapi's Query extension rejects with a 400, and then crashes on the
empty body.
"""

QUERY_URI_SUFFIX = "item-search#query"
REQUIRED_URI_SUFFIXES = (
    "core",
    "collections",
    "ogcapi-features",
    "item-search",
    "item-search#fields",
    "item-search#sort",
    QUERY_URI_SUFFIX,
)
"""Classes clients rely on: losing one fails instead of skipping its checks."""
QUERY_PROPERTY = "eo:cloud_cover"
QUERY_THRESHOLD = 50
QUERY_OPERATORS: dict[str, Callable[[float, float], bool]] = {
    "eq": operator.eq,
    "neq": operator.ne,
    "lt": operator.lt,
    "lte": operator.le,
    "gt": operator.gt,
    "gte": operator.ge,
}

FIXTURE_ASSETS: dict[str, Any] = {
    "data": {
        "href": "https://example.com/conformance-fixture.tif",
        "type": "image/tiff; application=geotiff; profile=cloud-optimized",
        "roles": ["data"],
    }
}
"""Never opened: the validator runs with ``open_assets_urls=False``."""

FIELDS_NESTED_PROPERTY = "properties.platform"
NO_QUERY_CONFIG = QueryConfig(*([None] * 13))

FIELDS_CONTEXT = r"\[Item Search - Fields Ext\] : "
SORT_CONTEXT = r"\[Item Search - Sort Ext\] : "
KNOWN_NONCONFORMANT: dict[str, dict[str, str]] = {
    "item-search#fields": {
        FIELDS_CONTEXT
        + r"(GET|POST) \{root\}/search .* content-type header is application/json"
        r" instead of 'application/geo\+json'": (
            "stac-fastapi answers application/json, not application/geo+json,"
            " once the fields extension filters a search response"
        ),
        FIELDS_CONTEXT
        + r"POST \{root\}/search params=None body=\{\"fields\": null\} had"
        r" unexpected status code 200 instead of 400: ": (
            "stac-fastapi treats a null fields object as absent instead of"
            " rejecting it"
        ),
        FIELDS_CONTEXT
        + r"POST \{'fields': \{'exclude': \['geometry'\], 'include': (\[\]|None)\}\}"
        r" response contained 'properties\.platform', but should have been"
        r" excluded": (
            "validator 0.6.8 bug: it expects its nested property excluded when"
            " the request excludes only geometry"
        ),
        FIELDS_CONTEXT + r"POST \{'fields': \{'exclude': \['properties'\], 'include':"
        r" \['properties\.platform'\]\}\} response contained fewer than 5 fields"
        r" \['id', 'collection', 'properties', 'links'\]": (
            "pgSTAC returns only id, collection, properties and links when the"
            " request includes one nested property; the validator wants 5 keys"
        ),
    },
    "item-search#sort": {
        SORT_CONTEXT
        + r"POST \{root\}/search params=None body=\{\"sortby\": .*, \"collections\":"
        r" \"\{collection\}\"\} had unexpected status code 400 instead of 200: ": (
            "validator 0.6.8 bug: its POST sort bodies send collections as a"
            " string, and item search requires an array"
        ),
    },
}
"""Conformance class -> {fullmatch pattern of a tolerated error: reason}.

Errors are normalised first (normalise_error), so ``{root}`` and
``{collection}`` stand for the per-run URL and fixture collection id.
"""


@dataclass(frozen=True)
class ConformanceTarget:
    """Where the validator runs.

    The app URL, the seeded collection, a geometry covering its items, and the
    conformance classes the landing page advertises.
    """

    root_url: str
    collection_id: str
    geometry: dict[str, Any]
    conforms_to: list[str]


def advertises(conforms_to: list[str], uri_suffix: str) -> bool:
    """Whether a STAC API class URI with this suffix is in ``conformsTo``."""
    pattern = re.compile(rf"https://api\.stacspec\.org/v[^/]+/{re.escape(uri_suffix)}")
    return any(pattern.fullmatch(uri) for uri in conforms_to)


def normalise_error(message: str, target: ConformanceTarget) -> str:
    """Replace the per-run URL and collection id so known errors stay stable."""
    return message.replace(target.root_url, "{root}").replace(
        target.collection_id, "{collection}"
    )


def conformance_problems(errors: list[str], known: dict[str, str]) -> list[str]:
    """Errors no known pattern matches, then known patterns that matched no error."""
    unknown = [
        f"new error: {error}"
        for error in errors
        if not any(re.fullmatch(pattern, error) for pattern in known)
    ]
    stale = [
        f"listed in KNOWN_NONCONFORMANT but did not occur, remove it: {pattern}"
        for pattern in known
        if not any(re.fullmatch(pattern, error) for error in errors)
    ]
    return unknown + stale


def _cell(row: int, col: int) -> dict[str, Any]:
    """Polygon of the grid cell at row, col: half a cell wide, so cells never touch."""
    west = GRID_ORIGIN[0] + col * CELL_DEG
    south = GRID_ORIGIN[1] + row * CELL_DEG
    east, north = west + CELL_DEG / 2, south + CELL_DEG / 2
    return {
        "type": "Polygon",
        "coordinates": [
            [[west, south], [east, south], [east, north], [west, north], [west, south]]
        ],
    }


def _covering_geometry() -> dict[str, Any]:
    """Polygon covering the whole seeded grid, for the validator's intersects checks."""
    west, south = GRID_ORIGIN
    east = west + GRID_SIZE * CELL_DEG
    north = south + GRID_ROWS * CELL_DEG
    return {
        "type": "Polygon",
        "coordinates": [
            [[west, south], [east, south], [east, north], [west, north], [west, south]]
        ],
    }


def _properties(index: int) -> dict[str, Any]:
    """Distinct datetimes for sort, and the values the query check compares."""
    return {
        "datetime": f"2024-06-{index + 1:02d}T12:00:00Z",
        "eo:cloud_cover": index * 5,
        "platform": "sentinel-2a" if index % 2 else "sentinel-2b",
    }


def _seed(
    client: TestClient,
    collection: dict[str, Any],
    item: dict[str, Any],
    collection_id: str,
) -> None:
    """Create the fixture collection and one item per grid cell through the API."""
    created = client.post(
        "/collections",
        json={**collection, "id": collection_id, "title": "Conformance fixture"},
    )
    if created.status_code not in (200, 201):
        pytest.fail(f"Could not create {collection_id!r}: {created.text}")
    for row in range(GRID_ROWS):
        for col in range(GRID_SIZE):
            geometry = _cell(row, col)
            ring = geometry["coordinates"][0]
            posted = client.post(
                f"/collections/{collection_id}/items",
                json={
                    **item,
                    "id": f"{collection_id}-item-{row}-{col}",
                    "collection": collection_id,
                    "geometry": geometry,
                    "bbox": [ring[0][0], ring[0][1], ring[2][0], ring[2][1]],
                    "properties": _properties(row * GRID_SIZE + col),
                    "assets": FIXTURE_ASSETS,
                },
            )
            if posted.status_code not in (200, 201):
                pytest.fail(f"Could not seed {collection_id!r}: {posted.text}")


def _serve() -> tuple[uvicorn.Server, threading.Thread, str]:
    """Start the app with uvicorn on a free local port; return server, thread, URL."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(create_app(), log_level="warning", lifespan="on")
    )
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    thread.start()
    deadline = time.monotonic() + SERVER_START_TIMEOUT_S
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            server.should_exit = True
            pytest.fail("uvicorn did not start the stac-api app for validation")
        time.sleep(0.05)
    return server, thread, f"http://127.0.0.1:{port}"


@pytest.fixture(scope="module")
def conformance_target(
    stac_integration_client: TestClient,
    sample_stac_collection: dict[str, Any],
    sample_stac_item: dict[str, Any],
    unique_suffix: str,
) -> Iterator[ConformanceTarget]:
    """Serve the app on a local port with a seeded collection; delete it after."""
    if not admin_credentials_available():
        skip_or_fail("PGSTAC admin credentials unset — cannot clean up")
    collection_id = f"test-conformance-{unique_suffix}"
    server, thread, root_url = _serve()
    try:
        _seed(
            stac_integration_client,
            sample_stac_collection,
            sample_stac_item,
            collection_id,
        )
        landing = httpx.get(f"{root_url}/", timeout=30)
        landing.raise_for_status()
        yield ConformanceTarget(
            root_url=root_url,
            collection_id=collection_id,
            geometry=_covering_geometry(),
            conforms_to=landing.json().get("conformsTo", []),
        )
    finally:
        admin_delete_collection(collection_id)
        server.should_exit = True
        thread.join(timeout=SERVER_START_TIMEOUT_S)


@pytest.mark.unit
def test_advertises_matches_any_version_and_whole_suffix() -> None:
    conforms_to = [
        "https://api.stacspec.org/v1.0.0/collections/extensions/transaction",
        "https://api.stacspec.org/v1.0.0-rc.2/item-search#filter",
    ]
    assert advertises(conforms_to, "item-search#filter")
    assert not advertises(conforms_to, "collections")
    assert not advertises(conforms_to, "item-search")


@pytest.mark.unit
def test_conformance_problems_reports_new_and_stale_errors() -> None:
    problems = conformance_problems(
        ["[Core] : still broken", "[Core] : brand new"],
        {r"\[Core\] : still \w+": "upstream bug", r"\[Core\] : fixed": "bug"},
    )
    assert problems == [
        "new error: [Core] : brand new",
        (
            "listed in KNOWN_NONCONFORMANT but did not occur, remove it: "
            r"\[Core\] : fixed"
        ),
    ]


@pytest.mark.unit
def test_conformance_problems_one_pattern_covers_several_errors() -> None:
    errors = ["[Core] : GET /a broke", "[Core] : GET /b broke"]
    assert conformance_problems(errors, {r"\[Core\] : GET /\w broke": "r"}) == []


@pytest.mark.unit
def test_conformance_problems_needs_a_full_match() -> None:
    problems = conformance_problems(["[Core] : x and more"], {r"\[Core\] : x": "r"})
    assert problems[0] == "new error: [Core] : x and more"


@pytest.mark.unit
def test_normalise_error_replaces_run_specific_values() -> None:
    target = ConformanceTarget(
        root_url="http://127.0.0.1:4242",
        collection_id="test-conformance-abc",
        geometry={},
        conforms_to=[],
    )
    assert (
        normalise_error(
            "GET http://127.0.0.1:4242/search collections=test-conformance-abc", target
        )
        == "GET {root}/search collections={collection}"
    )


@pytest.mark.integration
def test_required_conformance_classes_are_advertised(
    conformance_target: ConformanceTarget,
) -> None:
    """An upgrade that stops advertising a relied-on class fails, not skips."""
    missing = [
        suffix
        for suffix in REQUIRED_URI_SUFFIXES
        if not advertises(conformance_target.conforms_to, suffix)
    ]
    assert not missing, f"conformsTo no longer advertises {missing}"


@pytest.mark.integration
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_post_search_sortby_orders_by_datetime(
    conformance_target: ConformanceTarget, direction: str
) -> None:
    """POST sortby, which the validator cannot check (KNOWN_NONCONFORMANT), works."""
    response = httpx.post(
        f"{conformance_target.root_url}/search",
        json={
            "collections": [conformance_target.collection_id],
            "sortby": [{"field": "properties.datetime", "direction": direction}],
            "limit": 100,
        },
        timeout=30,
    )
    assert response.status_code == 200, response.text
    datetimes = [f["properties"]["datetime"] for f in response.json()["features"]]
    assert len(datetimes) == GRID_SIZE * GRID_ROWS
    assert datetimes == sorted(datetimes, reverse=direction == "desc")
    assert len(set(datetimes)) == len(datetimes)


@pytest.mark.integration
@pytest.mark.parametrize("validator_class", list(VALIDATOR_CLASSES))
def test_advertised_conformance_class_validates(
    conformance_target: ConformanceTarget, validator_class: str
) -> None:
    """The validator reports no error beyond KNOWN_NONCONFORMANT for the class."""
    if not advertises(
        conformance_target.conforms_to, VALIDATOR_CLASSES[validator_class]
    ):
        pytest.skip(f"stac-api does not advertise {validator_class!r}")
    _, errors = validate_api(
        root_url=conformance_target.root_url,
        ccs_to_validate=[validator_class],
        collection=conformance_target.collection_id,
        geometry=json.dumps(conformance_target.geometry),
        auth_bearer_token=None,
        auth_query_parameter=None,
        fields_nested_property=FIELDS_NESTED_PROPERTY,
        validate_pagination=False,
        query_config=NO_QUERY_CONFIG,
        transaction_collection=None,
        headers=None,
        open_assets_urls=False,
    )
    messages = [
        normalise_error(message, conformance_target) for _, message in errors.errors
    ]
    problems = conformance_problems(
        messages, KNOWN_NONCONFORMANT.get(validator_class, {})
    )
    assert not problems, "\n".join(problems)


@pytest.mark.integration
@pytest.mark.parametrize("query_operator", list(QUERY_OPERATORS))
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_query_extension_comparisons(
    conformance_target: ConformanceTarget, query_operator: str, method: str
) -> None:
    """Each comparison operator returns only, and some, matching fixture items."""
    if not advertises(conformance_target.conforms_to, QUERY_URI_SUFFIX):
        pytest.skip(f"stac-api does not advertise {QUERY_URI_SUFFIX!r}")
    query = {QUERY_PROPERTY: {query_operator: QUERY_THRESHOLD}}
    url = f"{conformance_target.root_url}/search"
    collections = [conformance_target.collection_id]
    if method == "GET":
        response = httpx.get(
            url,
            params={
                "query": json.dumps(query),
                "collections": ",".join(collections),
                "limit": 100,
            },
            timeout=30,
        )
    else:
        response = httpx.post(
            url,
            json={"query": query, "collections": collections, "limit": 100},
            timeout=30,
        )
    assert response.status_code == 200, response.text
    values = [f["properties"][QUERY_PROPERTY] for f in response.json()["features"]]
    compare = QUERY_OPERATORS[query_operator]
    expected = sorted(
        _properties(index)[QUERY_PROPERTY]
        for index in range(GRID_SIZE * GRID_ROWS)
        if compare(_properties(index)[QUERY_PROPERTY], QUERY_THRESHOLD)
    )
    assert expected, "fixture has no item matching the operator"
    assert sorted(values) == expected

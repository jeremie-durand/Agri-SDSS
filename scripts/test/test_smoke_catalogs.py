"""Unit tests for the asset href check of ``scripts/smoke_catalogs.py``.

Run via ``make test-scripts``, which bind-mounts the repo at ``/repo`` and puts
``scripts/`` on the import path.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import smoke_catalogs
from smoke_catalogs import asset_href_failure, item_asset_failures

pytestmark = pytest.mark.unit

ORIGIN: str = "https://localhost"
FILE_ASSET_PAGE: dict[str, Any] = {
    "type": "FeatureCollection",
    "features": [{"assets": {"a": {"href": "file:///data/x.tif"}}}],
}


@pytest.mark.parametrize(
    "href",
    [
        "https://localhost/cog/sable_fr_siigsol_cog.tif",
        "https://localhost/raster-api/cog/preview.png?url=/data/x.tif",
    ],
)
def test_public_hrefs_pass(href: str) -> None:
    assert asset_href_failure(href, ORIGIN) is None


@pytest.mark.parametrize(
    ("href", "cause"),
    [
        ("file:///data/x.tif", "file:// href"),
        ("/data/x.tif", "container path"),
        ("http://raster-api:8080/cog/x.tif", "internal service host raster-api"),
        ("http://localhost/cog/x.tif", "http:// behind HTTPS"),
        ("https://other.example/cog/x.tif", "not on the public origin"),
        ("https://localhost.evil.example/cog/x.tif", "not on the public origin"),
        ("https://localhost:8443/cog/x.tif", "not on the public origin"),
    ],
)
def test_off_origin_hrefs_name_their_cause(href: str, cause: str) -> None:
    failure = asset_href_failure(href, ORIGIN)

    assert failure is not None
    assert failure.startswith(cause)


@pytest.mark.parametrize(
    "href",
    ["https://localhost/cog/x.tif", "http://localhost/cog/x.tif"],
)
def test_localhost_href_blames_the_publisher_host_url(href: str) -> None:
    failure = asset_href_failure(href, "https://agri.example.ca")

    assert failure is not None
    assert failure.startswith("localhost href")


def test_origin_itself_without_a_path_does_not_pass() -> None:
    assert asset_href_failure("https://localhost", ORIGIN) is not None


def test_item_asset_failures_reports_path_key_cause_and_href() -> None:
    body = {
        "features": [
            {
                "assets": {
                    "data": {"href": "https://localhost/cog/x.tif"},
                    "preview": {"href": "file:///data/x.png"},
                }
            }
        ]
    }

    assert item_asset_failures("/stac-api/collections/c/items", body, ORIGIN) == [
        (
            "/stac-api/collections/c/items: asset preview: "
            "file:// href, a path on the publishing host (file:///data/x.png)"
        )
    ]


@pytest.mark.parametrize("asset", [{"href": None}, {"href": ""}, {}, "not an object"])
def test_asset_without_href_is_reported(asset: Any) -> None:
    body = {"features": [{"assets": {"data": asset}}]}

    assert item_asset_failures("/p", body, ORIGIN) == ["/p: asset data: no href"]


def test_assets_that_are_not_an_object_are_reported() -> None:
    body = {"features": [{"assets": [{"href": "file:///x"}]}]}

    assert item_asset_failures("/p", body, ORIGIN) == ["/p: assets is not an object"]


@pytest.mark.parametrize("body", [{}, {"features": []}, {"features": [{"assets": {}}]}])
def test_item_asset_failures_empty_without_assets(body: dict[str, Any]) -> None:
    assert item_asset_failures("/p", body, ORIGIN) == []


def test_stac_walk_fails_once_when_origin_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ids(list_path: str) -> Iterator[str]:
        yield from ("a", "b")

    monkeypatch.setattr(smoke_catalogs, "PUBLIC_ORIGIN", "")
    monkeypatch.setattr(smoke_catalogs, "collection_ids", ids)
    monkeypatch.setattr(smoke_catalogs, "check_items", lambda *_args: [])

    failures = smoke_catalogs.walk_collections("stac", "/stac-api/collections", None)

    assert failures == ["stac: SMOKE_PUBLIC_ORIGIN unset, asset hrefs not checked"]


def test_non_stac_walk_ignores_unset_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    def ids(list_path: str) -> Iterator[str]:
        yield "a"

    monkeypatch.setattr(smoke_catalogs, "PUBLIC_ORIGIN", "")
    monkeypatch.setattr(smoke_catalogs, "collection_ids", ids)
    monkeypatch.setattr(smoke_catalogs, "check_items", lambda *_args: [])

    assert (
        smoke_catalogs.walk_collections(
            "postgis", "/vector-api/postgis/collections", None
        )
        == []
    )


class TestCheckItems:
    @pytest.fixture(autouse=True)
    def public_origin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(smoke_catalogs, "PUBLIC_ORIGIN", ORIGIN)

    @staticmethod
    def serve(monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> None:
        monkeypatch.setattr(
            smoke_catalogs, "fetch_json", lambda path, accept="": (200, body)
        )

    def test_stac_items_page_checks_asset_hrefs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.serve(monkeypatch, FILE_ASSET_PAGE)

        failures = smoke_catalogs.check_items("/stac-api/collections", "c")

        assert failures == [
            (
                "/stac-api/collections/c/items?limit=1: asset a: "
                "file:// href, a path on the publishing host (file:///data/x.tif)"
            )
        ]

    def test_other_catalogs_do_not_check_asset_hrefs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.serve(monkeypatch, FILE_ASSET_PAGE)

        assert smoke_catalogs.check_items("/vector-api/postgis/collections", "c") == []

    def test_stac_next_link_outside_the_prefix_is_reported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.serve(
            monkeypatch,
            {
                "type": "FeatureCollection",
                "features": [],
                "links": [{"rel": "next", "href": "http://home:8080/collections/c"}],
            },
        )

        failures = smoke_catalogs.check_items("/stac-api/collections", "c")

        assert failures == [
            (
                "/stac-api/collections/c/items?limit=1: next link /collections/c "
                "is outside /stac-api/"
            )
        ]

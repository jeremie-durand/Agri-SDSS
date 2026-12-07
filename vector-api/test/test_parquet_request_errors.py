"""Input rejection and error contracts on the /parquet routes.

Every test goes through the real router and a real DuckDBManager over fixture
GeoParquet files, behind LocaleASGIMiddleware, so the status code and the
translated ``detail`` are the ones a client gets.
"""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from vector_api.duckdb_manager import DuckDBManager

ITEMS_URL: str = "/parquet/collections/test_collection/items"
BBOX_DETAIL_FR: str = "Format bbox invalide. Attendu minx,miny,maxx,maxy : "
BBOX_DETAIL_EN: str = "Invalid bbox format. Expected minx,miny,maxx,maxy: "

INVALID_BBOXES: list[str] = [
    "-181,45,-73,46",
    "-73,45,181,46",
    "-73,-91,-72,46",
    "-73,45,-72,91",
    "-73,45,-74,46",
    "-73,46,-72,45",
    "NaN,45,-72,46",
    "-73,45,inf,46",
    "-inf,45,-72,46",
]


@pytest.mark.integration
def test_unknown_collection_detail_defaults_to_french(
    parquet_locale_client: TestClient,
) -> None:
    resp = parquet_locale_client.get("/parquet/collections/missing")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Collection introuvable : missing"


@pytest.mark.integration
@pytest.mark.parametrize("bbox", INVALID_BBOXES)
def test_invalid_bbox_is_refused_before_any_query(
    parquet_locale_client: TestClient, bbox: str
) -> None:
    with patch.object(DuckDBManager, "query_items") as query_items:
        resp = parquet_locale_client.get(ITEMS_URL, params={"bbox": bbox})

    assert resp.status_code == 400
    assert resp.json()["detail"].startswith(BBOX_DETAIL_FR)
    query_items.assert_not_called()


@pytest.mark.integration
@pytest.mark.parametrize("bbox", INVALID_BBOXES)
def test_invalid_bbox_detail_follows_accept_language(
    parquet_locale_client: TestClient, bbox: str
) -> None:
    resp = parquet_locale_client.get(
        ITEMS_URL, params={"bbox": bbox}, headers={"Accept-Language": "en"}
    )

    assert resp.status_code == 400
    assert resp.json()["detail"].startswith(BBOX_DETAIL_EN)


@pytest.mark.integration
def test_valid_bbox_is_served(parquet_locale_client: TestClient) -> None:
    resp = parquet_locale_client.get(
        ITEMS_URL, params={"bbox": "-73.55,45.45,-73.45,45.55"}
    )

    assert resp.status_code == 200
    assert [f["id"] for f in resp.json()["features"]] == [1]

"""Input rejection and error contracts on the /parquet routes.

Every test goes through the real router and a real DuckDBManager over fixture
GeoParquet files, behind LocaleASGIMiddleware, so the status code and the
translated ``detail`` are the ones a client gets.
"""

import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from vector_api.duckdb_manager import (
    DuckDBManager,
    DuckDBSpatialExtensionError,
    ParquetSchemaInfo,
)

ITEMS_URL: str = "/parquet/collections/test_collection/items"
UNAVAILABLE_DETAIL_FR: str = (
    "Service Parquet indisponible : l’extension spatiale DuckDB n’a pas pu "
    "être chargée. Veuillez vérifier la configuration du serveur."
)
UNAVAILABLE_DETAIL_EN: str = (
    "Parquet service unavailable: DuckDB spatial extension could not be "
    "loaded. Please check server configuration."
)
LEAKED_MESSAGE: str = "/data/duckdb/secret.parquet: boom"

READ_ROUTES: list[str] = [
    "/parquet/collections",
    "/parquet/collections/test_collection",
    ITEMS_URL,
    f"{ITEMS_URL}/1",
    "/parquet/collections/test_collection/queryables",
]

ROUTE_FAILURES: list[tuple[str, str]] = [
    ("/parquet/collections", "list_parquet_files"),
    ("/parquet/collections/test_collection", "get_parquet_schema"),
    (ITEMS_URL, "query_items"),
    (f"{ITEMS_URL}/1", "get_item_by_id"),
    ("/parquet/collections/test_collection/queryables", "get_parquet_schema"),
]

BBOX_FORMAT: tuple[str, str] = (
    (
        "bbox invalide : quatre nombres séparés par des virgules sont attendus, "
        "minx,miny,maxx,maxy."
    ),
    "Invalid bbox: expected four comma-separated numbers minx,miny,maxx,maxy.",
)
BBOX_LONGITUDE: tuple[str, str] = (
    "bbox invalide : les longitudes doivent être comprises entre -180 et 180.",
    "Invalid bbox: longitudes must be between -180 and 180.",
)
BBOX_LATITUDE: tuple[str, str] = (
    "bbox invalide : les latitudes doivent être comprises entre -90 et 90.",
    "Invalid bbox: latitudes must be between -90 and 90.",
)
BBOX_X_ORDER: tuple[str, str] = (
    "bbox invalide : minx doit être inférieur à maxx.",
    "Invalid bbox: minx must be less than maxx.",
)
BBOX_Y_ORDER: tuple[str, str] = (
    "bbox invalide : miny doit être inférieur à maxy.",
    "Invalid bbox: miny must be less than maxy.",
)

INVALID_BBOXES: list[tuple[str, tuple[str, str]]] = [
    ("abc,def,ghi,jkl", BBOX_FORMAT),
    ("1,2,3", BBOX_FORMAT),
    ("1,2,3,4,5", BBOX_FORMAT),
    ("-181,45,-73,46", BBOX_LONGITUDE),
    ("-73,45,181,46", BBOX_LONGITUDE),
    ("-73,-91,-72,46", BBOX_LATITUDE),
    ("-73,45,-72,91", BBOX_LATITUDE),
    ("-73,45,-74,46", BBOX_X_ORDER),
    ("-73,46,-72,45", BBOX_Y_ORDER),
    ("NaN,45,-72,46", BBOX_LONGITUDE),
    ("-73,45,inf,46", BBOX_LONGITUDE),
    ("-73,-inf,-72,46", BBOX_LATITUDE),
]


@pytest.mark.integration
def test_unknown_collection_detail_defaults_to_french(
    parquet_locale_client: TestClient,
) -> None:
    resp = parquet_locale_client.get("/parquet/collections/missing")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Collection introuvable : missing"


@pytest.mark.integration
@pytest.mark.parametrize(("bbox", "details"), INVALID_BBOXES)
def test_invalid_bbox_is_refused_before_any_query(
    parquet_locale_client: TestClient, bbox: str, details: tuple[str, str]
) -> None:
    with patch.object(DuckDBManager, "query_items") as query_items:
        resp = parquet_locale_client.get(ITEMS_URL, params={"bbox": bbox})

    assert resp.status_code == 400
    assert resp.json()["detail"] == details[0]
    query_items.assert_not_called()


@pytest.mark.integration
@pytest.mark.parametrize(("bbox", "details"), INVALID_BBOXES)
def test_invalid_bbox_detail_follows_accept_language(
    parquet_locale_client: TestClient, bbox: str, details: tuple[str, str]
) -> None:
    resp = parquet_locale_client.get(
        ITEMS_URL, params={"bbox": bbox}, headers={"Accept-Language": "en"}
    )

    assert resp.status_code == 400
    assert resp.json()["detail"] == details[1]


@pytest.mark.integration
def test_valid_bbox_is_served(parquet_locale_client: TestClient) -> None:
    resp = parquet_locale_client.get(
        ITEMS_URL, params={"bbox": "-73.55,45.45,-73.45,45.55"}
    )

    assert resp.status_code == 200
    assert [f["id"] for f in resp.json()["features"]] == [1]


@pytest.mark.integration
@pytest.mark.parametrize("path", READ_ROUTES)
@pytest.mark.parametrize(
    ("headers", "detail"),
    [({}, UNAVAILABLE_DETAIL_FR), ({"Accept-Language": "en"}, UNAVAILABLE_DETAIL_EN)],
)
def test_unloadable_spatial_extension_answers_503(
    parquet_locale_client: TestClient,
    path: str,
    headers: dict[str, str],
    detail: str,
) -> None:
    with patch(
        "vector_api.parquet_router.get_shared_manager",
        side_effect=DuckDBSpatialExtensionError("spatial extension failed"),
    ):
        resp = parquet_locale_client.get(path, headers=headers)

    assert resp.status_code == 503
    assert resp.json()["detail"] == detail


@pytest.mark.integration
@pytest.mark.parametrize(("path", "method"), ROUTE_FAILURES)
@pytest.mark.parametrize(
    ("headers", "detail"),
    [
        ({}, "Erreur interne du serveur"),
        ({"Accept-Language": "en"}, "Internal server error"),
    ],
)
def test_unexpected_error_answers_generic_500(
    parquet_locale_client: TestClient,
    path: str,
    method: str,
    headers: dict[str, str],
    detail: str,
) -> None:
    with patch.object(DuckDBManager, method, side_effect=RuntimeError(LEAKED_MESSAGE)):
        resp = parquet_locale_client.get(path, headers=headers)

    assert resp.status_code == 500
    assert resp.json() == {"detail": detail}
    assert "secret.parquet" not in resp.text


@pytest.mark.integration
def test_collection_whose_schema_fails_is_still_listed(
    parquet_locale_client: TestClient, temp_parquet_dir: Path, sample_geoparquet: Path
) -> None:
    shutil.copy(sample_geoparquet, temp_parquet_dir / "broken.parquet")
    real_schema = DuckDBManager.get_parquet_schema

    def schema_or_failure(
        manager: DuckDBManager, collection_id: str
    ) -> ParquetSchemaInfo:
        if collection_id == "broken":
            raise RuntimeError(LEAKED_MESSAGE)
        return real_schema(manager, collection_id)

    with patch.object(
        DuckDBManager,
        "get_parquet_schema",
        autospec=True,
        side_effect=schema_or_failure,
    ):
        resp = parquet_locale_client.get("/parquet/collections")

    assert resp.status_code == 200
    collections = {c["id"]: c for c in resp.json()["collections"]}
    assert set(collections) == {"broken", "test_collection"}
    assert "extent" not in collections["broken"]
    assert collections["broken"]["title"] == "Broken"
    assert collections["broken"]["links"]
    assert collections["test_collection"]["extent"]["spatial"]["bbox"]
    assert "secret.parquet" not in resp.text

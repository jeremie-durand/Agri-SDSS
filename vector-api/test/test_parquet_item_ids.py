"""A single Parquet item is found by the id its items page serves (#496).

A text id column keeps leading zeros, so "000091" must not become 91; an
integer id column takes a decimal integer, padded or not.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import geopandas as gpd
import pytest
from fastapi.testclient import TestClient
from shapely.geometry import Point
from vector_api.duckdb_manager import DuckDBManager
from vector_api.materialize import materialize_collection

pytestmark = pytest.mark.integration

TEXT_ID_COLLECTION: str = "text_id_collection"
INT_ID_COLLECTION: str = "test_collection"
NO_ID_COLLECTION: str = "no_id_collection"
TEXT_IDS: list[str] = ["000091", "91", "02E901"]


def _write_geoparquet(path: Path, data: dict[str, list[Any]]) -> Path:
    """Write a point GeoParquet file and return its path."""
    gpd.GeoDataFrame(data, crs="EPSG:4326").to_parquet(path)
    return path


@pytest.fixture
def text_id_geoparquet(temp_parquet_dir: Path) -> Path:
    """GeoParquet whose gid is text, with a leading-zero and an alphanumeric id."""
    return _write_geoparquet(
        temp_parquet_dir / f"{TEXT_ID_COLLECTION}.parquet",
        {
            "gid": TEXT_IDS,
            "name": ["Padded", "Plain", "Alphanumeric"],
            "geometry": [Point(-73.5, 45.5), Point(-73.6, 45.6), Point(-73.7, 45.7)],
        },
    )


@pytest.fixture
def no_id_geoparquet(temp_parquet_dir: Path) -> Path:
    """GeoParquet without any recognised id column."""
    return _write_geoparquet(
        temp_parquet_dir / f"{NO_ID_COLLECTION}.parquet",
        {
            "name": ["Feature A", "Feature B"],
            "geometry": [Point(-73.5, 45.5), Point(-73.6, 45.6)],
        },
    )


@pytest.fixture
def manager(temp_parquet_dir: Path) -> Iterator[DuckDBManager]:
    """A DuckDBManager over the test directory, closed afterwards."""
    duckdb_manager = DuckDBManager(data_dir=str(temp_parquet_dir))
    yield duckdb_manager
    duckdb_manager.close()


@pytest.mark.parametrize(("item_id", "name"), [("000091", "Padded"), ("91", "Plain")])
def test_text_id_matches_the_stored_string(
    manager: DuckDBManager, text_id_geoparquet: Path, item_id: str, name: str
) -> None:
    feature = manager.get_item_by_id(TEXT_ID_COLLECTION, item_id)

    assert feature is not None
    assert feature["id"] == item_id
    assert feature["properties"]["name"] == name


def test_alphanumeric_text_id_is_found(
    manager: DuckDBManager, text_id_geoparquet: Path
) -> None:
    feature = manager.get_item_by_id(TEXT_ID_COLLECTION, "02E901")

    assert feature is not None
    assert feature["properties"]["name"] == "Alphanumeric"


def test_text_id_not_in_collection_returns_none(
    manager: DuckDBManager, text_id_geoparquet: Path
) -> None:
    assert manager.get_item_by_id(TEXT_ID_COLLECTION, "0091") is None


@pytest.mark.parametrize("item_id", ["0002", "2", 2])
def test_integer_id_column_takes_padded_and_plain_ids(
    manager: DuckDBManager, sample_geoparquet: Path, item_id: str | int
) -> None:
    feature = manager.get_item_by_id(INT_ID_COLLECTION, item_id)

    assert feature is not None
    assert feature["id"] == 2
    assert isinstance(feature["id"], int)
    assert feature["properties"]["gid"] == 2


@pytest.mark.parametrize("item_id", ["abc", "9_1", " 2", "2.0", "9" * 40, "9" * 5000])
def test_non_integer_id_on_integer_column_returns_none_without_warning(
    manager: DuckDBManager,
    sample_geoparquet: Path,
    caplog: pytest.LogCaptureFixture,
    item_id: str,
) -> None:
    with caplog.at_level(logging.WARNING, logger="vector_api.duckdb_manager"):
        feature = manager.get_item_by_id(INT_ID_COLLECTION, item_id)

    assert feature is None
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_row_number_without_id_column(
    manager: DuckDBManager, no_id_geoparquet: Path
) -> None:
    feature = manager.get_item_by_id(NO_ID_COLLECTION, "2")

    assert feature is not None
    assert feature["id"] == 2
    assert feature["properties"]["name"] == "Feature B"


@pytest.mark.parametrize("item_id", ["9" * 20, "9" * 39, "-" + "9" * 39])
def test_integer_id_beyond_the_column_range_returns_none_without_warning(
    manager: DuckDBManager,
    sample_geoparquet: Path,
    caplog: pytest.LogCaptureFixture,
    item_id: str,
) -> None:
    with caplog.at_level(logging.WARNING, logger="vector_api.duckdb_manager"):
        feature = manager.get_item_by_id(INT_ID_COLLECTION, item_id)

    assert feature is None
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_text_id_materialized_and_raw_agree(
    tmp_path: Path, text_id_geoparquet: Path, manager: DuckDBManager
) -> None:
    raw = manager.get_item_by_id(TEXT_ID_COLLECTION, "000091")

    materialize_collection(
        text_id_geoparquet, tmp_path / f"{TEXT_ID_COLLECTION}.duckdb"
    )
    materialized_manager = DuckDBManager(data_dir=str(tmp_path))
    try:
        materialized = materialized_manager.get_item_by_id(TEXT_ID_COLLECTION, "000091")
        served_from_duckdb = (
            TEXT_ID_COLLECTION in materialized_manager._materialized_conns
        )
    finally:
        materialized_manager.close()

    assert served_from_duckdb
    assert raw is not None
    assert materialized == raw
    assert materialized["properties"]["name"] == "Padded"


def test_endpoint_serves_text_id_with_leading_zeros(
    text_id_geoparquet: Path, parquet_locale_client: TestClient
) -> None:
    resp = parquet_locale_client.get(
        f"/parquet/collections/{TEXT_ID_COLLECTION}/items/000091"
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == "000091"
    assert body["properties"]["name"] == "Padded"
    self_link = next(link for link in body["links"] if link["rel"] == "self")
    assert self_link["href"].endswith(f"/{TEXT_ID_COLLECTION}/items/000091")


def test_endpoint_text_id_not_in_collection_answers_translated_404(
    text_id_geoparquet: Path, parquet_locale_client: TestClient
) -> None:
    resp = parquet_locale_client.get(
        f"/parquet/collections/{TEXT_ID_COLLECTION}/items/0091"
    )

    assert resp.status_code == 404
    assert resp.json()["detail"] == (
        f"Entité introuvable : 0091 dans la collection {TEXT_ID_COLLECTION}"
    )


def test_endpoint_integer_id_column_takes_a_padded_id(
    parquet_locale_client: TestClient,
) -> None:
    resp = parquet_locale_client.get(
        f"/parquet/collections/{INT_ID_COLLECTION}/items/0002"
    )

    assert resp.status_code == 200
    assert resp.json()["id"] == 2


def test_endpoint_non_integer_id_on_integer_column_answers_404(
    parquet_locale_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="vector_api.duckdb_manager"):
        resp = parquet_locale_client.get(
            f"/parquet/collections/{INT_ID_COLLECTION}/items/abc"
        )

    assert resp.status_code == 404
    assert resp.json()["detail"] == (
        f"Entité introuvable : abc dans la collection {INT_ID_COLLECTION}"
    )
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

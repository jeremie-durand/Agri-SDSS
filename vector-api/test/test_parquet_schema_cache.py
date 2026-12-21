"""Schema cache rules.

A schema whose bbox scan failed is retried, not kept, and /invalidate drops
the cached schema of a re-ingested collection (#318).
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import geopandas as gpd
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from shapely.geometry import Point
from vector_api.duckdb_manager import DuckDBManager
from vector_api.materialize import materialize_collection
from vector_api.parquet_router import router as parquet_router

pytestmark = pytest.mark.integration

COLLECTION_ID = "test_collection"
EXPECTED_BBOX = [-73.7, 45.5, -73.5, 45.7]
REINGESTED_ID: str = "reingested"


@pytest.fixture
def manager(temp_parquet_dir: Path) -> Iterator[DuckDBManager]:
    manager = DuckDBManager(data_dir=str(temp_parquet_dir))
    yield manager
    manager.close()


def _fail_bbox_once(manager: DuckDBManager) -> list[str]:
    """Make the first bbox query raise; return the log of bbox queries run."""
    original_fetchone = manager._fetchone
    bbox_queries: list[str] = []

    def fetchone(query: str, *args: Any, **kwargs: Any) -> Any:
        if "ST_XMin" in query:
            bbox_queries.append(query)
            if len(bbox_queries) == 1:
                raise duckdb.OutOfMemoryException("simulated bbox OOM")
        return original_fetchone(query, *args, **kwargs)

    manager._fetchone = fetchone
    return bbox_queries


def test_failed_bbox_scan_is_retried_on_next_call(
    manager: DuckDBManager, sample_geoparquet: Path
) -> None:
    bbox_queries = _fail_bbox_once(manager)

    first = manager.get_parquet_schema(COLLECTION_ID)
    second = manager.get_parquet_schema(COLLECTION_ID)

    assert first["bbox"] is None
    assert second["bbox"] == pytest.approx(EXPECTED_BBOX)
    assert len(bbox_queries) == 2


def test_successful_schema_is_computed_once(
    manager: DuckDBManager, sample_geoparquet: Path
) -> None:
    with patch.object(manager, "_fetchall", wraps=manager._fetchall) as fetchall:
        manager.get_parquet_schema(COLLECTION_ID)
        manager.get_parquet_schema(COLLECTION_ID)

    assert fetchall.call_count == 1


def test_schema_without_geometry_is_cached(
    manager: DuckDBManager, temp_parquet_dir: Path
) -> None:
    pd.DataFrame({"gid": [1, 2], "name": ["a", "b"]}).to_parquet(
        temp_parquet_dir / "attributes_only.parquet"
    )

    with patch.object(manager, "_fetchall", wraps=manager._fetchall) as fetchall:
        first = manager.get_parquet_schema("attributes_only")
        manager.get_parquet_schema("attributes_only")

    assert first["has_geometry"] is False
    assert first["bbox"] is None
    assert fetchall.call_count == 1


def test_collection_listing_recovers_extent_after_failed_bbox_scan(
    manager: DuckDBManager, sample_geoparquet: Path
) -> None:
    _fail_bbox_once(manager)
    app = FastAPI()
    app.include_router(parquet_router)

    with (
        patch("vector_api.parquet_router.get_shared_manager", return_value=manager),
        TestClient(app) as client,
    ):
        first = client.get("/parquet/collections").json()["collections"][0]
        second = client.get("/parquet/collections").json()["collections"][0]

    assert first["extent"] is None
    assert second["extent"]["spatial"]["bbox"][0] == pytest.approx(EXPECTED_BBOX)


def _reingest(
    data_dir: Path,
    collection_id: str,
    columns: dict[str, list[Any]],
    materialized: bool = False,
) -> None:
    """Replace a collection's files the way gis-pipeline does: write, then rename."""
    gdf = gpd.GeoDataFrame(columns, crs="EPSG:4326")
    parquet_path = data_dir / f"{collection_id}.parquet"
    tmp_path = parquet_path.with_suffix(".tmp")
    gdf.to_parquet(tmp_path)
    tmp_path.replace(parquet_path)
    if materialized:
        new_path = data_dir / f"{collection_id}.duckdb.new"
        materialize_collection(parquet_path, new_path)
        new_path.replace(data_dir / f"{collection_id}.duckdb")


def _points(count: int) -> list[Point]:
    return [Point(-73.5 - 0.1 * i, 45.5 + 0.1 * i) for i in range(count)]


@pytest.fixture
def client(manager: DuckDBManager) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(parquet_router)
    with (
        patch("vector_api.parquet_router.get_shared_manager", return_value=manager),
        TestClient(app, raise_server_exceptions=False) as test_client,
    ):
        yield test_client


def _invalidate(client: TestClient, collection_id: str) -> None:
    resp = client.post(f"/parquet/collections/{collection_id}/invalidate")
    assert resp.status_code == 200, resp.text


def test_invalidate_refreshes_feature_count_and_extent(
    client: TestClient, temp_parquet_dir: Path
) -> None:
    _reingest(
        temp_parquet_dir, REINGESTED_ID, {"gid": [1, 2, 3], "geometry": _points(3)}
    )
    before = client.get(f"/parquet/collections/{REINGESTED_ID}").json()
    _reingest(
        temp_parquet_dir,
        REINGESTED_ID,
        {"gid": [1, 2, 3, 4, 5], "geometry": _points(5)},
    )

    _invalidate(client, REINGESTED_ID)
    after = client.get(f"/parquet/collections/{REINGESTED_ID}").json()
    items = client.get(f"/parquet/collections/{REINGESTED_ID}/items").json()

    assert before["extent"]["spatial"]["bbox"][0] == pytest.approx(
        [-73.7, 45.5, -73.5, 45.7]
    )
    assert after["extent"]["spatial"]["bbox"][0] == pytest.approx(
        [-73.9, 45.5, -73.5, 45.9]
    )
    assert before["numberMatched"] == 3
    assert after["numberMatched"] == 5
    assert items["numberMatched"] == 5


@pytest.mark.parametrize("materialized", [False, True], ids=["raw", "materialized"])
def test_invalidate_after_binary_column_dropped(
    client: TestClient, temp_parquet_dir: Path, materialized: bool
) -> None:
    _reingest(
        temp_parquet_dir,
        REINGESTED_ID,
        {"gid": [1, 2], "blob": [b"\xaa\x00", b"\xbd"], "geometry": _points(2)},
        materialized,
    )
    assert client.get(f"/parquet/collections/{REINGESTED_ID}/items").status_code == 200
    _reingest(
        temp_parquet_dir,
        REINGESTED_ID,
        {"gid": [1, 2], "geometry": _points(2)},
        materialized,
    )

    _invalidate(client, REINGESTED_ID)
    items = client.get(f"/parquet/collections/{REINGESTED_ID}/items")
    item = client.get(f"/parquet/collections/{REINGESTED_ID}/items/1")

    assert items.status_code == 200, items.text
    assert item.status_code == 200, item.text


def test_invalidate_after_id_column_renamed(
    client: TestClient, temp_parquet_dir: Path
) -> None:
    _reingest(
        temp_parquet_dir, REINGESTED_ID, {"gid": [1, 2, 3], "geometry": _points(3)}
    )
    assert client.get(f"/parquet/collections/{REINGESTED_ID}/items").status_code == 200
    _reingest(
        temp_parquet_dir, REINGESTED_ID, {"id": [10, 20, 30], "geometry": _points(3)}
    )

    _invalidate(client, REINGESTED_ID)
    features = client.get(f"/parquet/collections/{REINGESTED_ID}/items").json()[
        "features"
    ]
    item = client.get(f"/parquet/collections/{REINGESTED_ID}/items/20")

    assert [str(feature["id"]) for feature in features] == ["10", "20", "30"]
    assert item.status_code == 200, item.text
    assert str(item.json()["id"]) == "20"


def test_invalidate_keeps_other_collections_cached(
    manager: DuckDBManager, temp_parquet_dir: Path
) -> None:
    _reingest(temp_parquet_dir, "collection_a", {"gid": [1], "geometry": _points(1)})
    _reingest(temp_parquet_dir, "collection_b", {"gid": [1], "geometry": _points(1)})
    manager.get_parquet_schema("collection_a")
    manager.get_parquet_schema("collection_b")

    manager.invalidate_materialized("collection_a")
    with patch.object(
        manager, "_compute_parquet_schema", wraps=manager._compute_parquet_schema
    ) as compute:
        manager.get_parquet_schema("collection_b")
        manager.get_parquet_schema("collection_a")

    assert [call.args[0] for call in compute.call_args_list] == ["collection_a"]


class _InvalidatedAfterFirstLookup(dict):
    """A schema cache where /invalidate pops the key right after any lookup."""

    def __contains__(self, key: object) -> bool:
        found = super().__contains__(key)
        self.pop(key, None)
        return found

    def get(self, key: Any, default: Any = None) -> Any:
        value = super().get(key, default)
        self.pop(key, None)
        return value


def test_cache_lookup_survives_concurrent_invalidation(
    manager: DuckDBManager, sample_geoparquet: Path
) -> None:
    cached = manager.get_parquet_schema(COLLECTION_ID)
    manager._schema_cache = _InvalidatedAfterFirstLookup(manager._schema_cache)

    schema = manager.get_parquet_schema(COLLECTION_ID)

    assert schema["feature_count"] == cached["feature_count"]


def test_schema_picks_highest_priority_id_and_geometry_columns(
    manager: DuckDBManager, temp_parquet_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Among several candidates, the first of each priority list wins."""
    gpd.GeoDataFrame(
        {
            "objectid": [10],
            "id": [1],
            "fid": [5],
            "shape": [b"\x00"],
            "geom": [Point(-73.5, 45.5)],
        },
        geometry="geom",
        crs="EPSG:4326",
    ).to_parquet(temp_parquet_dir / "many_candidates.parquet")

    with caplog.at_level("INFO", logger="vector_api.duckdb_manager"):
        schema = manager.get_parquet_schema("many_candidates")

    assert schema["id_column"] == "id"
    assert schema["geometry_column"] == "geom"
    assert schema["bbox"] == pytest.approx([-73.5, 45.5, -73.5, 45.5])
    assert (
        "Multiple ID column candidates found in many_candidates: "
        "['id', 'fid', 'objectid']. Using 'id' (highest priority)." in caplog.text
    )
    assert (
        "Multiple geometry column candidates found in many_candidates: "
        "['geom', 'shape']. Using 'geom' (highest priority)." in caplog.text
    )

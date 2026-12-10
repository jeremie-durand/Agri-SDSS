"""Pin the /parquet response bodies that no other test asserts in full.

Written before the router's ``*_body`` builders were split into helpers
(#490): the collection-listing fallback entry, the queryables type mapping
(substring match, first hit wins) and the paging links that keep ``bbox``.
"""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from vector_api.duckdb_manager import DuckDBManager
from vector_api.parquet_router import router

BASE: str = "http://testserver/vector-api/parquet/collections"
COLLECTION: str = "test_collection"
TYPED: str = "typed_columns"
ALL_POINTS_BBOX: str = "-74.0,45.0,-73.0,46.0"


@pytest.fixture
def client(temp_parquet_dir: Path, sample_geoparquet: Path) -> Iterator[TestClient]:
    """The parquet router over the 3-point sample, served under /vector-api."""
    manager = DuckDBManager(data_dir=str(temp_parquet_dir))
    app = FastAPI()
    app.include_router(router)
    with (
        patch("vector_api.parquet_router.get_shared_manager", return_value=manager),
        patch("vector_api.config.EXTERNAL_ROOT", "/vector-api"),
        TestClient(app) as test_client,
    ):
        yield test_client
    manager.close()


@pytest.mark.integration
def test_collections_lists_fallback_entry_when_schema_fails(
    client: TestClient,
) -> None:
    """A collection whose schema raises is still listed, without an extent."""
    with patch.object(
        DuckDBManager, "get_parquet_schema", side_effect=RuntimeError("corrupt")
    ):
        resp = client.get("/parquet/collections")

    assert resp.status_code == 200
    assert resp.json()["collections"] == [
        {
            "id": COLLECTION,
            "title": "Test Collection",
            "description": f"Parquet file: {COLLECTION}",
            "links": [
                {
                    "href": f"{BASE}/{COLLECTION}",
                    "rel": "self",
                    "type": "application/json",
                    "title": "This collection",
                },
                {
                    "href": f"{BASE}/{COLLECTION}/items",
                    "rel": "items",
                    "type": "application/geo+json",
                    "title": "Items",
                },
                {
                    "href": BASE,
                    "rel": "parent",
                    "type": "application/json",
                    "title": "Collections",
                },
            ],
        }
    ]


@pytest.mark.integration
def test_queryables_map_each_duckdb_type(
    client: TestClient, temp_parquet_dir: Path
) -> None:
    """Types map by substring, first hit wins; anything else is a string."""
    pq.write_table(
        pa.table(
            {
                "flag": pa.array([True]),
                "ratio": pa.array([0.5], pa.float32()),
                "count": pa.array([1], pa.uint32()),
                "counts": pa.array([[1, 2]], pa.list_(pa.int32())),
                "at": pa.array([1], pa.time64("us")),
                "day": pa.array([0], pa.date32()),
                "pair": pa.array(
                    [{"n": 1, "s": "a"}],
                    pa.struct([("n", pa.int32()), ("s", pa.string())]),
                ),
                "raw": pa.array([b"x"], pa.binary()),
                "key": pa.array([b"0123456789abcdef"], pa.uuid()),
            }
        ),
        temp_parquet_dir / f"{TYPED}.parquet",
    )

    resp = client.get(f"/parquet/collections/{TYPED}/queryables")

    assert resp.status_code == 200
    assert resp.json()["properties"] == {
        "flag": {"type": "boolean"},
        "ratio": {"type": "number"},
        "count": {"type": "integer"},
        "counts": {"type": "integer"},
        "at": {"type": "string"},
        "day": {"type": "string"},
        "pair": {"type": "integer"},
        "key": {"type": "string"},
    }


@pytest.mark.integration
def test_items_paging_links_keep_bbox(client: TestClient) -> None:
    """A middle page links to prev and next with the same limit and bbox."""
    query = f"limit=1&bbox={ALL_POINTS_BBOX}"

    resp = client.get(f"/parquet/collections/{COLLECTION}/items?{query}&offset=1")

    assert resp.status_code == 200
    items = f"{BASE}/{COLLECTION}/items?{query}"
    assert resp.json()["links"] == [
        {"href": f"{items}&offset=1", "rel": "self", "type": "application/geo+json"},
        {
            "href": f"{BASE}/{COLLECTION}",
            "rel": "collection",
            "type": "application/json",
        },
        {"href": f"{items}&offset=0", "rel": "prev", "type": "application/geo+json"},
        {"href": f"{items}&offset=2", "rel": "next", "type": "application/geo+json"},
    ]


@pytest.mark.integration
def test_last_page_has_prev_and_no_next(client: TestClient) -> None:
    """The last page links back only; prev never goes below offset 0."""
    resp = client.get(f"/parquet/collections/{COLLECTION}/items?limit=5&offset=2")

    assert resp.status_code == 200
    rels = {link["rel"]: link["href"] for link in resp.json()["links"]}
    assert set(rels) == {"self", "collection", "prev"}
    assert rels["prev"] == f"{BASE}/{COLLECTION}/items?limit=5&offset=0"

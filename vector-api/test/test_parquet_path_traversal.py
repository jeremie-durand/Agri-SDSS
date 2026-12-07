"""Path traversal defence of the /parquet routes.

Unit tests pin ``DuckDBManager.get_parquet_path()``, the only place that turns
an id into a path: the id pattern, then the resolve-inside-``data_dir`` check.
Route tests pin the status a client sees: 400 when the id reaches the
handler, 404 when it misses the route or the file; never 500 or 200.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from vector_api.duckdb_manager import DuckDBManager
from vector_api.parquet_router import router as parquet_router

from agri_i18n.middleware import LocaleASGIMiddleware


@contextmanager
def _client_over(data_dir: Path) -> Iterator[TestClient]:
    manager = DuckDBManager(data_dir=str(data_dir))
    app = FastAPI()
    app.include_router(parquet_router)
    app.add_middleware(LocaleASGIMiddleware)
    try:
        with patch(
            "vector_api.parquet_router.get_shared_manager", return_value=manager
        ):
            with TestClient(app, raise_server_exceptions=False) as client:
                yield client
    finally:
        manager.close()


@pytest.mark.unit
@pytest.mark.parametrize(
    "collection_id",
    ["..", "../etc/passwd", "/etc/passwd", "", "a/b", "é", "a\n", "a\nb"],
)
def test_get_parquet_path_rejects_non_identifier_ids(
    tmp_path: Path, collection_id: str
) -> None:
    manager = DuckDBManager(data_dir=str(tmp_path))
    try:
        with pytest.raises(ValueError):
            manager.get_parquet_path(collection_id)
    finally:
        manager.close()


@pytest.fixture
def escaping_symlink_dir(tmp_path: Path, sample_geoparquet: Path) -> Path:
    """A data directory whose ``evil.parquet`` links to a file outside it."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "evil.parquet").symlink_to(sample_geoparquet)
    return data_dir


@pytest.mark.unit
def test_symlink_leaving_data_dir_resolves_to_none(escaping_symlink_dir: Path) -> None:
    manager = DuckDBManager(data_dir=str(escaping_symlink_dir))
    try:
        assert manager.get_parquet_path("evil") is None
    finally:
        manager.close()


@pytest.mark.integration
def test_symlink_leaving_data_dir_answers_404(escaping_symlink_dir: Path) -> None:
    with _client_over(escaping_symlink_dir) as client:
        for path in ("/parquet/collections/evil", "/parquet/collections/evil/items"):
            resp = client.get(path)
            assert resp.status_code == 404
            assert resp.json()["detail"] == "Collection introuvable : evil"


@pytest.mark.unit
def test_unresolvable_path_resolves_to_none(
    temp_parquet_dir: Path, sample_geoparquet: Path
) -> None:
    manager = DuckDBManager(data_dir=str(temp_parquet_dir))
    try:
        with patch.object(Path, "resolve", side_effect=OSError("ELOOP")):
            assert manager.get_parquet_path("test_collection") is None
    finally:
        manager.close()


@pytest.mark.integration
def test_unresolvable_path_answers_404(parquet_locale_client: TestClient) -> None:
    with patch.object(Path, "resolve", side_effect=OSError("ELOOP")):
        resp = parquet_locale_client.get("/parquet/collections/test_collection")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Collection introuvable : test_collection"


@pytest.mark.integration
@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/parquet/collections/%2e%2e", 400),
        ("/parquet/collections/%2e%2e/items", 400),
        ("/parquet/collections/%C3%A9", 400),
        ("/parquet/collections/%C3%A9/items", 400),
        ("/parquet/collections/..", 404),
        ("/parquet/collections/../items", 404),
        ("/parquet/collections/..%2F..%2Fetc%2Fpasswd", 404),
        ("/parquet/collections/..%2F..%2Fetc%2Fpasswd/items", 404),
        ("/parquet/collections/%2Fetc%2Fpasswd", 404),
        ("/parquet/collections/%2Fetc%2Fpasswd/items", 404),
        ("/parquet/collections//items", 404),
    ],
)
def test_traversal_ids_never_reach_a_file(
    parquet_locale_client: TestClient, path: str, status: int
) -> None:
    """Ids that reach the handler are refused (400); the rest miss the route."""
    resp = parquet_locale_client.get(path)

    assert resp.status_code == status

"""Tests for the shared asyncpg pool used by the /pedo-properties router."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from vector_api import db_pool

POSTGRES_ENV: dict[str, str] = {
    "POSTGRES_USER": "app_user",
    "POSTGRES_PASS": "app_pass",
    "POSTGRES_HOST": "database",
    "POSTGRES_PORT": "5432",
    "POSTGRES_DBNAME": "agri",
}


@pytest.mark.mocked
def test_pool_is_created_once_from_the_environment_and_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in POSTGRES_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(db_pool, "_pool", None)
    pool = object()
    create_pool = AsyncMock(return_value=pool)

    async def get_twice() -> tuple[object, object]:
        return await db_pool.get_pool(), await db_pool.get_pool()

    with patch("vector_api.db_pool.asyncpg.create_pool", create_pool):
        first, second = asyncio.run(get_twice())

    assert first is pool
    assert second is pool
    create_pool.assert_awaited_once_with(
        user="app_user",
        password="app_pass",
        host="database",
        port=5432,
        database="agri",
        min_size=2,
        max_size=5,
    )

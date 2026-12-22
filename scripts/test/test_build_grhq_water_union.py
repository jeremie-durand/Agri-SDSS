"""Tests for ``scripts/build_grhq_water_union.py`` with PostgreSQL mocked.

The script starts by dropping a table, so these tests never open a connection.
Run via ``make test-scripts``.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import Self

import pytest

pytestmark = pytest.mark.mocked


class FakeDatabase:
    """Answers the script's queries from ``row_counts`` and records its SQL."""

    def __init__(self, row_counts: dict[str, int]) -> None:
        self.row_counts = row_counts
        self.executed: list[str] = []
        self.failing_offset: int | None = None
        self.rowcount = 0
        self._row: tuple[int] = (0,)

    def connect(self, conninfo: str, autocommit: bool = False) -> FakeDatabase:
        return self

    def cursor(self) -> FakeDatabase:
        return self

    def commit(self) -> None:
        self.executed.append("COMMIT")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def execute(self, sql: str) -> None:
        statement = " ".join(sql.split())
        self.executed.append(statement)
        if statement.startswith("SELECT COUNT(*)"):
            table = statement.rstrip(";").rsplit(".", 1)[1]
            self._row = (self.row_counts[table],)
        elif statement.startswith("INSERT"):
            table = statement.split("FROM public.")[1].split()[0]
            offset = int(statement.rstrip(";").rsplit(" ", 1)[1])
            if offset == self.failing_offset:
                raise RuntimeError("disk full")
            self.rowcount = min(5_000, self.row_counts[table] - offset)

    def fetchone(self) -> tuple[int]:
        return self._row

    def fetchall(self) -> list[tuple[str]]:
        return [(table,) for table in self.row_counts]


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("POSTGRES_PASS", "unused")
    return importlib.import_module("build_grhq_water_union")


def insert(table: str, offset: int) -> str:
    return (
        "INSERT INTO public.grhq_water_union_new (geometry, source_table) "
        f"SELECT ST_Force2D(geometry), '{table}' FROM public.{table} "
        f"ORDER BY ctid LIMIT 5000 OFFSET {offset};"
    )


NEXT_STEPS = [
    "",
    "Next steps (run manually):",
    "  1. DROP TABLE IF EXISTS public.grhq_water_union;",
    "  2. ALTER TABLE public.grhq_water_union_new RENAME TO grhq_water_union;",
    (
        "  3. CREATE INDEX CONCURRENTLY grhq_water_union_geom_idx "
        "ON public.grhq_water_union USING GIST(geometry);"
    ),
]


def test_main_copies_each_table_in_batches_and_skips_empty_ones(
    script: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = FakeDatabase({"grhq_a": 10_001, "grhq_empty": 0, "grhq_b": 5_000})
    monkeypatch.setattr(script.psycopg, "connect", database.connect)

    script.main()

    assert database.executed == [
        " ".join(script.SETUP_SQL.split()),
        " ".join(script.ELIGIBLE_TABLES_SQL.split()),
        "SELECT COUNT(*) FROM public.grhq_a;",
        insert("grhq_a", 0),
        "COMMIT",
        insert("grhq_a", 5_000),
        "COMMIT",
        insert("grhq_a", 10_000),
        "COMMIT",
        "SELECT COUNT(*) FROM public.grhq_empty;",
        "SELECT COUNT(*) FROM public.grhq_b;",
        insert("grhq_b", 0),
        "COMMIT",
    ]
    assert capsys.readouterr().out.splitlines() == [
        "Setting up grhq_water_union_new table...",
        "Table created.",
        "Found 3 eligible tables.",
        "  [1/3] grhq_a: 10,001 rows, 3 batch(es)",
        "    batch 1/3 +5000 rows (total=5,000)",
        "    batch 2/3 +5000 rows (total=10,000)",
        "    batch 3/3 +1 rows (total=10,001)",
        "  [2/3] grhq_empty: empty, skipping",
        "  [3/3] grhq_b: 5,000 rows, 1 batch(es)",
        "    batch 1/1 +5000 rows (total=15,001)",
        "",
        "Population complete. Total rows: 15,001",
        *NEXT_STEPS,
    ]


def test_main_stops_at_the_first_failed_batch(
    script: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = FakeDatabase({"grhq_a": 15_000, "grhq_b": 1})
    database.failing_offset = 5_000
    monkeypatch.setattr(script.psycopg, "connect", database.connect)

    with pytest.raises(SystemExit) as exit_info:
        script.main()

    assert exit_info.value.code == 1
    assert database.executed[-1] == insert("grhq_a", 5_000)
    captured = capsys.readouterr()
    assert captured.err == "    ERROR batch 2 offset=5000: disk full\n"
    assert "Population complete" not in captured.out

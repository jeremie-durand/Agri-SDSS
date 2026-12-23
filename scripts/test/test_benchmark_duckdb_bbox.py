"""Tests for ``scripts/benchmark_duckdb_bbox.py`` with DuckDB mocked.

A real connection would download the spatial extension.
Run via ``make test-scripts``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Self

import benchmark_duckdb_bbox
import pytest

pytestmark = pytest.mark.mocked

TRIALS = 3
ENVELOPE = "WHERE ST_Intersects(geometry, ST_MakeEnvelope(-74.0, 45.0, -72.5, 45.7))"


class FakeConnection:
    """Counts ``matched`` rows for every query and records the SQL."""

    def __init__(self, matched: int) -> None:
        self.matched = matched
        self.executed: list[str] = []
        self.closed = False

    def execute(self, sql: str) -> FakeConnection:
        self.executed.append(sql)
        return self

    def fetchone(self) -> tuple[int]:
        return (self.matched,)

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class FakeDuckDB:
    """Hands out one connection for the Parquet path and one for the index."""

    def __init__(self) -> None:
        self.raw = FakeConnection(matched=7)
        self.indexed = FakeConnection(matched=7)
        self.opened: list[tuple[str, bool]] = []

    def connect(self, database: str, read_only: bool = False) -> FakeConnection:
        self.opened.append((database, read_only))
        return self.raw if database == ":memory:" else self.indexed


@pytest.fixture
def fake_duckdb(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeDuckDB:
    fake = FakeDuckDB()
    monkeypatch.setattr(benchmark_duckdb_bbox.duckdb, "connect", fake.connect)
    monkeypatch.setattr(
        "sys.argv",
        [
            "benchmark_duckdb_bbox.py",
            *("--collection", "it's"),
            *("--data-dir", str(tmp_path)),
            *("--bbox", "-74.0", "45.0", "-72.5", "45.7"),
            *("--trials", str(TRIALS)),
        ],
    )
    return fake


def test_main_times_both_paths_after_one_warm_up_each(
    fake_duckdb: FakeDuckDB,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Start and end of each trial: read_parquet takes 1, 2 and 6 ms, the index
    # 0.5, 1 and 1.5 ms, so mean, median and sample stdev all differ.
    clock = iter(
        [0.0, 0.001, 0.0, 0.002, 0.0, 0.006, 0.0, 0.0005, 0.0, 0.001, 0.0, 0.0015]
    )
    monkeypatch.setattr(benchmark_duckdb_bbox.time, "perf_counter", lambda: next(clock))
    (tmp_path / "it's.parquet").touch()
    (tmp_path / "it's.duckdb").touch()

    benchmark_duckdb_bbox.main()

    setup = ["INSTALL spatial", "LOAD spatial"]
    escaped = f"{tmp_path}/it''s.parquet"
    raw_query = f"SELECT COUNT(*) FROM read_parquet('{escaped}') {ENVELOPE}"
    indexed_query = f"SELECT COUNT(*) FROM items {ENVELOPE}"
    assert fake_duckdb.raw.executed == setup + [raw_query] * (TRIALS + 1)
    assert fake_duckdb.indexed.executed == setup + [indexed_query] * (TRIALS + 1)
    assert fake_duckdb.opened == [
        (":memory:", False),
        (f"{tmp_path}/it's.duckdb", True),
    ]
    assert fake_duckdb.raw.closed
    assert fake_duckdb.indexed.closed
    assert capsys.readouterr().out.splitlines() == [
        "read_parquet (no index): numberMatched=7",
        "read_parquet (no index): mean=3.0ms median=2.0ms stdev=2.6ms",
        "materialized (RTree index): numberMatched=7",
        "materialized (RTree index): mean=1.0ms median=1.0ms stdev=0.5ms",
        "",
        "numberMatched consistent across both paths: 7",
        "speedup: 3.00x",
    ]


def test_main_exits_1_when_the_counts_differ(
    fake_duckdb: FakeDuckDB, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "it's.parquet").touch()
    (tmp_path / "it's.duckdb").touch()
    fake_duckdb.indexed.matched = 6

    with pytest.raises(SystemExit) as exit_info:
        benchmark_duckdb_bbox.main()

    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.err == (
        "MISMATCH: read_parquet numberMatched=7 != materialized numberMatched=6\n"
    )
    assert "speedup" not in captured.out


def test_main_exits_1_before_connecting_without_the_parquet_file(
    fake_duckdb: FakeDuckDB, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        benchmark_duckdb_bbox.main()

    assert exit_info.value.code == 1
    assert fake_duckdb.opened == []
    assert capsys.readouterr().err == (
        f"ERROR: Parquet file not found: {tmp_path}/it's.parquet\n"
    )


def test_main_exits_1_after_the_raw_run_without_the_duckdb_file(
    fake_duckdb: FakeDuckDB, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "it's.parquet").touch()

    with pytest.raises(SystemExit) as exit_info:
        benchmark_duckdb_bbox.main()

    assert exit_info.value.code == 1
    assert fake_duckdb.opened == [(":memory:", False)]
    captured = capsys.readouterr()
    assert "read_parquet (no index): numberMatched=7" in captured.out
    assert f"{tmp_path}/it's.duckdb does not exist yet" in captured.err


@pytest.mark.parametrize("trials", [-1, 0, 1])
def test_rejects_too_few_trials(
    trials: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "sys.argv",
        [
            "benchmark_duckdb_bbox.py",
            *("--collection", "demo"),
            *("--bbox", "0", "0", "1", "1"),
            *("--trials", str(trials)),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        benchmark_duckdb_bbox._parse_args()
    assert exc.value.code == 2
    assert "--trials must be at least 2" in capsys.readouterr().err

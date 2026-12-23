#!/usr/bin/env python3
r"""Benchmark a bbox filter: raw read_parquet() vs. the materialized RTree table.

Validates the win described in GitHub issue #104: numberMatched must be
identical between the two paths (indexing must not change results, only
speed), and reports mean/median/stdev over n warm-cache trials for each.

Example:
    docker compose run --rm \
        -v "$(pwd)/scripts/benchmark_duckdb_bbox.py:/tmp/benchmark_duckdb_bbox.py:ro" \
        vector-api \
        python3 /tmp/benchmark_duckdb_bbox.py \
        --collection bdppad_v03_an_2025_s_20260504 \
        --bbox -74.0 45.0 -72.5 45.7 \
        --trials 10
"""

import argparse
import os
import statistics
import sys
import time
from pathlib import Path

import duckdb


def _load_spatial(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("INSTALL spatial")
    conn.execute("LOAD spatial")


def _bbox_count_query(table_or_scan: str, bbox: tuple) -> str:
    minx, miny, maxx, maxy = bbox
    return (
        f"SELECT COUNT(*) FROM {table_or_scan} "
        f"WHERE ST_Intersects(geometry, "
        f"ST_MakeEnvelope({minx}, {miny}, {maxx}, {maxy}))"
    )


def _time_trials(
    conn: duckdb.DuckDBPyConnection, query: str, trials: int
) -> tuple[list[int], list[float]]:
    counts = []
    durations_ms = []
    for _ in range(trials):
        start = time.perf_counter()
        counts.append(conn.execute(query).fetchone()[0])
        durations_ms.append((time.perf_counter() - start) * 1000)
    return counts, durations_ms


def _report(label: str, counts: list, durations_ms: list) -> int:
    assert len(set(counts)) == 1, f"{label}: numberMatched varied: {counts}"
    print(f"{label}: numberMatched={counts[0]}")
    print(
        f"{label}: mean={statistics.mean(durations_ms):.1f}ms "
        f"median={statistics.median(durations_ms):.1f}ms "
        f"stdev={statistics.stdev(durations_ms):.1f}ms"
    )
    return counts[0]


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True)
    parser.add_argument(
        "--data-dir", default=os.environ.get("DUCKDB_DATA_DIR", "/data/duckdb")
    )
    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        required=True,
        metavar=("MINX", "MINY", "MAXX", "MAXY"),
    )
    parser.add_argument("--trials", type=int, default=10)
    args = parser.parse_args()
    if args.trials < 2:
        parser.error("--trials must be at least 2 to calculate sample standard deviation")
    return args


def _benchmark(
    conn: duckdb.DuckDBPyConnection, query: str, trials: int, label: str
) -> tuple[int, float]:
    """Time one path after a warm-up; return its numberMatched and mean ms."""
    _load_spatial(conn)
    conn.execute(query).fetchone()  # discarded warm-up, not timed
    counts, durations_ms = _time_trials(conn, query, trials)
    return _report(label, counts, durations_ms), statistics.mean(durations_ms)


def _compare(
    raw_matched: int, raw_mean_ms: float, idx_matched: int, idx_mean_ms: float
) -> None:
    """Print the speedup, or exit 1 when the two paths count differently."""
    print()
    if raw_matched != idx_matched:
        print(
            f"MISMATCH: read_parquet numberMatched={raw_matched} != "
            f"materialized numberMatched={idx_matched}",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"numberMatched consistent across both paths: {raw_matched}")
    print(f"speedup: {raw_mean_ms / idx_mean_ms:.2f}x")


def main() -> None:
    """Benchmark both paths; exit 1 on a missing file or differing counts."""
    args = _parse_args()
    data_dir = Path(args.data_dir)
    parquet_path = data_dir / f"{args.collection}.parquet"
    duckdb_path = data_dir / f"{args.collection}.duckdb"

    if not parquet_path.exists():
        print(f"ERROR: Parquet file not found: {parquet_path}", file=sys.stderr)
        sys.exit(1)

    escaped_path = str(parquet_path).replace("'", "''")
    raw_query = _bbox_count_query(f"read_parquet('{escaped_path}')", tuple(args.bbox))
    with duckdb.connect(database=":memory:") as conn:
        raw_matched, raw_mean_ms = _benchmark(
            conn, raw_query, args.trials, "read_parquet (no index)"
        )

    if not duckdb_path.exists():
        print(
            f"\n{duckdb_path} does not exist yet -- run "
            f"scripts/build_duckdb_spatial_index.py --collection "
            f"{args.collection} first.",
            file=sys.stderr,
        )
        sys.exit(1)

    idx_query = _bbox_count_query("items", tuple(args.bbox))
    with duckdb.connect(database=str(duckdb_path), read_only=True) as conn:
        idx_matched, idx_mean_ms = _benchmark(
            conn, idx_query, args.trials, "materialized (RTree index)"
        )

    _compare(raw_matched, raw_mean_ms, idx_matched, idx_mean_ms)


if __name__ == "__main__":
    main()

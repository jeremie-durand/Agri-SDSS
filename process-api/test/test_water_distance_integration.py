"""Live-PostGIS checks of the water-distance end points.

The closest point is computed by PostGIS on the geography type, which a mock
cannot reproduce, so these tests run against the live database on a throwaway
``zz_it_water_*`` table, dropped afterwards. They skip when PostgreSQL is
unreachable; ``make test-process-api`` starts the database service first.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from processes.config import DatabaseConfig
from processes.spatial_backend.water import nearest_water
from psycopg import sql

pytestmark = pytest.mark.integration

STREAM_WKT = "LINESTRING(-72.0 45.01, -71.98 45.01)"
# From the parcel point near (-71.995, 45.0): 0.010° east is ~787 m and 0.008°
# north is ~889 m, so degree order and metre order disagree.
EAST_DITCH_WKT = "LINESTRING(-71.985 44.99, -71.985 45.01)"
NORTH_DITCH_WKT = "LINESTRING(-72.0 45.008, -71.99 45.008)"
NO_WATER: dict[str, None] = {
    "distance_m": None,
    "parcel_point": None,
    "nearest_point": None,
}
PARCEL: dict[str, Any] = {
    "type": "Polygon",
    "coordinates": [
        [
            [-71.996, 44.999],
            [-71.994, 44.999],
            [-71.994, 45.001],
            [-71.996, 45.001],
            [-71.996, 44.999],
        ]
    ],
}


@pytest.fixture(scope="module")
def conn_params() -> dict[str, Any]:
    params = DatabaseConfig().to_conn_params()
    try:
        psycopg.connect(**params, connect_timeout=3).close()
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL unavailable, skipping water distance checks: {exc}")
    return params


def _water_table(
    conn_params: dict[str, Any], monkeypatch: pytest.MonkeyPatch, *wkts: str
) -> Iterator[str]:
    name = f"zz_it_water_{uuid4().hex[:8]}"
    table = sql.Identifier("public", name)
    with psycopg.connect(**conn_params) as conn:
        conn.execute(
            sql.SQL(
                "CREATE TABLE {} (id serial PRIMARY KEY, "
                "geometry geometry(Geometry, 4326))"
            ).format(table)
        )
        for wkt in wkts:
            conn.execute(
                sql.SQL(
                    "INSERT INTO {} (geometry) VALUES (ST_GeomFromText(%s, 4326))"
                ).format(table),
                (wkt,),
            )
    monkeypatch.setenv("WATER_TABLE_NAME", f"public.{name}")
    try:
        yield name
    finally:
        with psycopg.connect(**conn_params) as conn:
            conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table))


@pytest.fixture
def water_table(
    conn_params: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    yield from _water_table(conn_params, monkeypatch, STREAM_WKT)


@pytest.fixture
def two_ditches_table(
    conn_params: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    yield from _water_table(conn_params, monkeypatch, NORTH_DITCH_WKT, EAST_DITCH_WKT)


def _geodesic_m(conn_params: dict[str, Any], a: list[float], b: list[float]) -> float:
    with psycopg.connect(**conn_params) as conn:
        row = conn.execute(
            "SELECT ST_Distance("
            "ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, "
            "ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography)",
            (*a, *b),
        ).fetchone()
    return float(row[0])


def _distance_to_line_m(
    conn_params: dict[str, Any], wkt: str, point: list[float]
) -> float:
    with psycopg.connect(**conn_params) as conn:
        row = conn.execute(
            "SELECT ST_Distance(ST_GeomFromText(%s, 4326)::geography, "
            "ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography)",
            (wkt, *point),
        ).fetchone()
    return float(row[0])


def test_points_span_the_distance(
    conn_params: dict[str, Any], water_table: str
) -> None:
    result = nearest_water(PARCEL, 100_000)

    assert 1_000 < result["distance_m"] < 1_200
    spanned = _geodesic_m(conn_params, result["parcel_point"], result["nearest_point"])
    assert abs(spanned - result["distance_m"]) < 1.0


def test_nearest_point_lies_on_the_stream(
    conn_params: dict[str, Any], water_table: str
) -> None:
    result = nearest_water(PARCEL, 100_000)

    assert _distance_to_line_m(conn_params, STREAM_WKT, result["nearest_point"]) < 0.01


def test_parcel_point_is_inside_the_parcel(water_table: str) -> None:
    lon, lat = nearest_water(PARCEL, 100_000)["parcel_point"]

    assert -71.996 < lon < -71.994
    assert 44.999 < lat < 45.001


def test_cutoff_gives_no_points(water_table: str) -> None:
    assert nearest_water(PARCEL, 500) == NO_WATER


def test_closest_in_metres_wins_over_closest_in_degrees(
    conn_params: dict[str, Any], two_ditches_table: str
) -> None:
    result = nearest_water(PARCEL, 100_000)

    assert 750 < result["distance_m"] < 820
    assert (
        _distance_to_line_m(conn_params, EAST_DITCH_WKT, result["nearest_point"]) < 0.01
    )

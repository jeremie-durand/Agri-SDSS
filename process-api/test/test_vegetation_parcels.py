"""Tests for the BDPPAD parcel allowlist of the vegetation-indices process.

The match is an overlap ratio computed by PostGIS, which a mock cannot
reproduce, so the integration tests run against the live database on a
throwaway ``bdppad_zz_it_*`` table, dropped afterwards. They skip when
PostgreSQL is unreachable; ``make test-process-api`` starts the database
service first. Each test passes its own table's full name, or its own random
prefix, as the prefix, so nothing else in the database affects it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from processes.config import DatabaseConfig
from processes.vegetation_backend import ensure_bdppad_parcel
from psycopg import sql
from pygeoapi.process.base import ProcessorExecuteError
from shapely.geometry import Polygon, shape

import agri_i18n

WEST, SOUTH, EAST, NORTH = -72.752789123, 45.792135456, -72.748755789, 45.794140321


def _ring(west: float, south: float, east: float, north: float) -> dict[str, Any]:
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [west, south],
                [east, south],
                [east, north],
                [west, north],
                [west, south],
            ]
        ],
    }


PARCEL: dict[str, Any] = _ring(WEST, SOUTH, EAST, NORTH)
DISJOINT: dict[str, Any] = _ring(-71.95, 45.40, -71.94, 45.407)
RECTANGLE_OVER_PARCEL: dict[str, Any] = _ring(
    WEST - 0.002, SOUTH - 0.002, EAST + 0.002, NORTH + 0.002
)
SHIFTED_PARCEL: dict[str, Any] = _ring(WEST + 0.00002, SOUTH, EAST + 0.00002, NORTH)
PRIVATE_SQUARE_SIDE: float = 0.0002
PRIVATE_NEXT_TO_PARCEL: dict[str, Any] = _ring(
    EAST + 0.0005, SOUTH, EAST + 0.0005 + PRIVATE_SQUARE_SIDE, SOUTH + 0.0002
)
PRIVATE_INSIDE_PARCEL: dict[str, Any] = _ring(
    WEST + 0.001, SOUTH + 0.0005, WEST + 0.001 + PRIVATE_SQUARE_SIDE, SOUTH + 0.0007
)
REFUSAL_FRAGMENT = "parcelles BDPPAD"
DB_FAILURE_FRAGMENT = "réessayez plus tard"


@pytest.fixture(scope="module")
def conn_params() -> dict[str, Any]:
    params = DatabaseConfig().to_conn_params()
    try:
        psycopg.connect(**params, connect_timeout=3).close()
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL unavailable, skipping BDPPAD parcel checks: {exc}")
    return params


def _create_table(
    conn_params: dict[str, Any],
    name: str,
    srid: int,
    *,
    column: str = "geometry",
    polygon: dict[str, Any] = PARCEL,
) -> None:
    table = sql.Identifier("public", name)
    with psycopg.connect(**conn_params) as conn:
        conn.execute(
            sql.SQL(
                "CREATE TABLE {} (gid serial PRIMARY KEY, {} geometry(Polygon, {}))"
            ).format(table, sql.Identifier(column), sql.Literal(srid))
        )
        conn.execute(
            sql.SQL(
                "INSERT INTO {} ({}) VALUES "
                "(ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326), {}))"
            ).format(table, sql.Identifier(column), sql.Literal(srid)),
            (json.dumps(polygon),),
        )


def _drop_tables(conn_params: dict[str, Any], *names: str) -> None:
    with psycopg.connect(**conn_params) as conn:
        for name in names:
            conn.execute(
                sql.SQL("DROP TABLE IF EXISTS {}").format(
                    sql.Identifier("public", name)
                )
            )


def _single_table(conn_params: dict[str, Any], srid: int) -> Iterator[str]:
    name = f"bdppad_zz_it_{uuid4().hex[:8]}"
    try:
        _create_table(conn_params, name, srid)
        yield name
    finally:
        _drop_tables(conn_params, name)


@pytest.fixture
def table(conn_params: dict[str, Any]) -> Iterator[str]:
    yield from _single_table(conn_params, 4326)


@pytest.fixture
def lambert_table(conn_params: dict[str, Any]) -> Iterator[str]:
    yield from _single_table(conn_params, 32198)


@pytest.fixture
def two_tables_prefix(conn_params: dict[str, Any]) -> Iterator[str]:
    """Two tables under one prefix, the parcel only in the second one."""
    prefix = f"bdppad_zz_it_{uuid4().hex[:8]}"
    first, second = f"{prefix}_a", f"{prefix}_b"
    try:
        _create_table(conn_params, first, 4326, column="geom", polygon=DISJOINT)
        _create_table(conn_params, second, 32198)
        yield prefix
    finally:
        _drop_tables(conn_params, first, second)


@pytest.fixture
def two_matches_prefix(conn_params: dict[str, Any]) -> Iterator[str]:
    """A shifted copy of the parcel, still a match, beside the exact parcel."""
    prefix = f"bdppad_zz_it_{uuid4().hex[:8]}"
    shifted, exact = f"{prefix}_a", f"{prefix}_b"
    try:
        _create_table(conn_params, shifted, 4326, polygon=SHIFTED_PARCEL)
        _create_table(conn_params, exact, 4326)
        yield prefix
    finally:
        _drop_tables(conn_params, shifted, exact)


def _assert_is_stored_parcel(result: dict[str, Any]) -> None:
    returned = shape(result)
    assert isinstance(returned, Polygon)
    assert not returned.interiors
    assert returned.symmetric_difference(shape(PARCEL)).area < 1e-12


def _rounded(geometry: dict[str, Any], digits: int) -> dict[str, Any]:
    return {
        "type": geometry["type"],
        "coordinates": [
            [[round(x, digits), round(y, digits)] for x, y in ring]
            for ring in geometry["coordinates"]
        ],
    }


@pytest.mark.integration
def test_exact_parcel_is_accepted(table: str) -> None:
    _assert_is_stored_parcel(ensure_bdppad_parcel(PARCEL, table_prefix=table))


@pytest.mark.integration
def test_parcel_rounded_like_vector_api_is_accepted(table: str) -> None:
    result = ensure_bdppad_parcel(_rounded(PARCEL, 6), table_prefix=table)
    _assert_is_stored_parcel(result)


@pytest.mark.integration
def test_parcel_in_another_srid_is_accepted(lambert_table: str) -> None:
    _assert_is_stored_parcel(ensure_bdppad_parcel(PARCEL, table_prefix=lambert_table))


@pytest.mark.integration
@pytest.mark.parametrize(
    "polygon",
    [
        pytest.param(
            {
                "type": "MultiPolygon",
                "coordinates": [
                    PARCEL["coordinates"],
                    PRIVATE_NEXT_TO_PARCEL["coordinates"],
                ],
            },
            id="extra-part",
        ),
        pytest.param(
            {
                "type": "Polygon",
                "coordinates": [
                    PARCEL["coordinates"][0],
                    PRIVATE_INSIDE_PARCEL["coordinates"][0][::-1],
                ],
            },
            id="hole",
        ),
    ],
)
def test_only_the_stored_parcel_is_returned(
    table: str, polygon: dict[str, Any]
) -> None:
    _assert_is_stored_parcel(ensure_bdppad_parcel(polygon, table_prefix=table))


@pytest.mark.integration
@pytest.mark.parametrize(
    "polygon",
    [
        pytest.param(_ring(WEST, SOUTH, (WEST + EAST) / 2, NORTH), id="half"),
        pytest.param(RECTANGLE_OVER_PARCEL, id="rectangle-over-it"),
        pytest.param(DISJOINT, id="disjoint"),
    ],
)
def test_other_polygons_are_refused(table: str, polygon: dict[str, Any]) -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        ensure_bdppad_parcel(polygon, table_prefix=table)
    assert REFUSAL_FRAGMENT in str(exc.value)


@pytest.mark.integration
def test_no_matching_table_refuses(conn_params: dict[str, Any]) -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        ensure_bdppad_parcel(PARCEL, table_prefix=f"bdppad_zz_none_{uuid4().hex}")
    assert REFUSAL_FRAGMENT in str(exc.value)


@pytest.mark.integration
def test_parcel_in_a_later_table_of_the_prefix_is_accepted(
    two_tables_prefix: str,
) -> None:
    _assert_is_stored_parcel(
        ensure_bdppad_parcel(PARCEL, table_prefix=two_tables_prefix)
    )


@pytest.mark.integration
def test_the_best_matching_parcel_wins(two_matches_prefix: str) -> None:
    _assert_is_stored_parcel(
        ensure_bdppad_parcel(PARCEL, table_prefix=two_matches_prefix)
    )


@pytest.mark.integration
def test_rectangle_is_refused_across_tables_of_the_prefix(
    two_tables_prefix: str,
) -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        ensure_bdppad_parcel(RECTANGLE_OVER_PARCEL, table_prefix=two_tables_prefix)
    assert REFUSAL_FRAGMENT in str(exc.value)


@pytest.mark.mocked
def test_database_failure_refuses_in_french() -> None:
    with (
        patch(
            "processes.vegetation_backend.parcels.psycopg.connect",
            side_effect=psycopg.OperationalError("down"),
        ),
        pytest.raises(ProcessorExecuteError) as exc,
    ):
        ensure_bdppad_parcel(PARCEL)
    assert DB_FAILURE_FRAGMENT in str(exc.value)
    assert REFUSAL_FRAGMENT not in str(exc.value)


@pytest.mark.mocked
def test_database_failure_message_in_english() -> None:
    with (
        patch(
            "processes.vegetation_backend.parcels.psycopg.connect",
            side_effect=psycopg.OperationalError("down"),
        ),
        agri_i18n.use_locale("en"),
        pytest.raises(ProcessorExecuteError) as exc,
    ):
        ensure_bdppad_parcel(PARCEL)
    assert str(exc.value) == (
        "The parcel could not be checked against BDPPAD; try again later."
    )

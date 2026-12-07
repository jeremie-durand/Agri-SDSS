"""Distance from a parcel to the nearest GRHQ hydrographic feature."""

from __future__ import annotations

import json
from typing import Any

import psycopg

from ..config import DatabaseConfig, SpatialTablesConfig
from .tables import checked_table_name

POINT_DECIMALS: int = 7

# The interior point is inlined in ORDER BY rather than taken from a CTE so the
# planner keeps the GiST KNN index scan (<->); a CTE forces a sequential scan.
_SQL = """
    SELECT
        ST_Distance(geometry::geography, origin::geography) AS distance_m,
        ST_X(origin), ST_Y(origin),
        ST_X(nearest), ST_Y(nearest)
    FROM (
        SELECT
            geometry,
            origin,
            ST_ClosestPoint(geometry::geography, origin::geography)::geometry
                AS nearest
        FROM (
            SELECT
                geometry,
                ST_PointOnSurface(ST_SetSRID(ST_GeomFromGeoJSON(%(geom)s), 4326))
                    AS origin
            FROM {table}
            ORDER BY geometry
                <-> ST_PointOnSurface(ST_SetSRID(ST_GeomFromGeoJSON(%(geom)s), 4326))
            LIMIT 5
        ) candidates
    ) measured
    ORDER BY distance_m
    LIMIT 1
"""

NO_WATER: dict[str, Any] = {
    "distance_m": None,
    "parcel_point": None,
    "nearest_point": None,
}


def _point(lon: float, lat: float) -> list[float]:
    return [round(float(lon), POINT_DECIMALS), round(float(lat), POINT_DECIMALS)]


def nearest_water(geometry: dict[str, Any], max_distance_m: float) -> dict[str, Any]:
    """Return the distance to the nearest water feature and both end points.

    The KNN scan picks 5 candidates by planar distance, then the exact
    geography distance is computed on those rows only. The distance is
    measured from the parcel's interior point to the closest point of the
    feature.

    Returns:
        ``{"distance_m", "parcel_point", "nearest_point"}``, points as
        ``[lon, lat]``; all three are None when there is no feature within
        *max_distance_m*.
    """
    table = checked_table_name(SpatialTablesConfig().WATER_TABLE_NAME)
    with psycopg.connect(**DatabaseConfig().to_conn_params()) as conn:
        with conn.cursor() as cur:
            cur.execute(_SQL.format(table=table), {"geom": json.dumps(geometry)})
            row = cur.fetchone()

    if not row or row[0] is None or row[0] > max_distance_m:
        return dict(NO_WATER)
    distance_m, origin_x, origin_y, nearest_x, nearest_y = row
    return {
        "distance_m": float(distance_m),
        "parcel_point": _point(origin_x, origin_y),
        "nearest_point": _point(nearest_x, nearest_y),
    }

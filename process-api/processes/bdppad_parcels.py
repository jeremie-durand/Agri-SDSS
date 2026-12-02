"""BDPPAD parcel allowlist for processes that send an outline outside Agri-SDSS.

vegetation-indices, eodag-search and sentinel-fetch send an outline to external
providers, so only public BDPPAD parcels may go through: an outline is accepted
when it matches one parcel of a PostGIS ``public.bdppad*`` table, and only that
stored parcel is sent on.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import psycopg
from psycopg import sql
from pygeoapi.process.base import ProcessorExecuteError

from agri_i18n import _

from .config import DatabaseConfig

logger = logging.getLogger(__name__)

BDPPAD_TABLE_PREFIX: str = "bdppad"
MIN_OVERLAP_RATIO: float = 0.98

_TABLES_SQL = """
    SELECT f_table_name, f_geometry_column, srid
    FROM geometry_columns
    WHERE f_table_schema = 'public' AND srid > 0
      AND starts_with(f_table_name, %(prefix)s)
    ORDER BY f_table_name
"""

_PROBE_SQL = sql.SQL("""
    SELECT ST_AsGeoJSON(ST_Transform(t.{geom}, 4326)) AS parcel, o.ratio
    FROM {table} AS t
    CROSS JOIN (SELECT ST_Transform(p.g, {srid}) AS g FROM p) AS q
    CROSS JOIN LATERAL (
        SELECT ST_Area(ST_Intersection(t.{geom}, q.g))
               / NULLIF(ST_Area(ST_Union(t.{geom}, q.g)), 0) AS ratio
    ) AS o
    WHERE t.{geom} && q.g
      AND ST_Intersects(t.{geom}, q.g)
      AND o.ratio >= %(ratio)s
    """)


def _refusal() -> ProcessorExecuteError:
    return ProcessorExecuteError(
        _(
            "Vegetation indices are computed only for BDPPAD parcels: "
            "'polygon' must be the outline of one parcel of a BDPPAD collection."
        )
    )


def _probe_query(tables: list[tuple[str, str, int]]) -> sql.Composed:
    probes = [
        _PROBE_SQL.format(
            table=sql.Identifier("public", table),
            geom=sql.Identifier(geom),
            srid=sql.Literal(srid),
        )
        for table, geom, srid in tables
    ]
    return sql.SQL(
        "WITH p AS (SELECT ST_SetSRID(ST_GeomFromGeoJSON(%(geom)s), 4326) AS g) "
        "SELECT parcel FROM ({probes}) AS matches ORDER BY ratio DESC LIMIT 1"
    ).format(probes=sql.SQL(" UNION ALL ").join(probes))


def ensure_bdppad_parcel(
    geometry: dict[str, Any], *, table_prefix: str = BDPPAD_TABLE_PREFIX
) -> dict[str, Any]:
    """Return the stored BDPPAD parcel that *geometry* matches, in EPSG:4326.

    A parcel matches when its overlap with *geometry* covers at least
    ``MIN_OVERLAP_RATIO`` of their union; the best match wins. Callers send
    the returned parcel on, never *geometry*: a ratio test alone would let a
    small extra part or hole through. The check fails closed: no BDPPAD
    table, or a database error, refuses the polygon.

    Raises:
        ProcessorExecuteError: When no parcel matches or PostGIS cannot answer.
    """
    try:
        with psycopg.connect(**DatabaseConfig().to_conn_params()) as conn:
            with conn.cursor() as cur:
                cur.execute(_TABLES_SQL, {"prefix": table_prefix})
                tables = [
                    (str(name), str(geom), int(srid))
                    for name, geom, srid in cur.fetchall()
                ]
                if not tables:
                    logger.warning(
                        "No PostGIS table starts with %s: refusing the polygon",
                        table_prefix,
                    )
                    raise _refusal()
                cur.execute(
                    _probe_query(tables),
                    {"geom": json.dumps(geometry), "ratio": MIN_OVERLAP_RATIO},
                )
                row = cur.fetchone()
    except psycopg.Error as exc:
        logger.error("BDPPAD parcel lookup failed: %s", exc)
        raise ProcessorExecuteError(
            _("The parcel could not be checked against BDPPAD; try again later.")
        ) from exc
    if row is None:
        raise _refusal()
    parcel: dict[str, Any] = json.loads(row[0])
    return parcel

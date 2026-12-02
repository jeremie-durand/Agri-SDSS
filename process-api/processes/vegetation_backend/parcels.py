"""BDPPAD parcel allowlist for the vegetation-indices process.

The process sends its polygon to Microsoft Planetary Computer, so only public
BDPPAD parcels may go through: a polygon is accepted when it matches one parcel
of a PostGIS ``public.bdppad*`` table.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import psycopg
from psycopg import sql
from pygeoapi.process.base import ProcessorExecuteError

from agri_i18n import _

from ..config import DatabaseConfig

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
    SELECT 1 FROM {table}, (SELECT ST_Transform(p.g, {srid}) AS g FROM p) AS q
    WHERE {geom} && q.g
      AND ST_Intersects({geom}, q.g)
      AND ST_Area(ST_Intersection({geom}, q.g))
          >= %(ratio)s * ST_Area(ST_Union({geom}, q.g))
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
        "SELECT 1 FROM ({probes}) AS matches LIMIT 1"
    ).format(probes=sql.SQL(" UNION ALL ").join(probes))


def ensure_bdppad_parcel(
    geometry: dict[str, Any], *, table_prefix: str = BDPPAD_TABLE_PREFIX
) -> None:
    """Raise unless *geometry* matches one parcel of a BDPPAD PostGIS table.

    A parcel matches when its overlap with *geometry* covers at least
    ``MIN_OVERLAP_RATIO`` of their union. The check fails closed: no BDPPAD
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
                matched = cur.fetchone() is not None
    except psycopg.Error as exc:
        logger.error("BDPPAD parcel lookup failed: %s", exc)
        raise ProcessorExecuteError(
            _("The parcel could not be checked against BDPPAD; try again later.")
        ) from exc
    if not matched:
        raise _refusal()

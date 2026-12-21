"""Integration tests for PostGISManager against a live PostGIS database.

The unit tests mock the engine, so they cannot see a break between SQLAlchemy,
GeoAlchemy2, pandas and geopandas: SQLAlchemy 2.1 with GeoAlchemy2 0.18 passed
them all while every ``to_postgis`` call failed. These tests run the real write
paths on throwaway tables. They skip when PostgreSQL is unreachable; in CI the
database service is started before the suite.
"""

from collections.abc import Iterator
from uuid import uuid4

import geopandas as gpd
import pandas as pd
import psycopg
import pytest
import sqlalchemy
from shapely.geometry import Point, box

from gis_pipeline.core.config import Config
from gis_pipeline.modules.db.pg_utils import PostGISManager

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def postgis() -> Iterator[PostGISManager]:
    """Yield a live PostGISManager, or skip when PostgreSQL is unreachable."""
    try:
        psycopg.connect(
            host=Config.POSTGRES_HOST,
            port=Config.POSTGRES_PORT,
            dbname=Config.POSTGRES_DB,
            user=Config.POSTGRES_USER,
            password=Config.POSTGRES_PASSWORD,
            connect_timeout=3,
        ).close()
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL unavailable, skipping PostGIS integration: {exc}")
    with PostGISManager() as manager:
        yield manager


@pytest.fixture
def table_name(postgis: PostGISManager) -> Iterator[str]:
    """Yield a throwaway zz_it_ table name and drop the table afterwards."""
    name = f"zz_it_{uuid4().hex[:8]}"
    yield name
    with postgis.engine.begin() as conn:
        conn.execute(sqlalchemy.text(f'DROP TABLE IF EXISTS public."{name}"'))


def _points(count: int) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {"name": [f"feature_{i}" for i in range(count)]},
        geometry=[Point(-72 + i * 0.1, 46) for i in range(count)],
        crs="EPSG:4326",
    )


def _scalar(postgis: PostGISManager, sql: str) -> object:
    with postgis.engine.connect() as conn:
        return conn.execute(sqlalchemy.text(sql)).scalar_one()


def test_geodataframe_replace_then_append_keeps_gids_srid_and_pk(
    postgis: PostGISManager, table_name: str
) -> None:
    """Replace then append with an offset keeps gids, the SRID and the primary key."""
    postgis.insert_table_data(_points(2), table_name, override_method="replace")
    postgis.insert_table_data(
        _points(3), table_name, override_method="append", gid_offset=2
    )

    back = gpd.read_postgis(
        f'SELECT * FROM public."{table_name}" ORDER BY gid',
        postgis.engine,
        geom_col="geometry",
    )
    assert back["gid"].tolist() == [1, 2, 3, 4, 5]
    assert back.crs.to_epsg() == 4326
    assert (
        _scalar(postgis, f"SELECT Find_SRID('public', '{table_name}', 'geometry')")
        == 4326
    )
    assert (
        _scalar(
            postgis,
            "SELECT count(*) FROM pg_constraint "
            f"WHERE conrelid = 'public.\"{table_name}\"'::regclass "
            "AND contype = 'p'",
        )
        == 1
    )


def test_empty_geodataframe_creates_empty_table(
    postgis: PostGISManager, table_name: str
) -> None:
    """An empty GeoDataFrame creates the table with no rows."""
    postgis.insert_table_data(_points(0), table_name)

    assert postgis.has_table(table_name)
    assert _scalar(postgis, f'SELECT count(*) FROM public."{table_name}"') == 0


def test_dataframe_is_written_without_geometry(
    postgis: PostGISManager, table_name: str
) -> None:
    """A plain DataFrame round-trips without a geometry column."""
    df = pd.DataFrame({"code": ["a", "b"], "value": [1.5, 2.5]})

    postgis.insert_table_data(df, table_name)

    back = pd.read_sql(
        f'SELECT * FROM public."{table_name}" ORDER BY code', postgis.engine
    )
    assert back.to_dict("records") == df.to_dict("records")


def test_cog_metadata_creates_typed_table_and_upserts(
    postgis: PostGISManager, table_name: str
) -> None:
    """COG metadata creates the typed cogs table and a second insert updates the row."""
    metadata = {
        "id": "cog_1",
        "bbox": [-73.0, 45.0, -72.0, 46.0],
        "file_url": "https://example.test/cog_1.tif",
        "metadata": {"bands": 1},
    }

    postgis.insert_cog_metadata(metadata, table_name)
    postgis.insert_cog_metadata({**metadata, "metadata": {"bands": 3}}, table_name)

    with postgis.engine.connect() as conn:
        rows = conn.execute(
            sqlalchemy.text(
                "SELECT gid, bbox, metadata, ST_SRID(geometry), "
                "GeometryType(geometry) "
                f'FROM public."{table_name}"'
            )
        ).all()
    assert rows == [("cog_1", metadata["bbox"], {"bands": 3}, 4326, "POLYGON")]


def test_insert_into_existing_table_with_fail_raises(
    postgis: PostGISManager, table_name: str
) -> None:
    """override_method='fail' on an existing table raises RuntimeError."""
    postgis.insert_table_data(_points(1), table_name)

    with pytest.raises(RuntimeError, match="Error inserting"):
        postgis.insert_table_data(_points(1), table_name, override_method="fail")


def test_split_layer_keeps_integer_split_columns(
    postgis: PostGISManager, table_name: str
) -> None:
    """A split layer stores split_source_gid and split_part as integers (#292).

    to_postgis keeps int64 columns as bigint, as the GeoParquet keeps BIGINT,
    so the two stores agree without a type mapping of their own.
    """
    pieces = gpd.GeoDataFrame(
        {
            "name": ["small", "large", "large", "large"],
            "split_source_gid": [1, 2, 2, 2],
            "split_part": [1, 1, 2, 3],
        },
        geometry=[box(i, 0, i + 1, 1) for i in range(4)],
        crs="EPSG:4326",
    )

    postgis.insert_table_data(pieces, table_name, override_method="replace")

    with postgis.engine.connect() as conn:
        types = dict(
            conn.execute(
                sqlalchemy.text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :name"
                ),
                {"name": table_name},
            ).all()
        )
    back = pd.read_sql(
        f'SELECT gid, split_source_gid, split_part FROM public."{table_name}" '
        "ORDER BY split_source_gid, split_part",
        postgis.engine,
    )
    assert types["split_source_gid"] == "bigint"
    assert types["split_part"] == "bigint"
    assert back["gid"].tolist() == [1, 2, 3, 4]
    assert back["split_part"].tolist() == [1, 1, 2, 3]


def test_vector_columns_keep_declared_types(
    postgis: PostGISManager, table_name: str
) -> None:
    """The table holds the VectorSqlTypes types, documented in postgis_schema.md."""
    layer = gpd.GeoDataFrame(
        {
            "count": pd.Series([1, 2], dtype="int64"),
            "rank": pd.Series([1, 2], dtype="int32"),
            "share": [0.5, 1.0],
            "active": [True, False],
            "label": ["a", "b"],
            "observed": pd.to_datetime(["2024-01-01", "2024-06-01"], utc=True),
            "empty": pd.Series([None, None], dtype=object),
        },
        geometry=[Point(-72, 46), Point(-71.9, 46)],
        crs="EPSG:4326",
    )

    postgis.insert_table_data(layer, table_name)

    with postgis.engine.connect() as conn:
        columns = {
            name: (data_type, nullable, default)
            for name, data_type, nullable, default in conn.execute(
                sqlalchemy.text(
                    "SELECT column_name, data_type, is_nullable, column_default "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :name"
                ),
                {"name": table_name},
            )
        }
        geometry = conn.execute(
            sqlalchemy.text(
                "SELECT f_geometry_column, type, srid FROM geometry_columns "
                "WHERE f_table_schema = 'public' AND f_table_name = :name"
            ),
            {"name": table_name},
        ).one()
        primary_key = conn.execute(
            sqlalchemy.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = CAST(:name AS regclass) AND contype = 'p'"
            ),
            {"name": f'public."{table_name}"'},
        ).scalar_one()
        indexes = dict(
            conn.execute(
                sqlalchemy.text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = :name"
                ),
                {"name": table_name},
            ).all()
        )

    assert {name: spec[0] for name, spec in columns.items()} == {
        "gid": "bigint",
        "count": "bigint",
        "rank": "integer",
        "share": "double precision",
        "active": "boolean",
        "label": "text",
        "observed": "timestamp with time zone",
        "empty": "text",
        "geometry": "USER-DEFINED",
    }
    assert columns["gid"][1:] == ("NO", None)
    assert primary_key == "PRIMARY KEY (gid)"
    assert geometry == ("geometry", "POINT", 4326)
    assert "USING gist (geometry)" in indexes[f"idx_{table_name}_geometry"]

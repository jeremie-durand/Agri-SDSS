"""Database access: read a BDPPAD parcel table as the `DB_USER` role."""

import re

import geopandas as gpd
from hyperspectral.settings import DatabaseSettings
from sqlalchemy import Engine, create_engine, inspect
from sqlalchemy.engine import URL

PARCEL_SCHEMA = "public"
PARCEL_SRID = 4326
TABLE_NAME_PATTERN = re.compile(r"[a-z_][a-z0-9_]{0,62}")
PARCEL_COLUMNS: dict[str, str] = {
    "idanpar": "idanpar",
    "idpar": "idpar",
    "datetime": "crop_year",
    "descodpr1": "crop",
    "prcsuppr1": "crop_share",
}


class UnknownTableError(LookupError):
    """The parcel table does not exist."""


def validate_table_name(name: str) -> str:
    """Return a lowercase PostgreSQL identifier, or raise ValueError.

    This allowlist replaces identifier escaping: a name that matches carries
    no SQL into the parcel query, and no path into an output file name.
    """
    if not TABLE_NAME_PATTERN.fullmatch(name):
        raise ValueError(
            f"Table name {name!r} must be lowercase letters, digits and _ "
            "(at most 63 characters, not starting with a digit)"
        )
    return name


def make_engine(settings: DatabaseSettings | None = None) -> Engine:
    """Create an engine for the `DB_USER` role.

    Raises:
        ValueError: `POSTGRES_PASS` is unset (the error names the variable,
            never a value).
    """
    settings = settings if settings is not None else DatabaseSettings()
    if settings.POSTGRES_PASS is None:
        raise ValueError("Database password missing: POSTGRES_PASS")
    url = URL.create(
        "postgresql+psycopg",
        username=settings.POSTGRES_USER,
        password=settings.POSTGRES_PASS.get_secret_value(),
        host=settings.POSTGRES_HOST,
        port=settings.POSTGRES_PORT,
        database=settings.POSTGRES_DBNAME,
    )
    return create_engine(url, hide_parameters=True)


def require_table(engine: Engine, table: str) -> None:
    """Raise UnknownTableError unless `public.<table>` exists."""
    if not inspect(engine).has_table(validate_table_name(table), PARCEL_SCHEMA):
        raise UnknownTableError(f"Parcel table {PARCEL_SCHEMA}.{table} does not exist")


def read_parcels(engine: Engine, table: str) -> gpd.GeoDataFrame:
    """Read the parcels with their identifiers and declared main crop.

    Columns are renamed to the result names (`crop_year`, `crop`,
    `crop_share`). The geometry is transformed to EPSG:4326, the CRS of the
    EMIT grid and of CMR bboxes, whatever CRS the table was ingested in.

    Raises:
        ValueError: The table name is not a plain identifier.
        UnknownTableError: The table does not exist.
    """
    require_table(engine, table)
    selected = ", ".join(
        f"{source} AS {target}" for source, target in PARCEL_COLUMNS.items()
    )
    query = (
        f"SELECT {selected}, ST_Transform(geometry, {PARCEL_SRID}) AS geometry "
        f"FROM {PARCEL_SCHEMA}.{table}"
    )
    return gpd.read_postgis(query, engine, geom_col="geometry", crs=PARCEL_SRID)

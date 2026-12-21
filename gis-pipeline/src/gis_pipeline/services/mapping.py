"""Single source of truth for formats, column aliases, null tokens, CRS and SQL types."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum


# ---------------------------------------------------------------
# Pipeline ingestion and processing mappings
# ---------------------------------------------------------------
class SupportedVectorFormats(Enum):
    """Supported vector file formats."""

    SHP = ".shp"
    GEOJSON = ".geojson"
    GPKG = ".gpkg"
    GDB = ".gdb"
    CSV = ".csv"


class SupportedRasterFormats(Enum):
    """Supported raster file formats."""

    TIF = ".tif"
    TIFF = ".tiff"


@dataclass
class ColumnName:
    """A canonical column name and the aliases renamed to it, all lowercase."""

    canonical: str
    alias: Iterable[str] | str | None = None

    def __post_init__(self) -> None:
        """Normalize ``alias`` to a lowercase list and lowercase ``canonical``."""
        if isinstance(self.alias, str):
            self.alias = [self.alias]
        if self.alias is None:
            self.alias = []
        self.alias = [a.lower() for a in self.alias]
        self.canonical = self.canonical.lower()

    def all_names(self) -> set[str]:
        """Return the canonical name plus every alias, all lowercase."""
        return {self.canonical, *self.alias}


class ColumnMappings(Enum):
    """Column mappings for various data formats."""

    GID = ColumnName(
        canonical="gid", alias=["id", "id_station", "station_id", "no", "identif"]
    )
    GEOMETRY = ColumnName(canonical="geometry", alias="geom")
    DATETIME = ColumnName(
        canonical="datetime",
        alias=[
            "acq_date",
            "date",
            "timestamp",
            "TIFFTAG_DATETIME",
            "ACQUISITION_DATE",
            "ACQ_DATE",
            "DATE_MAJ",
            "date_maj",
            "an",
        ],
    )
    FILE_URL = ColumnName(canonical="file_url")
    METADATA = ColumnName(canonical="metadata", alias="properties")
    BBOX = ColumnName(canonical="bbox")
    LATITUDE = ColumnName(canonical="latitude", alias=["lat", "y"])
    LONGITUDE = ColumnName(canonical="longitude", alias=["lon", "long", "longi", "x"])
    DESCRIPTION = ColumnName(
        canonical="description", alias=["desc", "reftyppar", "DESCR_SOL"]
    )

    @staticmethod
    def find(norm_col: str) -> "ColumnMappings | None":
        """Find the ColumnMappings member for a given normalized column name.

        Args:
            norm_col (str): The normalized column name to look up.

        Returns:
            ColumnMappings | None: The corresponding ColumnMappings member, or None if not found.
        """
        norm_col = norm_col.lower().strip()

        for mapping in ColumnMappings:
            info = mapping.value

            # Check aliases
            if norm_col in info.alias:
                return mapping

            # Check canonical
            if norm_col == info.canonical:
                return mapping

        return None


class AttributeNullValues(Enum):
    """Null/NA values for normalization."""

    EMPTY_STRING = ""
    NA_LOWER = "na"
    NA_TITLE = "Na"
    NA_UPPER = "NA"
    NA_SLASH_LOWER = "n/a"
    NA_SLASH_UPPER = "N/A"
    NONE = None


class CSVDataRegistryForSourceCRS(Enum):
    """CSV data registry for source CRS."""

    STATIONS_HYDROMETRIQUES = ("stations_hydrometriques", "EPSG:4326")
    RESEAU_AGROMETEO = ("reseau_agrometeo", "EPSG:4326")
    QUEBEC_4326 = ("quebec_4326", "EPSG:4326")  # Test
    QUEBEC_32198 = ("quebec_32198", "EPSG:32198")  # Test


class RasterTargetCRSOverrides(Enum):
    """Per-dataset target CRS overrides for raster reprojection.

    A raster's target CRS defaults to the batch's global CRS. An override applies
    when the raster file stem contains the associated keyword (case-insensitive),
    letting a dataset be harmonized to its own native CRS instead — e.g. SIIGSOL
    is already published in EPSG:32198 (NAD83 / Quebec Lambert), so reprojecting
    it to the global default would force an avoidable resampling pass.
    """

    SIIGSOL = ("siigsol", "EPSG:32198")


# ---------------------------------------------------------------
# Layers to skip during data ingestion
# ---------------------------------------------------------------
class QGISInternalLayers(Enum):
    """QGIS internal layer names to skip during ingestion."""

    LAYER_STYLES = "layer_styles"
    QGIS_PROJECTS = "qgis_projects"


class EsriSystemLayerPatterns(Enum):
    """Name patterns of ESRI system tables to skip during ingestion."""

    GEOMETRIC_NETWORK_TABLE = r"N_\d+_\w+"


# ---------------------------------------------------------------
# Pipeline processing limits
# ---------------------------------------------------------------
CHUNK_SIZE = 50_000

# Largest polygonal feature stored whole. A larger one is cut into pieces of at
# most this many vertices, so no single feature is too heavy to serve (#292).
SPLIT_MAX_VERTICES: int = 100_000
# Columns a layer gains when at least one of its features is split.
SPLIT_SOURCE_GID_COLUMN: str = "split_source_gid"
SPLIT_PART_COLUMN: str = "split_part"


# ---------------------------------------------------------------
# Database and data storage harmonization
# ---------------------------------------------------------------


class PostgresDataTypes(Enum):
    """PostgreSQL data types for STAC columns."""

    TEXT_PRIMARY_KEY = "TEXT PRIMARY KEY"
    TEXT = "TEXT"
    TIMESTAMP_WITH_TIMEZONE = "TIMESTAMP WITH TIME ZONE"
    JSONB = "JSONB"
    FLOAT_ARRAY = "FLOAT[]"
    POLYGON_4326 = "geometry(Polygon, 4326)"


class RasterStacColumns(Enum):
    """Columns required in PostGIS for raster STAC."""

    GID = PostgresDataTypes.TEXT_PRIMARY_KEY.value
    DATETIME = PostgresDataTypes.TIMESTAMP_WITH_TIMEZONE.value
    BBOX = PostgresDataTypes.FLOAT_ARRAY.value
    GEOMETRY = PostgresDataTypes.POLYGON_4326.value
    FILE_URL = PostgresDataTypes.TEXT.value
    METADATA = PostgresDataTypes.JSONB.value


class SqlAlchemyTypeConfig:
    """Configuration for SQLAlchemy type mappings."""

    def __init__(self, postgres_type: str, sa_type: str, **kwargs: object) -> None:
        """Store both type names and any extra keyword as an attribute.

        Args:
            postgres_type: PostgreSQL type name.
            sa_type: SQLAlchemy type name.
            **kwargs: Extra type options (``geometry_type``, ``srid``, …).
        """
        self.postgres_type = postgres_type
        self.sa_type = sa_type
        for key, value in kwargs.items():
            setattr(self, key, value)

    def to_dict(self) -> dict[str, object]:
        """Convert to dictionary representation."""
        return {
            "postgres_type": self.postgres_type,
            "sa_type": self.sa_type,
            **{
                k: v
                for k, v in self.__dict__.items()
                if k not in ("postgres_type", "sa_type")
            },
        }


class SqlAlchemyTypes(Enum):
    """SQLAlchemy type mappings."""

    TEXT_PRIMARY_KEY = SqlAlchemyTypeConfig(
        postgres_type=PostgresDataTypes.TEXT_PRIMARY_KEY.value,
        sa_type="Text",
        primary_key=True,
    )
    TEXT = SqlAlchemyTypeConfig(
        postgres_type=PostgresDataTypes.TEXT.value,
        sa_type="Text",
    )
    TIMESTAMP_WITH_TIMEZONE = SqlAlchemyTypeConfig(
        postgres_type=PostgresDataTypes.TIMESTAMP_WITH_TIMEZONE.value,
        sa_type="TIMESTAMP",
        timezone=True,
    )
    JSONB = SqlAlchemyTypeConfig(
        postgres_type=PostgresDataTypes.JSONB.value,
        sa_type="JSONB",
    )
    FLOAT_ARRAY = SqlAlchemyTypeConfig(
        postgres_type=PostgresDataTypes.FLOAT_ARRAY.value,
        sa_type="ARRAY",
        item_type="Float",
    )
    POLYGON_4326 = SqlAlchemyTypeConfig(
        postgres_type=PostgresDataTypes.POLYGON_4326.value,
        sa_type="Geometry",
        geometry_type="POLYGON",
        srid=4326,
    )


class VectorSqlTypes(Enum):
    """PostgreSQL types of the attribute columns of vector tables.

    Each member is the type a pandas column of one inferred kind gets. The
    choice follows pandas' own ``SQLTable._sqlalchemy_type``, so the tables are
    the ones ``to_postgis``/``to_sql`` would create on their own;
    ``test_postgres_dtypes_match_pandas_defaults`` fails when the two drift.
    """

    TIMESTAMP_WITH_TIMEZONE = SqlAlchemyTypeConfig(
        postgres_type="timestamp with time zone", sa_type="TIMESTAMP", timezone=True
    )
    TIMESTAMP = SqlAlchemyTypeConfig(
        postgres_type="timestamp without time zone", sa_type="DateTime"
    )
    SMALLINT = SqlAlchemyTypeConfig(postgres_type="smallint", sa_type="SmallInteger")
    INTEGER = SqlAlchemyTypeConfig(postgres_type="integer", sa_type="Integer")
    BIGINT = SqlAlchemyTypeConfig(postgres_type="bigint", sa_type="BigInteger")
    REAL = SqlAlchemyTypeConfig(postgres_type="real", sa_type="Float", precision=23)
    DOUBLE_PRECISION = SqlAlchemyTypeConfig(
        postgres_type="double precision", sa_type="Float", precision=53
    )
    BOOLEAN = SqlAlchemyTypeConfig(postgres_type="boolean", sa_type="Boolean")
    DATE = SqlAlchemyTypeConfig(postgres_type="date", sa_type="Date")
    TIME = SqlAlchemyTypeConfig(postgres_type="time", sa_type="Time")
    TEXT = SqlAlchemyTypeConfig(postgres_type="text", sa_type="Text")


VECTOR_DATETIME_KINDS: frozenset[str] = frozenset({"datetime64", "datetime"})

# Keyed by (pandas.api.types.infer_dtype kind, dtype name); a None dtype name
# matches every width of that kind. A kind missing here is stored as TEXT.
# Floating keys are only "float32" or None: TypeMapper._vector_sql_type sends
# every other float dtype (nullable Float32 included) to None, as pandas does.
VECTOR_SQL_TYPE_BY_KIND: dict[tuple[str, str | None], VectorSqlTypes] = {
    ("timedelta64", None): VectorSqlTypes.BIGINT,
    ("floating", "float32"): VectorSqlTypes.REAL,
    ("floating", None): VectorSqlTypes.DOUBLE_PRECISION,
    ("integer", "int8"): VectorSqlTypes.SMALLINT,
    ("integer", "uint8"): VectorSqlTypes.SMALLINT,
    ("integer", "int16"): VectorSqlTypes.SMALLINT,
    ("integer", "uint16"): VectorSqlTypes.INTEGER,
    ("integer", "int32"): VectorSqlTypes.INTEGER,
    ("integer", None): VectorSqlTypes.BIGINT,
    ("boolean", None): VectorSqlTypes.BOOLEAN,
    ("date", None): VectorSqlTypes.DATE,
    ("time", None): VectorSqlTypes.TIME,
}

UNSUPPORTED_VECTOR_KINDS: dict[tuple[str, str | None], str] = {
    ("integer", "uint64"): "Unsigned 64 bit integer datatype is not supported",
    ("complex", None): "Complex datatypes not supported",
}

# ---------------------------------------------------------------
# STAC templates
# ---------------------------------------------------------------
STAC_ITEM_TEMPLATE = {
    "type": "Feature",
    "stac_version": "1.1.0",
    "stac_extensions": [],
    "id": None,
    "geometry": None,
    "bbox": None,
    "properties": {
        "datetime": None,
        "created": None,
        "updated": None,
        "title": None,
        "source": None,
    },
    "links": [],
    "assets": {},
    "collection": None,
}


STAC_COLLECTION_TEMPLATE = {
    "id": None,
    "description": "No description provided for this collection.",
    "extent": {
        "spatial": {
            "bbox": [[-180.0, -90.0, 180.0, 90.0]],
        },
        "temporal": {
            "interval": [[None, None]],
        },
    },
    "title": None,
    "license": "other",
}


# ---------------------------------------------------------------
# Constants and defaults
# ---------------------------------------------------------------


class NamingPatterns(Enum):
    """Naming convention patterns."""

    PATTERN_GDF_NAME = r"[^0-9a-zA-Z_]+"
    PATTERN_RASTER_NAME = r"[^0-9a-zA-Z_]+"  # noqa: PIE796 - alias, same rule as tables
    VALID_PG_IDENTIFIER = r"^[A-Za-z_][A-Za-z0-9_]*$"


class DatePatterns(Enum):
    """Date patterns searched in raster file names, most precise first."""

    PATTERNS = (
        re.compile(r"(?P<ymdhms>\d{8}[_T-]?\d{6})"),
        re.compile(r"(?P<ymd>\d{8})"),
    )
    YEAR_PATTERN = re.compile(r"(?P<year>(19|20)\d{2})(?!\d)")


class DefaultMetadata(Enum):
    """Default metadata values."""

    SOURCE = "unknown"
    DESCRIPTION = "No description provided"
    DATETIME = "1970-01-01T00:00:00Z"

    @classmethod
    def get_defaults(cls) -> dict[str, str]:
        """Get default metadata as a dictionary."""
        return {
            "source": cls.SOURCE.value,
            "description": cls.DESCRIPTION.value,
        }

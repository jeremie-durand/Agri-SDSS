"""PostGIS access: connection, gid handling, type mapping, DDL and inserts."""

import contextlib
import json
import re
from collections.abc import Mapping
from types import TracebackType
from typing import Self

import geopandas as gpd
import pandas as pd
import sqlalchemy
import structlog
from geoalchemy2 import Geometry
from geopandas.array import GeometryDtype
from pydantic import BaseModel
from shapely.geometry import box
from sqlalchemy.dialects.postgresql import JSONB

from gis_pipeline.core.config import Config
from gis_pipeline.core.logging_setup import handle_error
from gis_pipeline.services.mapping import (
    UNSUPPORTED_VECTOR_KINDS,
    VECTOR_DATETIME_KINDS,
    VECTOR_SQL_TYPE_BY_KIND,
    NamingPatterns,
    RasterStacColumns,
    SqlAlchemyTypes,
    VectorSqlTypes,
)

logger = structlog.get_logger()

SqlAlchemyType = sqlalchemy.types.TypeEngine | type[sqlalchemy.types.TypeEngine]


class ConnectionManager:
    """Owns the SQLAlchemy engine and validates PostGIS startup conditions."""

    def __init__(
        self,
        user: str = Config.POSTGRES_USER,
        password: str = Config.POSTGRES_PASSWORD,
        host: str = Config.POSTGRES_HOST,
        port: int = Config.POSTGRES_PORT,
        db: str = Config.POSTGRES_DB,
        engine: sqlalchemy.engine.Engine | None = None,
    ) -> None:
        """Connect, or reuse ``engine``, then check PostGIS and the name limit.

        Args:
            user: Database username.
            password: Database password.
            host: Database host.
            port: Database port.
            db: Database name.
            engine: Existing engine; the connection parameters are then ignored.

        Raises:
            RuntimeError: If the connection fails or PostGIS is not enabled.
            ValueError: If ``POSTGRES_MAX_NAME_LENGTH`` is out of range.
        """
        if engine is not None:
            self.engine = engine
            logger.info("postgis_engine_reused")
        else:
            try:
                self.engine = sqlalchemy.create_engine(
                    f"postgresql+psycopg://{user}:{password}@{host}:{port}/{db}"
                )
                logger.info("postgis_connected", database=db)
            except Exception:  # noqa: BLE001 - re-raised as RuntimeError
                error_msg = f"Error connecting to PostGIS database '{db}'"
                handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

        # Store connection info for reference
        self.connection_info = {
            "host": host,
            "port": port,
            "database": db,
            "user": user,
        }

        self._check_postgis_extension()
        self._check_postgis_variables()

    def _check_postgis_extension(self) -> None:
        """Check if PostGIS extension is enabled in the database."""
        try:
            with self.engine.connect() as conn:
                result = conn.execute(
                    sqlalchemy.text(
                        "SELECT extname FROM pg_extension WHERE extname = 'postgis';"
                    )
                )
                if result.fetchone() is None:
                    error_msg = "PostGIS extension is not enabled in the database"
                    handle_error(
                        logger=logger, error_msg=error_msg, exc_class=RuntimeError
                    )
                else:
                    logger.info("postgis_extension_enabled")
        except RuntimeError:
            raise
        except Exception:  # noqa: BLE001 - re-raised as RuntimeError
            error_msg = "Error checking PostGIS extension"
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

    def _check_postgis_variables(self) -> None:
        """Check if PostGIS-related configuration variables are valid."""
        if Config.POSTGRES_MAX_NAME_LENGTH < 7:
            error_msg = "POSTGRES_MAX_NAME_LENGTH must be greater than or equal to 7"
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)
        if Config.POSTGRES_MAX_NAME_LENGTH >= 63:
            error_msg = "POSTGRES_MAX_NAME_LENGTH must be less than 63"
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)
        logger.info("postgis_config_valid")

    def close(self) -> None:
        """Close the database connection."""
        self.engine.dispose()
        logger.info("postgis_connection_closed")

    def __enter__(self) -> Self:
        """Support for context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Context manager exit."""
        self.close()


class GIDValidator:
    """Validates and repairs the gid column in GeoDataFrames."""

    @staticmethod
    def _repair_null_gids(gid_numeric: pd.Series) -> pd.Series:
        """Replace null entries in a numeric GID series with conflict-free integers.

        Args:
            gid_numeric: Numeric series that may contain NaN for invalid entries.

        Returns:
            Series with nulls replaced by unique int64 values not already present.
        """
        # Collect the set of already-valid integer IDs to avoid conflicts
        valid_ids: set[int] = set(gid_numeric.dropna().astype("int64").tolist())
        # Start new IDs above the current maximum (or from 1 if all are null)
        next_id = int(gid_numeric.max()) + 1 if valid_ids else 1
        new_gids = gid_numeric.copy()
        for idx in gid_numeric[gid_numeric.isnull()].index:
            while next_id in valid_ids:
                next_id += 1
            new_gids.at[idx] = float(next_id)
            valid_ids.add(next_id)
            next_id += 1
        return new_gids.astype("int64")

    @staticmethod
    def _check_gid_integers(gid_series: pd.Series) -> None:
        """Raise unless every gid is a non-negative integer; whole floats pass.

        Args:
            gid_series: The gid column, already checked for nulls and duplicates.

        Raises:
            ValueError: If a gid cannot be converted to an integer. A fractional
                or negative gid raises inside the conversion check, so its message
                is wrapped in the conversion error message.
        """
        try:
            gid_as_int = pd.to_numeric(gid_series, errors="raise")
            # Whole floats (1.0, 2.0) are accepted as integers.
            if (
                not pd.api.types.is_integer_dtype(gid_as_int)
                and not (gid_as_int == gid_as_int.astype(int)).all()
            ):
                error_msg = "GID column contains non-integer values. All GID values must be integers."
                handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

            if (gid_as_int < 0).any():
                error_msg = "GID column contains negative values. All GID values must be positive integers."
                handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)
        except (ValueError, TypeError) as e:
            error_msg = f"GID column contains invalid values that cannot be converted to integers: {e}"
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

    @staticmethod
    def _validate_gid_column(gdf: gpd.GeoDataFrame) -> None:
        """Validate that the gid column contains unique, valid integer values.

        Args:
            gdf: GeoDataFrame to validate.

        Raises:
            ValueError: If gid column is missing, has duplicates, null values, or non-integer values.
        """
        if "gid" not in gdf.columns:
            error_msg = "GID column is missing from GeoDataFrame. Ensure _ensure_gid_column() is called before validation."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        gid_series = gdf["gid"]

        # Check for null values
        if gid_series.isnull().any():
            null_count = gid_series.isnull().sum()
            error_msg = f"GID column contains {null_count} null value(s). All GID values must be non-null."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        # Check for duplicates
        duplicates = gid_series[gid_series.duplicated()]
        if not duplicates.empty:
            dup_values = duplicates.unique().tolist()[:10]
            dup_values_str = ", ".join(
                map(str, dup_values)
            )  # Convert to string for logging
            error_msg = f"GID column contains duplicate values: {dup_values_str}... ({len(duplicates)} total duplicates)"
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        GIDValidator._check_gid_integers(gid_series)

        logger.info("gid_validated", count=len(gdf))

    @staticmethod
    def _gid_from_existing_column(gdf: gpd.GeoDataFrame) -> None:
        """Cast an existing gid column to int64 in place, repairing invalid entries.

        Invalid entries get unique ids above the valid ones. When the column
        cannot be used at all, it is replaced by 1..n.

        Args:
            gdf: GeoDataFrame with a gid column, modified in place.
        """
        try:
            gid_numeric = pd.to_numeric(gdf["gid"], errors="coerce")
            if gid_numeric.isnull().any():
                null_count = int(gid_numeric.isnull().sum())
                logger.warning("gid_invalid_values_repairing", count=null_count)
                gdf["gid"] = GIDValidator._repair_null_gids(gid_numeric)
                logger.info("gid_repaired", count=null_count)
            else:
                gdf["gid"] = gid_numeric.astype("int64")
                logger.info("gid_from_source_column")
        except Exception as e:  # noqa: BLE001 - falls back to a generated gid
            logger.warning("gid_conversion_failed", error=str(e))
            gdf["gid"] = range(1, len(gdf) + 1)

    @staticmethod
    def _gid_from_index_or_sequence(gdf: gpd.GeoDataFrame) -> None:
        """Add a gid column in place from the RangeIndex, else as 1..n.

        A 0-based RangeIndex is shifted to start at 1; one starting higher is
        used unchanged.

        Args:
            gdf: GeoDataFrame without a gid column, modified in place.
        """
        if isinstance(gdf.index, pd.RangeIndex) and gdf.index.start >= 0:
            shifted = gdf.index.start == 0
            logger.info("gid_from_index", index_start=gdf.index.start, shifted=shifted)
            gdf["gid"] = gdf.index + 1 if shifted else gdf.index
        else:
            logger.info("gid_generated")
            gdf["gid"] = range(1, len(gdf) + 1)

    @staticmethod
    def _ensure_gid_column(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        """Ensure GeoDataFrame has a valid gid column.

        Priority order for GID source:
        1. Existing 'gid' column (after column renaming)
        2. DataFrame index if it's a valid integer sequence
        3. Generate sequential integers starting from 1

        Args:
            gdf: GeoDataFrame to process.

        Returns:
            GeoDataFrame with valid gid column.
        """
        if "gid" in gdf.columns:
            GIDValidator._gid_from_existing_column(gdf)
        else:
            GIDValidator._gid_from_index_or_sequence(gdf)

        GIDValidator._validate_gid_column(gdf)

        return gdf


class TypeMapper:
    """Converts between Postgres and SQLAlchemy type representations."""

    @staticmethod
    def _create_sqlalchemy_column(
        col_name: str, sa_config: dict | object
    ) -> sqlalchemy.Column:
        """Create a SQLAlchemy column from a type configuration.

        Args:
            col_name: Name of the column.
            sa_config: Configuration dict or SqlAlchemyTypeConfig object.

        Returns:
            A SQLAlchemy Column instance.

        Raises:
            ValueError: If the SQLAlchemy type is not supported.
        """
        if hasattr(sa_config, "to_dict"):
            config_dict = sa_config.to_dict()
        elif isinstance(sa_config, dict):
            config_dict = sa_config
        else:
            raise ValueError(f"Invalid config type: {type(sa_config)}")

        column_type = TypeMapper._resolve_sqlalchemy_type(config_dict)

        # Build column kwargs
        column_kwargs = {}
        if "primary_key" in config_dict:
            column_kwargs["primary_key"] = True
            # For primary keys, use explicit autoincrement value from config if present,
            # otherwise default to False to preserve user-provided IDs (e.g. gid).
            column_kwargs["autoincrement"] = config_dict.get("autoincrement", False)
        elif "autoincrement" in config_dict:
            column_kwargs["autoincrement"] = config_dict["autoincrement"]

        return sqlalchemy.Column(col_name, column_type, **column_kwargs)

    @staticmethod
    def _resolve_sqlalchemy_type(config_dict: dict) -> SqlAlchemyType:
        """Return the SQLAlchemy type a column configuration names.

        Args:
            config_dict: Column configuration with an ``sa_type`` key and the
                options that type takes (``timezone``, ``precision``, …).

        Returns:
            A SQLAlchemy type class or instance.

        Raises:
            ValueError: If ``sa_type`` is missing or not supported.
        """
        col_type = config_dict.get("sa_type")

        if col_type is None:
            raise ValueError(
                f"Missing 'sa_type' in column configuration: {config_dict}"
            )

        type_handlers = {
            "SmallInteger": lambda cfg: sqlalchemy.SmallInteger,
            "Integer": lambda cfg: sqlalchemy.Integer,
            "BigInteger": lambda cfg: sqlalchemy.BigInteger,
            "Float": lambda cfg: sqlalchemy.Float(precision=cfg["precision"]),
            "Boolean": lambda cfg: sqlalchemy.Boolean,
            "Date": lambda cfg: sqlalchemy.Date,
            "Time": lambda cfg: sqlalchemy.Time,
            "DateTime": lambda cfg: sqlalchemy.DateTime,
            "Text": lambda cfg: sqlalchemy.Text,
            "TIMESTAMP": lambda cfg: sqlalchemy.TIMESTAMP(
                timezone=cfg.get("timezone", True)
            ),
            "JSONB": lambda cfg: JSONB,
            "ARRAY": lambda cfg: sqlalchemy.ARRAY(
                getattr(sqlalchemy, cfg["item_type"])
            ),
            "Geometry": lambda cfg: Geometry(
                geometry_type=cfg.get("geometry_type", "GEOMETRY"),
                srid=cfg.get("srid", Config.GLOBAL_CRS),
            ),
        }

        handler = type_handlers.get(col_type)

        if handler is None:
            raise ValueError(f"Unsupported SQLAlchemy type: {col_type}")

        return handler(config_dict)

    @staticmethod
    def _vector_sql_type(series: pd.Series) -> VectorSqlTypes:
        """Pick the VectorSqlTypes member for one pandas column.

        Args:
            series: Column whose values will be written.

        Returns:
            The member declared for the column's inferred kind and width.

        Raises:
            ValueError: For uint64 and complex columns, which pandas refuses too.
        """
        kind = pd.api.types.infer_dtype(series, skipna=True)
        if kind in VECTOR_DATETIME_KINDS:
            try:
                timezone = series.dt.tz
            except AttributeError:
                timezone = getattr(series, "tz", None)
            if timezone is not None:
                return VectorSqlTypes.TIMESTAMP_WITH_TIMEZONE
            return VectorSqlTypes.TIMESTAMP

        width = series.dtype.name.lower()
        if kind == "floating":
            # pandas compares the dtype object: nullable Float32 != "float32".
            width = "float32" if series.dtype == "float32" else None
        elif kind == "timedelta64":
            logger.warning("timedelta_column_stored_as_bigint", column=series.name)
        for key in ((kind, width), (kind, None)):
            if key in UNSUPPORTED_VECTOR_KINDS:
                raise ValueError(UNSUPPORTED_VECTOR_KINDS[key])
            if key in VECTOR_SQL_TYPE_BY_KIND:
                return VECTOR_SQL_TYPE_BY_KIND[key]
        return VectorSqlTypes.TEXT

    @staticmethod
    def postgres_dtypes(df: pd.DataFrame) -> dict[str, SqlAlchemyType]:
        """Build the ``dtype`` argument of to_postgis/to_sql from VectorSqlTypes.

        Geometry-dtype columns are left out: geopandas types the active one,
        and pandas keeps its own default for any other.

        Args:
            df: DataFrame or GeoDataFrame about to be written.

        Returns:
            Column name to SQLAlchemy type, for every non-geometry column.
        """
        return {
            name: TypeMapper._resolve_sqlalchemy_type(
                TypeMapper._vector_sql_type(column).value.to_dict()
            )
            for name, column in df.items()
            if not isinstance(column.dtype, GeometryDtype)
        }

    @staticmethod
    def _convert_pg_mapping_to_sqlalchemy(pg_mapping: dict) -> dict:
        """Convert a Postgres column mapping to a SQLAlchemy column mapping.

        Args:
            pg_mapping: Dictionary mapping column names to Postgres data types.

        Returns:
            Dictionary mapping column names to SQLAlchemy data types/configurations.
        """
        sqlalchemy_mapping = {}

        for col, pg_type in pg_mapping.items():
            found = False

            for member in SqlAlchemyTypes:
                if member.value.postgres_type == pg_type:
                    sqlalchemy_mapping[col] = member.value
                    found = True
                    break

            if not found:
                raise ValueError(f"Unknown Postgres type: {pg_type}")

        return sqlalchemy_mapping


class SchemaBuilder:
    """Handles DDL operations: table creation, schema validation, primary key management."""

    def __init__(self, engine: sqlalchemy.engine.Engine) -> None:
        """Keep the engine the DDL runs on.

        Args:
            engine: SQLAlchemy engine of the target database.
        """
        self.engine = engine

    @staticmethod
    def _validate_and_split_table_name(table_name: str) -> tuple[str, str]:
        """Validate table name and split into schema and table components.

        Validates both schema and table name against PostgreSQL identifier pattern
        to prevent SQL injection attacks.

        Args:
            table_name: Name of the table (optionally schema-qualified, e.g., 'public.my_table').

        Returns:
            Tuple of (schema, table) where schema defaults to 'public' if not specified.

        Raises:
            ValueError: If table name or schema name is invalid.
        """
        # Compile the validation pattern
        compiled_pattern = re.compile(NamingPatterns.VALID_PG_IDENTIFIER.value)

        # Extract schema and table name for individual validation
        schema, table = (
            table_name.split(".", 1) if "." in table_name else ("public", table_name)
        )

        # Validate both schema and table name
        pattern_text = NamingPatterns.VALID_PG_IDENTIFIER.value
        for name, identifier in [("schema", schema), ("table", table)]:
            if not compiled_pattern.match(identifier):
                error_msg = f"Invalid {name} name '{identifier}'. Must match regex {pattern_text}"
                handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        return schema, table

    def _create_table_from_mapping(
        self,
        table_name: str,
        column_mapping: dict[str, str],
        schema: str | None = None,
    ) -> None:
        """Create a PostGIS table based on a provided column mapping.

        Args:
            table_name: Name of the PostGIS table to create.
            column_mapping: Dictionary mapping column names to their SQL types.
            schema: Optional schema name (e.g., "public").
        """
        compiled_pattern = re.compile(NamingPatterns.VALID_PG_IDENTIFIER.value)

        if not compiled_pattern.match(table_name):
            pattern_text = NamingPatterns.VALID_PG_IDENTIFIER.value
            error_msg = (
                f"Invalid table name '{table_name}'. Must match regex {pattern_text}"
            )
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        try:
            metadata = sqlalchemy.MetaData(schema=schema)
            columns = []

            for col_name, col_config in column_mapping.items():
                # Use the dynamic column factory
                column = TypeMapper._create_sqlalchemy_column(col_name, col_config)
                columns.append(column)

            # Create the table
            table = sqlalchemy.Table(table_name, metadata, *columns)
            metadata.create_all(self.engine, tables=[table])

            logger.info("table_created_from_mapping", table=table_name)

        except Exception as exc:  # noqa: BLE001 - re-raised as RuntimeError
            error_msg = f"Error creating table '{table_name}' from mapping: {exc}"
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

    def _add_primary_key_constraint(self, table_name: str) -> None:
        """Add PRIMARY KEY constraint on gid column for a PostGIS table.

        This ensures TiPg can detect gid as the primary key for clean feature IDs.
        The operation is idempotent - existing PRIMARY KEY constraints are dropped first.
        A database error is logged as ``primary_key_failed`` and not raised.

        Args:
            table_name: Name of the table (optionally schema-qualified, e.g., 'public.my_table').
        """
        # Validate table name to prevent SQL injection
        schema, table = SchemaBuilder._validate_and_split_table_name(table_name)

        try:
            qualified_table_sql = (
                f'"{schema}"."{table}"' if "." in table_name else f'"{table}"'
            )
            self._run_primary_key_ddl(qualified_table_sql, f"{table}_pkey", table_name)
        except sqlalchemy.exc.SQLAlchemyError as pk_error:
            logger.warning("primary_key_failed", table=table_name, error=str(pk_error))

    def _run_primary_key_ddl(
        self, qualified_table_sql: str, constraint_name: str, table_name: str
    ) -> None:
        """Drop the PK, set gid NOT NULL and add the PK, in one transaction.

        Args:
            qualified_table_sql: Quoted, validated table name for the DDL.
            constraint_name: Name of the PRIMARY KEY constraint.
            table_name: Table name as given, for the log events.
        """
        # A fresh connection avoids inheriting a failed transaction.
        with self.engine.begin() as conn:
            conn.execute(sqlalchemy.text(f"""
                    ALTER TABLE {qualified_table_sql}
                    DROP CONSTRAINT IF EXISTS "{constraint_name}" CASCADE
                    """))
            # A PRIMARY KEY requires gid to be NOT NULL.
            conn.execute(sqlalchemy.text(f"""
                    ALTER TABLE {qualified_table_sql}
                    ALTER COLUMN gid SET NOT NULL
                    """))
            logger.info("gid_set_not_null", table=table_name)
            conn.execute(sqlalchemy.text(f"""
                    ALTER TABLE {qualified_table_sql}
                    ADD CONSTRAINT "{constraint_name}" PRIMARY KEY (gid)
                    """))
            logger.info(
                "primary_key_added", constraint=constraint_name, table=table_name
            )

    def add_fk_constraints(self, fk_defs: list[dict]) -> None:
        """Add UNIQUE + FK constraints derived from a GeoPackage FK schema.

        For each definition:
        1. Adds a UNIQUE constraint on the referenced column (required by PostgreSQL
           for any FK target that is not a primary key).
        2. Adds the FK constraint itself with NOT VALID so that pre-existing orphaned
           rows in the data do not abort ingestion.

        Both steps are idempotent: duplicate_object errors (pgcode 42710) are silently
        skipped. Other failures are logged as warnings per-constraint so one bad FK
        never blocks the rest.

        Args:
            fk_defs: List of {from_table, from_col, to_table, to_col} dicts, as
                returned by extract_gpkg_fk_schema().
        """
        for fk in fk_defs:
            from_table, from_col = fk["from_table"], fk["from_col"]
            to_table, to_col = fk["to_table"], fk["to_col"]
            if self._add_unique_for_fk(to_table, to_col):
                self._add_fk_not_valid(from_table, from_col, to_table, to_col)

    def _add_unique_for_fk(self, to_table: str, to_col: str) -> bool:
        """Add the UNIQUE constraint an FK needs on its referenced column.

        Args:
            to_table: Referenced table.
            to_col: Referenced column.

        Returns:
            True when the column is unique (added now or already), so the FK can
            follow; False when duplicate data or another error prevents it.
        """
        uq_name = f"uq_{to_table}_{to_col}"[:63]
        try:
            with self.engine.begin() as conn:
                conn.execute(
                    sqlalchemy.text(
                        f'ALTER TABLE "{to_table}" '
                        f'ADD CONSTRAINT "{uq_name}" UNIQUE ("{to_col}")'
                    )
                )
            logger.info("gpkg_fk_unique_added", constraint=uq_name, table=to_table)
        except (
            sqlalchemy.exc.ProgrammingError,
            sqlalchemy.exc.IntegrityError,
        ) as exc:
            pgcode = getattr(exc.orig, "pgcode", None)
            if pgcode == "42710":
                logger.debug("gpkg_fk_unique_already_exists", constraint=uq_name)
            elif pgcode == "23505":
                logger.warning(
                    "gpkg_fk_unique_skipped_duplicate_data",
                    constraint=uq_name,
                    table=to_table,
                )
                return False
            else:
                logger.warning(
                    "gpkg_fk_unique_failed",
                    constraint=uq_name,
                    table=to_table,
                    error=str(exc),
                )
                return False
        return True

    def _add_fk_not_valid(
        self, from_table: str, from_col: str, to_table: str, to_col: str
    ) -> None:
        """Add one FK constraint NOT VALID, so orphaned rows do not abort ingestion.

        Args:
            from_table: Referencing table.
            from_col: Referencing column.
            to_table: Referenced table.
            to_col: Referenced column, already unique.
        """
        fk_name = f"fk_{from_table}_{from_col}"[:63]
        try:
            with self.engine.begin() as conn:
                conn.execute(
                    sqlalchemy.text(
                        f'ALTER TABLE "{from_table}" '
                        f'ADD CONSTRAINT "{fk_name}" '
                        f'FOREIGN KEY ("{from_col}") '
                        f'REFERENCES "{to_table}" ("{to_col}") '
                        f"NOT VALID"
                    )
                )
            logger.info("gpkg_fk_constraint_added", constraint=fk_name)
        except sqlalchemy.exc.ProgrammingError as exc:
            if getattr(exc.orig, "pgcode", None) == "42710":
                logger.debug("gpkg_fk_already_exists", constraint=fk_name)
            else:
                logger.warning(
                    "gpkg_fk_constraint_failed",
                    constraint=fk_name,
                    from_table=from_table,
                    error=str(exc),
                )


class DataInserter:
    """Handles data insertion and retrieval for PostGIS tables."""

    def __init__(self, engine: sqlalchemy.engine.Engine) -> None:
        """Keep the engine the inserts run on.

        Args:
            engine: SQLAlchemy engine of the target database.
        """
        self.engine = engine

    def _drop_incoming_fk_constraints(self, table_name: str) -> None:
        """Drop FK constraints on child tables that reference this table.

        Called before DROP TABLE (if_exists="replace") to prevent
        DependentObjectsStillExist errors on pipeline re-runs.
        """
        try:
            qualified = f"public.{table_name}"
            with self.engine.begin() as conn:
                rows = conn.execute(
                    sqlalchemy.text("""
                        SELECT c.conname,
                               quote_ident(n.nspname) || '.' || quote_ident(r.relname)
                                 AS child_table_quoted
                        FROM pg_constraint c
                        JOIN pg_class r ON r.oid = c.conrelid
                        JOIN pg_namespace n ON n.oid = r.relnamespace
                        WHERE c.confrelid = to_regclass(:qualified)
                          AND c.contype = 'f'
                    """),
                    {"qualified": qualified},
                ).fetchall()
            for conname, child_table_quoted in rows:
                with self.engine.begin() as conn:
                    conn.execute(
                        sqlalchemy.text(
                            f"ALTER TABLE {child_table_quoted}"
                            f' DROP CONSTRAINT IF EXISTS "{conname}"'
                        )
                    )
                logger.debug(
                    "fk_dropped_before_replace",
                    constraint=conname,
                    child_table=child_table_quoted,
                    target_table=table_name,
                )
        except Exception as exc:  # noqa: BLE001 - best effort before a replace
            logger.warning(
                "fk_drop_before_replace_failed", table=table_name, error=str(exc)
            )

    def _insert_geodataframe(
        self, gdf: gpd.GeoDataFrame, table_name: str, override_method: str
    ) -> None:
        """Insert a GeoDataFrame into PostGIS.

        Args:
            gdf: GeoDataFrame to insert (must have valid gid column).
            table_name: Name of the table in PostGIS.
            override_method: 'replace', 'append', or 'fail' behavior if table exists.

        Note:
            This method expects gdf to already have a valid gid column.
            Use insert_table_data() for automatic gid handling.
        """
        if override_method == "replace":
            self._drop_incoming_fk_constraints(table_name)

        if gdf.crs is None:
            self._insert_without_crs(gdf, table_name, override_method)
            return

        if gdf.empty:
            logger.warning("empty_geodataframe", table=table_name)

        logger.info("postgis_insert_started", table=table_name, count=len(gdf))
        gdf.to_postgis(
            name=table_name,
            con=self.engine,
            if_exists=override_method,
            index=False,  # Explicitly use gid column, not DataFrame index
            chunksize=5000,
            dtype=TypeMapper.postgres_dtypes(gdf),
        )
        logger.info("geodataframe_inserted", table=table_name)

    def _insert_without_crs(
        self, gdf: gpd.GeoDataFrame, table_name: str, override_method: str
    ) -> None:
        """Insert a GeoDataFrame that has no CRS as a DataFrame with WKT geometry.

        Args:
            gdf: GeoDataFrame without a CRS; left unmodified.
            table_name: Name of the table in PostGIS.
            override_method: 'replace', 'append', or 'fail' behavior if table exists.
        """
        logger.warning("geodataframe_without_crs_fallback", table=table_name)
        df = gdf.copy()
        df["geometry"] = df["geometry"].apply(
            lambda geom: geom.wkt if geom is not None else None
        )
        df.to_sql(
            name=table_name,
            con=self.engine,
            if_exists=override_method,
            index=False,
            dtype=TypeMapper.postgres_dtypes(df),
        )
        logger.info("fallback_dataframe_inserted", table=table_name)

    def _insert_dataframe(
        self, df: pd.DataFrame, table_name: str, override_method: str
    ) -> None:
        """Insert a DataFrame into PostGIS.

        Args:
            df: DataFrame to insert.
            table_name: Name of the table in PostGIS.
            override_method: 'replace', 'append', or 'fail' behavior if table exists.
        """
        if override_method == "replace":
            self._drop_incoming_fk_constraints(table_name)

        if df.empty:
            logger.warning("empty_dataframe", table=table_name)

        df.to_sql(
            name=table_name,
            con=self.engine,
            schema="public",
            if_exists=override_method,
            index=False,
            dtype=TypeMapper.postgres_dtypes(df),
        )
        logger.info("dataframe_inserted", table=table_name)

    @staticmethod
    def _normalize_cog_metadata(metadata: object) -> dict:
        """Coerce metadata to a plain dict with normalized bbox and id types.

        Args:
            metadata: Raw metadata — BaseModel, Mapping, or attribute-bearing object.

        Returns:
            dict: Normalized metadata dict.
        """
        if isinstance(metadata, BaseModel):
            metadata = (
                metadata.model_dump()
                if hasattr(metadata, "model_dump")
                else metadata.dict()
            )
        elif not isinstance(metadata, Mapping):
            # Left as-is when vars() fails; the checks that follow then raise.
            with contextlib.suppress(TypeError):
                metadata = vars(metadata)

        # Coerce bbox to a list of floats if present (e.g. tuple, numpy types)
        if "bbox" in metadata and isinstance(metadata["bbox"], (list, tuple)):
            # Kept as-is when a value is not numeric; the validation then raises.
            with contextlib.suppress(Exception):
                metadata["bbox"] = [float(x) for x in metadata["bbox"]]

        # Ensure id exists as a primitive
        if "id" in metadata and not isinstance(metadata["id"], (str, int)):
            metadata["id"] = str(metadata["id"])

        return metadata

    @staticmethod
    def _validate_cog_metadata(metadata: dict) -> None:
        """Check that all required COG metadata fields are present and valid.

        Args:
            metadata: Normalized metadata dict.

        Raises:
            ValueError: If a required field is missing or bbox has wrong shape.
        """
        essential_fields = ["id", "bbox", "file_url"]
        for field in essential_fields:
            if field not in metadata:
                error_msg = f"Missing required field '{field}' in metadata"
                handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        # Verify bbox format
        if (
            not isinstance(metadata["bbox"], (list, tuple))
            or len(metadata["bbox"]) != 4
        ):
            error_msg = (
                "bbox must be a list/tuple of 4 coordinates [minx, miny, maxx, maxy]"
            )
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)


class PostGISManager:
    """Manager class for PostGIS database operations."""

    def __init__(
        self,
        user: str = Config.POSTGRES_USER,
        password: str = Config.POSTGRES_PASSWORD,
        host: str = Config.POSTGRES_HOST,
        port: int = Config.POSTGRES_PORT,
        db: str = Config.POSTGRES_DB,
        engine: sqlalchemy.engine.Engine | None = None,
    ) -> None:
        """Initialize PostGIS manager with database connection.

        Args:
            user: Database username.
            password: Database password.
            host: Database host.
            port: Database port.
            db: Database name.
            engine: Optional existing SQLAlchemy engine. If provided, connection params are ignored.
        """
        self._conn = ConnectionManager(user, password, host, port, db, engine)
        self.engine = self._conn.engine
        self.connection_info = self._conn.connection_info
        self._schema = SchemaBuilder(self.engine)
        self._inserter = DataInserter(self.engine)

    def close(self) -> None:
        """Close the database connection."""
        self._conn.close()

    def __enter__(self) -> Self:
        """Support for context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Context manager exit."""
        self.close()

    # --- Shims: delegate to helper classes, preserve patch.object compatibility ---

    def _ensure_gid_column(self, gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        return GIDValidator._ensure_gid_column(gdf)

    def _convert_pg_mapping_to_sqlalchemy(self, pg_mapping: dict) -> dict:
        return TypeMapper._convert_pg_mapping_to_sqlalchemy(pg_mapping)

    def _create_table_from_mapping(
        self,
        table_name: str,
        column_mapping: dict[str, str],
        schema: str | None = None,
    ) -> None:
        return self._schema._create_table_from_mapping(
            table_name, column_mapping, schema
        )

    @staticmethod
    def _validate_and_split_table_name(table_name: str) -> tuple[str, str]:
        return SchemaBuilder._validate_and_split_table_name(table_name)

    def _add_primary_key_constraint(self, table_name: str) -> None:
        return self._schema._add_primary_key_constraint(table_name)

    def apply_foreign_keys(self, fk_defs: list[dict]) -> None:
        """Apply FK constraints extracted from a GeoPackage to PostgreSQL tables.

        Args:
            fk_defs: List of {from_table, from_col, to_table, to_col} dicts,
                as returned by extract_gpkg_fk_schema().
        """
        self._schema.add_fk_constraints(fk_defs)

    def has_table(self, table_name: str) -> bool:
        """Return True if table_name exists in the connected database."""
        return sqlalchemy.inspect(self.engine).has_table(table_name)

    def stamp_gee_flags(self, table_name: str, gid_to_field_id: dict[int, int]) -> None:
        """Stamp gee_field_id and has_gee_data on every row of table_name.

        Idempotent: safe to call on every pipeline run. Runs ADD COLUMN + one
        UPDATE in a single transaction. Rows whose gid is not in
        gid_to_field_id get gee_field_id = NULL and has_gee_data = FALSE, so an
        empty mapping clears every stale flag.

        Args:
            table_name: Target PostGIS table (e.g. 'som_field_boundaries').
            gid_to_field_id: gid -> GEE FIELD_ID for the fields with GEE data.
        """
        try:
            with self.engine.begin() as conn:
                conn.execute(
                    sqlalchemy.text(
                        f'ALTER TABLE "{table_name}" '
                        "ADD COLUMN IF NOT EXISTS has_gee_data BOOLEAN DEFAULT FALSE, "
                        "ADD COLUMN IF NOT EXISTS gee_field_id INTEGER"
                    )
                )
                conn.execute(
                    sqlalchemy.text(
                        f'UPDATE "{table_name}" AS t '
                        "SET gee_field_id = m.field_id, "
                        "has_gee_data = (m.field_id IS NOT NULL) "
                        f'FROM "{table_name}" AS s '
                        "LEFT JOIN unnest(CAST(:gids AS integer[]), "
                        "CAST(:field_ids AS integer[])) AS m(gid, field_id) "
                        "ON m.gid = s.gid "
                        "WHERE t.gid = s.gid"
                    ),
                    {
                        "gids": list(gid_to_field_id),
                        "field_ids": list(gid_to_field_id.values()),
                    },
                )
            logger.info(
                "gee_flags_stamped", table=table_name, flagged=len(gid_to_field_id)
            )
        except sqlalchemy.exc.SQLAlchemyError as exc:
            logger.error("gee_flags_stamp_failed", table=table_name, error=str(exc))
            raise RuntimeError(f"Failed to stamp GEE flags on '{table_name}'") from exc

    def _insert_geodataframe(
        self, gdf: gpd.GeoDataFrame, table_name: str, override_method: str
    ) -> None:
        return self._inserter._insert_geodataframe(gdf, table_name, override_method)

    def _insert_dataframe(
        self, df: pd.DataFrame, table_name: str, override_method: str
    ) -> None:
        return self._inserter._insert_dataframe(df, table_name, override_method)

    @staticmethod
    def _normalize_cog_metadata(metadata: object) -> dict:
        return DataInserter._normalize_cog_metadata(metadata)

    @staticmethod
    def _validate_cog_metadata(metadata: dict) -> None:
        return DataInserter._validate_cog_metadata(metadata)

    def _ensure_cog_table(self, table_name: str) -> None:
        if not sqlalchemy.inspect(self.engine).has_table(table_name, schema="public"):
            logger.info("cog_table_missing", table=table_name)
            self._create_table_from_mapping(
                table_name=table_name,
                column_mapping=self._convert_pg_mapping_to_sqlalchemy(
                    {col.name.lower(): col.value for col in RasterStacColumns}
                ),
                schema="public",
            )

    # --- Public API ---

    def insert_table_data(
        self,
        gdf: pd.DataFrame,
        table_name: str,
        override_method: str = "replace",
        gid_offset: int = 0,
    ) -> None:
        """Insert a GeoDataFrame or DataFrame into PostGIS.

        Args:
            gdf: GeoDataFrame or DataFrame to insert.
            table_name: Name of the table in PostGIS.
            override_method: 'replace', 'append', or 'fail' behavior if table exists.
            gid_offset: Value added to each generated GID. Used for chunked ingestion to
                keep GIDs globally unique across chunks (chunk N uses offset = N * CHUNK_SIZE).

        Notes:
            - If the table does not exist, it will be created based on the GeoDataFrame/DataFrame schema.
            - For GeoDataFrames without a defined CRS, a warning is logged and data is inserted as a regular DataFrame with WKT geometries.
            - Function handles GeoDataFrames first and falls back to DataFrames.
        """
        with structlog.contextvars.bound_contextvars(table=table_name):
            if not isinstance(gdf, pd.DataFrame):
                error_msg = (
                    f"Input must be a GeoDataFrame or DataFrame, got {type(gdf)}"
                )
                handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

            try:
                self._write_table(gdf, table_name, override_method, gid_offset)
            except Exception as e:  # noqa: BLE001 - engine reset, then re-raised
                self._reset_engine_after_error()
                error_msg = f"Error inserting GeoDataFrame/DataFrame into PostGIS: {e}"
                handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

    def _write_table(
        self,
        gdf: pd.DataFrame,
        table_name: str,
        override_method: str,
        gid_offset: int,
    ) -> None:
        """Write a frame to PostGIS; a GeoDataFrame gets its gid, then a PRIMARY KEY.

        The gid offset is applied in place on ``gdf``: the GeoParquet export
        reads the same frame afterwards and must see the offset gids.

        Args:
            gdf: GeoDataFrame or DataFrame to insert.
            table_name: Name of the table in PostGIS.
            override_method: 'replace', 'append', or 'fail' behavior if table exists.
            gid_offset: Value added to each gid of a GeoDataFrame.
        """
        if not isinstance(gdf, gpd.GeoDataFrame):
            self._insert_dataframe(gdf, table_name, override_method)
            return

        gdf_with_gid = self._ensure_gid_column(gdf)
        if gid_offset > 0:
            gdf_with_gid["gid"] = gdf_with_gid["gid"] + gid_offset
        self._insert_geodataframe(gdf_with_gid, table_name, override_method)
        # TiPg detects gid as the primary key only through this constraint.
        self._add_primary_key_constraint(table_name)

    def _reset_engine_after_error(self) -> None:
        """Dispose the engine, so no later statement reuses a failed transaction."""
        try:
            self.engine.dispose()
        # Cleanup after an earlier error.
        except Exception as dispose_exc:  # noqa: BLE001
            logger.warning("engine_dispose_failed", error=str(dispose_exc))

    def insert_cog_metadata(self, metadata: dict, table_name: str) -> None:
        """Insert COG metadata into a PostGIS table.

        Args:
            metadata: Dictionary containing COG metadata.
            table_name: Name of the PostGIS table to insert into.
        """
        # Validate table name to prevent SQL injection
        schema, table = self._validate_and_split_table_name(table_name)

        # Build qualified table name for SQL statements
        qualified_table_sql = (
            f'"{schema}"."{table}"' if "." in table_name else f'"{table}"'
        )

        try:
            metadata = self._normalize_cog_metadata(metadata)
            self._ensure_cog_table(table_name)
            self._validate_cog_metadata(metadata)

            self._upsert_cog_row(qualified_table_sql, metadata)
            logger.info("cog_metadata_inserted", table=table_name)

        except ValueError:
            raise
        except Exception:  # noqa: BLE001 - re-raised as RuntimeError
            error_msg = "Error inserting COG metadata into PostGIS"
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

    def _upsert_cog_row(self, qualified_table_sql: str, metadata: dict) -> None:
        """Insert one COG row, or update the row with the same gid.

        Args:
            qualified_table_sql: Quoted, validated table name.
            metadata: Normalized and validated COG metadata.
        """
        datetime = metadata.get("datetime", Config.DEFAULT_DATETIME)

        with self.engine.begin() as conn:
            insert_stmt = sqlalchemy.text(f"""
                INSERT INTO {qualified_table_sql} (gid, datetime, bbox, geometry, file_url, metadata)
                VALUES (:gid, :datetime, :bbox, ST_GeomFromText(:geometry, 4326), :file_url, :metadata)
                ON CONFLICT (gid) DO UPDATE
                SET datetime = EXCLUDED.datetime,
                    bbox = EXCLUDED.bbox,
                    geometry = EXCLUDED.geometry,
                    file_url = EXCLUDED.file_url,
                    metadata = EXCLUDED.metadata;
                """)
            conn.execute(
                insert_stmt,
                {
                    "gid": metadata["id"],
                    "datetime": datetime,
                    "bbox": metadata["bbox"],
                    "geometry": box(*metadata["bbox"]).wkt,
                    "file_url": metadata.get("file_url", ""),
                    "metadata": json.dumps(metadata.get("metadata", {})),
                },
            )

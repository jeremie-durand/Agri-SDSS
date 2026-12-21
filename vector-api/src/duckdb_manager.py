"""DuckDB Manager for Vector API - Parquet/GeoParquet support.

This module provides functionality to query GeoParquet files using DuckDB's
spatial extension, enabling the Vector API to expose Parquet datasets alongside
PostGIS collections.

Adapted from gis-pipeline/src/gis_pipeline/modules/db/duckdb_utils.py
"""

import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Any, ClassVar, TypedDict, TypeVar

import anyio
import duckdb
from pydantic import ValidationError
from tipg.settings import DatabaseSettings

from .materialize import MATERIALIZED_TABLE_NAME

logger = logging.getLogger(__name__)

# Strict pattern for collection IDs to prevent path traversal
COLLECTION_ID_PATTERN = re.compile(r"[A-Za-z0-9_\-]+\Z")

DEFAULT_MEMORY_LIMIT: str = "819MB"
DEFAULT_MAX_OPEN_DUCKDB: int = 2
DEFAULT_MAX_DUCKDB_QUERIES: int = 1
DEFAULT_RAW_PARQUET_WARN_MB: int = 50
DEFAULT_MAX_PAGE_VERTICES: int = 1500000
BYTES_PER_MB: int = 1024 * 1024

MaterializedEntry = tuple[duckdb.DuckDBPyConnection, threading.Lock]
T = TypeVar("T")


class FeatureTooLargeError(RuntimeError):
    """Raised when one feature alone holds more vertices than a page may (#292).

    Deliberately not a ValueError (mapped to 400) nor a duckdb.Error (which
    get_item_by_id() turns into "not found"): the router maps it to 413.
    """

    def __init__(self, collection_id: str, vertices: int, budget: int) -> None:
        super().__init__(
            f"Feature in {collection_id} holds {vertices} vertices, "
            f"above the page budget of {budget}"
        )
        self.collection_id = collection_id
        self.vertices = vertices
        self.budget = budget


class DuckDBConfigError(RuntimeError):
    """Raised when a DuckDB manager setting is invalid.

    Deliberately not a ValueError: the router maps ValueError from manager
    calls to 400 "Invalid collection ID".
    """


def _positive_int_setting(name: str, value: int | None, default: int) -> int:
    """Return value, else the env var name, else default, as a positive int.

    Raises:
        DuckDBConfigError: If the resolved value is not a positive integer.
    """
    raw = value if value is not None else os.getenv(name)
    if raw is None or raw == "":
        return default
    error = DuckDBConfigError(f"{name} must be a positive integer, got {raw!r}")
    try:
        resolved = int(raw)
    except (TypeError, ValueError):
        raise error from None
    if resolved < 1:
        raise error
    return resolved


def excluded_parquet_collections() -> frozenset[str]:
    """Return the Parquet collection ids hidden along with TiPg's excluded tables.

    Each ``schema.table`` of TIPG_DB_EXCLUDE_TABLES hides the PostGIS table
    from TiPg and the Parquet collection ``table`` from the /parquet routes, so
    a private table is served by neither backend, whatever gis-pipeline writes
    to DUCKDB_DATA_DIR. The value is parsed by TiPg's own settings class.

    Raises:
        DuckDBConfigError: If a TIPG_DB_* setting is invalid, or if an entry of
            TIPG_DB_EXCLUDE_TABLES has no schema: TiPg would then keep serving
            the table that the Parquet backend hides.
    """
    try:
        tables = DatabaseSettings().exclude_tables or []
    except ValidationError as error:
        raise DuckDBConfigError(
            f"Invalid TiPg database settings (TIPG_DB_*): {error}"
        ) from None
    bare_names = [table for table in tables if "." not in table]
    if bare_names:
        raise DuckDBConfigError(
            f"TIPG_DB_EXCLUDE_TABLES entries must be schema.table names, got {bare_names}"
        )
    return frozenset(table.rsplit(".", 1)[-1] for table in tables)


def open_materialized(db_path: Path, memory_limit: str) -> duckdb.DuckDBPyConnection:
    """Open a materialized .duckdb file read-only and check its table answers.

    Shared by the service and the check_materialized operator check, so both
    agree on what a usable index is.

    Raises:
        duckdb.Error: If the file cannot be opened or queried; nothing is
            left open.
    """
    conn = duckdb.connect(
        database=str(db_path), read_only=True, config={"memory_limit": memory_limit}
    )
    try:
        conn.execute("INSTALL spatial")
        conn.execute("LOAD spatial")
        conn.execute(f"SELECT 1 FROM {MATERIALIZED_TABLE_NAME} LIMIT 1")
    except duckdb.Error:
        conn.close()
        raise
    return conn


class DuckDBDescribeColumn(IntEnum):
    """Column indices for DuckDB DESCRIBE query result.

    DuckDB's DESCRIBE returns a row per column with this structure:
    (column_name, column_type, null, key, default, extra)

    Reference: https://duckdb.org/docs/sql/statements/describe.html
    """

    NAME = 0
    TYPE = 1
    NULL = 2
    KEY = 3
    DEFAULT = 4
    EXTRA = 5


class ColumnInfo(TypedDict):
    """Type definition for column information dictionary."""

    name: str
    type: str


class ParquetSchemaInfo(TypedDict):
    """Type definition for Parquet schema information dictionary.

    Returned by get_parquet_schema() to describe a Parquet file's structure.
    """

    columns: list[ColumnInfo]
    id_column: str | None
    geometry_column: str | None
    has_geometry: bool
    feature_count: int
    bbox: list[float] | None  # [minx, miny, maxx, maxy]
    binary_columns: list[str]


BINARY_TYPE_PREFIXES: tuple[str, ...] = ("BLOB", "GEOMETRY")
INTEGER_TYPE_RANGES: dict[str, tuple[int, int]] = {
    "TINYINT": (-(2**7), 2**7 - 1),
    "SMALLINT": (-(2**15), 2**15 - 1),
    "INTEGER": (-(2**31), 2**31 - 1),
    "BIGINT": (-(2**63), 2**63 - 1),
    "HUGEINT": (-(2**127), 2**127 - 1),
    "UTINYINT": (0, 2**8 - 1),
    "USMALLINT": (0, 2**16 - 1),
    "UINTEGER": (0, 2**32 - 1),
    "UBIGINT": (0, 2**64 - 1),
    "UHUGEINT": (0, 2**128 - 1),
}
# 39 digits: the longest UHUGEINT. Python int() refuses over 4300 digits.
INTEGER_ID_PATTERN = re.compile(r"-?[0-9]{1,39}\Z")


@dataclass(frozen=True, slots=True)
class RawGeoJSON:
    """A geometry kept as the GeoJSON text DuckDB produced, not parsed (#292)."""

    text: str


@dataclass(frozen=True, slots=True)
class _ItemSource:
    """What every item query of one collection needs: schema and SQL names."""

    collection_id: str
    schema: ParquetSchemaInfo
    escaped_path: str
    table_sql: str
    geometry_column: str | None
    escaped_geom_col: str | None
    id_column: str | None
    left_out_columns: list[str]
    star_sql: str

    @property
    def has_geometry(self) -> bool:
        """Whether the collection serves a geometry."""
        return self.schema["has_geometry"]

    def from_sql(self, materialized: bool) -> str:
        """Return the FROM target: the materialized table or the Parquet file."""
        if materialized:
            return self.table_sql
        return f"read_parquet('{self.escaped_path}')"


@dataclass(frozen=True, slots=True)
class _ItemsPage:
    """The paging and filter clauses of one items request."""

    limit: int
    offset: int
    where_sql: str
    order_sql: str


@dataclass(frozen=True, slots=True)
class _ItemLookup:
    """How one item is found: by id column ($1) or by row number (OFFSET).

    row_number is the 1-based row served as the feature id without an id
    column, and None for an id column lookup.
    """

    where_sql: str
    offset_sql: str
    params: list[Any] | None
    row_number: int | None


def is_binary_type(duckdb_type: str) -> bool:
    """Return True for a DuckDB column type whose values DuckDB returns as bytes.

    GEOMETRY carries its CRS as a parameter (``GEOMETRY('EPSG:4326')``), hence
    a prefix test.
    """
    return duckdb_type.upper().startswith(BINARY_TYPE_PREFIXES)


def property_columns(schema: ParquetSchemaInfo) -> list[ColumnInfo]:
    """Return the columns a feature serves as properties.

    Leaves out the geometry column, served as the feature geometry, and the
    binary columns, which have no JSON form (#289).
    """
    hidden = {schema["geometry_column"], *schema["binary_columns"]}
    return [column for column in schema["columns"] if column["name"] not in hidden]


class DuckDBSpatialExtensionError(duckdb.Error):
    """Raised when the DuckDB spatial extension cannot be loaded."""


class DuckDBManager:
    """Manager for DuckDB operations on Parquet/GeoParquet files."""

    # Common ID column names to auto-detect (in priority order)
    ID_COLUMN_CANDIDATES: ClassVar[list[str]] = [
        "gid",
        "id",
        "fid",
        "ogc_fid",
        "objectid",
    ]

    # Common geometry column names to auto-detect (in priority order)
    GEOMETRY_COLUMN_CANDIDATES: ClassVar[list[str]] = [
        "geometry",
        "geom",
        "the_geom",
        "shape",
        "wkb_geometry",
    ]

    def __init__(
        self,
        data_dir: str | None = None,
        memory_limit: str | None = None,
        max_open: int | None = None,
        max_queries: int | None = None,
        raw_parquet_warn_mb: int | None = None,
        max_page_vertices: int | None = None,
        excluded_collections: frozenset[str] | None = None,
    ) -> None:
        """Initialize the DuckDBManager with an in-memory connection.

        Args:
            data_dir: Directory containing Parquet files. Defaults to DUCKDB_DATA_DIR env var.
            memory_limit: DuckDB memory_limit applied to every connection this
                manager opens (each one is a separate DuckDB instance).
                Defaults to the DUCKDB_MEMORY_LIMIT env var, then
                DEFAULT_MEMORY_LIMIT.
            max_open: Most materialized connections kept open at once.
                Defaults to VECTOR_API_MAX_OPEN_DUCKDB, then
                DEFAULT_MAX_OPEN_DUCKDB.
            max_queries: Most queries running on materialized connections at
                once. Defaults to VECTOR_API_MAX_DUCKDB_QUERIES, then
                DEFAULT_MAX_DUCKDB_QUERIES.
            raw_parquet_warn_mb: Parquet size in MB above which serving a
                collection without its .duckdb file is logged. Defaults to
                VECTOR_API_RAW_PARQUET_WARN_MB, then
                DEFAULT_RAW_PARQUET_WARN_MB.
            max_page_vertices: Most geometry vertices one items page or item
                may hold. Defaults to VECTOR_API_MAX_PAGE_VERTICES, then
                DEFAULT_MAX_PAGE_VERTICES.
            excluded_collections: Collection ids never listed nor served.
                Defaults to excluded_parquet_collections().

        Raises:
            DuckDBConfigError: If max_open, max_queries, raw_parquet_warn_mb
                or max_page_vertices (or their env var) is not a positive
                integer, or if TIPG_DB_EXCLUDE_TABLES is invalid.
        """
        self._resolve_settings(
            data_dir,
            memory_limit,
            max_open,
            max_queries,
            raw_parquet_warn_mb,
            max_page_vertices,
            excluded_collections,
        )
        self._init_connection_and_caches()
        self._init_extensions()

    def _resolve_settings(
        self,
        data_dir: str | None,
        memory_limit: str | None,
        max_open: int | None,
        max_queries: int | None,
        raw_parquet_warn_mb: int | None,
        max_page_vertices: int | None,
        excluded_collections: frozenset[str] | None,
    ) -> None:
        """Set each setting from its argument, else its env var, else its default.

        Raises:
            DuckDBConfigError: See __init__.
        """
        env_data_dir: str = os.getenv("DUCKDB_DATA_DIR", "/data/duckdb")
        self.data_dir = Path(data_dir or env_data_dir)
        self.memory_limit: str = (
            memory_limit or os.getenv("DUCKDB_MEMORY_LIMIT") or DEFAULT_MEMORY_LIMIT
        )
        self.max_open: int = _positive_int_setting(
            "VECTOR_API_MAX_OPEN_DUCKDB", max_open, DEFAULT_MAX_OPEN_DUCKDB
        )
        self.max_queries: int = _positive_int_setting(
            "VECTOR_API_MAX_DUCKDB_QUERIES", max_queries, DEFAULT_MAX_DUCKDB_QUERIES
        )
        self.raw_parquet_warn_mb: int = _positive_int_setting(
            "VECTOR_API_RAW_PARQUET_WARN_MB",
            raw_parquet_warn_mb,
            DEFAULT_RAW_PARQUET_WARN_MB,
        )
        self.max_page_vertices: int = _positive_int_setting(
            "VECTOR_API_MAX_PAGE_VERTICES",
            max_page_vertices,
            DEFAULT_MAX_PAGE_VERTICES,
        )
        self.excluded_collections: frozenset[str] = (
            excluded_collections
            if excluded_collections is not None
            else excluded_parquet_collections()
        )

    def _init_connection_and_caches(self) -> None:
        """Open the in-memory connection, then the locks, caches and query slots."""
        self.conn = duckdb.connect(
            database=":memory:", config={"memory_limit": self.memory_limit}
        )
        # DuckDB in-memory connections are not thread-safe; a single shared
        # connection requires serialised access.
        self._lock = threading.Lock()
        # Schema cache: collection_id -> ParquetSchemaInfo.
        # gis-pipeline overwrites <id>.parquet on re-ingestion, then calls
        # /invalidate, which drops the entry (invalidate_materialized()).
        # Filled at start-up by warm_schema_cache() and on any later miss.
        self._schema_cache: dict[str, ParquetSchemaInfo] = {}
        # Lazily-opened read-only connections to materialized, RTree-indexed
        # collections (see materialize.py), in least-recently-used order and
        # capped at max_open: each one is a separate DuckDB instance with its
        # own block cache, so an unbounded cache OOM-kills the process (#288).
        # Each entry pairs a connection with its own lock.
        self._materialized_conns: OrderedDict[str, MaterializedEntry] = OrderedDict()
        # Collection IDs whose .duckdb file exists but failed to open or
        # failed the validity probe during this process's lifetime -- avoids
        # retrying (and re-logging) on every request for a persistently
        # broken file. Cleared per-collection by invalidate_materialized()
        # after an external rebuild.
        self._failed_materialized: set[str] = set()
        # Collections already checked for a missing .duckdb, so each is
        # stat()-ed and reported at most once (#282). Cleared per-collection
        # by invalidate_materialized().
        self._raw_parquet_checked: set[str] = set()
        # Guards _materialized_conns, _failed_materialized and
        # _raw_parquet_checked. Separate from
        # self._lock, which is held for whole queries on the in-memory
        # connection and would make every cache lookup wait behind them.
        # invalidate_materialized() also pops _schema_cache entries under it,
        # only so as not to wait on self._lock: the store in
        # get_parquet_schema() runs under self._lock, so the two do not
        # exclude each other.
        self._cache_lock = threading.Lock()
        self._query_slots = threading.BoundedSemaphore(self.max_queries)
        self._warned_position_collisions: set[str] = set()

    def __enter__(self):
        """Support for context manager."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """No-op: the shared singleton connection must not be closed by callers.

        Call close() explicitly only during application shutdown.
        """

    def close(self) -> None:
        """Explicitly close the DuckDB connection(s). Use only on shutdown."""
        self.conn.close()
        with self._cache_lock:
            entries = list(self._materialized_conns.values())
            self._materialized_conns.clear()
            self._failed_materialized.clear()
        for conn, conn_lock in entries:
            with conn_lock:
                conn.close()

    def _init_extensions(self) -> None:
        """Install and load spatial extension."""
        try:
            self.conn.execute("INSTALL spatial")
            logger.info("DuckDB spatial extension installed.")
        except duckdb.IOException:
            logger.debug("Spatial extension already installed.")

        try:
            self.conn.execute("LOAD spatial")
            logger.info("DuckDB spatial extension loaded.")
        except duckdb.Error as e:
            logger.error("Failed to load spatial extension in DuckDB: %s", e)
            raise DuckDBSpatialExtensionError(
                "Failed to load spatial extension in DuckDB"
            ) from e

    @staticmethod
    def escape_identifier(name: str) -> str:
        """Escape a DuckDB identifier (e.g., table or column name).

        Args:
            name: The identifier to escape.

        Returns:
            The escaped identifier.
        """
        if not name:
            raise ValueError("Identifier name must be provided")
        escaped = name.replace('"', '""')
        return f'"{escaped}"'

    @staticmethod
    def _escape_sql_string(value: str) -> str:
        """Escape a string value for safe embedding in a SQL string literal.

        Single quotes are doubled (SQL standard), so a path like
        ``/data/it's data/file.parquet`` becomes
        ``/data/it''s data/file.parquet`` and can be placed inside
        surrounding single quotes without breaking the query.

        Args:
            value: The raw string to escape (e.g. a file-system path).

        Returns:
            The escaped string, safe to embed between single quotes in SQL.
        """
        return value.replace("'", "''")

    @staticmethod
    def _fetchone_unlocked(
        conn: duckdb.DuckDBPyConnection, query: str, params: list | None = None
    ) -> tuple | None:
        """Execute a query and return the first row. Caller must hold the connection's lock."""
        cursor = conn.execute(query, params) if params else conn.execute(query)
        return cursor.fetchone()

    @staticmethod
    def _fetchall_unlocked(
        conn: duckdb.DuckDBPyConnection, query: str, params: list | None = None
    ) -> tuple[list[tuple], list[str]]:
        """Execute a query and return (rows, column_names). Caller must hold the connection's lock."""
        conn.execute(query, params) if params else conn.execute(query)
        rows = conn.fetchall()
        column_names = (
            [desc[0] for desc in conn.description] if conn.description else []
        )
        return rows, column_names

    def _fetchone(
        self,
        query: str,
        params: list | None = None,
        conn: duckdb.DuckDBPyConnection | None = None,
        lock: threading.Lock | None = None,
    ) -> tuple | None:
        """Execute a query and return the first row with the connection lock held.

        Args:
            query: SQL query to execute.
            params: Optional parameter list for parameterized queries.
            conn: Connection to use. Defaults to the shared in-memory connection.
            lock: Lock guarding conn. Defaults to the shared connection's lock.

        Returns:
            First row as a tuple, or None if no rows.
        """
        conn = conn or self.conn
        lock = lock or self._lock
        with lock:
            return self._fetchone_unlocked(conn, query, params)

    def _fetchall(
        self,
        query: str,
        params: list | None = None,
        conn: duckdb.DuckDBPyConnection | None = None,
        lock: threading.Lock | None = None,
    ) -> tuple[list[tuple], list[str]]:
        """Execute a query and return (rows, column_names) with the connection lock held.

        conn.description reflects the *last* executed query on conn and must
        therefore be read while the lock is still held.

        Args:
            query: SQL query to execute.
            params: Optional parameter list for parameterized queries.
            conn: Connection to use. Defaults to the shared in-memory connection.
            lock: Lock guarding conn. Defaults to the shared connection's lock.

        Returns:
            Tuple of (rows, column_names).
        """
        conn = conn or self.conn
        lock = lock or self._lock
        with lock:
            return self._fetchall_unlocked(conn, query, params)

    @staticmethod
    def _extract_geometry_from_row(
        row_dict: dict[str, Any],
        has_geometry: bool,
        geometry_column: str | None,
        raw_geometry: bool = False,
    ) -> dict[str, Any] | RawGeoJSON | None:
        """Extract the geometry from a row dictionary.

        Args:
            row_dict: Row dictionary (will be modified in-place).
            has_geometry: Whether the row should contain geometry.
            geometry_column: Name of the geometry column to remove from properties.
            raw_geometry: Return the GeoJSON text unparsed, as RawGeoJSON.

        Returns:
            The GeoJSON geometry, parsed or raw, or None if no geometry.
        """
        geometry: dict[str, Any] | RawGeoJSON | None = None
        if has_geometry and "__geojson__" in row_dict:
            geojson_str = row_dict.pop("__geojson__")
            if geojson_str:
                geometry = (
                    RawGeoJSON(geojson_str) if raw_geometry else json.loads(geojson_str)
                )
            # Remove original geometry column from properties
            if geometry_column is not None:
                row_dict.pop(geometry_column, None)
        return geometry

    def list_parquet_files(self) -> list[dict[str, Any]]:
        """List the Parquet files in the data directory, minus excluded collections.

        Returns:
            List of dictionaries containing collection info:
            - id: Collection identifier (filename without extension)
            - path: Full path to the Parquet file
            - title: Human-readable title
        """
        collections: list[dict[str, Any]] = []
        if not self.data_dir.exists():
            logger.warning("Data directory does not exist: %s", self.data_dir)
            return collections

        for parquet_file in sorted(self.data_dir.glob("*.parquet")):
            collection_id = parquet_file.stem
            if collection_id in self.excluded_collections:
                continue
            collections.append(
                {
                    "id": collection_id,
                    "path": str(parquet_file),
                    "title": collection_id.replace("_", " ").title(),
                }
            )

        logger.info("Found %s Parquet files in %s", len(collections), self.data_dir)
        return collections

    def get_parquet_path(self, collection_id: str) -> Path | None:
        """Get the full path to a Parquet file by collection ID.

        Args:
            collection_id: The collection identifier (filename without extension).

        Returns:
            Path to the Parquet file, or None if not found or excluded.

        Raises:
            ValueError: If collection_id contains invalid characters.
        """
        # Validate collection_id against strict pattern to prevent path traversal
        if not collection_id or not COLLECTION_ID_PATTERN.fullmatch(collection_id):
            logger.warning("Invalid collection_id rejected: %r", collection_id)
            raise ValueError(
                "Invalid collection ID. Only alphanumeric characters, "
                "underscores, and hyphens are allowed."
            )

        if collection_id in self.excluded_collections:
            return None

        parquet_path = self.data_dir / f"{collection_id}.parquet"

        # Defense in depth: resolve and verify path is within data_dir
        try:
            resolved_path = parquet_path.resolve()
            if not str(resolved_path).startswith(str(self.data_dir.resolve()) + os.sep):
                logger.warning(
                    "Path traversal attempt detected: %r -> %s",
                    collection_id,
                    resolved_path,
                )
                return None
        except (OSError, ValueError) as e:
            logger.warning("Error resolving path for %s: %s", collection_id, e)
            return None

        if resolved_path.exists():
            return resolved_path
        return None

    def _get_validated_parquet_path(self, collection_id: str) -> Path:
        """Get and validate Parquet path, raising exception if not found.

        Args:
            collection_id: The collection identifier.

        Returns:
            Path to the Parquet file.

        Raises:
            FileNotFoundError: If collection does not exist.
            ValueError: If collection_id is invalid.
        """
        parquet_path = self.get_parquet_path(collection_id)
        if parquet_path is None:
            raise FileNotFoundError(f"Collection not found: {collection_id}")
        return parquet_path

    def parquet_source(self, collection_id: str) -> str:
        """Return a ``read_parquet(...)`` SQL expression for a collection.

        Raises:
            FileNotFoundError: If the collection does not exist.
            ValueError: If collection_id contains invalid characters.
        """
        path = self._get_validated_parquet_path(collection_id)
        return f"read_parquet('{self._escape_sql_string(str(path))}')"

    def query_rows(
        self, query: str, params: list | None = None
    ) -> list[dict[str, Any]]:
        """Run a read query on the shared connection and return rows as dicts."""
        rows, columns = self._fetchall(query, params)
        return [dict(zip(columns, row)) for row in rows]

    def _get_materialized_connection(
        self, collection_id: str
    ) -> MaterializedEntry | None:
        """Return the (connection, lock) for a materialized collection, if available.

        A collection is materialized purely by having a valid
        <collection_id>.duckdb file in data_dir -- there is no allowlist.
        Returns None when the file doesn't exist, previously failed to open,
        or fails now; callers must fall back to querying the Parquet file
        directly in that case.

        Opening one more than max_open closes the least recently used ones.
        Run queries through _run_materialized(), never on the returned pair
        directly: it may be closed by an eviction at any time.

        Args:
            collection_id: The collection identifier.

        Returns:
            (connection, lock) tuple, or None.
        """
        entry, evicted, opened = self._cached_or_opened(collection_id)
        if opened:
            logger.info("Opened materialized DuckDB connection for %s.", collection_id)
        self._close_evicted(evicted)
        return entry

    def _cached_or_opened(
        self, collection_id: str
    ) -> tuple[MaterializedEntry | None, list[tuple[str, MaterializedEntry]], bool]:
        """Look up or open the collection's connection, all under _cache_lock.

        Returns:
            The entry or None, the least recently used entries evicted to make
            room for it, and whether this call opened it.
        """
        with self._cache_lock:
            entry = self._materialized_conns.get(collection_id)
            if entry is not None:
                self._materialized_conns.move_to_end(collection_id)
                return entry, [], False

            if collection_id in self._failed_materialized:
                return None, [], False

            db_path = self.data_dir / f"{collection_id}.duckdb"
            if not db_path.exists():
                return None, [], False

            try:
                conn = open_materialized(db_path, self.memory_limit)
            except duckdb.Error as e:
                logger.warning(
                    "Failed to open materialized connection for %s: %s",
                    collection_id,
                    e,
                )
                self._failed_materialized.add(collection_id)
                return None, [], False

            entry = (conn, threading.Lock())
            self._materialized_conns[collection_id] = entry
            evicted: list[tuple[str, MaterializedEntry]] = []
            while len(self._materialized_conns) > self.max_open:
                evicted.append(self._materialized_conns.popitem(last=False))
        return entry, evicted, True

    @staticmethod
    def _close_evicted(evicted: list[tuple[str, MaterializedEntry]]) -> None:
        """Close evicted connections, each once its running query is done.

        Called outside _cache_lock: waiting here for an evicted connection's
        running query would otherwise block every cache lookup behind it.
        """
        for evicted_id, (evicted_conn, evicted_lock) in evicted:
            with evicted_lock:
                evicted_conn.close()
            logger.info("Evicted materialized DuckDB connection for %s.", evicted_id)

    def _run_materialized(
        self, collection_id: str, work: Callable[[duckdb.DuckDBPyConnection], T]
    ) -> T | None:
        """Run work on a collection's materialized connection, if it has one.

        Holds a query slot, then the connection's lock, for the whole of
        work. An entry is always removed from the cache before it is closed,
        and closed only under its lock, so finding the same entry still
        cached while holding the lock means the connection is open. A
        connection evicted or invalidated between lookup and lock is reopened
        once; if it is closed again, the caller falls back to read_parquet,
        which returns the same rows, more slowly.

        Args:
            collection_id: The collection identifier.
            work: Runs the queries; must not return None.

        Returns:
            work's result, or None when the collection has no usable
            materialized connection (callers then query read_parquet).
        """
        for _ in range(2):
            entry = self._get_materialized_connection(collection_id)
            if entry is None:
                return None
            conn, conn_lock = entry
            with self._query_slots, conn_lock:
                with self._cache_lock:
                    still_cached = self._materialized_conns.get(collection_id) is entry
                if not still_cached:
                    continue
                return work(conn)
        logger.warning(
            "Materialized connection for %s was closed twice before a query "
            "could use it; falling back to read_parquet",
            collection_id,
        )
        return None

    def _warn_if_large_raw_parquet(
        self, collection_id: str, has_geometry: bool
    ) -> None:
        """Log once when a large geometry collection has no .duckdb file.

        A collection without geometry can never be materialized, and one whose
        .duckdb exists but failed to open is already logged when it fails.
        """
        if not has_geometry or collection_id in self._raw_parquet_checked:
            return
        try:
            missing = not (self.data_dir / f"{collection_id}.duckdb").exists()
            size_bytes = (self.data_dir / f"{collection_id}.parquet").stat().st_size
        except OSError:
            missing, size_bytes = False, 0
        with self._cache_lock:
            if collection_id in self._raw_parquet_checked:
                return
            self._raw_parquet_checked.add(collection_id)
        if missing and size_bytes > self.raw_parquet_warn_mb * BYTES_PER_MB:
            logger.warning(
                "Serving %s from raw Parquet (%.1f MB, no .duckdb)",
                collection_id,
                size_bytes / BYTES_PER_MB,
            )

    def invalidate_materialized(self, collection_id: str) -> bool:
        """Drop a collection's cached connection, failure state and schema.

        Called after an external rebuild (the manual CLI script or
        gis-pipeline's automatic trigger) swaps in a fresh .parquet and
        .duckdb file, so the next request re-opens the connection and
        computes the schema from the current file. Safe to call even if
        nothing was cached yet.

        Args:
            collection_id: The collection identifier.

        Returns:
            True if a cached connection was found and closed, False otherwise.
            A dropped schema does not change this value.
        """
        with self._cache_lock:
            self._failed_materialized.discard(collection_id)
            self._raw_parquet_checked.discard(collection_id)
            self._schema_cache.pop(collection_id, None)
            entry = self._materialized_conns.pop(collection_id, None)

        if entry is None:
            return False

        conn, conn_lock = entry
        with conn_lock:
            conn.close()
        logger.info("Invalidated materialized connection for %s.", collection_id)
        return True

    def get_parquet_schema(self, collection_id: str) -> ParquetSchemaInfo:
        """Get schema information for a Parquet file.

        Results are cached per collection_id until invalidate_materialized()
        drops them, except a schema whose bbox scan failed: it is returned
        with bbox None and computed again on the next call.

        Args:
            collection_id: The collection identifier.

        Returns:
            Dictionary containing:
            - columns: List of column info (name, type)
            - id_column: Detected ID column name
            - geometry_column: Detected geometry column name
            - binary_columns: BLOB and non-served GEOMETRY columns, left out
              of feature properties and queryables
            - has_geometry: Whether file has geometry column
            - feature_count: Total number of features
            - bbox: Bounding box [minx, miny, maxx, maxy] if spatial
        """
        # Fast path without a lock. A single get(): invalidate_materialized()
        # can pop the entry between a membership test and a read.
        cached = self._schema_cache.get(collection_id)
        if cached is not None:
            return cached

        schema, bbox_failed = self._compute_parquet_schema(collection_id)
        if bbox_failed:
            return schema

        # Cache under the lock so concurrent first-time callers for the same
        # collection_id don't both write (harmless, but avoids redundant work).
        with self._lock:
            self._schema_cache[collection_id] = schema

        return schema

    def _compute_parquet_schema(
        self, collection_id: str
    ) -> tuple[ParquetSchemaInfo, bool]:
        """Compute schema by introspecting the Parquet file.

        Called by get_parquet_schema on cache miss.

        Returns:
            The schema, and whether its bbox query raised (bbox is then None).
        """
        parquet_path = self._get_validated_parquet_path(collection_id)
        escaped_path = self._escape_sql_string(str(parquet_path))
        columns = self._describe_columns(escaped_path)
        column_names = [col["name"] for col in columns]
        id_column = self._pick_column(
            self.ID_COLUMN_CANDIDATES, column_names, "ID", collection_id
        )
        geometry_column = self._pick_column(
            self.GEOMETRY_COLUMN_CANDIDATES, column_names, "geometry", collection_id
        )
        count_query = f"SELECT COUNT(*) FROM read_parquet('{escaped_path}')"
        feature_count = self._count_from(self._fetchone(count_query), count_query)
        bbox, bbox_failed = self._compute_bbox(
            escaped_path, geometry_column, collection_id
        )
        schema_info: ParquetSchemaInfo = {
            "columns": columns,
            "id_column": id_column,
            "geometry_column": geometry_column,
            "has_geometry": geometry_column is not None,
            "feature_count": feature_count,
            "bbox": bbox,
            "binary_columns": [
                col["name"]
                for col in columns
                if col["name"] != geometry_column and is_binary_type(col["type"])
            ],
        }
        return schema_info, bbox_failed

    def _describe_columns(self, escaped_path: str) -> list[ColumnInfo]:
        """Return the name and DuckDB type of every column of the Parquet file."""
        describe_query = f"DESCRIBE SELECT * FROM read_parquet('{escaped_path}')"
        columns_result, _ = self._fetchall(describe_query)
        return [
            {
                "name": row[DuckDBDescribeColumn.NAME],
                "type": row[DuckDBDescribeColumn.TYPE],
            }
            for row in columns_result
        ]

    @staticmethod
    def _pick_column(
        candidates: list[str], column_names: list[str], kind: str, collection_id: str
    ) -> str | None:
        """Return the first candidate present, logging when several are."""
        matching = [name for name in candidates if name in column_names]
        if not matching:
            return None
        if len(matching) > 1:
            logger.info(
                "Multiple %s column candidates found in %s: %s. "
                "Using '%s' (highest priority).",
                kind,
                collection_id,
                matching,
                matching[0],
            )
        return matching[0]

    def _compute_bbox(
        self, escaped_path: str, geometry_column: str | None, collection_id: str
    ) -> tuple[list[float] | None, bool]:
        """Return the extent of the non-null geometries, and whether the scan raised."""
        if geometry_column is None:
            return None, False
        try:
            escaped_geom_col = self.escape_identifier(geometry_column)
            bbox_query = f"""
                SELECT 
                    MIN(ST_XMin({escaped_geom_col})),
                    MIN(ST_YMin({escaped_geom_col})),
                    MAX(ST_XMax({escaped_geom_col})),
                    MAX(ST_YMax({escaped_geom_col}))
                FROM read_parquet('{escaped_path}')
                WHERE {escaped_geom_col} IS NOT NULL
            """
            bbox_result = self._fetchone(bbox_query)
        except duckdb.Error as e:
            logger.warning(
                "Could not compute bbox for %s, will retry: %s", collection_id, e
            )
            return None, True
        if bbox_result and all(v is not None for v in bbox_result):
            return list(bbox_result), False
        return None, False

    def _can_page_by_position(
        self, schema: ParquetSchemaInfo, position_column: str, collection_id: str
    ) -> bool:
        """Return False when a source column would shadow the row-position column.

        Warns once per collection and position column, not on every page.
        """
        column_names = {column["name"].lower() for column in schema["columns"]}
        if position_column not in column_names:
            return True
        warning_key = f"{collection_id}:{position_column}"
        with self._lock:
            first_time = warning_key not in self._warned_position_collisions
            self._warned_position_collisions.add(warning_key)
        if first_time:
            logger.warning(
                "Collection %s has a column named %s; paging with the "
                "single-statement query, which sorts full rows",
                collection_id,
                position_column,
            )
        return False

    @staticmethod
    def _vertices_sql(geometry_sql: str | None) -> str:
        """Return the vertex count of a geometry expression, 0 for a null geometry.

        Raises:
            ValueError: without a geometry expression. Counting 0 vertices
                there would let every row through the page vertex budget.
        """
        if geometry_sql is None:
            raise ValueError("The vertex count needs a geometry column")
        return f"COALESCE(ST_NPoints({geometry_sql}), 0) AS __vertices__"

    @staticmethod
    def _count_from(row: tuple | None, query: str) -> int:
        """Return the count a ``SELECT COUNT(*)`` row holds."""
        if row is None:
            raise RuntimeError(f"Count query returned no row: {query}")
        return row[0]

    @staticmethod
    def _rows_within_budget(vertex_counts: list[int], budget: int) -> int:
        """Return how many leading rows fit together within budget vertices."""
        total = 0
        for kept, vertices in enumerate(vertex_counts):
            total += vertices
            if total > budget:
                return kept
        return len(vertex_counts)

    def _page_size_within_budget(
        self, collection_id: str, vertex_counts: list[int]
    ) -> int:
        """Return the page size the budget allows for these rows.

        Raises:
            FeatureTooLargeError: If the first row alone exceeds the budget.
        """
        kept = self._rows_within_budget(vertex_counts, self.max_page_vertices)
        if kept == 0 and vertex_counts:
            raise FeatureTooLargeError(
                collection_id, vertex_counts[0], self.max_page_vertices
            )
        return kept

    @staticmethod
    def _columns_left_out(schema: ParquetSchemaInfo) -> list[str]:
        """Return the columns an item query leaves out of ``*``.

        The binary columns, and the served geometry, which the query already
        returns as GeoJSON text: selecting it too sent a second, unused copy
        of every geometry to Python as WKB bytes (#292).
        """
        geometry_column = schema["geometry_column"]
        served = (
            [geometry_column]
            if schema["has_geometry"] and geometry_column is not None
            else []
        )
        return [*schema["binary_columns"], *served]

    @staticmethod
    def _star_sql(excluded_columns: list[str], alias: str = "") -> str:
        """Return ``<alias>*``, with an EXCLUDE clause naming excluded_columns."""
        star = f"{alias}*"
        if not excluded_columns:
            return star
        escaped = ", ".join(
            DuckDBManager.escape_identifier(name) for name in excluded_columns
        )
        return f"{star} EXCLUDE ({escaped})"

    @staticmethod
    def _position_paged_select_sql(
        *,
        from_sql: str,
        position_column: str,
        excluded_columns: list[str],
        escaped_id_col: str,
        escaped_geom_col: str | None,
        where_sql: str,
        limit: int,
        offset: int,
        vertices_only: bool = False,
    ) -> str:
        """Build a page query that sorts only (id, row position), then joins full rows.

        A single ``SELECT * ... ORDER BY id LIMIT n OFFSET k`` makes DuckDB keep
        the top ``k + n`` full rows, geometry included, which exhausts memory
        on deep offsets of large collections (#279). Sorting the narrow
        (id, position) pair keeps memory proportional to the key width, and
        the position tie-break gives duplicate ids a fixed order, so every page
        holds exactly ``limit`` rows and pages never overlap.

        With vertices_only, the same rows are selected in the same order, but
        each one returns only its geometry's vertex count (the sizing query).
        """
        if vertices_only:
            select_sql = DuckDBManager._vertices_sql(
                f"t.{escaped_geom_col}" if escaped_geom_col else None
            )
        else:
            star_sql = DuckDBManager._star_sql(excluded_columns, alias="t.")
            geojson_sql = (
                f", ST_AsGeoJSON(t.{escaped_geom_col}) AS __geojson__"
                if escaped_geom_col
                else ""
            )
            select_sql = f"{star_sql}{geojson_sql}"
        return f"""
            WITH page AS (
                SELECT {position_column} AS __pos__, {escaped_id_col} AS __id__
                FROM {from_sql}
                {where_sql}
                ORDER BY {escaped_id_col}, {position_column}
                LIMIT {limit} OFFSET {offset}
            )
            SELECT {select_sql}
            FROM {from_sql} t
            JOIN page p ON t.{position_column} = p.__pos__
            ORDER BY p.__id__, p.__pos__
        """

    def query_items(
        self,
        collection_id: str,
        limit: int = 10,
        offset: int = 0,
        bbox: tuple[float, float, float, float] | None = None,
        raw_geometry: bool = False,
    ) -> dict[str, Any]:
        """Query items from a Parquet file.

        Args:
            collection_id: The collection identifier.
            limit: Maximum number of items to return.
            offset: Number of items to skip.
            bbox: Optional bounding box filter [minx, miny, maxx, maxy].
            raw_geometry: Return each geometry as RawGeoJSON instead of a dict.

        Returns:
            Dictionary containing:
            - features: List of feature dictionaries
            - numberMatched: Total count matching filter
            - numberReturned: Number returned in this response, fewer than
              limit when the page's geometry exceeds max_page_vertices

        Raises:
            FeatureTooLargeError: If the first feature of the page alone holds
                more than max_page_vertices vertices.
        """
        source = self._item_source(collection_id)
        page = _ItemsPage(
            limit=limit,
            offset=offset,
            where_sql=self._items_where_sql(source, bbox),
            order_sql=(
                f"ORDER BY {self.escape_identifier(source.id_column)}"
                if source.id_column is not None
                else ""
            ),
        )
        number_matched, rows, columns = self._items_rows(source, page)
        features = self._rows_to_features(source, rows, columns, offset, raw_geometry)
        return {
            "features": features,
            "numberMatched": number_matched,
            "numberReturned": len(features),
        }

    def _item_source(self, collection_id: str) -> _ItemSource:
        """Resolve the file, schema and SQL names every item query needs."""
        parquet_path = self._get_validated_parquet_path(collection_id)
        escaped_path = self._escape_sql_string(str(parquet_path))
        schema = self.get_parquet_schema(collection_id)
        geometry_column = schema["geometry_column"]
        left_out_columns = self._columns_left_out(schema)
        return _ItemSource(
            collection_id=collection_id,
            schema=schema,
            escaped_path=escaped_path,
            table_sql=self.escape_identifier(MATERIALIZED_TABLE_NAME),
            geometry_column=geometry_column,
            escaped_geom_col=(
                self.escape_identifier(geometry_column)
                if geometry_column is not None
                else None
            ),
            id_column=schema["id_column"],
            left_out_columns=left_out_columns,
            star_sql=self._star_sql(left_out_columns),
        )

    @staticmethod
    def _items_where_sql(
        source: _ItemSource, bbox: tuple[float, float, float, float] | None
    ) -> str:
        """Return the bbox WHERE clause, empty without a bbox or a geometry."""
        if not bbox or not source.has_geometry:
            return ""
        if len(bbox) != 4:
            raise ValueError(
                f"bbox must have exactly 4 values, got {len(bbox)}: {bbox}"
            )
        minx, miny, maxx, maxy = bbox
        return (
            f"WHERE ST_Intersects({source.escaped_geom_col}, "
            f"ST_MakeEnvelope({minx}, {miny}, {maxx}, {maxy}))"
        )

    @staticmethod
    def _items_count_sql(
        source: _ItemSource, page: _ItemsPage, materialized: bool
    ) -> str:
        """Return the query counting the items the page's filter matches."""
        return f"SELECT COUNT(*) FROM {source.from_sql(materialized)} {page.where_sql}"

    def _items_select_sql(
        self,
        source: _ItemSource,
        page: _ItemsPage,
        materialized: bool,
        page_limit: int,
        vertices_only: bool = False,
    ) -> str:
        """Return the page query, paged by row position when the id allows it."""
        position_column = "rowid" if materialized else "file_row_number"
        if source.id_column is None or not self._can_page_by_position(
            source.schema, position_column, source.collection_id
        ):
            return self._offset_select_sql(
                source, page, materialized, page_limit, vertices_only
            )
        return self._position_paged_select_sql(
            from_sql=(
                source.table_sql
                if materialized
                else f"read_parquet('{source.escaped_path}', file_row_number = true)"
            ),
            position_column=position_column,
            excluded_columns=(
                source.left_out_columns
                if materialized
                else [*source.left_out_columns, position_column]
            ),
            escaped_id_col=self.escape_identifier(source.id_column),
            escaped_geom_col=source.escaped_geom_col if source.has_geometry else None,
            where_sql=page.where_sql,
            limit=page_limit,
            offset=page.offset,
            vertices_only=vertices_only,
        )

    def _offset_select_sql(
        self,
        source: _ItemSource,
        page: _ItemsPage,
        materialized: bool,
        page_limit: int,
        vertices_only: bool,
    ) -> str:
        """Return the single-statement page query (ORDER BY id, LIMIT, OFFSET)."""
        if vertices_only:
            select_sql = self._vertices_sql(source.escaped_geom_col)
        elif source.has_geometry:
            select_sql = (
                f"{source.star_sql}, "
                f"ST_AsGeoJSON({source.escaped_geom_col}) as __geojson__"
            )
        else:
            select_sql = source.star_sql
        return f"""
            SELECT {select_sql}
            FROM {source.from_sql(materialized)}
            {page.where_sql}
            {page.order_sql}
            LIMIT {page_limit} OFFSET {page.offset}
        """

    def _run_items_page(
        self,
        source: _ItemSource,
        page: _ItemsPage,
        materialized: bool,
        fetchone: Callable[[str], tuple | None],
        fetchall: Callable[[str], tuple[list[tuple], list[str]]],
    ) -> tuple[int, list[tuple], list[str]]:
        """Count, size the page within the vertex budget, then fetch it."""
        matched_query = self._items_count_sql(source, page, materialized)
        matched = self._count_from(fetchone(matched_query), matched_query)
        page_limit = page.limit
        if source.has_geometry:
            sizes, _ = fetchall(
                self._items_select_sql(
                    source, page, materialized, page.limit, vertices_only=True
                )
            )
            if not sizes:
                return matched, [], []
            page_limit = self._page_size_within_budget(
                source.collection_id, [row[0] for row in sizes]
            )
        rows, row_columns = fetchall(
            self._items_select_sql(source, page, materialized, page_limit)
        )
        return matched, rows, row_columns

    def _items_rows(
        self, source: _ItemSource, page: _ItemsPage
    ) -> tuple[int, list[tuple], list[str]]:
        """Run the page on the .duckdb file, or on the raw Parquet without one."""
        collection_id = source.collection_id
        found = (
            self._run_materialized(
                collection_id,
                lambda conn: self._run_items_page(
                    source,
                    page,
                    True,
                    lambda query: self._fetchone_unlocked(conn, query),
                    lambda query: self._fetchall_unlocked(conn, query),
                ),
            )
            if (self.data_dir / f"{collection_id}.duckdb").exists()
            else None
        )
        if found is not None:
            return found
        self._warn_if_large_raw_parquet(collection_id, source.has_geometry)
        return self._run_items_page(source, page, False, self._fetchone, self._fetchall)

    def _rows_to_features(
        self,
        source: _ItemSource,
        rows: list[tuple],
        columns: list[str],
        offset: int,
        raw_geometry: bool,
    ) -> list[dict[str, Any]]:
        """Turn page rows into features, numbered from offset without an id column."""
        features: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            row_dict = dict(zip(columns, row))
            feature_id = (
                row_dict[source.id_column]
                if source.id_column is not None and source.id_column in row_dict
                else offset + index + 1
            )
            features.append(self._feature(source, row_dict, feature_id, raw_geometry))
        return features

    def _feature(
        self,
        source: _ItemSource,
        row_dict: dict[str, Any],
        feature_id: Any,
        raw_geometry: bool,
    ) -> dict[str, Any]:
        """Build one GeoJSON feature, its geometry taken out of the row."""
        geometry = self._extract_geometry_from_row(
            row_dict, source.has_geometry, source.geometry_column, raw_geometry
        )
        return {
            "type": "Feature",
            "id": feature_id,
            "geometry": geometry,
            "properties": row_dict,
        }

    def get_item_by_id(
        self, collection_id: str, item_id: Any, raw_geometry: bool = False
    ) -> dict[str, Any] | None:
        """Get a single item by ID from a Parquet file.

        Args:
            collection_id: The collection identifier.
            item_id: The item ID to retrieve, matched by the id column's type
                (see _item_lookup).
            raw_geometry: Return the geometry as RawGeoJSON instead of a dict.

        Returns:
            Feature dictionary, or None if not found.

        Raises:
            FeatureTooLargeError: If the feature holds more than
                max_page_vertices vertices.
        """
        if item_id is None:
            return None
        source = self._item_source(collection_id)
        lookup = self._item_lookup(source, item_id)
        if lookup is None:
            return None
        try:
            rows, columns = self._fetch_item(source, lookup)
        except duckdb.Error as e:
            logger.warning(
                "Error querying item %s from %s: %s", item_id, collection_id, e
            )
            return None
        if not rows:
            return None
        row_dict = dict(zip(columns, rows[0]))
        feature_id = (
            row_dict.get(source.id_column, item_id)
            if source.id_column is not None
            else lookup.row_number
        )
        return self._feature(source, row_dict, feature_id, raw_geometry)

    def _item_lookup(self, source: _ItemSource, item_id: Any) -> _ItemLookup | None:
        """Match the id column, or the 1-based row number without one.

        An integer id column takes a decimal integer, so "0002" finds 2. Any
        other id column type is compared with the id as a string, so a text id
        keeps its leading zeros (#496).

        Returns None, so that no query runs, for an id that is not an integer
        where one is needed (on an integer id column, or as a row number), or
        that lies outside the integer id column's range.
        """
        id_text = str(item_id)
        if source.id_column is None:
            try:
                row_num = int(id_text)
            except ValueError:
                return None
            return _ItemLookup(
                where_sql="",
                offset_sql=f"OFFSET {row_num - 1}",
                params=None,
                row_number=row_num,
            )
        value: int | str = id_text
        integer_range = INTEGER_TYPE_RANGES.get(self._id_column_type(source).upper())
        if integer_range is not None:
            if INTEGER_ID_PATTERN.match(id_text) is None:
                return None
            value = int(id_text)
            # DuckDB refuses to bind an int beyond 128 bits (InvalidInputException).
            if not integer_range[0] <= value <= integer_range[1]:
                return None
        return _ItemLookup(
            where_sql=f"WHERE {self.escape_identifier(source.id_column)} = $1",
            offset_sql="",
            params=[value],
            row_number=None,
        )

    @staticmethod
    def _id_column_type(source: _ItemSource) -> str:
        """Return the DuckDB type of the id column, from the cached schema."""
        return next(
            column["type"]
            for column in source.schema["columns"]
            if column["name"] == source.id_column
        )

    def _item_select_sql(
        self,
        source: _ItemSource,
        lookup: _ItemLookup,
        materialized: bool,
        vertices_only: bool = False,
    ) -> str:
        """Return the single-item query, or its vertex-count sizing query."""
        geojson_sql = (
            f", ST_AsGeoJSON({source.escaped_geom_col}) as __geojson__"
            if source.has_geometry
            else ""
        )
        select_sql = (
            self._vertices_sql(source.escaped_geom_col)
            if vertices_only
            else f"{source.star_sql}{geojson_sql}"
        )
        return f"""
            SELECT {select_sql}
            FROM {source.from_sql(materialized)}
            {lookup.where_sql}
            LIMIT 1 {lookup.offset_sql}
        """

    def _run_item(
        self,
        source: _ItemSource,
        lookup: _ItemLookup,
        materialized: bool,
        fetchall: Callable[[str, list[Any] | None], tuple[list[tuple], list[str]]],
    ) -> tuple[list[tuple], list[str]]:
        """Size the item within the vertex budget, then fetch it."""
        if source.has_geometry:
            sizes, _ = fetchall(
                self._item_select_sql(source, lookup, materialized, vertices_only=True),
                lookup.params,
            )
            self._page_size_within_budget(
                source.collection_id, [row[0] for row in sizes]
            )
        return fetchall(
            self._item_select_sql(source, lookup, materialized), lookup.params
        )

    def _fetch_item(
        self, source: _ItemSource, lookup: _ItemLookup
    ) -> tuple[list[tuple], list[str]]:
        """Fetch the item from the .duckdb file, or from the raw Parquet."""
        found = self._run_materialized(
            source.collection_id,
            lambda conn: self._run_item(
                source,
                lookup,
                True,
                lambda query, query_params: self._fetchall_unlocked(
                    conn, query, query_params
                ),
            ),
        )
        if found is not None:
            return found
        self._warn_if_large_raw_parquet(source.collection_id, source.has_geometry)
        return self._run_item(source, lookup, False, self._fetchall)


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_shared_manager: DuckDBManager | None = None
_manager_init_lock = threading.Lock()


def get_shared_manager() -> DuckDBManager:
    """Return the module-level DuckDBManager singleton (lazy, thread-safe init).

    Notes :
        Uses double-checked locking so that after the first initialisation the
        hot path (already initialised) never acquires the lock.

    Raises:
        DuckDBSpatialExtensionError: If the spatial extension cannot be loaded.
    """
    global _shared_manager
    if _shared_manager is None:
        with _manager_init_lock:
            if _shared_manager is None:
                _shared_manager = DuckDBManager()
                logger.info("DuckDB shared manager singleton created.")
    return _shared_manager


# ---------------------------------------------------------------------------
# Request gate
# ---------------------------------------------------------------------------

_REQUEST_GATE = anyio.CapacityLimiter(1)


async def run_duckdb_request(func: Callable[..., T], *args: Any) -> T:
    """Run a request's DuckDB work and response building in a worker thread.

    Every request-time DuckDB call goes through here, so it never blocks the
    event loop (#280). The gate admits one request at a time across the
    in-memory and the materialized connections, keeping the one-heavy-query
    memory envelope measured for #279 and #288. A request waiting for the gate
    holds no worker thread.

    Args:
        func: Synchronous callable doing the DuckDB work.
        *args: Positional arguments passed to func.

    Returns:
        func's result. Exceptions raised by func propagate unchanged.
    """
    return await anyio.to_thread.run_sync(func, *args, limiter=_REQUEST_GATE)


async def warm_schema_cache() -> None:
    """Compute every Parquet collection's schema once, right after start-up.

    Each collection takes the request gate on its own, so a request arriving
    meanwhile waits for one schema scan, not for the whole warm-up (#281).
    Failures are logged and never raised: a broken collection is skipped, and
    a manager that cannot start leaves the /parquet routes answering 503.
    """
    started = time.monotonic()
    try:
        manager = await run_duckdb_request(get_shared_manager)
        parquet_files = await run_duckdb_request(manager.list_parquet_files)
    except Exception as e:  # noqa: BLE001 - warm-up must not block start-up
        logger.warning("Parquet schema warm-up skipped: %s", e)
        return

    failed = 0
    for parquet_file in parquet_files:
        collection_id = parquet_file["id"]
        try:
            await run_duckdb_request(manager.get_parquet_schema, collection_id)
        except Exception as e:  # noqa: BLE001 - warm-up must not block start-up
            failed += 1
            logger.warning("Parquet schema warm-up failed for %s: %s", collection_id, e)

    logger.info(
        "Parquet schema warm-up: %d of %d collections scanned in %.1f s",
        len(parquet_files) - failed,
        len(parquet_files),
        time.monotonic() - started,
    )

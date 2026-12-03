"""Environment configuration for process-api processes.

All environment variables consumed by this service are declared here as typed
pydantic-settings classes so that missing or mis-typed values are caught at
startup rather than at the first affected request.
"""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

COLUMN_NAME_PATTERN: str = r"^[a-z_][a-z0-9_]*$"


class DatabaseConfig(BaseSettings):
    """PostGIS connection parameters.

    POSTGRES_PASS is the only required field — the container will refuse to
    start if it is absent. All other fields have Docker-compose-friendly
    defaults.
    """

    model_config = SettingsConfigDict(env_prefix="")

    POSTGRES_HOST: str = "database"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "agri_sdss"
    POSTGRES_PASS: str
    POSTGRES_DBNAME: str = "agri_sdss"

    def to_conn_params(self) -> dict:
        """Return a dict suitable for passing to psycopg.connect()."""
        return {
            "host": self.POSTGRES_HOST,
            "port": self.POSTGRES_PORT,
            "dbname": self.POSTGRES_DBNAME,
            "user": self.POSTGRES_USER,
            "password": self.POSTGRES_PASS,
        }


class FarmConfig(BaseSettings):
    """PostGIS farm table schema."""

    model_config = SettingsConfigDict(env_prefix="")

    FARM_TABLE_NAME: str = "public.bdppad_2024_4326_sample_stac"
    FARM_GEOMETRY_COLUMN: str = "geom"
    FARM_ID_COLUMN: str = "gid"


class SpatialTablesConfig(BaseSettings):
    """PostGIS tables read by the spatial utility processes."""

    model_config = SettingsConfigDict(env_prefix="")

    WATER_TABLE_NAME: str = "public.grhq_water_union"
    PEDO_TABLE_NAME: str = "public.couverture_pedologique_2026_01_couverture_p_cbc3c8"
    PEDO_2022_TABLE_NAME: str = "public.couverture_pedo_2022"
    SOM_TABLE_NAME: str = "public.som_field_boundaries"
    SOM_ID_COLUMN: str = Field(default="gid", pattern=COLUMN_NAME_PATTERN)


class ApiConfig(BaseSettings):
    """Downstream internal service APIs, and whether processes publish to STAC."""

    model_config = SettingsConfigDict(env_prefix="")

    STAC_API_URL: str = "http://stac-api:8081"
    STAC_PUBLISH_ENABLED: bool = True
    RASTER_API_PORT: int = 8082


class PublicUrlConfig(BaseSettings):
    """Externally reachable origin of this deployment."""

    model_config = SettingsConfigDict(env_prefix="")

    HOST_PROTOCOL: str = "http"
    HOST_URL: str = "localhost"

    @property
    def base_url(self) -> str:
        """Return the public origin, without a trailing slash."""
        return f"{self.HOST_PROTOCOL}://{self.HOST_URL}".rstrip("/")


class StorageConfig(BaseSettings):
    """File-system paths for mounted data volumes."""

    model_config = SettingsConfigDict(env_prefix="")

    DUCKDB_DATA_DIR: str = "/data/duckdb"
    LIDAR_OUTPUT_DIR: str = "/data"
    SENTINEL_OUTPUT_DIR: str = "/data"


class JobQueueConfig(BaseSettings):
    """Async job execution: jobs table, worker time budget, polling and retention."""

    model_config = SettingsConfigDict(env_prefix="")

    # 56: the NOTIFY channel "<schema>_<name>" must fit PostgreSQL's 63-byte
    # identifier limit, or every async submission fails while boot succeeds.
    PROCESS_JOBS_TABLE: str = Field(
        default="public.process_jobs",
        pattern=r"^([a-z_][a-z0-9_]*\.)?[a-z_][a-z0-9_]*$",
        max_length=56,
    )
    PROCESS_JOB_TIMEOUT_SECONDS: int = Field(default=1800, gt=0)
    PROCESS_JOB_RETENTION_DAYS: int = Field(default=7, gt=0)
    PROCESS_WORKER_POLL_SECONDS: float = Field(default=5, gt=0)
    PROCESS_WORKER_SWEEP_SECONDS: float = Field(default=60, gt=0)


class FinchConfig(BaseSettings):
    """PAVICS Finch WPS 1.0 endpoint and time budget of a pavics-indicators chain."""

    model_config = SettingsConfigDict(env_prefix="")

    FINCH_URL: str = Field(
        default="https://pavics.ouranos.ca/twitcher/ows/proxy/finch",
        pattern=r"^https?://[^/\s]+(/\S*)?$",
    )
    FINCH_POLL_SECONDS: float = Field(default=3, gt=0)
    FINCH_TIMEOUT_SECONDS: float = Field(default=540, gt=0)
    FINCH_REQUEST_TIMEOUT_SECONDS: float = Field(default=30, gt=0)
    FINCH_ACCEPT_TIMEOUT_SECONDS: float = Field(default=60, gt=0)
    FINCH_OUTAGE_MARKER: str = "/data/.finch-outage"
    FINCH_OUTAGE_COOLDOWN_SECONDS: float = Field(default=300, ge=0)

"""Environment settings of the hyperspectral service.

Every value is optional at import time, so the pure analysis modules and their
tests need no environment. Commands that reach the database or NASA check the
values they need before any network call.
"""

from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings

OUTPUT_DIR: Path = Path("/data/output/hyperspectral")


def _empty_to_none(value: object) -> object:
    """Treat an empty variable (compose `${VAR:-}`) as unset."""
    if isinstance(value, str) and value.strip() == "":
        return None
    return value


class DatabaseSettings(BaseSettings):
    """PostgreSQL connection, mapped by compose from the `DB_USER` role."""

    POSTGRES_USER: str = "agri_sdss"
    POSTGRES_PASS: SecretStr | None = None
    POSTGRES_HOST: str = "database"
    POSTGRES_PORT: int = 5432
    POSTGRES_DBNAME: str = "agri_sdss"

    _blank_is_unset = field_validator("POSTGRES_PASS", mode="before")(_empty_to_none)


class EarthdataSettings(BaseSettings):
    """NASA Earthdata Login credentials, used to download EMIT granules."""

    EARTHDATA_USERNAME: str | None = None
    EARTHDATA_PASSWORD: SecretStr | None = None

    _blank_is_unset = field_validator(
        "EARTHDATA_USERNAME", "EARTHDATA_PASSWORD", mode="before"
    )(_empty_to_none)

    def missing(self) -> list[str]:
        """Return the names of the credential variables that are unset."""
        values = {
            "EARTHDATA_USERNAME": self.EARTHDATA_USERNAME,
            "EARTHDATA_PASSWORD": self.EARTHDATA_PASSWORD,
        }
        return [name for name, value in values.items() if value is None]

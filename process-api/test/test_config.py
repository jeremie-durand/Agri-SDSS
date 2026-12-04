"""Unit tests for the environment configuration classes."""

import pytest
from processes.config import (
    ApiConfig,
    FinchConfig,
    JobQueueConfig,
    SpatialTablesConfig,
    StorageConfig,
)
from pydantic import ValidationError

JOB_QUEUE_VARIABLES: tuple[str, ...] = (
    "PROCESS_JOB_TIMEOUT_SECONDS",
    "PROCESS_JOB_RETENTION_DAYS",
    "PROCESS_WORKER_POLL_SECONDS",
    "PROCESS_WORKER_SWEEP_SECONDS",
)
FINCH_VARIABLES: tuple[str, ...] = (
    "FINCH_URL",
    "FINCH_POLL_SECONDS",
    "FINCH_TIMEOUT_SECONDS",
    "FINCH_REQUEST_TIMEOUT_SECONDS",
    "FINCH_ACCEPT_TIMEOUT_SECONDS",
    "FINCH_OUTAGE_MARKER",
    "FINCH_OUTAGE_COOLDOWN_SECONDS",
)


@pytest.mark.unit
def test_spatial_tables_defaults(monkeypatch):
    for name in (
        "WATER_TABLE_NAME",
        "PEDO_TABLE_NAME",
        "PEDO_2022_TABLE_NAME",
        "SOM_TABLE_NAME",
        "SOM_ID_COLUMN",
    ):
        monkeypatch.delenv(name, raising=False)

    config = SpatialTablesConfig()

    assert config.WATER_TABLE_NAME == "public.grhq_water_union"
    assert (
        config.PEDO_TABLE_NAME
        == "public.couverture_pedologique_2026_01_couverture_p_cbc3c8"
    )
    assert config.PEDO_2022_TABLE_NAME == "public.couverture_pedo_2022"
    assert config.SOM_TABLE_NAME == "public.som_field_boundaries"
    assert config.SOM_ID_COLUMN == "gid"


@pytest.mark.unit
def test_spatial_tables_read_from_env(monkeypatch):
    monkeypatch.setenv("PEDO_TABLE_NAME", "public.other_pedo")

    assert SpatialTablesConfig().PEDO_TABLE_NAME == "public.other_pedo"


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", "GID", "Gid_source", "1gid", "t.gid", "gid;"])
def test_invalid_som_id_column_rejected(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("SOM_ID_COLUMN", value)

    with pytest.raises(ValidationError, match="SOM_ID_COLUMN"):
        SpatialTablesConfig()


@pytest.mark.unit
@pytest.mark.parametrize("value", ["gid", "gid_source", "_id", "field2"])
def test_valid_som_id_column_accepted(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("SOM_ID_COLUMN", value)

    assert SpatialTablesConfig().SOM_ID_COLUMN == value


@pytest.mark.unit
def test_job_queue_defaults(monkeypatch):
    for name in JOB_QUEUE_VARIABLES:
        monkeypatch.delenv(name, raising=False)

    config = JobQueueConfig()

    assert config.PROCESS_JOB_TIMEOUT_SECONDS == 1800
    assert config.PROCESS_JOB_RETENTION_DAYS == 7
    assert config.PROCESS_WORKER_POLL_SECONDS == 5
    assert config.PROCESS_WORKER_SWEEP_SECONDS == 60


@pytest.mark.unit
def test_jobs_table_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROCESS_JOBS_TABLE", raising=False)

    assert JobQueueConfig().PROCESS_JOBS_TABLE == "public.process_jobs"


@pytest.mark.unit
def test_jobs_table_read_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROCESS_JOBS_TABLE", "jobs.process_jobs")

    assert JobQueueConfig().PROCESS_JOBS_TABLE == "jobs.process_jobs"


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        "",
        "jobs.",
        ".process_jobs",
        "Jobs.process_jobs",
        "jobs.process-jobs",
        "a.b.c",
        "1jobs.process_jobs",
        "j" * 57,
    ],
)
def test_invalid_jobs_table_rejected(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PROCESS_JOBS_TABLE", value)

    with pytest.raises(ValidationError):
        JobQueueConfig()


@pytest.mark.unit
@pytest.mark.parametrize("value", ["process_jobs", "jobs.process_jobs", "j" * 56])
def test_valid_jobs_table_accepted(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PROCESS_JOBS_TABLE", value)

    assert JobQueueConfig().PROCESS_JOBS_TABLE == value


@pytest.mark.unit
@pytest.mark.parametrize("name", JOB_QUEUE_VARIABLES)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_job_queue_rejects_non_positive_values(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError):
        JobQueueConfig()


@pytest.mark.unit
def test_stac_publishing_enabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STAC_PUBLISH_ENABLED", raising=False)

    assert ApiConfig().STAC_PUBLISH_ENABLED is True


@pytest.mark.unit
def test_stac_publishing_disabled_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAC_PUBLISH_ENABLED", "false")

    assert ApiConfig().STAC_PUBLISH_ENABLED is False


@pytest.mark.unit
def test_sentinel_output_dir_default_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SENTINEL_OUTPUT_DIR", raising=False)
    assert StorageConfig().SENTINEL_OUTPUT_DIR == "/data"

    monkeypatch.setenv("SENTINEL_OUTPUT_DIR", "/tmp/cog")
    assert StorageConfig().SENTINEL_OUTPUT_DIR == "/tmp/cog"


@pytest.mark.unit
def test_finch_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in FINCH_VARIABLES:
        monkeypatch.delenv(name, raising=False)

    config = FinchConfig()

    assert config.FINCH_URL == "https://pavics.ouranos.ca/twitcher/ows/proxy/finch"
    assert config.FINCH_POLL_SECONDS == 3
    assert config.FINCH_TIMEOUT_SECONDS == 540
    assert config.FINCH_REQUEST_TIMEOUT_SECONDS == 30
    assert config.FINCH_ACCEPT_TIMEOUT_SECONDS == 60
    assert config.FINCH_OUTAGE_MARKER == "/data/.finch-outage"
    assert config.FINCH_OUTAGE_COOLDOWN_SECONDS == 300


@pytest.mark.unit
def test_finch_url_read_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINCH_URL", "https://finch.example.org/wps")

    assert FinchConfig().FINCH_URL == "https://finch.example.org/wps"


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", "finch.example.org", "ftp://finch.example.org"])
def test_invalid_finch_url_rejected(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("FINCH_URL", value)

    with pytest.raises(ValidationError, match="FINCH_URL"):
        FinchConfig()


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    [
        "FINCH_POLL_SECONDS",
        "FINCH_TIMEOUT_SECONDS",
        "FINCH_REQUEST_TIMEOUT_SECONDS",
        "FINCH_ACCEPT_TIMEOUT_SECONDS",
    ],
)
def test_non_positive_finch_durations_rejected(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "0")

    with pytest.raises(ValidationError, match=name):
        FinchConfig()


@pytest.mark.unit
def test_finch_outage_cooldown_zero_allowed_negative_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINCH_OUTAGE_COOLDOWN_SECONDS", "0")
    assert FinchConfig().FINCH_OUTAGE_COOLDOWN_SECONDS == 0

    monkeypatch.setenv("FINCH_OUTAGE_COOLDOWN_SECONDS", "-1")
    with pytest.raises(ValidationError, match="FINCH_OUTAGE_COOLDOWN_SECONDS"):
        FinchConfig()

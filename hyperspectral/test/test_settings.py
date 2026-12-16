import pytest
from hyperspectral.settings import DatabaseSettings, EarthdataSettings

EARTHDATA_VARS = ("EARTHDATA_USERNAME", "EARTHDATA_PASSWORD")


@pytest.fixture
def no_earthdata_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in EARTHDATA_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.unit
def test_earthdata_settings_load_when_unset(no_earthdata_env: None) -> None:
    settings = EarthdataSettings()

    assert settings.EARTHDATA_USERNAME is None
    assert settings.EARTHDATA_PASSWORD is None
    assert settings.missing() == list(EARTHDATA_VARS)


@pytest.mark.unit
def test_blank_earthdata_variables_count_as_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EARTHDATA_USERNAME", "")
    monkeypatch.setenv("EARTHDATA_PASSWORD", "  ")

    assert EarthdataSettings().missing() == list(EARTHDATA_VARS)


@pytest.mark.unit
def test_earthdata_password_is_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EARTHDATA_USERNAME", "someone")
    monkeypatch.setenv("EARTHDATA_PASSWORD", "s3cret-value")

    settings = EarthdataSettings()

    assert settings.missing() == []
    assert "s3cret-value" not in repr(settings)
    assert "s3cret-value" not in str(settings)
    assert settings.EARTHDATA_PASSWORD is not None
    assert settings.EARTHDATA_PASSWORD.get_secret_value() == "s3cret-value"


@pytest.mark.unit
def test_blank_database_password_counts_as_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POSTGRES_PASS", "")

    assert DatabaseSettings().POSTGRES_PASS is None


@pytest.mark.unit
def test_database_settings_defaults_and_hidden_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("POSTGRES_USER", "POSTGRES_HOST", "POSTGRES_PORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("POSTGRES_PASS", "db-secret")

    settings = DatabaseSettings()

    assert settings.POSTGRES_USER == "agri_sdss"
    assert settings.POSTGRES_HOST == "database"
    assert settings.POSTGRES_PORT == 5432
    assert "db-secret" not in repr(settings)

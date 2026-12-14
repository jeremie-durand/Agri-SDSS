"""Unit tests for the skip-or-fail helpers of the agri_i18n tests."""

import json

import pytest

from agri_i18n.test.support import REQUIRE_INTEGRATION_ENV, import_or_skip, require


@pytest.mark.unit
def test_require_passes_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """An available artifact neither skips nor fails, even under the flag."""
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, "1")
    require(True, "catalog absent")


@pytest.mark.unit
def test_require_skips_without_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing artifact skips when the flag is unset."""
    monkeypatch.delenv(REQUIRE_INTEGRATION_ENV, raising=False)
    with pytest.raises(pytest.skip.Exception, match="catalog absent"):
        require(False, "catalog absent")


@pytest.mark.unit
@pytest.mark.parametrize("value", ["0", "", "true"])
def test_require_skips_unless_flag_is_one(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Only the exact value ``1`` turns the skip into a failure."""
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, value)
    with pytest.raises(pytest.skip.Exception):
        require(False, "catalog absent")


@pytest.mark.unit
def test_require_fails_under_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing artifact fails under the flag."""
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, "1")
    with pytest.raises(pytest.fail.Exception, match="catalog absent"):
        require(False, "catalog absent")


@pytest.mark.unit
@pytest.mark.parametrize("value", ["1", "0"])
def test_import_or_skip_returns_importable_module(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """An importable module is returned with or without the flag."""
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, value)
    assert import_or_skip("json", "json absent") is json


@pytest.mark.unit
def test_import_or_skip_skips_missing_module_without_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing module skips the caller when the flag is unset."""
    monkeypatch.delenv(REQUIRE_INTEGRATION_ENV, raising=False)
    with pytest.raises(pytest.skip.Exception, match="probe absent"):
        import_or_skip("agri_i18n_missing_probe", "probe absent")


@pytest.mark.unit
def test_import_or_skip_raises_missing_module_under_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing module raises under the flag instead of skipping."""
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, "1")
    with pytest.raises(ImportError):
        import_or_skip("agri_i18n_missing_probe", "probe absent")

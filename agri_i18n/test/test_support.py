"""Unit tests for the skip-or-fail helper of the agri_i18n tests."""

import pytest

from agri_i18n.test.support import REQUIRE_INTEGRATION_ENV, require


@pytest.mark.unit
def test_require_passes_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, "1")
    require(True, "catalog absent")


@pytest.mark.unit
def test_require_skips_without_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(REQUIRE_INTEGRATION_ENV, raising=False)
    with pytest.raises(pytest.skip.Exception, match="catalog absent"):
        require(False, "catalog absent")


@pytest.mark.unit
@pytest.mark.parametrize("value", ["0", "", "true"])
def test_require_skips_unless_flag_is_one(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, value)
    with pytest.raises(pytest.skip.Exception):
        require(False, "catalog absent")


@pytest.mark.unit
def test_require_fails_under_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, "1")
    with pytest.raises(pytest.fail.Exception, match="catalog absent"):
        require(False, "catalog absent")

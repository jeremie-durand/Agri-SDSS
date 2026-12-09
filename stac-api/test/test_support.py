"""skip_or_fail turns a missing environment into a skip or, when required, a failure."""

import pytest
from stac_api.test.support import REQUIRE_INTEGRATION_ENV, skip_or_fail


@pytest.mark.unit
def test_skips_when_variable_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(REQUIRE_INTEGRATION_ENV, raising=False)
    with pytest.raises(pytest.skip.Exception, match="database down"):
        skip_or_fail("database down")


@pytest.mark.unit
def test_fails_when_integration_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, "1")
    with pytest.raises(
        pytest.fail.Exception, match=r"database down \(REQUIRE_INTEGRATION=1\)"
    ):
        skip_or_fail("database down")


@pytest.mark.unit
@pytest.mark.parametrize("value", ["0", "", "true"])
def test_skips_for_any_other_value(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, value)
    with pytest.raises(pytest.skip.Exception, match="database down"):
        skip_or_fail("database down")

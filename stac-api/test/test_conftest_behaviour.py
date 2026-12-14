"""The integration client fixture must skip only for an absent database.

Under REQUIRE_INTEGRATION=1 that skip becomes a failure.
"""

from typing import NoReturn

import pytest
from stac_api.test import conftest
from stac_api.test.support import REQUIRE_INTEGRATION_ENV


@pytest.mark.unit
def test_client_fixture_reraises_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-connection error must propagate, not become a skip."""

    class _BoomError(TypeError):
        """A programming error, which the fixture must not turn into a skip."""

    def _explode(*_args: object, **_kwargs: object) -> NoReturn:
        """Stand in for TestClient with a programming error."""
        raise _BoomError("programming error, not a missing database")

    monkeypatch.setattr(conftest, "TestClient", _explode)

    gen = conftest.stac_integration_client.__wrapped__()
    with pytest.raises(_BoomError):
        next(gen)


@pytest.mark.unit
def test_client_fixture_skips_when_database_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection-level failure is still a legitimate skip."""
    monkeypatch.delenv(REQUIRE_INTEGRATION_ENV, raising=False)

    def _unreachable(*_args: object, **_kwargs: object) -> NoReturn:
        """Stand in for TestClient with a refused database connection."""
        raise ConnectionRefusedError("no database here")

    monkeypatch.setattr(conftest, "TestClient", _unreachable)

    gen = conftest.stac_integration_client.__wrapped__()
    with pytest.raises(pytest.skip.Exception):
        next(gen)


@pytest.mark.unit
def test_client_fixture_fails_when_database_unreachable_and_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under REQUIRE_INTEGRATION=1 an absent database fails the run."""
    monkeypatch.setenv(REQUIRE_INTEGRATION_ENV, "1")

    def _unreachable(*_args: object, **_kwargs: object) -> NoReturn:
        """Stand in for TestClient with a refused database connection."""
        raise ConnectionRefusedError("no database here")

    monkeypatch.setattr(conftest, "TestClient", _unreachable)

    gen = conftest.stac_integration_client.__wrapped__()
    with pytest.raises(pytest.fail.Exception, match="REQUIRE_INTEGRATION=1"):
        next(gen)

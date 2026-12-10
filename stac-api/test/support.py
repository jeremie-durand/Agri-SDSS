"""Shared helpers for the stac-api tests."""

import os
from typing import NoReturn

import pytest

REQUIRE_INTEGRATION_ENV = "REQUIRE_INTEGRATION"


def skip_or_fail(reason: str) -> NoReturn:
    """Skip the calling test or fixture because its environment is missing.

    Under ``REQUIRE_INTEGRATION=1`` (set by ``make test-stac-api``) it fails
    instead, so a missing database or missing admin credentials cannot turn
    the integration suite into green skips.
    """
    if os.environ.get(REQUIRE_INTEGRATION_ENV) == "1":
        pytest.fail(f"{reason} ({REQUIRE_INTEGRATION_ENV}=1)")
    pytest.skip(reason)

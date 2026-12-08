"""Shared helpers for the agri_i18n tests."""

from __future__ import annotations

import os

import pytest

REQUIRE_INTEGRATION_ENV = "REQUIRE_INTEGRATION"


def require(available: bool, reason: str) -> None:
    """Skip the calling test when a build artifact or tool is missing.

    Under ``REQUIRE_INTEGRATION=1`` (set by ``make test-i18n``) the test fails
    instead, so a broken image build cannot turn these tests into green skips.
    """
    if available:
        return
    if os.environ.get(REQUIRE_INTEGRATION_ENV) == "1":
        pytest.fail(f"{reason} ({REQUIRE_INTEGRATION_ENV}=1)")
    pytest.skip(reason)

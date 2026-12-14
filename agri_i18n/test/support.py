"""Shared helpers for the agri_i18n tests."""

from __future__ import annotations

import importlib
import os
from types import ModuleType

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


def import_or_skip(module: str, reason: str) -> ModuleType:
    """Import ``module``, skipping the calling test module when it is missing.

    Under ``REQUIRE_INTEGRATION=1`` the import runs unguarded, so a missing
    module errors the collection instead of turning the tests into skips.
    """
    if os.environ.get(REQUIRE_INTEGRATION_ENV) == "1":
        return importlib.import_module(module)
    return pytest.importorskip(module, reason=reason)

"""Locale binding through the real raster_api app.

agri_i18n's own tests cover the raw ASGI protocol; these assert the middleware
is installed on the shipped app, outermost, so every message raster-api builds
sees the request's locale.
"""

import pytest
from raster_api.main import app

from agri_i18n.middleware import LocaleASGIMiddleware


@pytest.mark.unit
def test_locale_middleware_is_outermost() -> None:
    """The locale middleware wraps every other middleware on the app."""
    assert app.user_middleware[0].cls is LocaleASGIMiddleware

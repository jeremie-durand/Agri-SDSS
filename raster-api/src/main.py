"""Custom Raster API Application.

Extends the stock TiTiler application with a /collections endpoint so the
frontend data catalog can discover locally-mounted COG files, which TiTiler
itself has no mechanism to list (it only serves a COG given its exact path).
"""

from starlette.middleware import Middleware
from titiler.application.main import app

from agri_i18n.middleware import LocaleASGIMiddleware

from .collections_router import router as collections_router
from .error_handlers import install_error_handlers
from .url_guard import CogUrlGuard

# Mutates the shared TiTiler app singleton in place (not a copy) so every
# existing route, middleware, and OpenAPI entry is preserved unchanged.
app.include_router(collections_router)
install_error_handlers(app)

# Innermost (add_middleware would make it outermost): TiTiler's CORS middleware
# must still wrap its 400/404 answers, or browsers cannot read them.
app.user_middleware.append(Middleware(CogUrlGuard))

# Outermost, so the locale is bound before any handler builds a message.
app.add_middleware(LocaleASGIMiddleware)

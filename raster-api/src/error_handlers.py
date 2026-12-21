"""Generic answers for raster read failures and unexpected errors.

TiTiler answers rasterio errors, and any exception it does not map, with a
500 whose ``detail`` is ``str(exc)``: the GDAL message, which carries the file
path and the reason GDAL gave, or whatever text a bug produced. These handlers
replace that ``detail`` with one fixed message and keep the cause in the
server log.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from rasterio.errors import RasterioError, RasterioIOError

from agri_i18n import _, negotiate, use_locale
from agri_i18n.middleware import QUERY_PARAM

logger = logging.getLogger(__name__)

# Both keys are needed: TiTiler registers each class, and Starlette's MRO
# lookup would find TiTiler's RasterioIOError entry before a base-class one.
READ_ERRORS: tuple[type[Exception], ...] = (RasterioIOError, RasterioError)


async def raster_read_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Answer a rasterio failure with a 500 that names no path or GDAL text.

    Notes:
        rasterio raises block-read failures as ``RasterioIOError("Read
        failed...") from <GDAL error>``, so the log keeps ``exc_info``: the
        chained GDAL error is the only record of the file and the reason.
    """
    logger.warning("Raster read failed on %s", request.url.path, exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={"detail": _("The raster file could not be read.")},
    )


async def unexpected_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Answer any unmapped exception with a 500 that holds no exception text.

    Notes:
        Starlette runs this handler outside every user middleware, after the
        locale binding is gone, so it negotiates the locale itself. It logs
        nothing: Starlette re-raises the exception afterwards, and the server
        logs its traceback.
    """
    # The first value, as LocaleASGIMiddleware takes it, so every answer to a
    # request with a repeated lang parameter uses the same language.
    explicit = next(iter(request.query_params.getlist(QUERY_PARAM)), None)
    locale = negotiate(request.headers.get("accept-language"), explicit)
    with use_locale(locale):
        detail = _("An unexpected error occurred.")
    return JSONResponse(status_code=500, content={"detail": detail})


def install_error_handlers(app: FastAPI) -> None:
    """Replace TiTiler's rasterio and catch-all error handlers on ``app``."""
    for exc_class in READ_ERRORS:
        app.add_exception_handler(exc_class, raster_read_error_handler)
    app.add_exception_handler(Exception, unexpected_error_handler)

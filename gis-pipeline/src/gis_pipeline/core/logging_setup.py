"""Structlog configuration for the pipeline and the fatal-error helper."""

import contextlib
import logging
import sys
from logging.handlers import RotatingFileHandler
from os import getenv
from pathlib import Path
from typing import NoReturn

import structlog

from gis_pipeline.core.config import Config

LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
LOG_FILE_BACKUP_COUNT = 5


def _resolve_log_level() -> int:
    """Return the numeric level named by ``LOG_LEVEL``, INFO when unset or unknown."""
    log_level_str = getenv("LOG_LEVEL", "INFO").upper()
    return getattr(logging, log_level_str, logging.INFO)


def _build_formatter() -> structlog.stdlib.ProcessorFormatter:
    """Return the console formatter shared by the stdout and file handlers."""
    return structlog.stdlib.ProcessorFormatter(
        processor=structlog.dev.ConsoleRenderer(pad_level=False),
        foreign_pre_chain=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
        ],
    )


def _build_handlers(
    log_path: Path, formatter: logging.Formatter
) -> list[logging.Handler]:
    """Return the rotating file handler, when writable, and the stdout handler.

    Args:
        log_path: Path of the rotating log file.
        formatter: Formatter set on every handler.

    Returns:
        The handlers to attach to the root logger, file handler first.
    """
    handlers: list[logging.Handler] = []
    # A log directory that is not writable (CI bind mount owned by root) skips
    # the file handler instead of failing the run.
    with contextlib.suppress(PermissionError):
        file_handler = RotatingFileHandler(
            log_path,
            mode="a",
            maxBytes=LOG_FILE_MAX_BYTES,
            backupCount=LOG_FILE_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        handlers.append(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    handlers.append(stream_handler)
    return handlers


def _configure_structlog(numeric_level: int) -> None:
    """Route structlog through stdlib logging, filtered at ``numeric_level``.

    Args:
        numeric_level: Lowest level the bound loggers emit.
    """
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def setup_logging() -> structlog.typing.FilteringBoundLogger:
    """Configure structlog and file logging, then return a structlog logger.

    Returns:
        The structlog logger, already configured.
    """
    numeric_level = _resolve_log_level()

    log_dir = Path(Config.LOG_DIR)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "app.log"

    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)
    for handler in _build_handlers(log_path, _build_formatter()):
        root_logger.addHandler(handler)

    _configure_structlog(numeric_level)

    logger = structlog.get_logger()
    logger.info("logging_initialized", log_file=str(log_path))
    return logger


def handle_error(
    logger: structlog.typing.FilteringBoundLogger,
    error_msg: str,
    exc_class: type[Exception] = RuntimeError,
) -> NoReturn:
    """Log an error with its traceback, then raise it.

    Args:
        logger: Logger that records the ``pipeline_error`` event.
        error_msg: The message describing the error, also the exception text.
        exc_class: The exception class to raise (default: RuntimeError).

    Raises:
        Exception: Always, an instance of ``exc_class`` carrying ``error_msg``.
    """
    logger.exception("pipeline_error", message=error_msg)
    raise exc_class(error_msg)

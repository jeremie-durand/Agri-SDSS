"""Unit tests for core/logging_setup.py."""

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import structlog
from structlog.testing import capture_logs

from gis_pipeline.core.logging_setup import handle_error, setup_logging

ROOT_LEVEL_AT_IMPORT: int = logging.getLogger().level

# ---------------------------------------------------------------------------
# TestHandleError
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestHandleError:
    """handle_error() logs the failure, then raises."""

    def test_raises_default_runtime_error(self) -> None:
        """Without exc_class, handle_error raises RuntimeError."""
        mock_logger = MagicMock()
        with pytest.raises(RuntimeError):
            handle_error(mock_logger, "something went wrong")

    def test_raises_custom_exception_class(self) -> None:
        """handle_error raises the exc_class it is given."""
        mock_logger = MagicMock()
        with pytest.raises(ValueError, match="bad value"):
            handle_error(mock_logger, "bad value", exc_class=ValueError)

    def test_message_preserved_in_exception(self) -> None:
        """The raised exception carries the message."""
        mock_logger = MagicMock()
        msg = "descriptive error message"
        with pytest.raises(RuntimeError, match=msg):
            handle_error(mock_logger, msg)

    def test_logger_exception_called(self) -> None:
        """handle_error logs pipeline_error with the message once."""
        mock_logger = MagicMock()
        msg = "log this"
        with pytest.raises(RuntimeError):
            handle_error(mock_logger, msg)
        mock_logger.exception.assert_called_once_with("pipeline_error", message=msg)

    def test_always_raises_never_returns(self) -> None:
        """handle_error never returns normally."""
        mock_logger = MagicMock()
        with pytest.raises(Exception, match="msg"):
            handle_error(mock_logger, "msg")


# ---------------------------------------------------------------------------
# TestSetupLogging
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.usefixtures("restore_logging_state")
class TestSetupLogging:
    """setup_logging() configures the root logger and structlog."""

    def test_returns_object_with_info_method(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """setup_logging returns a logger with info and warning."""
        monkeypatch.setattr(
            "gis_pipeline.core.logging_setup.Config.LOG_DIR", str(tmp_path)
        )
        logger = setup_logging()
        assert hasattr(logger, "info")
        assert hasattr(logger, "warning")

    def test_log_level_defaults_to_info(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With LOG_LEVEL unset the root level is INFO."""
        monkeypatch.setattr(
            "gis_pipeline.core.logging_setup.Config.LOG_DIR", str(tmp_path)
        )
        monkeypatch.delenv("LOG_LEVEL", raising=False)
        setup_logging()
        assert logging.getLogger().level == logging.INFO

    def test_log_level_env_override_debug(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """LOG_LEVEL=DEBUG sets the root level to DEBUG."""
        monkeypatch.setattr(
            "gis_pipeline.core.logging_setup.Config.LOG_DIR", str(tmp_path)
        )
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        setup_logging()
        assert logging.getLogger().level == logging.DEBUG

    def test_logs_logging_initialized_event(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """setup_logging() logs logging_initialized with the log file path."""
        monkeypatch.setattr(
            "gis_pipeline.core.logging_setup.Config.LOG_DIR", str(tmp_path)
        )
        with patch.object(structlog, "get_logger") as get_logger:
            logger = setup_logging()
        assert logger is get_logger.return_value
        logger.info.assert_called_once_with(
            "logging_initialized", log_file=str(tmp_path / "app.log")
        )

    def test_permission_error_on_file_handler_does_not_raise(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unwritable log file keeps the stdout handler and adds no file handler."""
        monkeypatch.setattr(
            "gis_pipeline.core.logging_setup.Config.LOG_DIR", str(tmp_path)
        )
        root = logging.getLogger()
        handlers_before = list(root.handlers)
        with patch.object(RotatingFileHandler, "__init__", side_effect=PermissionError):
            setup_logging()
        added = [h for h in root.handlers if h not in handlers_before]
        assert not [h for h in added if isinstance(h, RotatingFileHandler)]
        assert [
            h
            for h in added
            if type(h) is logging.StreamHandler
            and h.stream is sys.stdout
            and isinstance(h.formatter, structlog.stdlib.ProcessorFormatter)
        ]


@pytest.mark.unit
def test_setup_logging_tests_leave_no_logging_state() -> None:
    """Fail if TestSetupLogging leaked structlog or root logger state.

    Relies on pytest running this file in definition order, after the class.
    """
    root = logging.getLogger()

    with capture_logs() as logs:
        structlog.get_logger().debug("debug_event")

    assert logs == [{"event": "debug_event", "log_level": "debug"}]
    assert root.level == ROOT_LEVEL_AT_IMPORT
    assert not [
        handler
        for handler in root.handlers
        if isinstance(handler.formatter, structlog.stdlib.ProcessorFormatter)
    ]

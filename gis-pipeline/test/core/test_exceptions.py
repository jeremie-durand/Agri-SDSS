"""Unit tests for core/exceptions.py: the GISPipelineError hierarchy."""

import pytest

from gis_pipeline.core.exceptions import (
    ConfigurationError,
    GISPipelineError,
    RasterProcessingError,
    VectorProcessingError,
)


@pytest.mark.unit
def test_gis_pipeline_error_is_exception() -> None:
    """GISPipelineError must be a subclass of Exception."""
    assert issubclass(GISPipelineError, Exception)


@pytest.mark.unit
def test_vector_processing_error_is_gis_pipeline_error() -> None:
    """VectorProcessingError must be catchable as GISPipelineError."""
    assert issubclass(VectorProcessingError, GISPipelineError)


@pytest.mark.unit
def test_raster_processing_error_is_gis_pipeline_error() -> None:
    """RasterProcessingError must be catchable as GISPipelineError."""
    assert issubclass(RasterProcessingError, GISPipelineError)


@pytest.mark.unit
def test_configuration_error_is_gis_pipeline_error() -> None:
    """ConfigurationError must be catchable as GISPipelineError."""
    assert issubclass(ConfigurationError, GISPipelineError)


@pytest.mark.unit
def test_can_catch_specific_as_base() -> None:
    """Raising a specific subclass must be caught by the base class handler."""
    with pytest.raises(GISPipelineError):
        raise VectorProcessingError("test vector error")


@pytest.mark.unit
def test_exception_preserves_message() -> None:
    """All exception classes must preserve their message string."""
    for cls in (
        GISPipelineError,
        VectorProcessingError,
        RasterProcessingError,
        ConfigurationError,
    ):
        exc = cls("my error message")
        assert "my error message" in str(exc)

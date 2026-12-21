"""Identifier harmonization and the run report and banner log helpers."""

import hashlib
import re

import structlog

from gis_pipeline.core.config import Config
from gis_pipeline.core.logging_setup import handle_error

logger = structlog.get_logger()


def harmonize_name(name: str, pattern: str, max_len: int) -> str:
    """Normalize a string to a PostgreSQL-compatible identifier.

    Lowercases the input, replaces invalid characters via regex, and appends an
    MD5 hash suffix when the result exceeds ``max_len``.

    Args:
        name: The original name to harmonize.
        pattern: Regex pattern whose matches are replaced with ``_``.
        max_len: Maximum allowed length for the returned identifier.

    Returns:
        A harmonized, PostgreSQL-compatible identifier.

    Raises:
        ValueError: If ``name`` is empty or whitespace-only.
    """
    if not name.strip():
        error_msg = f"Name must not be empty or whitespace. Received: '{name}'"
        handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

    clean_name = re.sub(pattern, Config.HASH_SEPARATOR, name.lower()).strip(
        Config.HASH_SEPARATOR
    )

    if len(clean_name) > max_len:
        h = hashlib.md5(clean_name.encode()).hexdigest()[: Config.HASH_HEX_LENGTH]
        available_length = max_len - Config.HASH_SUFFIX_LENGTH
        if available_length > 0:
            clean_name = f"{clean_name[:available_length]}{Config.HASH_SEPARATOR}{h}"
        else:
            clean_name = h[:max_len]

    return clean_name


def generate_processing_report(
    log: structlog.typing.FilteringBoundLogger,
    report_data: dict[str, dict[str, int]],
) -> None:
    """Log a summary report of the geoprocessing pipeline.

    Args:
        log: Logger that receives the report lines.
        report_data: Dictionary with keys 'vector_data', 'raster_data', each
            mapping counter names ('processed', 'errors', 'skipped', and
            'non_spatial_csv' for vector_data) to counts.
    """
    log.info("-" * 60)
    log.info("PROCESSING REPORT SUMMARY")
    log.info("-" * 60)

    for i, data_type in enumerate(sorted(report_data.keys()), start=1):
        stats = report_data[data_type]
        log.info(f"{i}. {data_type.replace('_', ' ').capitalize()}:")
        for stat_name, value in stats.items():
            log.info(f"    {stat_name.capitalize():<25}: {value}")
        log.info("-" * 60)


def add_section_to_logger(
    log: structlog.typing.FilteringBoundLogger, section_title: str
) -> None:
    """Log a section title between two separator lines.

    Args:
        log: Logger that receives the banner.
        section_title: Title printed between the separators.
    """
    log.info("-" * 60)
    log.info(section_title)
    log.info("-" * 60)


def add_process_to_logger(
    log: structlog.typing.FilteringBoundLogger, process_title: str
) -> None:
    """Log a ``[PROCESS]`` line naming the step that starts.

    Args:
        log: Logger that receives the line.
        process_title: Name of the step.
    """
    log.info(f"[PROCESS]: {process_title}")

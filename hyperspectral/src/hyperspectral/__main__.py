"""Command line of the hyperspectral service: `python -m hyperspectral residue`."""

import argparse
import logging
import sys
from collections.abc import Sequence
from datetime import date

import psycopg
from hyperspectral.db import (
    PARCEL_SCHEMA,
    UnknownTableError,
    make_engine,
    publish_residue,
)
from hyperspectral.emit_search import (
    BARE_SOIL_MONTHS,
    EarthdataLoginError,
    MissingCredentialsError,
)
from hyperspectral.parcel_stats import DEFAULT_INNER_BUFFER_M, DEFAULT_MIN_PIXELS
from hyperspectral.residue_job import (
    DEFAULT_MAX_CLOUD,
    ResidueRequest,
    ResidueResult,
    compute_residue,
)
from hyperspectral.scene_analysis import AnalysisSettings
from hyperspectral.unmixing import DEFAULT_ENDMEMBERS, MAX_LABEL_ANGLE_RAD
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

# Under `python -m`, __name__ is "__main__"; name the package logger instead.
logger = logging.getLogger("hyperspectral")

EXIT_FAILURE = 2


def _months(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(month) for month in value.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"months must be comma-separated integers: {value!r}"
        ) from exc


def _add_analysis_options(residue: argparse.ArgumentParser) -> None:
    """Add the parcel and estimator settings of the `residue` command."""
    residue.add_argument(
        "--inner-buffer-m",
        type=float,
        default=DEFAULT_INNER_BUFFER_M,
        help="Inward parcel buffer in metres (default: %(default)s)",
    )
    residue.add_argument(
        "--min-pixels",
        type=int,
        default=DEFAULT_MIN_PIXELS,
        help="Fewest pure pixels to keep a parcel (default: %(default)s)",
    )
    residue.add_argument(
        "--endmembers",
        type=int,
        default=DEFAULT_ENDMEMBERS,
        help="Endmembers extracted by VCA per scene (default: %(default)s)",
    )
    residue.add_argument(
        "--max-angle",
        type=float,
        default=MAX_LABEL_ANGLE_RAD,
        help="Spectral angle above which an endmember is unknown, in radians "
        "(default: %(default)s)",
    )


def build_parser() -> argparse.ArgumentParser:
    """Parser with the `residue` command and its options."""
    parser = argparse.ArgumentParser(prog="python -m hyperspectral")
    commands = parser.add_subparsers(dest="command", required=True)
    residue = commands.add_parser(
        "residue", help="Crop residue per parcel from EMIT scenes, to GeoParquet"
    )
    residue.add_argument(
        "--parcel-table", required=True, help="e.g. bdppad_demo_an_2024"
    )
    residue.add_argument(
        "--output-name", required=True, help="e.g. emit_residue_2025_spring"
    )
    residue.add_argument(
        "--start", required=True, type=date.fromisoformat, help="YYYY-MM-DD"
    )
    residue.add_argument(
        "--end", required=True, type=date.fromisoformat, help="YYYY-MM-DD"
    )
    residue.add_argument(
        "--months",
        type=_months,
        default=BARE_SOIL_MONTHS,
        help="Calendar months kept (default: 4,5,10,11)",
    )
    residue.add_argument(
        "--max-cloud",
        type=float,
        default=DEFAULT_MAX_CLOUD,
        help="Highest scene cloud cover in percent (default: %(default)s)",
    )
    _add_analysis_options(residue)
    residue.add_argument(
        "--publish",
        action="store_true",
        help="Also replace the PostGIS table public.<output-name> with the "
        "results, after the GeoParquet file is written",
    )
    return parser


def request_from_args(args: argparse.Namespace) -> ResidueRequest:
    """Build the residue request from parsed options."""
    return ResidueRequest(
        parcel_table=args.parcel_table,
        output_name=args.output_name,
        start=args.start,
        end=args.end,
        months=args.months,
        max_cloud=args.max_cloud,
        inner_buffer_m=args.inner_buffer_m,
        min_pixels=args.min_pixels,
        analysis=AnalysisSettings(
            n_endmembers=args.endmembers, max_angle=args.max_angle
        ),
    )


def publish(result: ResidueResult, name: str) -> bool:
    """Replace the residue table; log and return False when it fails.

    A missing database password or a database error fails only the
    publication: the GeoParquet file is already written.
    """
    engine: Engine | None = None
    try:
        engine = make_engine()
        publish_residue(result.frame, name, engine)
    except (ValueError, SQLAlchemyError, psycopg.Error) as exc:
        logger.error("Publication of %s.%s failed: %s", PARCEL_SCHEMA, name, exc)
        return False
    finally:
        if engine is not None:
            engine.dispose()
    logger.info("Published %d rows to %s.%s", len(result.frame), PARCEL_SCHEMA, name)
    return True


def main(argv: Sequence[str] | None = None) -> int:
    """Run a command; return the process exit code."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    try:
        result = compute_residue(request_from_args(args))
    except (
        ValueError,
        UnknownTableError,
        MissingCredentialsError,
        EarthdataLoginError,
    ) as exc:
        logger.error("Residue run failed: %s", exc)
        return EXIT_FAILURE
    logger.info("Wrote %d rows to %s", len(result.frame), result.path)
    if args.publish and not publish(result, args.output_name):
        return EXIT_FAILURE
    return 0


if __name__ == "__main__":
    sys.exit(main())

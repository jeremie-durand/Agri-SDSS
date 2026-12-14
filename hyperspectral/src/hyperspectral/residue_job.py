"""Residue run: EMIT scenes over a parcel table, to a per-parcel GeoParquet file.

Every check (output name, options, credentials, parcel table, search
criteria) runs before the first download. Each granule is then downloaded
(or reused from the cache), read over the parcels' bbox, analysed and
summarised per parcel.
"""

import logging
import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import geopandas as gpd
import pandas as pd
from hyperspectral.db import make_engine, read_parcels, validate_table_name
from hyperspectral.emit_reader import BBox, read_window
from hyperspectral.emit_search import (
    BARE_SOIL_MONTHS,
    EmitGranule,
    MaskNotFoundError,
    download_scene,
    require_credentials,
    search_granules,
)
from hyperspectral.parcel_stats import (
    DEFAULT_INNER_BUFFER_M,
    DEFAULT_MIN_PIXELS,
    parcel_statistics,
)
from hyperspectral.reference_library import load_reference_library
from hyperspectral.scene_analysis import (
    ESTIMATORS,
    AnalysisSettings,
    InsufficientPixelsError,
    analyse_window,
)
from hyperspectral.settings import OUTPUT_DIR
from sqlalchemy import Engine

logger = logging.getLogger(__name__)

OUTPUT_PREFIX = "emit_residue_"
DEFAULT_MAX_CLOUD = 30.0
# VCA needs n_endmembers - 1 MNF components, at most the ~244 bands kept, or
# it fails after the download; 30 is well above the tuning sweep (3 to 8).
MAX_ENDMEMBERS = 30
PARCEL_COLUMNS: tuple[str, ...] = (
    "idanpar",
    "idpar",
    "crop_year",
    "crop",
    "crop_share",
)
RESULT_COLUMNS: tuple[str, ...] = (
    *PARCEL_COLUMNS,
    "granule_id",
    "acquired_at",
    "n_pixels",
    *(f"{name}_{stat}" for name in ESTIMATORS for stat in ("mean", "std")),
)


@dataclass
class ResidueRequest:
    """Options of one residue run (see the `residue` command)."""

    parcel_table: str
    output_name: str
    start: date
    end: date
    months: tuple[int, ...] = BARE_SOIL_MONTHS
    max_cloud: float = DEFAULT_MAX_CLOUD
    inner_buffer_m: float = DEFAULT_INNER_BUFFER_M
    min_pixels: int = DEFAULT_MIN_PIXELS
    analysis: AnalysisSettings = field(default_factory=AnalysisSettings)


@dataclass
class SceneCounts:
    """Parcels kept and excluded by reason for one scene used."""

    kept: int
    excluded: dict[str, int]


@dataclass
class RunReport:
    """What a run found, used, skipped, kept and excluded.

    For each scene used, the parcels kept plus those excluded equal the
    parcel count.
    """

    parcels: int = 0
    scenes_found: int = 0
    scenes_used: dict[str, SceneCounts] = field(default_factory=dict)
    scenes_skipped: dict[str, str] = field(default_factory=dict)
    notes: dict[str, list[str]] = field(default_factory=dict)

    @property
    def rows(self) -> int:
        """Rows kept over all scenes used."""
        return sum(counts.kept for counts in self.scenes_used.values())

    def lines(self) -> list[str]:
        """Human-readable report lines, one per scene used or skipped."""
        lines = [
            f"parcels: {self.parcels}",
            f"scenes found: {self.scenes_found}, used: {len(self.scenes_used)}, "
            f"skipped: {len(self.scenes_skipped)}",
            *(f"skipped {gid}: {why}" for gid, why in self.scenes_skipped.items()),
        ]
        for granule_id, counts in self.scenes_used.items():
            excluded = ", ".join(f"{r} {n}" for r, n in counts.excluded.items())
            total = counts.kept + sum(counts.excluded.values())
            lines.append(
                f"{granule_id}: kept {counts.kept}, excluded {excluded} "
                f"(total {total})"
            )
            lines.extend(f"{granule_id}: {note}" for note in self.notes[granule_id])
        lines.append(f"rows kept: {self.rows}")
        return lines


@dataclass
class ResidueResult:
    """Rows of a run, the GeoParquet file they were written to, and the report."""

    frame: gpd.GeoDataFrame
    path: Path
    report: RunReport


def validate_output_name(name: str) -> str:
    """Return the output name, or raise ValueError.

    The `emit_residue_` prefix keeps a later publication from replacing a
    platform table, and keeps it outside the `bdppad` prefix that
    process-api treats as parcel tables.

    Raises:
        ValueError: The name is not a plain identifier or lacks the prefix.
    """
    validate_table_name(name)
    if not name.startswith(OUTPUT_PREFIX) or name == OUTPUT_PREFIX:
        raise ValueError(f"Output name {name!r} must start with {OUTPUT_PREFIX!r}")
    return name


def validate_request(request: ResidueRequest) -> None:
    """Reject options that would fail only after a download.

    Raises:
        ValueError: Invalid output name, dates, buffer, pixel minimum,
            endmember count or angle threshold.
    """
    validate_output_name(request.output_name)
    if request.start > request.end:
        raise ValueError(f"Start date {request.start} is after {request.end}")
    if request.inner_buffer_m < 0:
        raise ValueError(f"Inner buffer must be >= 0 m: {request.inner_buffer_m}")
    if request.min_pixels < 1:
        raise ValueError(f"Minimum pixel count must be >= 1: {request.min_pixels}")
    if not 2 <= request.analysis.n_endmembers <= MAX_ENDMEMBERS:
        raise ValueError(
            f"Endmember count must be within [2, {MAX_ENDMEMBERS}]: "
            f"{request.analysis.n_endmembers}"
        )
    if not 0 < request.analysis.max_angle <= math.pi:
        raise ValueError(
            f"Angle threshold must be within (0, pi] rad: {request.analysis.max_angle}"
        )


def _parcel_bbox(parcels: gpd.GeoDataFrame) -> BBox:
    if parcels.empty:
        raise ValueError("Parcel table holds no parcel")
    west, south, east, north = (float(v) for v in parcels.total_bounds)
    return west, south, east, north


def _scene_rows(
    granule: EmitGranule,
    parcels: gpd.GeoDataFrame,
    request: ResidueRequest,
    report: RunReport,
) -> gpd.GeoDataFrame | None:
    """Rows of one granule, or None when it is skipped (reason in the report)."""
    try:
        scene = download_scene(granule)
    except MaskNotFoundError as exc:
        report.scenes_skipped[granule.granule_id] = str(exc)
        return None
    window = read_window(scene.reflectance, scene.mask, _parcel_bbox(parcels))
    if window is None:
        report.scenes_skipped[granule.granule_id] = "parcels outside the footprint"
        return None
    library = load_reference_library(window.wavelengths)
    try:
        estimates = analyse_window(
            window.cube, window.wavelengths, library, request.analysis
        )
    except InsufficientPixelsError as exc:
        report.scenes_skipped[granule.granule_id] = str(exc)
        return None
    stats = parcel_statistics(
        parcels,
        window.transform,
        estimates.maps,
        estimates.usable,
        request.inner_buffer_m,
        request.min_pixels,
    )
    report.scenes_used[granule.granule_id] = SceneCounts(
        kept=len(stats.table), excluded=stats.excluded
    )
    report.notes[granule.granule_id] = estimates.notes
    rows = parcels.iloc[stats.table.index].reset_index(drop=True)
    rows["granule_id"] = granule.granule_id
    rows["acquired_at"] = pd.Timestamp(granule.acquired_at)
    rows = pd.concat([rows, stats.table.reset_index(drop=True)], axis=1)
    return gpd.GeoDataFrame(
        rows[[*RESULT_COLUMNS, "geometry"]], geometry="geometry", crs=parcels.crs
    )


def _empty_result(crs: object) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {column: [] for column in RESULT_COLUMNS}, geometry=[], crs=crs
    )


def _load_parcels(table: str, engine: Engine | None) -> gpd.GeoDataFrame:
    """Read the parcels, disposing of an engine created here."""
    if engine is not None:
        return read_parcels(engine, table)
    own_engine = make_engine()
    try:
        return read_parcels(own_engine, table)
    finally:
        own_engine.dispose()


def compute_residue(
    request: ResidueRequest,
    engine: Engine | None = None,
    output_dir: Path = OUTPUT_DIR,
) -> ResidueResult:
    """Run the residue estimators over every usable scene of the request.

    Writes `<output_dir>/<output_name>.parquet` and logs the run report; the
    database is only read.

    Raises:
        ValueError: Invalid options or search criteria, or an empty parcel
            table.
        MissingCredentialsError: An Earthdata variable is unset.
        EarthdataLoginError: Earthdata Login rejects the credentials.
        UnknownTableError: The parcel table does not exist.
        RuntimeError: A download is incomplete.
    """
    validate_request(request)
    require_credentials()
    parcels = _load_parcels(request.parcel_table, engine)
    bbox = _parcel_bbox(parcels)
    granules = search_granules(
        bbox, request.start, request.end, request.months, request.max_cloud
    )
    report = RunReport(parcels=len(parcels), scenes_found=len(granules))
    frames = [
        rows
        for granule in granules
        if (rows := _scene_rows(granule, parcels, request, report)) is not None
    ]
    frame = (
        pd.concat(frames, ignore_index=True) if frames else _empty_result(parcels.crs)
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"{request.output_name}.parquet"
    frame.to_parquet(path)
    for line in report.lines():
        logger.info("Residue run %s: %s", request.output_name, line)
    return ResidueResult(frame=gpd.GeoDataFrame(frame), path=path, report=report)

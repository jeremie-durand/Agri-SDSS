"""EMIT L2A granule search on NASA CMR and download into the local cache."""

import logging
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import earthaccess
from hyperspectral.emit_reader import BBox
from hyperspectral.settings import OUTPUT_DIR, EarthdataSettings

logger = logging.getLogger(__name__)

REFLECTANCE_COLLECTION: tuple[str, str] = ("EMITL2ARFL", "002")
MASK_COLLECTION: tuple[str, str] = ("EMITL2AMASK", "003")
CACHE_DIR: Path = OUTPUT_DIR / "emit"
BARE_SOIL_MONTHS: tuple[int, ...] = (4, 5, 10, 11)
REFLECTANCE_FILE_PREFIX = "EMIT_L2A_RFL_"
MASK_FILE_PREFIX = "EMIT_L2A_MASK_"
SCENE_KEY_PATTERN = re.compile(r"\d{8}T\d{6}")
MASK_SEARCH_WINDOW = timedelta(minutes=1)


class MissingCredentialsError(RuntimeError):
    """Raised when an Earthdata credential variable is unset."""


class MaskNotFoundError(LookupError):
    """No mask granule matches a reflectance granule."""


class EarthdataLoginError(RuntimeError):
    """Raised when Earthdata Login rejects the configured credentials."""


@dataclass(frozen=True)
class EmitGranule:
    """One EMIT granule as described by its CMR metadata."""

    granule_id: str
    acquired_at: datetime
    cloud_cover: float | None
    data_urls: tuple[str, ...]

    @property
    def scene_key(self) -> str:
        """Acquisition timestamp shared by a scene's reflectance and mask."""
        match = SCENE_KEY_PATTERN.search(self.granule_id)
        if match is None:
            raise ValueError(f"No acquisition timestamp in {self.granule_id}")
        return match.group(0)

    def url_with_prefix(self, prefix: str) -> str:
        """Return the data URL whose file name starts with `prefix`."""
        matches = [url for url in self.data_urls if _file_name(url).startswith(prefix)]
        if len(matches) != 1:
            raise ValueError(
                f"Expected one {prefix}* file in {self.granule_id}, "
                f"found {len(matches)}"
            )
        return matches[0]


@dataclass(frozen=True)
class SceneFiles:
    """Local paths of a scene's reflectance and mask files."""

    granule: EmitGranule
    reflectance: Path
    mask: Path


def _file_name(url: str) -> str:
    return url.rsplit("/", 1)[-1]


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def granule_from_umm(umm: Mapping[str, Any]) -> EmitGranule:
    """Build an `EmitGranule` from a CMR UMM-G record.

    Args:
        umm: The `umm` member of a CMR granule result.

    Returns:
        The granule with its HTTPS NetCDF download links.
    """
    links = umm.get("RelatedUrls", [])
    data_urls = tuple(
        link["URL"]
        for link in links
        if link.get("Type") == "GET DATA"
        and link["URL"].startswith("https://")
        and link["URL"].endswith(".nc")
    )
    cloud_cover = umm.get("CloudCover")
    return EmitGranule(
        granule_id=umm["GranuleUR"],
        acquired_at=_parse_time(
            umm["TemporalExtent"]["RangeDateTime"]["BeginningDateTime"]
        ),
        cloud_cover=float(cloud_cover) if cloud_cover is not None else None,
        data_urls=data_urls,
    )


def validate_search(
    bbox: BBox, start: date, end: date, months: Sequence[int], max_cloud: float
) -> None:
    """Reject search criteria that cannot match anything."""
    west, south, east, north = bbox
    if not (west < east and south < north):
        raise ValueError(f"Invalid bbox (west, south, east, north): {bbox}")
    if start > end:
        raise ValueError(f"Start date {start} is after end date {end}")
    if not months or any(month not in range(1, 13) for month in months):
        raise ValueError(f"Months must be within 1-12: {list(months)}")
    if not 0 <= max_cloud <= 100:
        raise ValueError(f"Cloud threshold must be within 0-100: {max_cloud}")


def _keep(granule: EmitGranule, months: Sequence[int], max_cloud: float) -> bool:
    return (
        granule.acquired_at.month in months
        and granule.cloud_cover is not None
        and granule.cloud_cover <= max_cloud
    )


def search_granules(
    bbox: BBox,
    start: date,
    end: date,
    months: Sequence[int] = BARE_SOIL_MONTHS,
    max_cloud: float = 30.0,
) -> list[EmitGranule]:
    """Find EMIT L2A reflectance granules over a bbox and season.

    Args:
        bbox: (west, south, east, north) in EPSG:4326.
        start: First acquisition date, inclusive.
        end: Last acquisition date, inclusive.
        months: Calendar months to keep (bare-soil season by default).
        max_cloud: Highest scene cloud cover to keep, in percent.

    Returns:
        Matching granules, oldest first; empty when nothing matches.
    """
    validate_search(bbox, start, end, months, max_cloud)
    short_name, version = REFLECTANCE_COLLECTION
    results = earthaccess.search_data(
        short_name=short_name,
        version=version,
        bounding_box=bbox,
        temporal=(f"{start.isoformat()}T00:00:00Z", f"{end.isoformat()}T23:59:59Z"),
        cloud_cover=(0, max_cloud),
    )
    granules = sorted(
        (
            granule
            for granule in (granule_from_umm(result["umm"]) for result in results)
            if _keep(granule, months, max_cloud)
        ),
        key=lambda granule: granule.acquired_at,
    )
    if not granules:
        logger.info(
            "No EMIT granule matched bbox=%s from %s to %s, months=%s, max_cloud=%s",
            bbox,
            start,
            end,
            list(months),
            max_cloud,
        )
    return granules


def find_mask_granule(granule: EmitGranule) -> EmitGranule | None:
    """Return the mask granule acquired with a reflectance granule, if any."""
    short_name, version = MASK_COLLECTION
    window_start = granule.acquired_at - MASK_SEARCH_WINDOW
    window_end = granule.acquired_at + MASK_SEARCH_WINDOW
    results = earthaccess.search_data(
        short_name=short_name,
        version=version,
        temporal=(window_start.isoformat(), window_end.isoformat()),
    )
    masks = [granule_from_umm(result["umm"]) for result in results]
    return next((mask for mask in masks if mask.scene_key == granule.scene_key), None)


def require_credentials(settings: EarthdataSettings | None = None) -> None:
    """Raise unless both Earthdata variables are set; never shows their values."""
    missing = (settings if settings is not None else EarthdataSettings()).missing()
    if missing:
        raise MissingCredentialsError(
            f"Earthdata credentials missing: {', '.join(missing)}"
        )


def download_files(urls: Iterable[str], cache_dir: Path = CACHE_DIR) -> list[Path]:
    """Download files into the cache, reusing those already there.

    Files land in a temporary directory inside the cache and are moved into
    place only once complete, so a file present in the cache is whole.

    Args:
        urls: HTTPS data URLs.
        cache_dir: Cache directory.

    Returns:
        The local path of each URL, in order.

    Raises:
        MissingCredentialsError: An Earthdata variable is unset.
        EarthdataLoginError: Earthdata Login rejects the credentials.
        RuntimeError: A file is still missing after the download.
    """
    require_credentials()
    url_list = list(urls)
    paths = [cache_dir / _file_name(url) for url in url_list]
    to_fetch = [url for url, path in zip(url_list, paths) if not path.exists()]
    if to_fetch:
        cache_dir.mkdir(parents=True, exist_ok=True)
        auth = earthaccess.login(strategy="environment")
        if not auth.authenticated:
            raise EarthdataLoginError(
                "Earthdata Login rejected EARTHDATA_USERNAME / EARTHDATA_PASSWORD"
            )
        with tempfile.TemporaryDirectory(prefix=".staging-", dir=cache_dir) as staging:
            fetched = earthaccess.download(
                to_fetch, local_path=staging, show_progress=False
            )
            for file_path in fetched:
                Path(file_path).replace(cache_dir / Path(file_path).name)
    still_missing = [path.name for path in paths if not path.exists()]
    if still_missing:
        raise RuntimeError(f"Download incomplete, missing: {still_missing}")
    return paths


def download_scene(granule: EmitGranule, cache_dir: Path = CACHE_DIR) -> SceneFiles:
    """Download a scene's reflectance file and its mask file.

    Raises:
        MissingCredentialsError: An Earthdata variable is unset.
        MaskNotFoundError: No mask granule matches the scene.
    """
    require_credentials()
    mask = find_mask_granule(granule)
    if mask is None:
        raise MaskNotFoundError(f"No mask granule for {granule.granule_id}")
    reflectance_path, mask_path = download_files(
        [
            granule.url_with_prefix(REFLECTANCE_FILE_PREFIX),
            mask.url_with_prefix(MASK_FILE_PREFIX),
        ],
        cache_dir,
    )
    return SceneFiles(granule=granule, reflectance=reflectance_path, mask=mask_path)

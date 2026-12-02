"""Season series of a vegetation index over one parcel."""

from __future__ import annotations

import json
import logging
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import requests
from pygeoapi.process.base import ProcessorExecuteError
from shapely.geometry import mapping

from agri_i18n import _

from ..cache_utils import TTLCache
from ..eodag_backend import EodagBackend
from .indices import build_expression, parse_baseline, read_baseline
from .models import VegetationIndicesInput, geodesic_area_m2
from .pc_data import (
    SceneStatistics,
    SceneStatisticsError,
    image_url,
    parcel_feature,
    scene_statistics,
)

logger = logging.getLogger(__name__)

PROVIDER: str = "planetary_computer"
COLLECTION: str = "S2_MSI_L2A"
TILE_CLOUD_COVER_MAX: float = 80
MAX_SCENES: int = 50
MAX_WORKERS: int = 4
SERIES_DEADLINE_SECONDS: float = 120.0
PIXEL_AREA_M2: float = 100.0
LOW_COVERAGE_RATIO: float = 0.5
UNUSABLE_SCL_CLASSES: frozenset[int] = frozenset({0, 1, 3, 8, 9, 10, 11})
CACHE_TTL_SECONDS: int = 900
DECIMALS: int = 4

_cache: TTLCache[dict[str, Any]] = TTLCache(ttl=CACHE_TTL_SECONDS)


@dataclass(frozen=True)
class _Scene:
    item_id: str
    acquired: datetime
    expression: str
    baseline: float | None


def unusable_pct(scl_counts: dict[int, float], expected_pixels: float) -> float:
    """Share of the parcel's pixels that are unusable or missing, in percent.

    Pixels the COG masks as nodata never reach the histogram, so the gap
    between the expected and the counted pixels counts as unusable too.
    """
    if expected_pixels <= 0:
        return 100.0
    unusable = sum(
        count for cls, count in scl_counts.items() if cls in UNUSABLE_SCL_CLASSES
    )
    missing = max(0.0, expected_pixels - sum(scl_counts.values()))
    return min(100.0, max(0.0, 100.0 * (unusable + missing) / expected_pixels))


def _acquired(value: Any) -> datetime:
    acquired = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if acquired.tzinfo is None:
        return acquired.replace(tzinfo=timezone.utc)
    return acquired.astimezone(timezone.utc)


def _to_scene(product: dict[str, Any], index: str) -> _Scene | None:
    properties = product.get("properties") or {}
    item_id = product.get("id") or properties.get("id")
    try:
        acquired = _acquired(properties["datetime"])
    except (KeyError, ValueError) as exc:
        logger.warning(
            "Skipping product %s without a usable datetime: %s", item_id, exc
        )
        return None
    if not item_id:
        logger.warning("Skipping a product without an id acquired %s", acquired)
        return None
    raw_baseline = properties.get("s2:processing_baseline")
    return _Scene(
        item_id=str(item_id),
        acquired=acquired,
        expression=build_expression(index, parse_baseline(raw_baseline, acquired)),
        baseline=read_baseline(raw_baseline),
    )


def _cache_key(inputs: VegetationIndicesInput) -> str:
    payload = inputs.model_dump(
        mode="json", include={"start_date", "end_date", "index", "max_cloud_pct"}
    )
    payload["geometry"] = inputs.geometry.wkt
    return json.dumps(payload, sort_keys=True)


def _warn_on_low_coverage(
    scene: _Scene, stats: SceneStatistics, expected_pixels: float
) -> None:
    counted = sum(stats.scl_counts.values())
    if counted < LOW_COVERAGE_RATIO * expected_pixels:
        logger.warning(
            "Scene %s covers %.0f of %.0f expected 10 m pixels: the parcel is "
            "partly outside the swath, or the data API no longer reads on the "
            "10 m grid",
            scene.item_id,
            counted,
            expected_pixels,
        )


def _round(value: float) -> float:
    return round(value, DECIMALS)


class VegetationSeriesBackend:
    """Computes per-scene index statistics on Planetary Computer."""

    def __init__(self, eodag: EodagBackend | None = None) -> None:
        self._eodag = eodag or EodagBackend()

    def series(self, inputs: VegetationIndicesInput) -> dict[str, Any]:
        """Return the season series of the index over the parcel.

        Raises:
            ProcessorExecuteError: When the scene search fails, or when every
                processed scene failed on Planetary Computer.
        """
        key = _cache_key(inputs)
        cached = _cache.get(key)
        if cached is not None:
            return cached
        result = self._series_uncached(inputs)
        if result["skipped"]["failed"] == 0:
            _cache.set(key, result)
        return result

    def _series_uncached(self, inputs: VegetationIndicesInput) -> dict[str, Any]:
        geometry = inputs.geometry
        products = self._eodag.search_products(
            collection=COLLECTION,
            provider=PROVIDER,
            geometry=geometry,
            start=inputs.start_date,
            end=inputs.end_date,
            cloud_cover_max=TILE_CLOUD_COVER_MAX,
            limit=MAX_SCENES + 1,
        )
        truncated = len(products) > MAX_SCENES
        processed = products[:MAX_SCENES]
        parsed = [_to_scene(p, inputs.index) for p in processed]
        scenes = [scene for scene in parsed if scene is not None]
        feature = parcel_feature(mapping(geometry))
        stats = self._statistics(scenes, feature)

        expected_pixels = geodesic_area_m2(geometry) / PIXEL_AREA_M2
        skipped = {
            "cloudy": 0,
            "duplicate_date": 0,
            "failed": len(parsed) - len(scenes),
        }
        by_date: dict[str, dict[str, Any]] = {}
        for scene, scene_stats in zip(scenes, stats):
            if scene_stats is None:
                skipped["failed"] += 1
                continue
            _warn_on_low_coverage(scene, scene_stats, expected_pixels)
            share = unusable_pct(scene_stats.scl_counts, expected_pixels)
            if share > inputs.max_cloud_pct:
                skipped["cloudy"] += 1
                continue
            entry = self._entry(scene, scene_stats, share, inputs.index)
            current = by_date.get(entry["date"])
            if current is not None:
                skipped["duplicate_date"] += 1
                if current["unusable_pct"] <= entry["unusable_pct"]:
                    continue
            by_date[entry["date"]] = entry

        if processed and skipped["failed"] == len(processed):
            raise ProcessorExecuteError(
                _("Planetary Computer could not compute statistics for this parcel.")
            )

        minx, miny, maxx, maxy = geometry.bounds
        return {
            "index": inputs.index,
            "start_date": inputs.start_date.isoformat(),
            "end_date": inputs.end_date.isoformat(),
            "max_cloud_pct": inputs.max_cloud_pct,
            "bbox": [minx, miny, maxx, maxy],
            "truncated": truncated,
            "skipped": skipped,
            "scenes": [by_date[d] for d in sorted(by_date)],
        }

    @staticmethod
    def _statistics(
        scenes: list[_Scene], feature: dict[str, Any]
    ) -> list[SceneStatistics | None]:
        def compute(scene: _Scene) -> SceneStatistics | None:
            try:
                return scene_statistics(
                    session, scene.item_id, scene.expression, feature
                )
            except SceneStatisticsError as exc:
                logger.warning(
                    "Planetary Computer statistics failed for %s: %s",
                    scene.item_id,
                    exc,
                )
                return None

        session = requests.Session()
        pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
        try:
            futures: list[Future[SceneStatistics | None]] = [
                pool.submit(compute, scene) for scene in scenes
            ]
            _done, pending = wait(futures, timeout=SERIES_DEADLINE_SECONDS)
            if pending:
                logger.warning(
                    "%d Planetary Computer statistics requests missed the %.0f s "
                    "series deadline",
                    len(pending),
                    SERIES_DEADLINE_SECONDS,
                )
            if not pending:
                session.close()
            return [None if f in pending else f.result() for f in futures]
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _entry(
        scene: _Scene, stats: SceneStatistics, share: float, index: str
    ) -> dict[str, Any]:
        return {
            "date": scene.acquired.date().isoformat(),
            "datetime": scene.acquired.isoformat().replace("+00:00", "Z"),
            "item_id": scene.item_id,
            "processing_baseline": scene.baseline,
            "mean": _round(stats.mean),
            "median": _round(stats.median),
            "min": _round(stats.minimum),
            "max": _round(stats.maximum),
            "unusable_pct": round(share, 1),
            "image_url": image_url(scene.item_id, scene.expression, index),
        }

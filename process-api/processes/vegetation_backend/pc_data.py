"""Planetary Computer data API calls: per-scene statistics and image URL."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import requests

from ..vegetation_index_utils import INDICES

PC_DATA_API: str = "https://planetarycomputer.microsoft.com/api/data/v1"
PC_COLLECTION: str = "sentinel-2-l2a"
SCL_BAND: str = "SCL"
SCL_CLASS_COUNT: int = 12
REQUEST_TIMEOUT: tuple[float, float] = (10.0, 60.0)
RETRY_STATUSES: frozenset[int] = frozenset({429, 502, 503, 504})
RETRY_DEFAULT_SECONDS: float = 2.0
RETRY_MAX_SECONDS: float = 5.0


class SceneStatisticsError(Exception):
    """Planetary Computer could not compute the statistics of one scene."""


@dataclass(frozen=True)
class SceneStatistics:
    """Index statistics and SCL class counts of one scene over the parcel."""

    mean: float
    median: float
    minimum: float
    maximum: float
    scl_counts: dict[int, float]


def parcel_feature(polygon: dict[str, Any]) -> dict[str, Any]:
    """Wrap the parcel geometry as the GeoJSON Feature the data API expects."""
    return {"type": "Feature", "properties": {}, "geometry": polygon}


def _retry_delay(response: requests.Response) -> float:
    try:
        delay = float(response.headers.get("Retry-After", RETRY_DEFAULT_SECONDS))
    except ValueError:
        delay = RETRY_DEFAULT_SECONDS
    return min(max(delay, 0.0), RETRY_MAX_SECONDS)


def _post_statistics(
    session: requests.Session, query: str, feature: dict[str, Any]
) -> requests.Response:
    url = f"{PC_DATA_API}/item/statistics?{query}"
    response = session.post(url, json=feature, timeout=REQUEST_TIMEOUT)
    if response.status_code in RETRY_STATUSES:
        time.sleep(_retry_delay(response))
        response = session.post(url, json=feature, timeout=REQUEST_TIMEOUT)
    return response


def _parse(body: dict[str, Any], expression: str) -> SceneStatistics:
    blocks = body["properties"]["statistics"]
    index_block = blocks[expression]
    counts, edges = blocks[SCL_BAND]["histogram"]
    scl_counts = {int(edge): float(count) for count, edge in zip(counts, edges)}
    return SceneStatistics(
        mean=float(index_block["mean"]),
        median=float(index_block["median"]),
        minimum=float(index_block["min"]),
        maximum=float(index_block["max"]),
        scl_counts=scl_counts,
    )


def scene_statistics(
    session: requests.Session,
    item_id: str,
    expression: str,
    feature: dict[str, Any],
) -> SceneStatistics:
    """Return the index statistics and SCL class counts over the parcel.

    One request computes both: the index expression and the SCL band, with
    unit histogram bins from 0 to 12 so the SCL histogram counts each class.

    Raises:
        SceneStatisticsError: When the request fails or the body is malformed.
    """
    query = urlencode(
        {
            "collection": PC_COLLECTION,
            "item": item_id,
            "expression": f"{expression};{SCL_BAND}",
            "asset_as_band": "true",
            "histogram_bins": str(SCL_CLASS_COUNT),
            "histogram_range": f"0,{SCL_CLASS_COUNT}",
        }
    )
    try:
        response = _post_statistics(session, query, feature)
        response.raise_for_status()
        return _parse(response.json(), expression)
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise SceneStatisticsError(str(exc)) from exc


def image_url(item_id: str, expression: str, index: str) -> str:
    """Return the data API URL that renders the parcel-clipped index PNG."""
    definition = INDICES[index]
    low, high = definition.rescale
    query = urlencode(
        {
            "collection": PC_COLLECTION,
            "item": item_id,
            "expression": expression,
            "asset_as_band": "true",
            "rescale": f"{low:g},{high:g}",
            "colormap_name": definition.colormap,
            "dst_crs": "epsg:4326",
        }
    )
    return f"{PC_DATA_API}/item/feature.png?{query}"

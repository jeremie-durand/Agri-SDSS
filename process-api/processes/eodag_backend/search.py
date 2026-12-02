"""EODAG search backend for the eodag-search process.

Searches one public-search provider through EODAG and returns a GeoJSON
FeatureCollection of curated product properties. Planetary Computer
Sentinel-2 L2A products also get an NDVI TileJSON link rendered by the
Planetary Computer data API, so no imagery is downloaded or computed here.
``EodagBackend.search_products()`` returns the raw product dicts for other
backends, such as the vegetation-indices series.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any
from urllib.parse import urlencode

from eodag import EODataAccessGateway
from eodag.utils.exceptions import (
    EodagError,
    NoMatchingCollection,
    UnsupportedCollection,
    UnsupportedProvider,
)
from eodag.utils.exceptions import ValidationError as EodagValidationError
from pygeoapi.process.base import ProcessorExecuteError
from shapely.geometry import Point, box, shape
from shapely.geometry.base import BaseGeometry

from agri_i18n import _

from ..backend_utils import LocationType
from ..cache_utils import TTLCache
from ..vegetation_index_utils import (
    build_expression,
    parse_acquired,
    parse_baseline,
    read_baseline,
)
from .models import EodagSearchInput

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS: int = 900
PC_PROVIDER: str = "planetary_computer"
PC_TILEJSON_URL: str = (
    "https://planetarycomputer.microsoft.com/api/data/v1/item/tilejson.json"
)
PC_NDVI_COLLECTIONS: dict[str, str] = {
    "S2_MSI_L2A": "sentinel-2-l2a",
}

_cache: TTLCache[dict[str, Any]] = TTLCache(ttl=CACHE_TTL_SECONDS)


def search_geometry(
    location_type: LocationType,
    bbox: tuple[float, float, float, float],
    polygon: dict[str, Any] | None,
) -> BaseGeometry:
    """Return the resolved location geometry: polygon, point or bbox."""
    if polygon is not None:
        return shape(polygon)
    if location_type == LocationType.POINT:
        return Point(bbox[0], bbox[1])
    return box(*bbox)


def _offset_baseline(source: dict[str, Any]) -> float | None:
    raw_baseline = source.get("s2:processing_baseline")
    try:
        acquired = parse_acquired(source["datetime"])
    except (KeyError, ValueError):
        return read_baseline(raw_baseline)
    return parse_baseline(raw_baseline, acquired)


def pc_ndvi_tilejson(collection: str, item_id: str, baseline: float) -> str | None:
    """Return the PC data API NDVI TileJSON URL, or None if unsupported.

    The expression removes the L2A reflectance offset when ``baseline`` has it.
    """
    pc_collection_id = PC_NDVI_COLLECTIONS.get(collection)
    if pc_collection_id is None:
        return None
    query = urlencode(
        {
            "collection": pc_collection_id,
            "item": item_id,
            "expression": build_expression("ndvi", baseline),
            "asset_as_band": "true",
            "rescale": "-1,1",
            "colormap_name": "rdylgn",
        }
    )
    return f"{PC_TILEJSON_URL}?{query}"


def _absolute_href(href: Any) -> str | None:
    if isinstance(href, str) and href.startswith(("https://", "http://")):
        return href
    return None


def to_feature(
    product: dict[str, Any], provider: str, collection: str
) -> dict[str, Any]:
    """Build a curated GeoJSON Feature from one EODAG product dict."""
    source = product.get("properties") or {}
    assets = product.get("assets") or {}
    preview = assets.get("preview.png") or {}
    self_link = next(
        (
            link.get("href")
            for link in product.get("links") or []
            if link.get("rel") == "self"
        ),
        None,
    )
    item_id = product.get("id") or source.get("id")
    properties: dict[str, Any] = {
        "provider": provider,
        "collection": collection,
        "datetime": source.get("datetime"),
        "cloud_cover": source.get("eo:cloud_cover"),
    }
    optional: dict[str, str | None] = {
        "quicklook": _absolute_href(source.get("eodag:quicklook"))
        or _absolute_href(preview.get("href")),
        "download_link": _absolute_href(source.get("eodag:download_link")),
        "stac_item": _absolute_href(self_link),
    }
    if provider == PC_PROVIDER and item_id:
        baseline = _offset_baseline(source)
        if baseline is not None:
            optional["ndvi_tilejson"] = pc_ndvi_tilejson(collection, item_id, baseline)
    properties.update({k: v for k, v in optional.items() if v is not None})
    return {
        "type": "Feature",
        "id": item_id,
        "geometry": product.get("geometry"),
        "properties": properties,
    }


def _cache_key(inputs: EodagSearchInput, geometry: BaseGeometry) -> str:
    payload = inputs.model_dump(
        mode="json",
        include={
            "provider",
            "collection",
            "start_date",
            "end_date",
            "cloud_cover_max",
            "limit",
        },
    )
    payload["geometry"] = geometry.wkt
    return json.dumps(payload, sort_keys=True)


class EodagBackend:
    """Searches EODAG providers; the gateway is created on first use."""

    def __init__(self) -> None:
        self._dag: EODataAccessGateway | None = None

    def _gateway(self) -> EODataAccessGateway:
        if self._dag is None:
            self._dag = EODataAccessGateway()
        return self._dag

    def search(
        self,
        inputs: EodagSearchInput,
        bbox: tuple[float, float, float, float],
        polygon: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Search the provider and return a GeoJSON FeatureCollection dict.

        Raises:
            ProcessorExecuteError: When the collection is not offered by the
                provider, the search parameters are rejected, or the provider
                cannot be searched.
        """
        geometry = search_geometry(inputs.location_type, bbox, polygon)
        key = _cache_key(inputs, geometry)
        cached = _cache.get(key)
        if cached is not None:
            return cached

        result = self._search_uncached(inputs, geometry)
        _cache.set(key, result)
        return result

    def search_products(
        self,
        *,
        collection: str,
        provider: str,
        geometry: BaseGeometry,
        start: date,
        end: date,
        cloud_cover_max: float | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Search the provider and return the raw EODAG product dicts.

        Raises:
            ProcessorExecuteError: When the collection is not offered by the
                provider, the search parameters are rejected, or the provider
                cannot be searched.
        """
        filters: dict[str, Any] = {}
        if cloud_cover_max is not None:
            filters["eo:cloud_cover"] = cloud_cover_max
        try:
            results = self._gateway().search(
                collection=collection,
                start=start.isoformat(),
                end=f"{end.isoformat()}T23:59:59Z",
                geom=geometry,
                provider=provider,
                limit=limit,
                raise_errors=True,
                **filters,
            )
        except (
            UnsupportedProvider,
            UnsupportedCollection,
            NoMatchingCollection,
        ) as exc:
            logger.warning(
                "EODAG collection %s unavailable on %s: %s",
                collection,
                provider,
                exc,
            )
            raise ProcessorExecuteError(
                _("Collection {collection} is not available on {provider}.").format(
                    collection=collection, provider=provider
                )
            ) from exc
        except EodagValidationError as exc:
            logger.warning("EODAG rejected the search parameters: %s", exc)
            raise ProcessorExecuteError(
                _("Invalid inputs: {errors}").format(errors=exc)
            ) from exc
        except EodagError as exc:
            logger.error("EODAG search on %s failed: %s", provider, exc)
            raise ProcessorExecuteError(
                _("Provider {provider} could not be searched.").format(
                    provider=provider
                )
            ) from exc
        return [product.as_dict() for product in results]

    def _search_uncached(
        self, inputs: EodagSearchInput, geometry: BaseGeometry
    ) -> dict[str, Any]:
        products = self.search_products(
            collection=inputs.collection,
            provider=inputs.provider,
            geometry=geometry,
            start=inputs.start_date,
            end=inputs.end_date,
            cloud_cover_max=inputs.cloud_cover_max,
            limit=inputs.limit,
        )
        features = [
            to_feature(product, inputs.provider, inputs.collection)
            for product in products
        ]
        return {"type": "FeatureCollection", "features": features}

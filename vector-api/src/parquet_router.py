"""Parquet Router for Vector API - OGC API Features style endpoints.

This module provides FastAPI routes for exposing GeoParquet files through
an OGC-compliant API interface under the /parquet namespace.
"""

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Dict, List, Optional

import anyio
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import TypeAdapter

from agri_i18n import _

from .config import PARQUET_COLLECTIONS, PARQUET_PREFIX, external_base_url
from .duckdb_manager import (
    DuckDBManager,
    DuckDBSpatialExtensionError,
    FeatureTooLargeError,
    ParquetSchemaInfo,
    RawGeoJSON,
    get_shared_manager,
    property_columns,
    run_duckdb_request,
)

logger = logging.getLogger(__name__)

# OGC standard CRS for WGS84 longitude/latitude
OGC_CRS84 = "http://www.opengis.net/def/crs/OGC/1.3/CRS84"

router = APIRouter(prefix=PARQUET_PREFIX, tags=["Parquet Collections"])

_JSON_ADAPTER: TypeAdapter[Any] = TypeAdapter(Any)
JSON_MEDIA_TYPE: str = "application/json"

# Matched by substring in this order, first hit wins, so reordering changes the
# type of composite columns such as "STRUCT(n INTEGER, s VARCHAR)".
DUCKDB_JSON_SCHEMA_TYPES: tuple[tuple[str, str], ...] = (
    ("INTEGER", "integer"),
    ("BIGINT", "integer"),
    ("SMALLINT", "integer"),
    ("TINYINT", "integer"),
    ("DOUBLE", "number"),
    ("FLOAT", "number"),
    ("DECIMAL", "number"),
    ("VARCHAR", "string"),
    ("BOOLEAN", "boolean"),
    ("DATE", "string"),
    ("TIMESTAMP", "string"),
    ("TIME", "string"),
)


def validate_collection_exists(collection_id: str) -> Path:
    """Validate collection ID and check if Parquet file exists.

    Delegates to the shared DuckDBManager so that the path is always
    resolved from the manager's authoritative ``data_dir``.

    Args:
        collection_id: The collection identifier.

    Returns:
        Path to the validated Parquet file.

    Raises:
        HTTPException: 400 if the collection ID is invalid, 404 if the
            collection does not exist, 503 if the DuckDB spatial extension
            cannot be loaded.
    """
    try:
        manager = get_shared_manager()
        parquet_path = manager.get_parquet_path(collection_id)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=_(
                "Invalid collection ID. Only alphanumeric characters, "
                "underscores, and hyphens are allowed."
            ),
        )
    except DuckDBSpatialExtensionError as e:
        logger.error("Failed to initialize DuckDB manager: %s", e)
        raise HTTPException(
            status_code=503,
            detail=_(
                "Parquet service unavailable: DuckDB spatial extension could "
                "not be loaded. Please check server configuration."
            ),
        )

    if parquet_path is None:
        raise HTTPException(
            status_code=404,
            detail=_("Collection not found: {collection}").format(
                collection=collection_id
            ),
        )

    return parquet_path


def _feature_too_large(error: FeatureTooLargeError) -> HTTPException:
    """Map a feature above the page vertex budget to a translated 413."""
    logger.warning(
        "Refused feature in %s: %s vertices, page budget %s",
        error.collection_id,
        error.vertices,
        error.budget,
    )
    return HTTPException(
        status_code=413,
        detail=_(
            "Feature too large to be served in collection {collection}: "
            "{vertices} vertices, the limit is {limit}."
        ).format(
            collection=error.collection_id,
            vertices=error.vertices,
            limit=error.budget,
        ),
    )


def get_duckdb_manager() -> DuckDBManager:
    """Return the shared DuckDBManager singleton.

    Notes :
        A single connection is reused across all requests to avoid the overhead
        of loading the spatial extension on every call. Thread safety is handled
        internally by DuckDBManager via a per-instance lock.

    Raises:
        HTTPException: 503 if DuckDB spatial extension cannot be loaded.
    """
    try:
        return get_shared_manager()
    except DuckDBSpatialExtensionError as e:
        logger.error("Failed to initialize DuckDB manager: %s", e)
        raise HTTPException(
            status_code=503,
            detail=_(
                "Parquet service unavailable: DuckDB spatial extension could "
                "not be loaded. Please check server configuration."
            ),
        )


def build_links(request: Request, collection_id: Optional[str] = None) -> List[Dict]:
    """Build OGC-style links for responses.

    Args:
        request: FastAPI request object for URL building.
        collection_id: Optional collection ID for item-level links.

    Returns:
        List of link dictionaries.
    """
    base_url = external_base_url(request)
    links = []

    if collection_id:
        links.extend(
            [
                {
                    "href": f"{base_url}{PARQUET_COLLECTIONS}/{collection_id}",
                    "rel": "self",
                    "type": "application/json",
                    "title": "This collection",
                },
                {
                    "href": f"{base_url}{PARQUET_COLLECTIONS}/{collection_id}/items",
                    "rel": "items",
                    "type": "application/geo+json",
                    "title": "Items",
                },
                {
                    "href": f"{base_url}{PARQUET_COLLECTIONS}",
                    "rel": "parent",
                    "type": "application/json",
                    "title": "Collections",
                },
            ]
        )
    else:
        links.append(
            {
                "href": f"{base_url}{PARQUET_COLLECTIONS}",
                "rel": "self",
                "type": "application/json",
                "title": "Parquet Collections",
            }
        )

    return links


def _encode_json(value: Any) -> bytes:
    """Encode value exactly as FastAPI renders a dict[str, Any] response model.

    Validates, serializes in Pydantic's JSON mode (dates as ISO strings,
    decimals as strings), then encodes with the json.dumps arguments of
    Starlette's JSONResponse, so the worker thread produces the same bytes the
    event loop used to.
    """
    dumped = _JSON_ADAPTER.dump_python(
        _JSON_ADAPTER.validate_python(value), mode="json"
    )
    return json.dumps(
        dumped, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")
    ).encode("utf-8")


def _json_response(body: dict[str, Any]) -> Response:
    """Render a whole body through _encode_json."""
    return Response(_encode_json(body), media_type=JSON_MEDIA_TYPE)


def _feature_parts(feature: dict[str, Any]) -> list[bytes]:
    """Encode a feature as parts, with its geometry text passed through as is.

    Pops the geometry, so the RawGeoJSON text is released once encoded rather
    than held until the whole body is joined (#292). Every other key goes
    through _encode_json, and the key order is the one FastAPI emitted. The
    manager always sets "type" to "Feature", so it is written as a literal.
    """
    geometry = feature.pop("geometry")
    geometry_bytes = (
        geometry.text.encode("utf-8")
        if isinstance(geometry, RawGeoJSON)
        else _encode_json(geometry)
    )
    parts = [
        b'{"type":"Feature","id":',
        _encode_json(feature["id"]),
        b',"geometry":',
        geometry_bytes,
        b',"properties":',
        _encode_json(feature["properties"]),
    ]
    if "links" in feature:
        parts += [b',"links":', _encode_json(feature["links"])]
    parts.append(b"}")
    return parts


def _feature_response(body: dict[str, Any]) -> Response:
    """Render a single Feature, its geometry passed through."""
    return Response(b"".join(_feature_parts(body)), media_type=JSON_MEDIA_TYPE)


def _feature_collection_response(body: dict[str, Any]) -> Response:
    """Render a FeatureCollection, each geometry passed through.

    All parts are joined once, so the body is never copied more than once.
    """
    parts = [b'{"type":', _encode_json(body["type"]), b',"features":[']
    for index, feature in enumerate(body["features"]):
        if index > 0:
            parts.append(b",")
        parts += _feature_parts(feature)
    parts += [
        b'],"links":',
        _encode_json(body["links"]),
        b',"numberMatched":',
        _encode_json(body["numberMatched"]),
        b',"numberReturned":',
        _encode_json(body["numberReturned"]),
        b"}",
    ]
    return Response(b"".join(parts), media_type=JSON_MEDIA_TYPE)


def _render(
    renderer: Callable[[dict[str, Any]], Response],
    build: Callable[..., dict[str, Any]],
    *args: Any,
) -> Response:
    """Build a response body and render it, both in the calling worker thread."""
    return renderer(build(*args))


@router.get("/collections", response_class=JSONResponse, response_model=dict[str, Any])
async def list_collections(request: Request) -> Response:
    """List all available Parquet collections.

    Args:
        request: FastAPI request object for URL building.

    Returns:
        OGC API Features style collection listing, auto-discovering
        all *.parquet files in the configured data directory.
    """
    return await run_duckdb_request(_render, _json_response, _collections_body, request)


def _collections_body(request: Request) -> dict[str, Any]:
    """Build the GET /parquet/collections response body."""
    try:
        manager = get_duckdb_manager()
        collections = [
            _collection_entry(request, manager, parquet_file)
            for parquet_file in manager.list_parquet_files()
        ]
        return {
            "collections": collections,
            "links": build_links(request),
            "numberMatched": len(collections),
            "numberReturned": len(collections),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error listing collections: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=_("Internal server error"))


def _collection_entry(
    request: Request, manager: DuckDBManager, parquet_file: dict[str, Any]
) -> dict[str, Any]:
    """Build one collection of the listing, without an extent if its schema fails."""
    collection_id = parquet_file["id"]
    try:
        schema: ParquetSchemaInfo = manager.get_parquet_schema(collection_id)
    except Exception as e:
        logger.warning(
            "Could not get schema for %s: %s", collection_id, e, exc_info=True
        )
        return {
            "id": collection_id,
            "title": parquet_file["title"],
            "description": f"Parquet file: {collection_id}",
            "links": build_links(request, collection_id),
        }
    extent = None
    if schema.get("bbox"):
        extent = {"spatial": {"bbox": [schema["bbox"]], "crs": OGC_CRS84}}
    return {
        "id": collection_id,
        "title": parquet_file["title"],
        "description": f"GeoParquet collection: {collection_id}",
        "extent": extent,
        "itemType": "feature",
        "crs": [OGC_CRS84],
        "links": build_links(request, collection_id),
    }


@router.get(
    "/collections/{collection_id}",
    response_class=JSONResponse,
    response_model=dict[str, Any],
)
async def get_collection(request: Request, collection_id: str) -> Response:
    """Get metadata for a specific Parquet collection.

    Args:
        request: FastAPI request object for URL building.
        collection_id: The collection identifier (Parquet filename without extension).

    Returns:
        OGC API Features style collection metadata.
    """
    return await run_duckdb_request(
        _render, _json_response, _collection_body, request, collection_id
    )


def _collection_body(request: Request, collection_id: str) -> dict[str, Any]:
    """Build the GET /parquet/collections/{id} response body."""
    try:
        # Validate collection exists before opening DB connection
        validate_collection_exists(collection_id)

        manager = get_duckdb_manager()
        schema: ParquetSchemaInfo = manager.get_parquet_schema(collection_id)

        extent = None
        if schema.get("bbox"):
            extent = {
                "spatial": {
                    "bbox": [schema["bbox"]],
                    "crs": OGC_CRS84,
                }
            }

        queryables = [
            {"name": col["name"], "type": col["type"]}
            for col in property_columns(schema)
        ]

        return {
            "id": collection_id,
            "title": collection_id.replace("_", " ").title(),
            "description": f"GeoParquet collection with {schema['feature_count']} features",
            "extent": extent,
            "itemType": "feature",
            "crs": [OGC_CRS84],
            "storageCrs": OGC_CRS84,
            "links": build_links(request, collection_id),
            "queryables": queryables,
            "numberMatched": schema["feature_count"],
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting collection %s: %s", collection_id, e, exc_info=True)
        raise HTTPException(status_code=500, detail=_("Internal server error"))


@router.get(
    "/collections/{collection_id}/items",
    response_class=JSONResponse,
    response_model=dict[str, Any],
)
async def get_items(
    request: Request,
    collection_id: str,
    limit: int = Query(
        default=10, ge=1, le=10000, description="Number of items to return"
    ),
    offset: int = Query(default=0, ge=0, description="Number of items to skip"),
    bbox: Optional[str] = Query(
        default=None,
        description="Bounding box filter: minx,miny,maxx,maxy",
    ),
) -> Response:
    """Get items from a Parquet collection.

    Args:
        request: FastAPI request object for URL building.
        collection_id: The collection identifier.
        limit: Maximum number of items to return (default: 10, max: 10000).
        offset: Number of items to skip for pagination.
        bbox: Optional bounding box filter as comma-separated values.

    Returns:
        GeoJSON FeatureCollection.
    """
    return await run_duckdb_request(
        _render,
        _feature_collection_response,
        _items_body,
        request,
        collection_id,
        limit,
        offset,
        bbox,
    )


def _invalid_bbox(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=detail)


def _parse_bbox(bbox: str) -> tuple[float, float, float, float]:
    """Parse ``minx,miny,maxx,maxy`` into four WGS84 floats.

    Raises:
        HTTPException: 400 with a translated detail naming the first rule the
            value breaks. NaN and infinities fail the range checks.
    """
    try:
        parts = [float(x.strip()) for x in bbox.split(",")]
    except ValueError:
        parts = []
    if len(parts) != 4:
        raise _invalid_bbox(
            _(
                "Invalid bbox: expected four comma-separated numbers "
                "minx,miny,maxx,maxy."
            )
        )
    min_lon, min_lat, max_lon, max_lat = parts
    if not (-180 <= min_lon <= 180 and -180 <= max_lon <= 180):
        raise _invalid_bbox(_("Invalid bbox: longitudes must be between -180 and 180."))
    if not (-90 <= min_lat <= 90 and -90 <= max_lat <= 90):
        raise _invalid_bbox(_("Invalid bbox: latitudes must be between -90 and 90."))
    if min_lon >= max_lon:
        raise _invalid_bbox(_("Invalid bbox: minx must be less than maxx."))
    if min_lat >= max_lat:
        raise _invalid_bbox(_("Invalid bbox: miny must be less than maxy."))
    return (min_lon, min_lat, max_lon, max_lat)


def _items_body(
    request: Request,
    collection_id: str,
    limit: int,
    offset: int,
    bbox: str | None,
) -> dict[str, Any]:
    """Build the GET .../items response body."""
    try:
        bbox_tuple = _parse_bbox(bbox) if bbox else None

        # Validate collection exists before opening DB connection
        validate_collection_exists(collection_id)

        manager = get_duckdb_manager()
        result = manager.query_items(
            collection_id=collection_id,
            limit=limit,
            offset=offset,
            bbox=bbox_tuple,
            raw_geometry=True,
        )

        return {
            "type": "FeatureCollection",
            "features": result["features"],
            "links": _items_links(request, collection_id, limit, offset, bbox, result),
            "numberMatched": result["numberMatched"],
            "numberReturned": result["numberReturned"],
        }
    except HTTPException:
        raise
    except FeatureTooLargeError as e:
        raise _feature_too_large(e)
    except Exception as e:
        logger.error("Error getting items from %s: %s", collection_id, e, exc_info=True)
        raise HTTPException(status_code=500, detail=_("Internal server error"))


def _items_links(
    request: Request,
    collection_id: str,
    limit: int,
    offset: int,
    bbox: str | None,
    result: dict[str, Any],
) -> list[dict[str, str]]:
    """Build the self, collection, prev and next links of an items page.

    The paging links keep the page's limit and bbox filter.
    """
    base_url = external_base_url(request)
    query_params = f"limit={limit}"
    if bbox:
        query_params += f"&bbox={bbox}"
    items_url = f"{base_url}{PARQUET_COLLECTIONS}/{collection_id}/items?{query_params}"

    links: list[dict[str, str]] = [
        {
            "href": f"{items_url}&offset={offset}",
            "rel": "self",
            "type": "application/geo+json",
        },
        {
            "href": f"{base_url}{PARQUET_COLLECTIONS}/{collection_id}",
            "rel": "collection",
            "type": "application/json",
        },
    ]
    if offset > 0:
        links.append(
            {
                "href": f"{items_url}&offset={max(0, offset - limit)}",
                "rel": "prev",
                "type": "application/geo+json",
            }
        )
    next_offset = offset + result["numberReturned"]
    if next_offset < result["numberMatched"]:
        links.append(
            {
                "href": f"{items_url}&offset={next_offset}",
                "rel": "next",
                "type": "application/geo+json",
            }
        )
    return links


@router.get(
    "/collections/{collection_id}/items/{item_id}",
    response_class=JSONResponse,
    response_model=dict[str, Any],
)
async def get_item(request: Request, collection_id: str, item_id: str) -> Response:
    """Get a single item from a Parquet collection.

    Args:
        request: FastAPI request object for URL building.
        collection_id: The collection identifier.
        item_id: The item identifier (value of ID column or row number).

    Returns:
        GeoJSON Feature.
    """
    return await run_duckdb_request(
        _render, _feature_response, _item_body, request, collection_id, item_id
    )


def _item_body(request: Request, collection_id: str, item_id: str) -> dict[str, Any]:
    """Build the GET .../items/{itemId} response body."""
    try:
        # Try to convert item_id to int if it looks numeric
        parsed_id: int | str
        try:
            parsed_id = int(item_id)
        except ValueError:
            parsed_id = item_id

        # Validate collection exists before opening DB connection
        validate_collection_exists(collection_id)

        manager = get_duckdb_manager()
        feature = manager.get_item_by_id(collection_id, parsed_id, raw_geometry=True)
        if feature is None:
            raise HTTPException(
                status_code=404,
                detail=_("Item not found: {item} in collection {collection}").format(
                    item=item_id, collection=collection_id
                ),
            )
        feature["links"] = _item_links(request, collection_id, item_id)
        return feature
    except HTTPException:
        raise
    except FeatureTooLargeError as e:
        raise _feature_too_large(e)
    except Exception as e:
        logger.error(
            "Error getting item %s from %s: %s",
            item_id,
            collection_id,
            e,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=_("Internal server error"))


def _item_links(
    request: Request, collection_id: str, item_id: str
) -> list[dict[str, str]]:
    """Build the self and collection links of a single item."""
    base_url = external_base_url(request)
    return [
        {
            "href": f"{base_url}/parquet/collections/{collection_id}/items/{item_id}",
            "rel": "self",
            "type": "application/geo+json",
        },
        {
            "href": f"{base_url}/parquet/collections/{collection_id}",
            "rel": "collection",
            "type": "application/json",
        },
    ]


@router.get(
    "/collections/{collection_id}/queryables",
    response_class=JSONResponse,
    response_model=dict[str, Any],
)
async def get_queryables(request: Request, collection_id: str) -> Response:
    """Get queryable properties for a Parquet collection.

    Args:
        request: FastAPI request object for URL building.
        collection_id: The collection identifier.

    Returns:
        JSON Schema describing queryable properties.
    """
    return await run_duckdb_request(
        _render, _json_response, _queryables_body, request, collection_id
    )


def _queryables_body(request: Request, collection_id: str) -> dict[str, Any]:
    """Build the GET .../queryables response body."""
    try:
        # Validate collection exists before opening DB connection
        validate_collection_exists(collection_id)

        manager = get_duckdb_manager()
        schema: ParquetSchemaInfo = manager.get_parquet_schema(collection_id)

        properties = {
            column["name"]: {"type": _json_schema_type(column["type"])}
            for column in property_columns(schema)
        }
        base_url = external_base_url(request)

        return {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": f"{base_url}/parquet/collections/{collection_id}/queryables",
            "type": "object",
            "title": f"Queryables for {collection_id}",
            "properties": properties,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Error getting queryables for %s: %s", collection_id, e, exc_info=True
        )
        raise HTTPException(status_code=500, detail=_("Internal server error"))


def _json_schema_type(duckdb_type: str) -> str:
    """Return the JSON Schema type of a DuckDB column type, "string" by default."""
    upper = duckdb_type.upper()
    return next(
        (
            json_type
            for duckdb_name, json_type in DUCKDB_JSON_SCHEMA_TYPES
            if duckdb_name in upper
        ),
        "string",
    )


@router.post("/collections/{collection_id}/invalidate", response_class=JSONResponse)
async def invalidate_collection(collection_id: str) -> Dict[str, Any]:
    """Drop the cached materialized connection and schema of a collection.

    Called after an external rebuild (the manual CLI script or gis-pipeline's
    automatic trigger) swaps in a fresh .parquet and .duckdb file for this
    collection, so the next request re-opens the connection and reads the
    columns, feature count and extent from the current file instead of
    serving stale cached data. Idempotent: returns success whether or not
    anything was cached, and regardless of whether collection_id refers to a
    real collection at all.

    Args:
        collection_id: The collection identifier.

    Returns:
        Whether a cached connection was found and dropped.
    """
    invalidated = await anyio.to_thread.run_sync(_invalidate, collection_id)
    return {"collection_id": collection_id, "invalidated": invalidated}


def _invalidate(collection_id: str) -> bool:
    """Close the collection's cached connection, waiting for its running query."""
    return get_duckdb_manager().invalidate_materialized(collection_id)

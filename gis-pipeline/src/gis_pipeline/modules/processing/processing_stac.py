"""STAC items and collections built from COG metadata, and their publication."""

from __future__ import annotations

import contextlib
import re
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, overload

import geopandas as gpd
import numpy as np
import structlog
from dateutil.parser import parse
from pydantic import BaseModel, Field, ValidationError
from pystac import Asset, Collection, Extent, Item, SpatialExtent, TemporalExtent
from requests import RequestException, Response, Session
from requests.adapters import HTTPAdapter, Retry
from shapely.geometry import box
from stac_pydantic.collection import Collection as PydanticCollection
from stac_pydantic.item import Item as PydanticItem
from structlog.typing import FilteringBoundLogger

from gis_pipeline.core.config import Config
from gis_pipeline.core.logging_setup import handle_error
from gis_pipeline.services.mapping import (
    STAC_COLLECTION_TEMPLATE,
    STAC_ITEM_TEMPLATE,
    ColumnMappings,
    DatePatterns,
    DefaultMetadata,
)

logger = structlog.get_logger()


# ---------------------------------------
# Precomputed constants
# ---------------------------------------
# precompute datetime keys and their case variants once
_DATETIME_KEYS_LOWER = ColumnMappings.DATETIME.value.all_names()


# ---------------------------------------
# Helper functions
# ---------------------------------------
def _ensure_datetime_with_tz(dt: object) -> datetime | None:
    """Ensure a datetime object is timezone-aware (UTC).

    Args:
        dt: A date, datetime or date string; anything else gives None.

    Returns:
        Timezone-aware datetime object, or None when ``dt`` is not a date,
        a datetime or a parseable string.

    Notes:
        STAC requires datetime fields to be timezone-aware.
    """
    if isinstance(dt, str):
        try:
            dt = parse(dt)
        except Exception:  # noqa: BLE001 - unparseable date means no date
            return None

    # Handle date and datetime objects
    if isinstance(dt, date) and not isinstance(dt, datetime):
        return datetime(dt.year, dt.month, dt.day, tzinfo=UTC)

    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)

    logger.debug("datetime_value_invalid", value=repr(dt))
    return None


@overload
def _clean_metadata(obj: dict) -> dict: ...


@overload
def _clean_metadata(obj: list) -> list: ...


@overload
def _clean_metadata(obj: object) -> object: ...


def _clean_metadata(obj: object) -> object:
    """Recursively clean metadata for STAC compliance.

    Args:
        obj: The input metadata object (dict, list, or primitive).

    Returns:
        Cleaned metadata object.
    """
    # If given a numpy scalar at top level, convert it to native Python type
    if isinstance(obj, np.generic):
        with contextlib.suppress(Exception):
            obj = obj.item()
    if isinstance(obj, dict):  # Recursively clean dictionary values
        return {k: _clean_metadata(v) for k, v in obj.items()}
    elif isinstance(obj, list):  # Recursively clean list elements
        return [_clean_metadata(v) for v in obj]
    elif isinstance(obj, float) and (
        np.isnan(obj) or np.isinf(obj)
    ):  # Handle NaN and Inf
        return None
    elif isinstance(obj, (date, datetime)):  # Convert dates/datetimes to ISO strings
        return obj.isoformat().replace("+00:00", "Z")
    else:
        return obj


def _parse_xml_metadata(xml_path: Path) -> dict:
    """Parse XML metadata from a file into a dictionary.

    Args:
        xml_path: Path to the XML metadata file.

    Returns:
        The band descriptions, or ``DefaultMetadata`` defaults when the file is
        missing, unreadable or has none.
    """
    logger.info("aux_xml_parsing", path=str(xml_path))

    try:
        if not _is_readable_aux_xml(xml_path):
            return DefaultMetadata.get_defaults()
        properties = _read_band_descriptions(xml_path)
    except ET.ParseError as e:
        logger.error("aux_xml_parse_failed", path=str(xml_path), error=str(e))
        return DefaultMetadata.get_defaults()
    except FileNotFoundError as e:
        logger.error("aux_xml_not_found", path=str(xml_path), error=str(e))
        return DefaultMetadata.get_defaults()
    except PermissionError as e:
        logger.error("aux_xml_permission_denied", path=str(xml_path), error=str(e))
        return DefaultMetadata.get_defaults()
    except Exception as e:  # noqa: BLE001 - falls back to default metadata
        logger.error("aux_xml_read_failed", path=str(xml_path), error=str(e))
        return DefaultMetadata.get_defaults()

    if not properties:
        logger.warning("aux_xml_no_band_descriptions", path=str(xml_path))
        return DefaultMetadata.get_defaults()

    return properties


def _is_readable_aux_xml(xml_path: Path) -> bool:
    """Return True when ``xml_path`` is an existing file, logging why otherwise.

    Args:
        xml_path: Path to the XML metadata file.
    """
    if not xml_path.exists():
        logger.warning("aux_xml_missing", path=str(xml_path))
        return False
    if not xml_path.is_file():
        logger.warning("aux_xml_not_a_file", path=str(xml_path))
        return False
    return True


def _read_band_descriptions(xml_path: Path) -> dict[str, str]:
    """Read the ``Description`` of every ``PAMRasterBand`` in an aux.xml file.

    Args:
        xml_path: Path to the XML metadata file.

    Returns:
        ``band_<n>_description`` -> description, for the bands that have one.

    Raises:
        ET.ParseError: If the file is not well-formed XML.
        OSError: If the file cannot be read.
    """
    properties: dict[str, str] = {}
    root = ET.parse(xml_path).getroot()
    for band in root.findall(".//PAMRasterBand"):
        band_num = band.attrib.get("band")
        desc_elem = band.find("Description")
        if band_num and desc_elem is not None and desc_elem.text:
            properties[f"band_{band_num}_description"] = desc_elem.text

    logger.info("aux_xml_band_descriptions_extracted", descriptions=properties)
    return properties


def _extract_datetime_from_metadata(metadata: dict | None) -> datetime | None:
    """Extract datetime from metadata only.

    Args:
        metadata: Metadata dictionary.
    """
    if not metadata:
        return None

    # 1) explicit keys and common raster tag keys (case-insensitive)
    meta_lc = (
        {k.lower(): v for k, v in metadata.items()}
        if isinstance(metadata, dict)
        else {}
    )

    for key_lc in _DATETIME_KEYS_LOWER:
        if key_lc in meta_lc:
            val = meta_lc[key_lc]
            logger.debug("datetime_found_in_metadata", key=key_lc, value=val)
            dt = _ensure_datetime_with_tz(val)
            if dt is not None:
                return dt

    # 2) shallow nested values
    for v in metadata.values():
        if isinstance(v, (str, date, datetime)):
            dt = _ensure_datetime_with_tz(v)
            if dt is not None:
                return dt

    return None


def _extract_datetime_from_filename(filename: str | None) -> datetime | None:
    """Extract datetime from filename using fast regex + manual parsing.

    Args:
        filename: Filename string.

    Returns:
        The first valid timestamp or date in the name, else January 1st of a
        standalone 19xx/20xx year, else None.
    """
    if not filename:
        return None

    for pat in DatePatterns.PATTERNS.value:
        m = re.search(pat, filename)
        if m:
            dt = _datetime_from_digits(m.group(0))
            if dt is not None:
                return dt

    return _year_start_from_filename(filename)


def _datetime_from_digits(val: str) -> datetime | None:
    """Build a UTC datetime from a ``YYYYMMDD[_T-]HHMMSS`` or ``YYYYMMDD`` match.

    Args:
        val: Matched digits, optionally with one ``_``, ``T`` or ``-`` separator.

    Returns:
        The datetime, or None when the digits are not a valid date or time.
    """
    cleaned = re.sub(r"[_T-]", "", val)

    if len(cleaned) == 14 and cleaned.isdigit():
        with contextlib.suppress(ValueError):
            return datetime(
                int(cleaned[0:4]),
                int(cleaned[4:6]),
                int(cleaned[6:8]),
                int(cleaned[8:10]),
                int(cleaned[10:12]),
                int(cleaned[12:14]),
                tzinfo=UTC,
            )

    if len(val) == 8 and val.isdigit():
        with contextlib.suppress(ValueError):
            return datetime(int(val[0:4]), int(val[4:6]), int(val[6:8]), tzinfo=UTC)

    return None


def _year_start_from_filename(filename: str) -> datetime | None:
    """Return January 1st (UTC) of a standalone 19xx/20xx year in ``filename``.

    Args:
        filename: Filename string.
    """
    m = re.search(DatePatterns.YEAR_PATTERN.value, filename)
    if m is None:
        return None
    return datetime(int(m.group("year")), 1, 1, tzinfo=UTC)


def _extract_datetime_from_sources(
    metadata: dict | None = None,
    filename: str | None = None,
) -> datetime:
    """Try metadata first, then filename, else fallback.

    Args:
        metadata: Raster properties or tags.
        filename: File path or name of the raster.

    Returns:
        The first datetime found, else ``Config.DEFAULT_DATETIME``.
    """
    # 1. Try metadata
    dt = _extract_datetime_from_metadata(metadata)
    if dt:
        return dt

    # 2. Try filename
    dt = _extract_datetime_from_filename(filename)
    if dt:
        return dt

    # 3. Final fallback
    return Config.DEFAULT_DATETIME


# ---------------------------------------
# STAC Item processing
# ---------------------------------------
def _create_stac_item_from_raster(
    raster_dict: dict, unique_id: str, asset_key: str = "data"
) -> Item:
    """Create a STAC Item from raster data.

    Args:
        raster_dict: Dictionary containing raster metadata and properties.
        unique_id: Unique identifier for the item.
        asset_key: Asset key name. e.g. "ndvi", "classification", "DEM", "soil".

    Returns:
        pystac.Item: The generated STAC Item.

    Raises:
        ValueError: If ``raster_dict`` has no geometry or no bbox.
    """
    geometry, bbox = _required_geometry_and_bbox(raster_dict)
    template = STAC_ITEM_TEMPLATE.copy()
    raster_props = _collect_raster_properties(raster_dict)
    dt_value = _resolve_item_datetime(raster_dict)

    properties = template["properties"].copy()
    properties.update(_clean_metadata(raster_props))
    properties.update(
        {
            "datetime": dt_value,
            "updated": Config.NOW_DATETIME,
            "title": unique_id,
            "source": "cog_processing",
            "description": raster_dict.get("description"),
        }
    )
    properties = {key: value for key, value in properties.items() if value is not None}

    item = Item(
        id=unique_id,
        geometry=geometry,
        bbox=bbox,
        datetime=dt_value,
        properties=properties,
        stac_extensions=raster_dict.get("stac_extensions")
        or template.get("stac_extensions", []),
    )

    _add_cog_asset(item, raster_dict, asset_key)
    _add_render_assets(item, raster_dict)

    return item


def _required_geometry_and_bbox(raster_dict: dict) -> tuple[dict, list]:
    """Return the geometry and bbox of a raster, which an item cannot lack.

    Args:
        raster_dict: Raster metadata.

    Returns:
        ``(geometry, bbox)``.

    Raises:
        ValueError: If either is missing.
    """
    geometry = raster_dict.get("geometry")
    if geometry is None:
        error_msg = "Raster data does not contain geometry information."
        handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

    bbox = raster_dict.get("bbox")
    if bbox is None:
        error_msg = "Raster data does not contain bbox information."
        handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

    return geometry, bbox


def _collect_raster_properties(raster_dict: dict) -> dict:
    """Merge the raster metadata, else the aux.xml band descriptions, into properties.

    The ``properties`` dict of ``raster_dict`` is updated in place and returned:
    the datetime lookup that follows reads the merged values.

    Args:
        raster_dict: Raster metadata.

    Returns:
        The raster properties.
    """
    raster_props = raster_dict.get("properties", {})
    if "metadata" in raster_dict:
        raster_props.update(raster_dict.get("metadata", {}))
    else:
        file_url = raster_dict.get("file_url")
        if file_url:
            aux_path = Path(file_url).with_suffix(".aux.xml")
            raster_props.update(_parse_xml_metadata(aux_path))
    return raster_props


def _resolve_item_datetime(raster_dict: dict) -> datetime:
    """Return the item datetime: the explicit one, else one found in the sources.

    Args:
        raster_dict: Raster metadata.

    Returns:
        A UTC datetime, ``Config.DEFAULT_DATETIME`` when none can be parsed.
    """
    dt_raw = raster_dict.get("datetime")
    if dt_raw is None:
        dt_raw = _extract_datetime_from_sources(
            metadata=raster_dict.get("properties", {}) or raster_dict.get("tags", {}),
            filename=raster_dict.get("file_url"),
        )

    dt_value = _ensure_datetime_with_tz(dt_raw)
    return dt_value if dt_value is not None else Config.DEFAULT_DATETIME


def _add_cog_asset(item: Item, raster_dict: dict, asset_key: str) -> None:
    """Attach the COG itself as the item's main asset, when it has an href.

    Args:
        item: STAC Item to attach the asset to.
        raster_dict: Raster metadata.
        asset_key: Asset key name.
    """
    # `href` is the public URL; `file_url` is the local path kept for older
    # callers that never set one.
    asset_href = raster_dict.get("href") or raster_dict.get("file_url")
    if not asset_href:
        return
    cog_bands = (raster_dict.get("assets") or {}).get("cog", {}).get("bands")
    item.add_asset(
        asset_key,
        Asset(
            href=asset_href,
            media_type="image/tiff; application=geotiff; profile=cloud-optimized",
            roles=["data"],
            extra_fields=({"bands": _clean_metadata(cog_bands)} if cog_bands else None),
        ),
    )


def _add_render_assets(item: Item, raster_dict: dict) -> None:
    """Attach the raster-api renderings of the COG to the item.

    The main asset is the COG itself, a download; these are the URLs that let a
    client display the same pixels without fetching the file. The ``cog`` entry
    is skipped because it is the same file already published under
    ``asset_key``.

    Args:
        item: STAC Item to attach the assets to.
        raster_dict: Raster metadata, whose ``assets`` key holds the
            renderings built by ``prepare_cog_metadata_for_stac``.
    """
    for key, asset in (raster_dict.get("assets") or {}).items():
        if key == "cog" or not asset.get("href"):
            continue
        item.add_asset(
            key,
            Asset(
                href=asset["href"],
                media_type=asset.get("type"),
                roles=asset.get("roles"),
                title=asset.get("title"),
            ),
        )


def _build_single_stac_item(raster_dict: dict, idx: int, source_name: str) -> Item:
    """Build one STAC Item from a raster metadata dict.

    Args:
        raster_dict: Metadata for a single raster.
        idx: Loop index used to generate a fallback item ID.
        source_name: Source label attached to the item properties.

    Returns:
        A pystac.Item built from the raster metadata.

    Raises:
        ValueError: If ``raster_dict`` is not a dict or the item cannot be created.
    """
    if not isinstance(raster_dict, dict):
        error_msg = f"Raster data {idx} is not a dictionary: {type(raster_dict)}"
        handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

    # Generate unique ID
    unique_id = raster_dict.get("id", f"{source_name}_{idx}")
    logger.debug("stac_item_building", index=idx, item=unique_id)

    # Create the STAC item
    item = _create_stac_item_from_raster(raster_dict=raster_dict, unique_id=unique_id)

    if not isinstance(item, Item):
        error_msg = f"Failed to create valid Item object: {type(item)}"
        handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

    item.properties.update({"source": source_name})
    logger.debug("stac_item_built", item=unique_id)
    return item


def _validate_stac_items(items: list[Item]) -> None:
    """Validate each STAC item against the pystac schema.

    Args:
        items: List of pystac.Item objects to validate.
    """
    for item in items:
        if hasattr(item, "to_dict"):
            validate_stac(item.to_dict(), stac_type="item")
        else:
            validate_stac(item, stac_type="item")


def build_stac_items_from_cog(
    raster_metadata_list: list[dict], source_name: str = "Python gis_pipeline"
) -> list[Item]:
    """Build STAC items from a list of raster metadata dictionaries.

    Args:
        raster_metadata_list: List of dictionaries containing raster metadata.
        source_name: Name of the source for provenance tracking.

    Returns:
        list: List of STAC items created from the raster metadata.
    """
    logger.info("stac_items_building", count=len(raster_metadata_list))

    items: list[Item] = []
    errors: list[str] = []

    for idx, raster_dict in enumerate(raster_metadata_list):
        try:
            items.append(_build_single_stac_item(raster_dict, idx, source_name))
        except Exception as e:  # noqa: BLE001 - one bad item must not drop the others
            logger.error("stac_item_failed", index=idx, error=str(e))
            errors.append(f"Error creating STAC item {idx}: {e}")

    if not items and errors:
        error_msg = f"Failed to create any STAC items. Errors: {errors}"
        handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

    if errors:
        logger.warning(
            "stac_items_built_with_errors", count=len(items), errors=len(errors)
        )

    logger.info("stac_items_built", count=len(items))

    # Validate all STAC items
    _validate_stac_items(items)
    return items


# ---------------------------------------
# STAC Collection processing
# ---------------------------------------
def _compute_spatial_extent(items: list[Item]) -> SpatialExtent:
    """Compute the bounding box for a list of STAC items.

    Args:
        items: List of pystac.Item objects, each with a valid ``bbox``.

    Returns:
        SpatialExtent covering all items.

    Raises:
        ValueError: If any item is missing a valid bbox.
    """
    boxes = []
    # Check if all items have a valid bbox
    for item in items:
        if not hasattr(item, "bbox") or not item.bbox:
            error_msg = f"Item {item.id} does not have a valid bbox."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)
        boxes.append(box(*item.bbox))
    all_bounds = gpd.GeoSeries(boxes).total_bounds
    return SpatialExtent([list(all_bounds)])


def _compute_temporal_extent(items: list[Item]) -> TemporalExtent:
    """Compute the datetime range for a list of STAC items.

    Args:
        items: List of pystac.Item objects.

    Returns:
        TemporalExtent spanning the earliest and latest item datetimes.

    Raises:
        ValueError: If no items carry a datetime value.
    """
    datetimes = [item.datetime for item in items if getattr(item, "datetime", None)]
    if not datetimes:
        error_msg = "No datetime found in items to create the collection."
        handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)
    return TemporalExtent([[min(datetimes), max(datetimes)]])


def build_stac_collection_from_items(
    items: list[Item], collection_id: str
) -> Collection:
    """Create a STAC Collection from a list of pystac.Item objects.

    Args:
        items: List of pystac.Item objects.
        collection_id: Collection identifier.

    Returns:
        pystac.Collection: The generated STAC Collection.
    """
    logger.info("stac_collection_building", collection=collection_id)

    if not items:
        error_msg = "The list of items is empty."
        handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

    spatial_extent = _compute_spatial_extent(items)
    temporal_extent = _compute_temporal_extent(items)
    extent = Extent(spatial=spatial_extent, temporal=temporal_extent)

    template = STAC_COLLECTION_TEMPLATE.copy()
    template["id"] = collection_id
    template["description"] = "A STAC Collection generated from Python"
    template["extent"] = extent
    template["title"] = collection_id

    collection = Collection(**template)
    logger.info("stac_collection_built", collection=collection_id, items=len(items))

    # Validate STAC collection
    if hasattr(collection, "to_dict"):
        validate_stac(stac_obj=collection.to_dict(), stac_type="collection")
    else:
        validate_stac(stac_obj=collection, stac_type="collection")
    return collection


# ---------------------------------------
# STAC API interaction functions
# ---------------------------------------
def validate_stac(stac_obj: dict, stac_type: str) -> None:
    """Validate a STAC object (item or collection) using Pydantic models.

    Args:
        stac_obj: The STAC object as a dictionary.
        stac_type: Either 'item' or 'collection'.

    Raises:
        ValueError: If ``stac_type`` is unknown or the object is not valid STAC.
    """
    if stac_type not in ("item", "collection"):
        error_msg = (
            "stac_type must be either 'item' or 'collection'. "
            f"It is currently: {stac_type}"
        )
        handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

    try:
        if stac_type == "item":
            PydanticItem(**stac_obj)
        else:
            PydanticCollection(**stac_obj)
        logger.info("stac_validated", stac_type=stac_type)
    except ValidationError as e:
        error_msg = f"STAC {stac_type} validation error: {e!s}"
        handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)
    except Exception as e:  # noqa: BLE001 - re-raised as ValueError
        error_msg = f"Unexpected error during STAC {stac_type} validation: {e!s}"
        handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)


class StacApiResponse(BaseModel):
    """Structured and validated response for STAC API operations."""

    success: bool = Field(..., description="Whether the operation succeeded")
    status_code: int = Field(..., description="HTTP status code")
    message: str = Field(..., description="Informative message about the result")
    data: Any | None = Field(None, description="Payload data (JSON or pystac object)")


class StacApiClient:
    """Publish one collection and its items to the STAC API, with HTTP retries."""

    def __init__(
        self,
        api_url: str,
        collection_id: str,
        stac_collection: Collection,  # pystac.Collection
        stac_items: list[Item],  # list of pystac.Item
        retries: int = 3,
        backoff_factor: float = 0.3,
        logger: FilteringBoundLogger | None = None,
    ) -> None:
        """Initialize the STAC API client with the base URL.

        Args:
            api_url: Internal STAC API base URL.
            collection_id: Collection the items belong to.
            stac_collection: Collection to POST.
            stac_items: Items to upsert.
            retries: Retries on connection errors and 500, 502, 503 and 504 responses.
            backoff_factor: Backoff factor between retries.
            logger: Logger to use instead of the module's structlog logger.
        """
        self.api_url = api_url
        self.collection_id = collection_id
        self.stac_collection = stac_collection
        self.stac_items = stac_items

        self.logger = logger if logger is not None else structlog.get_logger()

        self.session = Session()
        retry_strategy = Retry(
            total=retries,
            backoff_factor=backoff_factor,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["GET", "POST", "DELETE", "PUT"],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    def _request(
        self, method: str, endpoint: str, payload: dict[str, Any] | None = None
    ) -> StacApiResponse:
        """Send one HTTP request and wrap the response.

        The session retries 500, 502, 503 and 504 responses.

        Args:
            method: HTTP method (e.g., GET, POST, DELETE, PUT).
            endpoint: API endpoint (e.g., '/collections').
            payload: JSON payload for POST/PUT requests.

        Returns:
            StacApiResponse: Structured response object; a network error gives
            ``success=False`` and ``status_code=0``.
        """
        url = f"{self.api_url}{endpoint}"
        self.logger.info(
            "stac_request_sending", method=method, url=url, payload=payload
        )

        try:
            response = self.session.request(
                method=method.upper(),
                url=url,
                headers={"Content-Type": "application/json"},
                json=_clean_metadata(payload),
                timeout=30,
            )
            self.logger.info(
                "stac_response_received",
                status=response.status_code,
                body=response.text,
            )
            return self._to_api_response(response)
        except RequestException as e:
            self.logger.error(
                "stac_request_failed", method=method, url=url, error=str(e)
            )
            return StacApiResponse(
                success=False, status_code=0, message=f"Network error: {e}"
            )

    @staticmethod
    def _to_api_response(response: Response) -> StacApiResponse:
        """Wrap an HTTP response, decoding a JSON body and keeping any other as text.

        Args:
            response: Response returned by the session.

        Returns:
            StacApiResponse: Structured response object.
        """
        data = None
        if response.content:
            try:
                data = response.json()
            except ValueError:
                data = response.text

        return StacApiResponse(
            success=response.ok,
            status_code=response.status_code,
            message=(
                "Success"
                if response.ok
                else f"Error {response.status_code}: {response.text}"
            ),
            data=data,
        )

    def post_collection(self) -> StacApiResponse:
        """Post a STAC collection to the API.

        Returns:
            StacApiResponse: Structured response object.
        """
        self.logger.info("stac_collection_posting", collection=self.collection_id)
        collection_dict = _clean_metadata(self.stac_collection.to_dict())
        resp = self._request(
            method="POST",
            endpoint="/collections",
            payload=collection_dict,
        )

        resp.message = (
            f"Collection {self.collection_id} created successfully."
            if resp.success
            else resp.message
        )
        return resp

    def _upsert_single_item(self, item_dict: dict, item_id: str) -> tuple[bool, str]:
        """POST one STAC item; fall back to PUT on 409 Conflict.

        Args:
            item_dict: STAC item payload as a plain dict.
            item_id: Unique item identifier (used in the PUT URL and log messages).

        Returns:
            ``(success, result_str)`` where ``result_str`` is ``"success"`` or an
            error description.
        """
        endpoint = f"/collections/{self.collection_id}/items"
        self.logger.info(
            "stac_item_posting", item=item_id, collection=self.collection_id
        )

        resp = self._request(method="POST", endpoint=endpoint, payload=item_dict)

        # Retry with PUT if item already exists (409 Conflict)
        if resp.status_code == 409:
            self.logger.info("stac_item_exists_updating", item=item_id)
            resp = self._request(
                method="PUT",
                endpoint=f"{endpoint}/{item_id}",
                payload=item_dict,
            )

        if resp.success:
            return True, "success"
        return False, f"error ({resp.status_code})"

    def upsert_items(self) -> StacApiResponse:
        """Post or update STAC items to the API.

        Returns:
            StacApiResponse: Structured response object.
        """
        success_count = 0
        error_count = 0
        results: dict[str, str] = {}

        for stac_item in self.stac_items:
            item_dict = _clean_metadata(stac_item.to_dict())
            item_id = stac_item.id

            try:
                ok, result_str = self._upsert_single_item(item_dict, item_id)
                if ok:
                    success_count += 1
                else:
                    error_count += 1
                results[item_id] = result_str
            except Exception as e:
                error_count += 1
                results[item_id] = f"exception ({e})"
                self.logger.exception(
                    "stac_item_upsert_failed", item=item_id, error=str(e)
                )

        return StacApiResponse(
            success=(error_count == 0),
            status_code=200 if error_count == 0 else 207,
            message=f"Upsert finished ({success_count} success, {error_count} errors)",
            data={
                "success": success_count,
                "errors": error_count,
                "results": results,
            },
        )

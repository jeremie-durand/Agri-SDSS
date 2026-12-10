"""
Quebec LiDAR Derived Products Fetch Process

Fetches LiDAR-derived rasters (DTM, CHM, hillshade, slope) from the Quebec MRNF
open data portal for a given farm polygon, clips them to the farm bounding box,
converts to Cloud Optimized GeoTIFF (COG), and publishes to the STAC catalog.

Data source: https://www.donneesquebec.ca/recherche/dataset/produits-derives-de-base-du-lidar
"""

import hashlib
import json
import logging
import math
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

import numpy as np
import psycopg
import rasterio
import requests
from pygeoapi.process.base import BaseProcessor, ProcessorExecuteError
from rasterio.features import geometry_mask
from shapely.geometry import shape

from agri_i18n import _

from .asset_url_utils import cog_href, preview_href, tilejson_href
from .config import ApiConfig, DatabaseConfig, FarmConfig, StorageConfig
from .file_lock import exclusive_file_lock
from .lidar_backend.quebec_lidar_config import VALID_PRODUCTS
from .lidar_backend.quebec_lidar_tile_index import LidarTileIndex
from .quebec_lidar_fetch_metadata import PROCESS_METADATA

logger = logging.getLogger(__name__)


def _finite_range(band: "np.ma.MaskedArray") -> Optional[str]:
    """Return the ``min,max`` of a band's real pixels, or None if unusable.

    NaN is not covered by the nodata mask, so a single NaN pixel would make a
    plain ``min()``/``max()`` return NaN and put ``rescale=nan,nan`` in a
    published href. Non-finite values are dropped first. None is returned when
    nothing is left, or when the range is constant — rio-tiler divides by the
    span, so an equal min and max is a division by zero.
    """
    values = band.compressed()
    values = values[np.isfinite(values)]
    if values.size == 0:
        return None
    low, high = float(values.min()), float(values.max())
    if low == high:
        return None
    return f"{low},{high}"


@dataclass(frozen=True)
class _FarmTarget:
    """The farm one lidar-fetch run builds and publishes COGs for."""

    geometry_geojson: dict[str, Any]
    bbox: tuple[float, float, float, float]
    farm_identifier: str


@dataclass
class _ProductOutputs:
    """What _add_product_asset fills in for each published product."""

    stac_items: list[dict[str, Any]] = field(default_factory=list)
    assets: dict[str, dict[str, Any]] = field(default_factory=dict)
    summaries: dict[str, dict[str, float | None]] = field(default_factory=dict)


class LidarFetchProcessor(BaseProcessor):
    """Processor for fetching Quebec LiDAR-derived raster products."""

    # Area limit — no cloud-compute cost, but large areas produce very large COGs
    MAX_FARM_AREA_KM2: float = 200.0

    # Nodata value written to output COGs
    DEFAULT_NODATA: int = -9999

    # Spatial reference for output COGs
    DEFAULT_CRS: str = "EPSG:4326"

    # GDAL / COG settings
    COG_COMPRESSION: str = "DEFLATE"
    COG_BLOCKSIZE: int = 512
    COG_OVERVIEWS: str = "AUTO"
    # gdalwarp -of COG otherwise resamples cubically, which overshoots at sharp
    # edges: negative slopes, and aspect overviews past 0-360.
    WARP_RESAMPLING: str = "near"
    COG_OVERVIEW_RESAMPLING: str = "NEAREST"
    # Not ".tif": raster-api's /collections lists every *.tif in /data.
    PARTIAL_COG_SUFFIX: str = ".partial"
    COG_LOCK_SUFFIX: str = ".lock"
    # Shared by every GDAL call of one request.
    PROCESS_TIME_BUDGET_SECONDS: int = 570

    # STAC settings
    STAC_COLLECTION_ID: str = "lidar_quebec"
    STAC_COLLECTION_TITLE: str = "Quebec LiDAR Derived Products"
    STAC_COLLECTION_DESCRIPTION: str = (
        "LiDAR-derived raster products (DTM, CHM, hillshade, slope) "
        "from the Quebec MRNF open data portal, clipped to individual "
        "farm extents."
    )
    STAC_PROJ_CODE: str = "EPSG:4326"
    ITEM_ID_PREFIX: str = "lidar"
    STAC_VERSION: str = "1.1.0"

    # Keys of the raster-api renderings published beside each product asset.
    PREVIEW_ASSET_KEY: str = "preview"
    TILEJSON_ASSET_KEY: str = "tilejson"
    # Quebec bounding box (west, south, east, north)
    STAC_SPATIAL_EXTENT_BBOX: List[float] = [-79.75, 41.75, -56.0, 63.0]
    # Approximate acquisition start; MRNF campaigns began ~2015
    STAC_TEMPORAL_START: str = "2015-01-01T00:00:00Z"

    # Derived (non-MRNF) product and the MRNF product it's derived from
    ASPECT_PRODUCT: str = "aspect"
    ASPECT_SOURCE_PRODUCT: str = "dtm"

    # Default products when the caller omits 'products' — matches
    # PROCESS_METADATA["inputs"]["products"]["schema"]["default"]; excludes
    # aspect (opt-in only, since it triggers an extra gdaldem computation).
    DEFAULT_PRODUCTS: List[str] = ["dtm", "chm", "hillshade", "slope"]

    # Geographic calculation constants
    KM_PER_DEGREE: float = 111.32

    # API service ports
    DEFAULT_STAC_API_PORT: int = 8081
    DEFAULT_RASTER_API_PORT: int = 8082

    # API timeouts (seconds)
    API_TIMEOUT_SHORT: int = 10
    API_TIMEOUT_LONG: int = 30

    PROCESS_METADATA_DEF: dict[str, Any] = PROCESS_METADATA

    # Class-level cache so the collection existence check runs once per
    # lifetime. Read from the concrete class's own __dict__ so a subclass
    # publishing to another collection never inherits this class's flag.
    _collection_checked: bool = False

    def __init__(self, processor_def: Dict[str, Any]) -> None:
        super().__init__(processor_def, self.PROCESS_METADATA_DEF)
        self.output_dir: Path = Path(StorageConfig().LIDAR_OUTPUT_DIR)

    # ------------------------------------------------------------------
    # Public entrypoint
    # ------------------------------------------------------------------

    def execute(
        self, data: Dict[str, Any], outputs: Optional[Any] = None
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Execute the LiDAR fetch and processing workflow.

        Args:
            data: Input parameters from process request.
            outputs: Optional output configuration (unused).

        Returns:
            Tuple of (mimetype, result_dict).
        """
        mimetype = "application/json"
        deadline = time.monotonic() + self.PROCESS_TIME_BUDGET_SECONDS

        try:
            return mimetype, self._run(data, deadline)
        except ProcessorExecuteError:
            raise
        except Exception as exc:
            logger.error(
                "Unexpected error in LidarFetchProcessor: %s", exc, exc_info=True
            )
            raise ProcessorExecuteError(
                _("Unexpected error processing LiDAR data.")
            ) from exc

    def _run(self, data: dict[str, Any], deadline: float) -> dict[str, Any]:
        """Validate, resolve the farm, fetch or reuse each COG, and publish it."""
        farm_geometry, farm_id, products = self._validate_inputs(data)
        geometry_geojson, farm_identifier = self._resolve_geometry(
            farm_geometry, farm_id
        )
        # (west, south, east, north)
        bbox: tuple[float, float, float, float] = shape(geometry_geojson).bounds
        self._check_farm_area(bbox)
        tile_urls = self._lookup_tiles(bbox, products)

        target = _FarmTarget(geometry_geojson, bbox, farm_identifier)
        outputs = _ProductOutputs()
        cog_paths = self._fetch_products(tile_urls, products, target, outputs, deadline)
        if self.ASPECT_PRODUCT in products:
            self._derive_aspect(
                cog_paths[self.ASPECT_SOURCE_PRODUCT], target, outputs, deadline
            )

        # The existing assets/stac_items structure, plus a flat slope/aspect
        # summary for callers that don't need to parse STAC asset internals
        # (e.g. external integrations).
        return {
            "stac_items": [item["id"] for item in outputs.stac_items],
            "assets": outputs.assets,
            "bbox": list(bbox),
            "products": list(outputs.assets.keys()),
            **outputs.summaries,
        }

    def _validate_inputs(
        self, data: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, int | None, list[str]]:
        """Return (farm_geometry, farm_id, products) once they are valid.

        Raises:
            ProcessorExecuteError: On a missing or doubled geometry source, a
                non-positive farm_id, or an unknown product.
        """
        farm_geometry: dict[str, Any] | None = data.get("farm_geometry")
        farm_id: int | None = data.get("farm_id")
        products: list[str] = data.get("products", self.DEFAULT_PRODUCTS)

        if farm_geometry is None and farm_id is None:
            raise ProcessorExecuteError(
                _("Either 'farm_geometry' or 'farm_id' must be provided")
            )
        if farm_geometry is not None and farm_id is not None:
            raise ProcessorExecuteError(
                _("Provide only one of 'farm_geometry' or 'farm_id', not both")
            )
        if farm_id is not None and farm_id <= 0:
            raise ProcessorExecuteError(
                _("'farm_id' must be a positive integer, got: {value}").format(
                    value=farm_id
                )
            )

        unknown = set(products) - set(VALID_PRODUCTS)
        if unknown:
            raise ProcessorExecuteError(
                _("Unknown product(s): {products}. Valid values: {valid}").format(
                    products=sorted(unknown), valid=VALID_PRODUCTS
                )
            )
        return farm_geometry, farm_id, products

    def _resolve_geometry(
        self, farm_geometry: dict[str, Any] | None, farm_id: int | None
    ) -> tuple[dict[str, Any], str]:
        """Return the farm geometry and the identifier its COGs are named by."""
        if farm_id is not None:
            return self._get_geometry_from_db(farm_id), f"farm_{farm_id}"

        # _validate_inputs guarantees exactly one geometry source.
        geometry_geojson = cast(dict[str, Any], farm_geometry)
        bbox_key = "_".join(f"{v:.4f}" for v in shape(geometry_geojson).bounds)
        farm_identifier = f"geom_{hashlib.md5(bbox_key.encode()).hexdigest()[:8]}"
        return geometry_geojson, farm_identifier

    def _check_farm_area(self, bbox: tuple[float, float, float, float]) -> None:
        """Reject a farm whose bounding box exceeds MAX_FARM_AREA_KM2.

        Raises:
            ProcessorExecuteError: When the bbox area is over the limit.
        """
        area_km2 = self._calculate_area_km2(bbox)
        if area_km2 > self.MAX_FARM_AREA_KM2:
            raise ProcessorExecuteError(
                _(
                    "Farm area ({area} km²) exceeds maximum allowed ({maximum} km²)"
                ).format(area=f"{area_km2:.1f}", maximum=self.MAX_FARM_AREA_KM2)
            )

    def _lookup_tiles(
        self, bbox: tuple[float, float, float, float], products: list[str]
    ) -> dict[str, list[str]]:
        """Return the tile URLs of each product to fetch, DTM included for aspect.

        Raises:
            ProcessorExecuteError: When no tile covers the bbox, or aspect is
                requested and no DTM tile does.
        """
        fetch_products: list[str] = [p for p in products if p != self.ASPECT_PRODUCT]
        if (
            self.ASPECT_PRODUCT in products
            and self.ASPECT_SOURCE_PRODUCT not in fetch_products
        ):
            fetch_products.append(self.ASPECT_SOURCE_PRODUCT)

        tile_urls = LidarTileIndex().get_tile_urls(bbox, fetch_products)

        missing = set(fetch_products) - set(tile_urls)
        if missing:
            logger.warning(
                "No LiDAR tiles found for products %s within bbox %s",
                sorted(missing),
                bbox,
            )
        if not tile_urls:
            raise ProcessorExecuteError(
                _(
                    "No LiDAR tiles found for the supplied geometry "
                    "(bbox={bbox}). The area may not be covered by MRNF "
                    "LiDAR data."
                ).format(bbox=bbox)
            )
        if (
            self.ASPECT_PRODUCT in products
            and self.ASPECT_SOURCE_PRODUCT not in tile_urls
        ):
            raise ProcessorExecuteError(
                _(
                    "Cannot compute 'aspect': no DTM tiles found for the "
                    "supplied geometry (bbox={bbox}). Aspect is derived "
                    "from DTM."
                ).format(bbox=bbox)
            )
        return tile_urls

    def _fetch_products(
        self,
        tile_urls: dict[str, list[str]],
        products: list[str],
        target: _FarmTarget,
        outputs: _ProductOutputs,
        deadline: float,
    ) -> dict[str, Path]:
        """Stream, clip and cache one COG per product; publish the requested ones.

        Returns:
            The COG path of every fetched product, the aspect source included.
        """
        cog_paths: dict[str, Path] = {}
        for product, urls in tile_urls.items():
            logger.info(
                "Processing LiDAR product '%s' (%d tile(s))", product, len(urls)
            )

            # Stream tiles directly via /vsicurl/ — no full download needed.
            # gdalwarp fetches only the blocks covering the bbox.
            vsicurl_paths = [f"/vsicurl/{url}" for url in urls]

            cog_path = self.output_dir / f"lidar_{product}_{target.farm_identifier}.tif"
            self._get_or_build_cog(
                cog_path,
                product,
                lambda output_path: self._clip_and_convert_to_cog(
                    vsicurl_paths, output_path, target.bbox, deadline
                ),
            )
            cog_paths[product] = cog_path

            if product not in products:
                # Fetched only as an input dependency (DTM for aspect
                # derivation) — not a product the caller asked for.
                continue

            self._publish_product(product, cog_path, target, outputs)
        return cog_paths

    def _derive_aspect(
        self,
        dtm_cog_path: Path,
        target: _FarmTarget,
        outputs: _ProductOutputs,
        deadline: float,
    ) -> None:
        """Build (or reuse) the aspect COG from the DTM COG, and publish it."""
        aspect_filename = f"lidar_{self.ASPECT_PRODUCT}_{target.farm_identifier}.tif"
        aspect_cog_path = self.output_dir / aspect_filename
        self._get_or_build_cog(
            aspect_cog_path,
            self.ASPECT_PRODUCT,
            lambda output_path: self._compute_aspect_cog(
                str(dtm_cog_path), output_path, deadline
            ),
        )
        self._publish_product(self.ASPECT_PRODUCT, aspect_cog_path, target, outputs)

    def _publish_product(
        self,
        product: str,
        cog_path: Path,
        target: _FarmTarget,
        outputs: _ProductOutputs,
    ) -> None:
        """Add one product's asset, STAC item and summary to outputs."""
        self._add_product_asset(
            assets=outputs.assets,
            stac_items=outputs.stac_items,
            summaries=outputs.summaries,
            product=product,
            cog_path=cog_path,
            geometry_geojson=target.geometry_geojson,
            bbox=target.bbox,
            farm_identifier=target.farm_identifier,
        )

    # ------------------------------------------------------------------
    # Geometry helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _get_geometry_from_db(farm_id: int) -> Dict:
        """Retrieve farm geometry from PostGIS database."""
        try:
            conn_params = DatabaseConfig().to_conn_params()
            farm = FarmConfig()

            with psycopg.connect(**conn_params) as conn:
                with conn.cursor() as cur:
                    table_name: str = farm.FARM_TABLE_NAME
                    geom_column: str = farm.FARM_GEOMETRY_COLUMN
                    id_column: str = farm.FARM_ID_COLUMN

                    for _var, _value, _pattern in (
                        ("FARM_TABLE_NAME", table_name, r"^[a-zA-Z0-9_.-]+$"),
                        ("FARM_GEOMETRY_COLUMN", geom_column, r"^[a-zA-Z0-9_]+$"),
                        ("FARM_ID_COLUMN", id_column, r"^[a-zA-Z0-9_]+$"),
                    ):
                        if not re.match(_pattern, _value):
                            logger.error(
                                "%s contains disallowed characters: %s", _var, _value
                            )
                            raise ProcessorExecuteError(
                                _("Could not retrieve the farm geometry.")
                            )

                    query: str = f"""
                        SELECT ST_AsGeoJSON({geom_column}) as geom
                        FROM {table_name}
                        WHERE {id_column} = %s
                    """
                    cur.execute(query, (farm_id,))
                    result = cur.fetchone()

                    if not result:
                        raise ProcessorExecuteError(
                            _("Farm ID {farm_id} not found in database").format(
                                farm_id=farm_id
                            )
                        )

                    try:
                        return json.loads(result[0])
                    except json.JSONDecodeError as exc:
                        logger.error(
                            "Stored geometry for farm %s is not valid JSON: %s",
                            farm_id,
                            exc,
                            exc_info=True,
                        )
                        raise ProcessorExecuteError(
                            _("Invalid geometry data for farm ID {farm_id}").format(
                                farm_id=farm_id
                            )
                        ) from exc

        except psycopg.Error as exc:
            logger.error("Farm geometry lookup failed: %s", exc, exc_info=True)
            raise ProcessorExecuteError(
                _("Could not retrieve the farm geometry.")
            ) from exc

    @staticmethod
    def _calculate_area_km2(bounds: Tuple[float, float, float, float]) -> float:
        """Calculate approximate area in km² from a bounding box in EPSG:4326."""
        lon_span: float = bounds[2] - bounds[0]
        lat_span: float = bounds[3] - bounds[1]
        lat_mid: float = (bounds[1] + bounds[3]) / 2
        km_per_deg_lon: float = LidarFetchProcessor.KM_PER_DEGREE * math.cos(
            math.radians(lat_mid)
        )
        km_per_deg_lat: float = LidarFetchProcessor.KM_PER_DEGREE
        return lon_span * km_per_deg_lon * lat_span * km_per_deg_lat

    # ------------------------------------------------------------------
    # Raster processing
    # ------------------------------------------------------------------

    def _get_or_build_cog(
        self, cog_path: Path, product: str, build: Callable[[str], None]
    ) -> None:
        """
        Reuse an existing COG at cog_path, or build it via the supplied
        callback. Shared by the tile-fetch loop and the aspect-derivation
        step, which both cache by output path.

        The callback writes to a temporary path that is renamed onto
        cog_path only once it succeeds, so an interrupted build never leaves
        a truncated file that later calls would take for a cache hit.

        Rebuilding invalidates any cached STAC-publish marker for the same
        path, so a stale item describing the previous raster isn't served
        by _add_product_asset.

        A missing COG is built under an exclusive lock on <cog>.lock, so
        concurrent runs on the same host build it once: the others wait,
        find the COG and reuse it. Only the lock holder touches the fixed
        partial path, so a killed holder's leftover is overwritten by the
        next build.
        """
        if self._reuse_cached_cog(cog_path, product):
            return

        with exclusive_file_lock(f"{cog_path}{self.COG_LOCK_SUFFIX}"):
            if self._reuse_cached_cog(cog_path, product):
                return
            partial_path = Path(f"{cog_path}{self.PARTIAL_COG_SUFFIX}")
            try:
                build(str(partial_path))
                partial_path.replace(cog_path)
            finally:
                partial_path.unlink(missing_ok=True)
            self._invalidate_stac_marker(cog_path)

    @staticmethod
    def _reuse_cached_cog(cog_path: Path, product: str) -> bool:
        """Return True, logging the cache hit, when cog_path already exists."""
        if not cog_path.exists():
            return False
        logger.info("Cache hit: reusing existing COG for '%s': %s", product, cog_path)
        return True

    def _clip_and_convert_to_cog(
        self,
        input_paths: List[str],
        output_path: str,
        bbox: Tuple[float, float, float, float],
        deadline: float,
    ) -> None:
        """
        Clip one or more raster sources to bbox and write a COG.

        Sources are passed directly to gdalwarp — use /vsicurl/<url> paths to
        stream only the required blocks over HTTP without a full download.
        Multiple inputs are mosaicked implicitly by gdalwarp. gdalwarp is
        killed at deadline (a time.monotonic() value).
        """
        west, south, east, north = bbox
        cmd: List[str] = [
            "gdalwarp",
            "-te",
            str(west),
            str(south),
            str(east),
            str(north),
            "-te_srs",
            self.DEFAULT_CRS,
            "-t_srs",
            self.DEFAULT_CRS,
            "-r",
            self.WARP_RESAMPLING,
            "-of",
            "COG",
            "-co",
            f"COMPRESS={self.COG_COMPRESSION}",
            "-co",
            "NUM_THREADS=ALL_CPUS",
            "-co",
            f"OVERVIEWS={self.COG_OVERVIEWS}",
            "-co",
            f"OVERVIEW_RESAMPLING={self.COG_OVERVIEW_RESAMPLING}",
            "-co",
            f"BLOCKSIZE={self.COG_BLOCKSIZE}",
            "-dstnodata",
            str(self.DEFAULT_NODATA),
            "-overwrite",
            *input_paths,
            output_path,
        ]
        result = self._run_gdal(cmd, deadline)
        if result.returncode != 0:
            logger.error("gdalwarp clip/COG conversion failed: %s", result.stderr)
            raise ProcessorExecuteError(
                _("Could not clip and convert the LiDAR raster to COG format.")
            )

    def _compute_aspect_cog(
        self, dtm_path: str, output_path: str, deadline: float
    ) -> None:
        """
        Derive an aspect raster (compass bearing in degrees, 0=North) from a
        clipped DTM COG. Aspect is not a native MRNF product, so it's
        computed locally instead of fetched from a tile URL. Flat cells get
        nodata (-9999) by default, which _masked_zonal_values excludes.
        gdaldem is killed at deadline (a time.monotonic() value).
        """
        cmd: List[str] = [
            "gdaldem",
            "aspect",
            dtm_path,
            output_path,
            "-of",
            "COG",
            "-co",
            f"COMPRESS={self.COG_COMPRESSION}",
            "-co",
            "NUM_THREADS=ALL_CPUS",
            "-co",
            f"OVERVIEWS={self.COG_OVERVIEWS}",
            "-co",
            f"OVERVIEW_RESAMPLING={self.COG_OVERVIEW_RESAMPLING}",
            "-co",
            f"BLOCKSIZE={self.COG_BLOCKSIZE}",
        ]
        result = self._run_gdal(cmd, deadline)
        if result.returncode != 0:
            logger.error("gdaldem aspect computation failed: %s", result.stderr)
            raise ProcessorExecuteError(
                _("Could not compute the aspect raster from the terrain model.")
            )

    def _run_gdal(self, cmd: List[str], deadline: float) -> subprocess.CompletedProcess:
        """
        Run a GDAL command with whatever is left of the request's time budget.
        subprocess.run kills the command when that runs out, so no GDAL
        process outlives the request; a spent budget never starts one.
        """
        remaining = deadline - time.monotonic()
        if remaining > 0:
            try:
                return subprocess.run(
                    cmd, capture_output=True, text=True, timeout=remaining
                )
            except subprocess.TimeoutExpired:
                pass
        logger.error(
            "%s stopped: LiDAR time budget of %s s exhausted",
            cmd[0],
            self.PROCESS_TIME_BUDGET_SECONDS,
        )
        raise ProcessorExecuteError(
            _(
                "LiDAR processing exceeded the time limit of {seconds} seconds. "
                "Try a smaller area or fewer products."
            ).format(seconds=self.PROCESS_TIME_BUDGET_SECONDS)
        )

    # ------------------------------------------------------------------
    # Zonal statistics (exact polygon, not bounding box)
    # ------------------------------------------------------------------

    @staticmethod
    def _masked_zonal_values(cog_path: Path, geometry: Dict[str, Any]) -> np.ndarray:
        """
        Return raster values at pixels that are both valid (not nodata) and
        inside the exact polygon geometry — not just its bounding box, which
        is what the COG itself is clipped to.
        """
        with rasterio.open(cog_path) as src:
            band = src.read(1, masked=True)
            polygon_mask = geometry_mask(
                [geometry],
                out_shape=(src.height, src.width),
                transform=src.transform,
                invert=True,
            )
        nodata_mask = np.ma.getmaskarray(band)
        valid = polygon_mask & ~nodata_mask
        return band.data[valid]

    def _slope_statistics(
        self, cog_path: Path, geometry: Dict[str, Any]
    ) -> Dict[str, Optional[float]]:
        """Mean slope in percent and degrees, over the exact farm polygon.

        MRNF's Pentes product stores slope in percent (rise / run × 100), so
        values above 90 are legitimate steep slopes, not errors.
        """
        values = self._masked_zonal_values(cog_path, geometry)
        if values.size == 0:
            return {"mean_degrees": None, "mean_percent": None}
        mean_percent = float(values.mean())
        # Degrees must be averaged per-pixel (atan is nonlinear) — converting
        # the mean percent value afterward would be mathematically wrong.
        degree_values = np.degrees(np.arctan(values / 100.0))
        mean_degrees = float(degree_values.mean())
        return {"mean_degrees": mean_degrees, "mean_percent": mean_percent}

    def _aspect_statistics(
        self, cog_path: Path, geometry: Dict[str, Any]
    ) -> Dict[str, Optional[float]]:
        """
        Circular mean aspect in degrees (compass bearing, 0=North), over the
        exact farm polygon. Aspect wraps at 360/0, so a naive arithmetic
        mean is wrong (e.g. 350 deg and 10 deg must average to ~0 deg, not
        ~180 deg) — this uses vector averaging instead.
        """
        values = self._masked_zonal_values(cog_path, geometry)
        if values.size == 0:
            return {"mean_degrees": None}
        radians = np.radians(values)
        mean_rad = math.atan2(
            float(np.sin(radians).mean()), float(np.cos(radians).mean())
        )
        mean_degrees = math.degrees(mean_rad) % 360.0
        return {"mean_degrees": float(mean_degrees)}

    # ------------------------------------------------------------------
    # STAC helpers
    # ------------------------------------------------------------------

    def _add_product_asset(
        self,
        assets: Dict[str, Dict[str, Any]],
        stac_items: List[Dict[str, Any]],
        summaries: dict[str, dict[str, float | None]],
        product: str,
        cog_path: Path,
        geometry_geojson: Dict[str, Any],
        bbox: Tuple[float, float, float, float],
        farm_identifier: str,
    ) -> None:
        """
        Build the STAC asset entry (with one STAC 1.1 band) for one product,
        appending it to the caller's accumulators. The band statistics are
        always recomputed from the COG (a local read), but the STAC item
        itself is only (re)published when there's no cached marker from a
        prior successful publish for this cog_path — see
        _load_cached_stac_item. The band mean is in the band's unit; the full
        slope/aspect statistics go to ``summaries`` for the top-level
        response. dtm/chm/hillshade use the bounding-box mean; slope/aspect
        use the exact-polygon statistics.
        """
        with rasterio.open(cog_path) as src:
            data_type = str(src.dtypes[0])
            nodata = src.nodata
            band_values = (
                src.read(1, masked=True)
                if product not in ("slope", self.ASPECT_PRODUCT)
                else None
            )
        if product == "slope":
            summaries[product] = self._slope_statistics(cog_path, geometry_geojson)
            mean = summaries[product]["mean_percent"]
        elif product == self.ASPECT_PRODUCT:
            summaries[product] = self._aspect_statistics(cog_path, geometry_geojson)
            mean = summaries[product]["mean_degrees"]
        else:
            finite_values = band_values.compressed()
            finite_values = finite_values[np.isfinite(finite_values)]
            mean = float(finite_values.mean()) if finite_values.size > 0 else None

        band: dict[str, Any] = {
            "name": product,
            "data_type": data_type,
            "description": self._get_product_description(product),
        }
        if nodata is not None:
            band["nodata"] = nodata if np.isfinite(nodata) else str(nodata)
        unit = self._get_product_unit(product)
        if unit:
            band["unit"] = unit
        if mean is not None:
            band["statistics"] = {"mean": mean}

        assets[product] = {
            "href": cog_href(cog_path),
            "type": "image/tiff; application=geotiff; profile=cloud-optimized",
            "roles": ["data"],
            "title": self._get_product_title(product),
            "bands": [band],
        }

        marker_path = self._stac_marker_path(cog_path)
        cached_item = self._load_cached_stac_item(marker_path)
        expected_assets = {product, self.PREVIEW_ASSET_KEY, self.TILEJSON_ASSET_KEY}
        if cached_item is not None and (
            set(cached_item.get("assets", {})) == expected_assets
        ):
            logger.info(
                "STAC cache hit: '%s' already published as %s",
                product,
                cached_item.get("id"),
            )
            stac_items.append(cached_item)
            return

        stac_item = self._create_stac_item(
            item_id=f"{self.ITEM_ID_PREFIX}_{product}_{farm_identifier}",
            geometry=geometry_geojson,
            bbox=tuple(bbox),
            product=product,
            asset=assets[product],
            cog_path=cog_path,
            marker_path=marker_path,
        )
        stac_items.append(stac_item)

    @staticmethod
    def _preview_rescale(cog_path: Path) -> Optional[str]:
        """Return the ``min,max`` rescale for a COG's rendered assets, or None.

        TiTiler casts a float band straight to uint8 when no rescale is given,
        which renders every LiDAR product except hillshade as a flat image, so
        the preview and TileJSON hrefs carry the raster's own value range.
        Returns None when the file cannot be read or has no usable range,
        leaving those hrefs unrescaled rather than failing the publish.
        """
        try:
            with rasterio.open(cog_path) as src:
                step = max(1, max(src.height, src.width) // 1024)
                band = src.read(
                    1,
                    masked=True,
                    out_shape=(src.height // step, src.width // step),
                )
                return _finite_range(band)
        except (rasterio.errors.RasterioIOError, OSError) as exc:
            logger.warning("Could not read %s for preview rescale: %s", cog_path, exc)
            return None

    def _create_stac_item(
        self,
        item_id: str,
        geometry: Dict[str, Any],
        bbox: Tuple[float, float, float, float],
        product: str,
        asset: Dict[str, Any],
        cog_path: Path,
        marker_path: Path,
        extra_properties: dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        """
        Build a STAC item and publish it to the STAC API. On success, a
        cache marker is written next to the COG so subsequent calls can
        skip re-publishing; a failed publish leaves no marker, so the next
        call retries it instead of the item staying unpublished forever.

        Args:
            item_id: STAC item identifier.
            geometry: Item geometry (GeoJSON).
            bbox: Item bounding box.
            product: LiDAR product key (dtm, chm, hillshade, slope, aspect).
            asset: Pre-built data asset dict for this product.
            cog_path: Local path to the COG, used to build the public preview
                and TileJSON URLs.
            marker_path: Path to the cache marker for this COG.
            extra_properties: Extra item properties. They never override the
                common ones (datetime, product, proj:code, ...).
        """
        rescale = self._preview_rescale(cog_path)
        stac_item: Dict[str, Any] = {
            "type": "Feature",
            "stac_version": self.STAC_VERSION,
            "stac_extensions": [
                "https://stac-extensions.github.io/projection/v2.0.0/schema.json",
            ],
            "id": item_id,
            "geometry": geometry,
            "bbox": list(bbox),
            "properties": {
                **(extra_properties or {}),
                "datetime": datetime.now(timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
                "created": datetime.now(timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
                "platform": "lidar-mrnf",
                "instruments": ["lidar"],
                "agri_sdss:product": product,
                "agri_sdss:source": "MRNF Quebec open data",
                "proj:code": self.STAC_PROJ_CODE,
            },
            "assets": {
                product: asset,
                self.PREVIEW_ASSET_KEY: {
                    "href": preview_href(cog_path, rescale=rescale),
                    "type": "image/png",
                    "roles": ["overview"],
                    "title": "PNG preview",
                },
                self.TILEJSON_ASSET_KEY: {
                    "href": tilejson_href(cog_path, rescale=rescale),
                    "type": "application/json",
                    "roles": ["tiles"],
                    "title": "TileJSON (XYZ tiles)",
                },
            },
            "links": [],
        }

        if self._post_to_stac_api(stac_item):
            self._write_stac_marker(marker_path, stac_item)
        return stac_item

    @staticmethod
    def _stac_marker_path(cog_path: Path) -> Path:
        """Path to the sidecar marker recording a successful STAC publish."""
        return Path(f"{cog_path}.stac.json")

    @staticmethod
    def _invalidate_stac_marker(cog_path: Path) -> None:
        """Remove a stale publish marker after the COG it describes is rebuilt."""
        LidarFetchProcessor._stac_marker_path(cog_path).unlink(missing_ok=True)

    @classmethod
    def _load_cached_stac_item(cls, marker_path: Path) -> Optional[Dict[str, Any]]:
        """Return the previously-published STAC item, or None if unpublished.

        A marker written under another STAC version describes an item in an
        outdated shape, so it counts as unpublished and the item is republished.
        """
        if not marker_path.exists():
            return None
        try:
            with marker_path.open("r") as f:
                item = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Could not read STAC marker %s: %s", marker_path, exc)
            return None
        if item.get("stac_version") != cls.STAC_VERSION:
            return None
        return item

    @staticmethod
    def _write_stac_marker(marker_path: Path, stac_item: Dict[str, Any]) -> None:
        """Persist a successfully-published STAC item as a cache marker."""
        try:
            with marker_path.open("w") as f:
                json.dump(stac_item, f)
        except OSError as exc:
            logger.warning("Could not write STAC marker %s: %s", marker_path, exc)

    def _ensure_collection_exists(self) -> None:
        """Ensure this processor's STAC collection exists in the STAC API."""
        processor_class = type(self)
        if processor_class.__dict__.get("_collection_checked", False):
            return

        stac_api_url: str = ApiConfig().STAC_API_URL
        collection_id: str = self.STAC_COLLECTION_ID
        collection_url: str = f"{stac_api_url}/collections/{collection_id}"

        try:
            resp = requests.get(collection_url, timeout=self.API_TIMEOUT_SHORT)
            if resp.status_code == 200:
                logger.info("STAC collection %s already exists", collection_id)
                processor_class._collection_checked = True
                return
            elif resp.status_code != 404:
                logger.warning(
                    "Unexpected response checking collection: %s", resp.status_code
                )
                return

            collection: Dict[str, Any] = {
                "type": "Collection",
                "id": collection_id,
                "stac_version": self.STAC_VERSION,
                "title": self.STAC_COLLECTION_TITLE,
                "description": self.STAC_COLLECTION_DESCRIPTION,
                "license": "CC-BY-4.0",
                "extent": {
                    "spatial": {"bbox": [self.STAC_SPATIAL_EXTENT_BBOX]},
                    "temporal": {"interval": [[self.STAC_TEMPORAL_START, None]]},
                },
                "links": [],
            }

            resp = requests.post(
                f"{stac_api_url}/collections",
                json=collection,
                headers={"Content-Type": "application/json"},
                timeout=self.API_TIMEOUT_LONG,
            )

            if resp.status_code in [200, 201]:
                logger.info("Created STAC collection %s", collection_id)
                processor_class._collection_checked = True
            else:
                logger.error(
                    "Failed to create STAC collection: %s - %s",
                    resp.status_code,
                    resp.text,
                )

        except requests.exceptions.RequestException as exc:
            logger.warning("Could not connect to STAC API to check collection: %s", exc)
        except Exception as exc:
            logger.error(
                "Error ensuring STAC collection exists: %s", exc, exc_info=True
            )

    def _post_to_stac_api(self, stac_item: Dict[str, Any]) -> bool:
        """Post a STAC item to the STAC API, updating if it already exists.

        Returns False without any request when STAC_PUBLISH_ENABLED is false.
        """
        if not ApiConfig().STAC_PUBLISH_ENABLED:
            logger.info("STAC publishing disabled; item %s not posted", stac_item["id"])
            return False
        self._ensure_collection_exists()

        stac_api_url: str = ApiConfig().STAC_API_URL
        collection_id: str = self.STAC_COLLECTION_ID
        items_url: str = f"{stac_api_url}/collections/{collection_id}/items"
        item_id: str = stac_item["id"]

        try:
            resp = requests.post(
                items_url,
                json=stac_item,
                headers={"Content-Type": "application/json"},
                timeout=self.API_TIMEOUT_LONG,
            )

            if resp.status_code in [200, 201]:
                logger.info("Successfully posted STAC item %s", item_id)
                return True
            elif resp.status_code == 409:
                logger.info("STAC item %s already exists, updating…", item_id)
                resp = requests.put(
                    f"{items_url}/{item_id}",
                    json=stac_item,
                    headers={"Content-Type": "application/json"},
                    timeout=self.API_TIMEOUT_LONG,
                )
                if resp.ok:
                    logger.info("Successfully updated STAC item %s", item_id)
                    return True
                logger.error(
                    "Failed to update STAC item: %s - %s", resp.status_code, resp.text
                )
                return False
            else:
                logger.error(
                    "Failed to post STAC item: %s - %s", resp.status_code, resp.text
                )
                return False

        except requests.exceptions.Timeout:
            logger.error("Timeout posting STAC item %s", item_id)
            return False
        except requests.exceptions.RequestException as exc:
            logger.error("Network error posting STAC item %s: %s", item_id, exc)
            return False
        except Exception as exc:
            logger.error(
                "Unexpected error posting STAC item %s: %s", item_id, exc, exc_info=True
            )
            return False

    # ------------------------------------------------------------------
    # Product metadata helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _get_product_title(product: str) -> str:
        """Return a human-readable title for a product key."""
        titles: Dict[str, str] = {
            "dtm": "Digital Terrain Model (DTM)",
            "chm": "Canopy Height Model (CHM)",
            "hillshade": "Hillshade (Shaded Relief)",
            "slope": "Slope (percent)",
            "aspect": "Aspect (compass bearing, degrees)",
        }
        return titles.get(product, product.upper())

    @staticmethod
    def _get_product_unit(product: str) -> str | None:
        """Return the UCUM unit of a product's band, or None when unitless."""
        units: dict[str, str] = {"dtm": "m", "chm": "m", "slope": "%", "aspect": "deg"}
        return units.get(product)

    @staticmethod
    def _get_product_description(product: str) -> str:
        """Return a short description for a product key."""
        descriptions: Dict[str, str] = {
            "dtm": "Bare-ground elevation in metres above sea level (1 m resolution)",
            "chm": "Vegetation height in metres derived as DSM − DTM (1 m resolution)",
            "hillshade": "Shaded relief computed from DTM (2 m resolution)",
            "slope": (
                "Terrain slope in percent (rise / run × 100) computed from DTM "
                "(2 m resolution)"
            ),
            "aspect": (
                "Downslope compass bearing in degrees (0=North, clockwise), "
                "derived from DTM via gdaldem aspect (1 m resolution); not a "
                "native MRNF product"
            ),
        }
        return descriptions.get(product, "")

"""
Earth Observation Sentinel-2 Data Fetch Process

This process fetches Sentinel-2 data from openEO backends for a given farm polygon,
calculates vegetation indices (NDVI, EVI, SAVI) and other products, converts to COG,
and stores in STAC catalog.
"""

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, cast

import numpy as np
import openeo
import psycopg
import rasterio
import requests
from openeo.rest import JobFailedException
from pygeoapi.process.base import BaseProcessor, ProcessorExecuteError
from shapely.geometry import MultiPolygon, Polygon, shape

from agri_i18n import _

from .asset_url_utils import cog_href, preview_href, tilejson_href
from .bdppad_parcels import ensure_bdppad_parcel
from .config import ApiConfig, DatabaseConfig, FarmConfig, StorageConfig
from .eo_backend import vegetation_indices as veg_indices
from .eo_sentinel_fetch_metadata import PROCESS_METADATA
from .file_lock import exclusive_file_lock

logger = logging.getLogger(__name__)


def _extract_cog_stats(cog_path: Path) -> list[dict[str, float]]:
    """Return the STAC 1.1 statistics of each band of a COG, in band order.

    NaN is not covered by the nodata mask, so non-finite pixels are dropped
    first: a single one would otherwise make every statistic NaN, which is not
    valid JSON and would poison both the published item and the rescale
    derived from it. A band with no valid pixel gets an empty object, since
    STAC statistics fields must be numbers.
    """
    stats: list[dict[str, float]] = []
    with rasterio.open(cog_path) as src:
        for i in src.indexes:
            values = src.read(i, masked=True).compressed()
            values = values[np.isfinite(values)]
            if values.size == 0:
                stats.append({})
                continue
            stats.append(
                {
                    "minimum": float(values.min()),
                    "maximum": float(values.max()),
                    "mean": float(values.mean()),
                    "stddev": float(values.std()),
                }
            )
    return stats


@dataclass(frozen=True)
class _SentinelRequest:
    """The request inputs of one sentinel-fetch run, as the caller sent them."""

    farm_geometry: dict[str, Any] | None
    farm_id: int | None
    temporal_extent: list[str]
    output_products: list[str]
    aggregation_method: str
    cloud_cover_max: float
    cloud_mask: Any


class SentinelFetchProcessor(BaseProcessor):
    """Processor for fetching and processing Sentinel-2 data via openEO"""

    _ensure_parcel: Callable[[dict[str, Any]], dict[str, Any]] = staticmethod(
        ensure_bdppad_parcel
    )

    # Area limits
    MAX_FARM_AREA_KM2: float = 100.0

    # Nodata values
    DEFAULT_NODATA: int = -9999

    # OpenEO configuration
    OPENEO_BACKEND_URL: str = "openeo.dataspace.copernicus.eu"
    SENTINEL2_COLLECTION: str = "SENTINEL2_L2A"
    # Sentinel-2 L2A surface reflectance is stored as integer DN with QUANTIFICATION_VALUE=10000.
    # Ref: ESA Sentinel-2 Product Specification Document (S2-PDGS-TAS-DI-PSD), §Field QUANTIFICATION_VALUE.
    SENTINEL2_SCALE_FACTOR: float = 0.0001
    # Scene Classification Layer classes masked per pixel when cloud_mask is on:
    # 3 cloud shadow, 8 cloud medium probability, 9 cloud high probability,
    # 10 thin cirrus. Class 7 (unclassified) is kept: it is often valid bare
    # soil or vegetation.
    SCL_BAND: str = "SCL"
    SCL_MASKED_CLASSES: tuple[int, ...] = (3, 8, 9, 10)
    TOKEN_EXPIRY_MSG: str = (
        "Both the primary (OPENEO_REFRESH_TOKEN env var) and fallback (refresh-tokens.json config file) tokens expire after approximately 30 days."
    )
    TOKEN_SCRIPT_PATH: str = "./process-api/scripts/get_openeo_token.sh"
    OPENEO_CONFIG_HOME_DEFAULT: str = "~/.local/share/openeo-python-client"
    # Placeholder patterns to detect unconfigured tokens (case-insensitive)
    TOKEN_PLACEHOLDER_PATTERNS: Tuple[str, ...] = (
        "default_refresh_token_value_here",
        "your_refresh_token_here",
        "placeholder",
        "changeme",
    )

    # Spatial reference
    DEFAULT_CRS: str = "EPSG:4326"

    # EVI coefficients from Huete et al. (2002), doi:10.1016/S0034-4257(02)00096-2
    # Formula: EVI = G * (NIR - Red) / (NIR + C1*Red - C2*Blue + L)
    EVI_COEFF_G: float = 2.5  # Gain factor
    EVI_COEFF_C1: float = 6.0  # Aerosol resistance coefficient (red)
    EVI_COEFF_C2: float = 7.5  # Aerosol resistance coefficient (blue)
    EVI_COEFF_L: float = 1.0  # Canopy background adjustment
    # SAVI coefficients from Huete (1988), doi:10.1016/0034-4257(88)90106-X
    # Formula: SAVI = ((NIR - Red) / (NIR + Red + L)) * (1 + L)
    SAVI_COEFF: float = 1.5  # (1 + L) factor
    SAVI_L_FACTOR: float = (
        0.5  # Soil brightness correction (L=0.5 for intermediate cover)
    )

    # Geographic calculations
    KM_PER_DEGREE: float = 111.32

    # GDAL/COG configuration
    COG_COMPRESSION: str = "DEFLATE"
    COG_BLOCKSIZE: int = 512
    COG_OVERVIEWS: str = "AUTO"
    # Not ".tif": raster-api's /collections lists every *.tif in /data.
    PARTIAL_COG_SUFFIX: str = ".partial"
    COG_LOCK_SUFFIX: str = ".lock"

    # STAC configuration
    STAC_COLLECTION_ID: str = "sentinel2_eo_products"
    STAC_VERSION: str = "1.1.0"
    STAC_SPATIAL_EXTENT_BBOX: List[float] = [
        -79.75,
        41.75,
        -56.0,
        51.75,
    ]  # Quebec bounding box (west, south, east, north)
    STAC_TEMPORAL_START: str = (
        "2024-01-01T00:00:00Z"  # Collection temporal extent start
    )

    # Raster metadata
    RASTER_DATA_TYPE: str = "float32"

    # API service ports
    DEFAULT_STAC_API_PORT: int = 8081
    DEFAULT_RASTER_API_PORT: int = 8082

    # API timeouts (seconds)
    API_TIMEOUT_SHORT: int = 10
    API_TIMEOUT_LONG: int = 30

    # Class state
    _collection_checked: bool = False  # Cache for collection existence check

    def __init__(self, processor_def: Dict[str, Any]) -> None:
        super().__init__(processor_def, PROCESS_METADATA)
        self.output_dir: Path = Path(StorageConfig().SENTINEL_OUTPUT_DIR)

    @classmethod
    def _is_valid_token(cls, token: str) -> bool:
        """Check if a refresh token is valid (not a placeholder value).

        Args:
            token: The refresh token string to validate

        Returns:
            True if the token appears to be a real token, False if it matches
            a known placeholder pattern
        """
        if not token:
            return False

        token_lower = token.lower().strip()

        # Check against known placeholder patterns (case-insensitive)
        for pattern in cls.TOKEN_PLACEHOLDER_PATTERNS:
            if pattern.lower() in token_lower:
                return False

        # Reject suspiciously short tokens
        if (
            len(token) < 200
        ):  # arbitrary threshold for token length - real tokens are typically much longer
            logger.warning(
                f"Refresh token appears too short ({len(token)} chars). "
                "Valid tokens are typically 500+ characters."
            )
            return False

        return True

    @staticmethod
    def _get_geometry_from_db(farm_id: int) -> Dict:
        """
        Retrieve farm geometry from PostGIS database

        Args:
            farm_id: Database ID of the farm

        Returns:
            GeoJSON geometry dict
        """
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
                    except json.JSONDecodeError as e:
                        logger.error(
                            "Stored geometry for farm %s is not valid JSON: %s",
                            farm_id,
                            e,
                            exc_info=True,
                        )
                        raise ProcessorExecuteError(
                            _("Invalid geometry data for farm ID {farm_id}").format(
                                farm_id=farm_id
                            )
                        ) from e

        except psycopg.Error as e:
            logger.error("Farm geometry lookup failed: %s", e, exc_info=True)
            raise ProcessorExecuteError(
                _("Could not retrieve the farm geometry.")
            ) from e

    @staticmethod
    def _calculate_area_km2(bounds: Tuple[float, float, float, float]) -> float:
        """Calculate area in km² using simple approximation

        Args:
            bounds: Bounding box (west, south, east, north) in decimal degrees

        Returns:
            Approximate area in square kilometers

        Note:
            Bounds format is (minx, miny, maxx, maxy) i.e., (west, south, east, north)
        """
        longitude_span: float = bounds[2] - bounds[0]  # east - west
        latitude_span: float = bounds[3] - bounds[1]  # north - south
        # Approximate km at mid-latitude (1 degree ≈ 111 km)
        lat_mid: float = (bounds[1] + bounds[3]) / 2
        km_per_deg_lon: float = SentinelFetchProcessor.KM_PER_DEGREE * math.cos(
            math.radians(lat_mid)
        )
        km_per_deg_lat: float = SentinelFetchProcessor.KM_PER_DEGREE
        return longitude_span * km_per_deg_lon * latitude_span * km_per_deg_lat

    @staticmethod
    def _get_required_bands(output_products: List[str]) -> set:
        """Determine required Sentinel-2 bands based on requested products

        Args:
            output_products: List of products to generate
                Examples: ["ndvi"], ["evi", "savi"], ["true_color"]

        Returns:
            Set of required band identifiers (e.g., {"B02", "B04", "B08"})
        """
        required_bands: set = set()
        for product in output_products:
            if product in ["ndvi", "evi", "savi"]:
                required_bands.update(["B04", "B08"])  # Red, NIR
                if product == "evi":
                    required_bands.add("B02")  # Blue for EVI
            elif product == "true_color":
                required_bands.update(["B02", "B03", "B04"])  # Blue, Green, Red
            elif product == "raw_bands":
                required_bands.update(["B02", "B03", "B04", "B08"])
        return required_bands

    def _load_sentinel2_cube(
        self,
        connection: Any,
        bbox: Tuple[float, float, float, float],
        temporal_extent: List[str],
        required_bands: set,
        cloud_cover_max: float,
        cloud_mask: bool = True,
    ) -> Any:
        """Load and prepare Sentinel-2 data cube from openEO

        Args:
            connection: Authenticated openEO connection
            bbox: Bounding box (west, south, east, north) in decimal degrees
            temporal_extent: [start_date, end_date] in ISO 8601 format
            required_bands: Set of Sentinel-2 band identifiers to load
            cloud_cover_max: Maximum cloud cover percentage (0-100)
            cloud_mask: Mask cloud and cloud-shadow pixels with the Scene
                Classification Layer before scaling and temporal reduction

        Returns:
            Processed Sentinel-2 data cube with applied filters and scaling

        Raises:
            ProcessorExecuteError: If loading or processing data cube fails
        """
        try:
            bands: list[str] = sorted(required_bands)
            s2_cube = connection.load_collection(
                self.SENTINEL2_COLLECTION,
                spatial_extent={
                    "west": bbox[0],
                    "south": bbox[1],
                    "east": bbox[2],
                    "north": bbox[3],
                    "crs": self.DEFAULT_CRS,
                },
                temporal_extent=temporal_extent,
                bands=(bands + [self.SCL_BAND]) if cloud_mask else bands,
                properties={"eo:cloud_cover": lambda cc: cc <= cloud_cover_max},
            )

            # Mask on the raw SCL class codes, before the reflectance scaling
            # below would multiply them too.
            if cloud_mask:
                invalid = self._scl_invalid_mask(s2_cube.band(self.SCL_BAND))
                s2_cube = s2_cube.filter_bands(bands).mask(invalid)

            # Apply scale factor to convert DN to reflectance
            # Sentinel-2 L2A stores reflectance values as integers (0-10000)
            # Multiply by 0.0001 to get actual reflectance values (0.0-1.0, dimensionless)
            s2_cube = s2_cube.apply(lambda x: x * self.SENTINEL2_SCALE_FACTOR)

            return s2_cube

        except Exception as e:
            logger.error(f"Failed to load Sentinel-2 data: {str(e)}", exc_info=True)
            raise ProcessorExecuteError(
                _(
                    "Failed to load Sentinel-2 data from OpenEO. "
                    "Check server logs for details."
                )
            ) from e

    @classmethod
    def _scl_invalid_mask(cls, scl: Any) -> Any:
        """Return True where the SCL class is one of SCL_MASKED_CLASSES.

        Works on an openEO band (building the process graph) as well as on a
        numpy array of class codes.
        """
        invalid = scl == cls.SCL_MASKED_CLASSES[0]
        for scl_class in cls.SCL_MASKED_CLASSES[1:]:
            invalid = invalid | (scl == scl_class)
        return invalid

    def _generate_assets(
        self,
        s2_cube: Any,
        geometry: Dict[str, Any],
        output_products: List[str],
        aggregation_method: str,
        temporal_extent: List[str],
        farm_identifier: str,
    ) -> Dict[str, Dict[str, Any]]:
        """Generate output assets from Sentinel-2 data cube

        Args:
            s2_cube: Loaded and prepared Sentinel-2 data cube
            geometry: GeoJSON geometry for masking
            output_products: List of products to generate
            aggregation_method: Temporal aggregation method
            temporal_extent: [start_date, end_date] for naming
            farm_identifier: Unique identifier for file naming

        Returns:
            Dict mapping product names to STAC asset metadata

        Raises:
            ProcessorExecuteError: If no output products could be generated
        """
        assets: Dict[str, Dict[str, Any]] = {}
        temp_dir = Path(tempfile.mkdtemp())

        try:
            for product in output_products:
                try:
                    product_cube = self._calculate_product(
                        s2_cube, product, aggregation_method
                    )

                    # Mask to farm geometry
                    product_cube = product_cube.mask_polygon(geometry)

                    # Deterministic COG path — enables cache hit on repeat calls
                    cog_filename = f"sentinel2_{farm_identifier}_{product}_{temporal_extent[0]}_{temporal_extent[1]}.tif"
                    cog_path = self.output_dir / cog_filename

                    # Held across the openEO batch job, so a concurrent run
                    # for the same COG waits and reuses it instead of paying
                    # for a second job.
                    with exclusive_file_lock(f"{cog_path}{self.COG_LOCK_SUFFIX}"):
                        if cog_path.exists():
                            logger.info(
                                "Cache hit: %s, skipping OpenEO download",
                                cog_filename,
                            )
                            assets[product] = self._product_asset(product, cog_path)
                            continue

                        temp_file = temp_dir / f"{product}_temp.tif"
                        job = product_cube.execute_batch()
                        job.download_result(temp_file)

                        self._convert_to_cog(temp_file, cog_path)

                    assets[product] = self._product_asset(product, cog_path)

                except (ValueError, KeyError) as e:
                    logger.warning(f"Data error processing {product}: {str(e)}")
                    continue
                except (OSError, IOError) as e:
                    logger.error(
                        f"File system error processing {product}: {str(e)}",
                        exc_info=True,
                    )
                    continue
                except rasterio.errors.RasterioIOError as e:
                    logger.error(
                        f"Raster I/O error processing {product}: {str(e)}",
                        exc_info=True,
                    )
                    continue
                except subprocess.CalledProcessError as e:
                    logger.error(
                        f"GDAL conversion failed for {product}: {str(e)}", exc_info=True
                    )
                    continue
                except JobFailedException as e:
                    logger.error(
                        "OpenEO job failed for %s: %s", product, e, exc_info=True
                    )
                    continue
                except Exception as e:
                    logger.error("Error processing %s: %s", product, e, exc_info=True)
                    continue

            if not assets:
                raise ProcessorExecuteError(_("Failed to generate any output products"))

            return assets
        finally:
            # Clean up temporary files
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _authenticate_with_env_token(self, connection: Any, refresh_token: str) -> None:
        """Authenticate using the OPENEO_REFRESH_TOKEN environment variable.

        Falls back to refresh-tokens.json config file if the env var token fails
        (e.g. expired). Raises ProcessorExecuteError if both paths fail.

        Args:
            connection: Active openEO connection
            refresh_token: Validated refresh token from the environment variable
        """
        logger.info(
            "Authenticating to openEO using OPENEO_REFRESH_TOKEN environment variable"
        )
        try:
            # Don't specify client_id - let openEO use the client that generated the token
            connection.authenticate_oidc_refresh_token(refresh_token=refresh_token)
            logger.info(
                "Successfully authenticated using environment variable refresh token"
            )
        except Exception as env_auth_error:
            logger.warning(
                f"Authentication failed with OPENEO_REFRESH_TOKEN (token may be expired): "
                f"{str(env_auth_error)}. Falling back to refresh-tokens.json config file.",
                exc_info=True,
            )
            try:
                connection.authenticate_oidc_refresh_token()
                logger.info(
                    "Successfully authenticated using stored refresh token from config file "
                    "(fallback after expired env var token)"
                )
            except Exception as config_auth_error:
                logger.error(
                    f"Authentication failed with config file fallback: {str(config_auth_error)}",
                    exc_info=True,
                )
                error_msg = _(
                    "OpenEO authentication failed. The OPENEO_REFRESH_TOKEN env "
                    "var token is expired or invalid, and the config file "
                    "fallback also failed. {expiry_note} Please re-run: "
                    "{script} to obtain a new token."
                ).format(
                    expiry_note=self.TOKEN_EXPIRY_MSG,
                    script=self.TOKEN_SCRIPT_PATH,
                )
                raise ProcessorExecuteError(error_msg) from config_auth_error

    def _authenticate_with_config_file(self, connection: Any) -> None:
        """Authenticate using the refresh-tokens.json config file (fallback / local dev).

        Used when OPENEO_REFRESH_TOKEN is not set or contains a placeholder value.
        The openEO client auto-loads the token from $OPENEO_CONFIG_HOME/refresh-tokens.json.
        Raises ProcessorExecuteError if the config file token is missing or invalid.

        Args:
            connection: Active openEO connection
        """
        logger.warning(
            "OPENEO_REFRESH_TOKEN not set or using placeholder value, "
            "falling back to refresh-tokens.json config file (OPENEO_CONFIG_HOME)"
        )
        try:
            connection.authenticate_oidc_refresh_token()
            logger.info(
                "Successfully authenticated using stored refresh token from config file"
            )
        except Exception as config_auth_error:
            logger.error(
                f"Authentication failed with config file: {str(config_auth_error)}",
                exc_info=True,
            )
            config_home = os.getenv(
                "OPENEO_CONFIG_HOME", self.OPENEO_CONFIG_HOME_DEFAULT
            )
            error_msg = _(
                "OpenEO authentication failed. No valid refresh token found. "
                "Looked for refresh-tokens.json in "
                "OPENEO_CONFIG_HOME={config_home}. {expiry_note} Please run: "
                "{script} to set up authentication and copy the token to your "
                ".env file."
            ).format(
                config_home=config_home,
                expiry_note=self.TOKEN_EXPIRY_MSG,
                script=self.TOKEN_SCRIPT_PATH,
            )
            raise ProcessorExecuteError(error_msg) from config_auth_error

    def _process_sentinel_data(
        self,
        bbox: Tuple[float, float, float, float],
        geometry: Dict[str, Any],
        temporal_extent: List[str],
        output_products: List[str],
        aggregation_method: str,
        cloud_cover_max: float,
        farm_identifier: str,
        cloud_mask: bool = True,
    ) -> Tuple[Dict[str, Dict[str, Any]], bool]:
        """
        Fetch Sentinel-2 data from openEO and generate requested products

        Args:
            bbox: Bounding box (west, south, east, north) in decimal degrees
                Example: (-73.5, 45.4, -73.3, 45.6)
            geometry: GeoJSON geometry for masking
            temporal_extent: [start_date, end_date] in ISO 8601 format (YYYY-MM-DD)
                Example: ["2024-06-01", "2024-08-31"]
            output_products: List of products to generate
                Example: ["ndvi", "evi", "true_color"]
            aggregation_method: Temporal aggregation method
                One of: "median", "max", "min", "mean"
            cloud_cover_max: Maximum allowed cloud cover percentage (0-100)
                Example: 20 (means 20% maximum cloud cover)
            farm_identifier: Unique identifier for file naming
                Example: "farm_123" or "farm_a1b2c3d4"
            cloud_mask: Apply the per-pixel SCL cloud and shadow mask

        Returns:
            Tuple of (dict mapping product names to asset metadata, whether
            every requested product was served from the on-disk cache —
            the caller uses this to decide whether the STAC item can also
            be served from its own cache marker instead of republished)
        """
        # Early-exit: serve all products from cache without connecting to OpenEO
        cached_assets: Dict[str, Dict[str, Any]] = {}
        for product in output_products:
            cog_filename = f"sentinel2_{farm_identifier}_{product}_{temporal_extent[0]}_{temporal_extent[1]}.tif"
            cog_path = self.output_dir / cog_filename
            if cog_path.exists():
                try:
                    cached_assets[product] = self._product_asset(product, cog_path)
                    logger.info(f"Early cache hit: {cog_filename}, skipping OpenEO")
                except Exception as e:
                    logger.warning(
                        f"Cache read failed for {cog_filename}, will re-fetch: {e}"
                    )

        if len(cached_assets) == len(output_products):
            logger.info("All products served from cache — OpenEO connection skipped")
            return cached_assets, True

        # Connect to openEO backend (only reached when ≥1 product needs fetching)
        try:
            connection = openeo.connect(self.OPENEO_BACKEND_URL)

            # Primary: Try OPENEO_REFRESH_TOKEN environment variable
            refresh_token: Optional[str] = os.getenv("OPENEO_REFRESH_TOKEN")
            refresh_token = refresh_token.strip() if refresh_token else None

            if refresh_token and self._is_valid_token(refresh_token):
                self._authenticate_with_env_token(connection, refresh_token)
            else:
                self._authenticate_with_config_file(connection)

        except ProcessorExecuteError:
            raise
        except Exception as e:
            logger.error(f"Failed to connect to openEO: {str(e)}", exc_info=True)
            raise ProcessorExecuteError(
                _("Could not connect to the openEO backend. Please try again later.")
            ) from e

        # Determine required bands based on requested products
        required_bands: set = self._get_required_bands(output_products)

        # Load Sentinel-2 L2A collection
        s2_cube = self._load_sentinel2_cube(
            connection,
            bbox,
            temporal_extent,
            required_bands,
            cloud_cover_max,
            cloud_mask,
        )

        # Generate output assets from data cube
        assets = self._generate_assets(
            s2_cube,
            geometry,
            output_products,
            aggregation_method,
            temporal_extent,
            farm_identifier,
        )

        return assets, False

    def _calculate_product(
        self, cube: Any, product: str, aggregation_method: str = "median"
    ) -> Any:
        """Calculate vegetation index or prepare product from data cube

        Args:
            cube: openEO data cube
            product: Product type to generate
            aggregation_method: Temporal aggregation method. Must be one of: "median", "max", "min", "mean"

        Returns:
            Processed data cube for the requested product
        """
        # Validate aggregation method
        valid_methods = ["median", "max", "min", "mean"]
        if aggregation_method not in valid_methods:
            raise ProcessorExecuteError(
                _(
                    "Invalid aggregation method '{method}'. "
                    "Must be one of: {methods}"
                ).format(method=aggregation_method, methods=", ".join(valid_methods))
            )

        # Apply temporal aggregation
        cube = cube.reduce_dimension(dimension="t", reducer=aggregation_method)

        if product == "ndvi":
            return veg_indices.calculate_ndvi(cube)

        elif product == "evi":
            return veg_indices.calculate_evi(
                cube,
                coeff_g=self.EVI_COEFF_G,
                coeff_c1=self.EVI_COEFF_C1,
                coeff_c2=self.EVI_COEFF_C2,
                coeff_l=self.EVI_COEFF_L,
            )

        elif product == "savi":
            return veg_indices.calculate_savi(
                cube, coeff=self.SAVI_COEFF, l_factor=self.SAVI_L_FACTOR
            )

        elif product == "true_color":
            return veg_indices.get_true_color(cube)

        elif product == "raw_bands":
            return veg_indices.get_raw_bands(cube)

        return cube

    def _convert_to_cog(self, input_path: Path, output_path: Path) -> None:
        """Convert GeoTIFF to Cloud Optimized GeoTIFF using gdalwarp.

        gdalwarp writes to a temporary path that is renamed onto output_path
        only once it succeeds, so an interrupted conversion never leaves a
        truncated file that later calls would take for a cache hit.
        """
        partial_path = Path(f"{output_path}{self.PARTIAL_COG_SUFFIX}")
        try:
            self._run_gdalwarp_to_cog(str(input_path), str(partial_path))
            partial_path.replace(output_path)
        finally:
            partial_path.unlink(missing_ok=True)

    def _run_gdalwarp_to_cog(self, input_path: str, output_path: str) -> None:
        """Run gdalwarp -of COG, raising ProcessorExecuteError on failure."""
        cmd: List[str] = [
            "gdalwarp",
            "-of",
            "COG",
            "-co",
            f"COMPRESS={self.COG_COMPRESSION}",
            "-co",
            "NUM_THREADS=ALL_CPUS",
            "-co",
            f"OVERVIEWS={self.COG_OVERVIEWS}",
            "-co",
            f"BLOCKSIZE={self.COG_BLOCKSIZE}",
            "-t_srs",
            self.DEFAULT_CRS,
            "-dstnodata",
            str(self.DEFAULT_NODATA),
            "-overwrite",
            input_path,
            output_path,
        ]

        result: subprocess.CompletedProcess = subprocess.run(
            cmd, capture_output=True, text=True
        )
        if result.returncode != 0:
            logger.error("GDAL COG conversion failed: %s", result.stderr)
            raise ProcessorExecuteError(
                _("Could not convert the raster to Cloud Optimized GeoTIFF.")
            )

    def _get_product_title(self, product: str) -> str:
        """Get human-readable title for product"""
        titles: Dict[str, str] = {
            "ndvi": "Normalized Difference Vegetation Index (NDVI)",
            "evi": "Enhanced Vegetation Index (EVI)",
            "savi": "Soil Adjusted Vegetation Index (SAVI)",
            "true_color": "True Color RGB Composite",
            "raw_bands": "Raw Sentinel-2 Bands",
        }
        return titles.get(product, product.upper())

    def _get_bands_metadata(self, product: str) -> list[dict[str, Any]]:
        """Return the STAC 1.1 band objects describing a product, without statistics.

        The vegetation indices are dimensionless, so they carry no ``unit``.
        """
        index_descriptions: dict[str, str] = {
            "ndvi": "NDVI values ranging from -1 to 1",
            "evi": "EVI values",
            "savi": "SAVI values",
        }
        if product in index_descriptions:
            return [
                {
                    "name": product,
                    "description": index_descriptions[product],
                    "nodata": self.DEFAULT_NODATA,
                    "data_type": self.RASTER_DATA_TYPE,
                }
            ]
        if product == "true_color":
            return [
                {
                    "name": colour,
                    "eo:common_name": colour,
                    "nodata": self.DEFAULT_NODATA,
                }
                for colour in ("red", "green", "blue")
            ]
        return [{"nodata": self.DEFAULT_NODATA}]

    def _build_bands(
        self, product: str, stats: list[dict[str, float]]
    ) -> list[dict[str, Any]]:
        """Merge a product's band metadata with the statistics read from its COG.

        The COG decides the band count: ``raw_bands`` has one metadata entry
        for several bands, so a band without its own entry gets the default.
        """
        metadata = self._get_bands_metadata(product)
        bands: list[dict[str, Any]] = []
        for index, band_stats in enumerate(stats):
            band = (
                dict(metadata[index])
                if index < len(metadata)
                else {"nodata": self.DEFAULT_NODATA}
            )
            if band_stats:
                band["statistics"] = band_stats
            bands.append(band)
        return bands

    def _product_asset(self, product: str, cog_path: Path) -> dict[str, Any]:
        """Build the STAC asset of one product COG, with its per-band statistics."""
        return {
            "href": cog_href(cog_path),
            "type": "image/tiff; application=geotiff; profile=cloud-optimized",
            "roles": ["data"] if product != "true_color" else ["visual"],
            "title": self._get_product_title(product),
            "bands": self._build_bands(product, _extract_cog_stats(cog_path)),
        }

    @staticmethod
    def _render_params(asset: Dict[str, Any]) -> Tuple[Optional[int], Optional[str]]:
        """Return the ``(bidx, rescale)`` TiTiler needs to render an asset.

        Both come from the band statistics already extracted for the asset
        rather than a second read of the file.

        TiTiler encodes a 1-band COG as greyscale and a 3-band one as RGB, but
        can encode nothing else — a 6-band COG answers 500 — so any other band
        count renders band 1 explicitly. It also casts a float band straight to
        uint8 when given no rescale, which renders a vegetation index flat, so
        a rendered band carries its own value range. ``true_color`` is the only
        3-band product, an RGB composite already displayable as-is, and needs
        neither.

        The rescale is None whenever the range is unusable — absent,
        non-finite, or constant, which would make rio-tiler divide by zero.
        """
        bands = asset.get("bands") or []
        if not bands or len(bands) == 3:
            return None, None
        bidx = None if len(bands) == 1 else 1
        band_stats = bands[0].get("statistics") or {}
        low, high = band_stats.get("minimum"), band_stats.get("maximum")
        if low is None or high is None:
            return bidx, None
        low, high = float(low), float(high)
        if not (math.isfinite(low) and math.isfinite(high)) or low == high:
            return bidx, None
        return bidx, f"{low},{high}"

    def _render_assets(
        self, assets: Dict[str, Dict[str, Any]]
    ) -> Dict[str, Dict[str, Any]]:
        """Return the raster-api renderings of each product COG.

        The COG assets are byte-range downloads; these are the URLs that let a
        client display the same pixels without downloading anything. An item
        carries several products, unlike a LiDAR one, so each gets its own pair
        keyed ``<product>_preview`` / ``<product>_tilejson`` beside it.

        Args:
            assets: Product assets, each holding the public href of its COG.
        """
        rendered: Dict[str, Dict[str, Any]] = {}
        for product, asset in assets.items():
            href = asset.get("href")
            if not href:
                continue
            bidx, rescale = self._render_params(asset)
            title = self._get_product_title(product)
            rendered[f"{product}_preview"] = {
                "href": preview_href(href, rescale=rescale, bidx=bidx),
                "type": "image/png",
                "roles": ["overview"],
                "title": f"{title} — PNG preview",
            }
            rendered[f"{product}_tilejson"] = {
                "href": tilejson_href(href, rescale=rescale, bidx=bidx),
                "type": "application/json",
                "roles": ["tiles"],
                "title": f"{title} — TileJSON (XYZ tiles)",
            }
        return rendered

    def _create_stac_item(
        self,
        item_id: str,
        geometry: Dict[str, Any],
        bbox: Tuple[float, float, float, float],
        temporal_extent: List[str],
        assets: Dict[str, Dict[str, Any]],
        cloud_cover_max: float,
        marker_path: Path,
        cloud_mask: bool = True,
    ) -> Dict[str, Any]:
        """Build the STAC item, publish it, and mark a successful publish.

        Args:
            item_id: Unique STAC item identifier
                (e.g. "sentinel2_farm_123_2024-06-01_2024-08-31").
            geometry: GeoJSON Polygon or MultiPolygon of the farm.
            bbox: (west, south, east, north) in decimal degrees.
            temporal_extent: [start_date, end_date] as ISO 8601 dates.
            assets: Product name to STAC asset (href, type, roles, title,
                bands). Each also gains a raster-api preview and TileJSON
                sibling (see _render_assets).
            cloud_cover_max: Maximum cloud cover percentage used (0-100).
            marker_path: Cache marker written on a successful publish, so a
                later call with an identical cached product set can skip
                republishing (see _stac_marker_path).
            cloud_mask: Whether the products were SCL cloud-masked.

        Returns:
            The STAC 1.1.0 item, whether or not its publish succeeded.
        """
        stac_item = self._build_stac_item(
            item_id,
            geometry,
            bbox,
            temporal_extent,
            assets,
            cloud_cover_max,
            cloud_mask,
        )

        # Post to STAC API. On success, write a cache marker so a later call
        # with an identical (fully-cached) product set can skip
        # republishing; a failed publish leaves no marker, so it's retried
        # on the next call instead of staying unpublished forever.
        if self._post_to_stac_api(stac_item):
            self._write_stac_marker(marker_path, stac_item)

        return stac_item

    def _build_stac_item(
        self,
        item_id: str,
        geometry: dict[str, Any],
        bbox: tuple[float, float, float, float],
        temporal_extent: list[str],
        assets: dict[str, dict[str, Any]],
        cloud_cover_max: float,
        cloud_mask: bool,
    ) -> dict[str, Any]:
        """Return the STAC item for one farm and period, with render assets.

        Arguments are those of _create_stac_item. The item records
        cloud_mask in its properties so clients reusing published items can
        tell masked from unmasked ones.
        """
        return {
            "type": "Feature",
            "stac_version": self.STAC_VERSION,
            "stac_extensions": self._stac_extensions(assets),
            "id": item_id,
            "geometry": geometry,
            "bbox": list(bbox),
            "properties": self._stac_properties(
                temporal_extent, cloud_cover_max, cloud_mask
            ),
            "assets": {**assets, **self._render_assets(assets)},
            "links": [],
        }

    @staticmethod
    def _stac_extensions(assets: dict[str, dict[str, Any]]) -> list[str]:
        """Return the extension schemas the item uses; eo only when a band has eo:*."""
        stac_extensions: list[str] = [
            "https://stac-extensions.github.io/projection/v2.0.0/schema.json"
        ]
        if any(
            key.startswith("eo:")
            for asset in assets.values()
            for band in asset.get("bands", [])
            for key in band
        ):
            stac_extensions.append(
                "https://stac-extensions.github.io/eo/v2.0.0/schema.json"
            )
        stac_extensions.append(
            "https://stac-extensions.github.io/processing/v1.2.0/schema.json"
        )
        return stac_extensions

    def _stac_properties(
        self, temporal_extent: list[str], cloud_cover_max: float, cloud_mask: bool
    ) -> dict[str, Any]:
        """Return the item properties: period, platform and masking settings."""
        start: datetime = datetime.fromisoformat(temporal_extent[0])
        end: datetime = datetime.fromisoformat(temporal_extent[1])
        midpoint: datetime = start + (end - start) / 2
        return {
            "datetime": midpoint.isoformat() + "Z",
            "start_datetime": temporal_extent[0] + "T00:00:00Z",
            "end_datetime": temporal_extent[1] + "T23:59:59Z",
            "created": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "platform": "sentinel-2",
            "instruments": ["msi"],
            "constellation": "sentinel-2",
            "mission": "copernicus",
            "processing:level": "L2A",
            "proj:code": "EPSG:4326",
            "agri_sdss:cloud_cover_max": cloud_cover_max,
            "agri_sdss:cloud_mask": cloud_mask,
            "agri_sdss:scl_masked_classes": (
                list(self.SCL_MASKED_CLASSES) if cloud_mask else []
            ),
        }

    def _stac_marker_path(self, stac_item_id: str) -> Path:
        """Path to the sidecar marker recording a successful STAC publish."""
        return self.output_dir / f"{stac_item_id}.stac.json"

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
        """Ensure the sentinel2_eo_products collection exists in STAC API"""
        if SentinelFetchProcessor._collection_checked:
            return

        stac_api_url: str = ApiConfig().STAC_API_URL
        collection_id: str = self.STAC_COLLECTION_ID
        collection_url: str = f"{stac_api_url}/collections/{collection_id}"

        try:
            # Check if collection exists
            resp = requests.get(collection_url, timeout=self.API_TIMEOUT_SHORT)
            if resp.status_code == 200:
                logger.info(f"STAC collection {collection_id} already exists")
                SentinelFetchProcessor._collection_checked = True
                return
            elif resp.status_code != 404:
                logger.warning(
                    f"Unexpected response checking collection: {resp.status_code}"
                )
                return

            # Collection doesn't exist, create it
            collection: Dict[str, Any] = {
                "type": "Collection",
                "id": collection_id,
                "stac_version": self.STAC_VERSION,
                "title": "Sentinel-2 Earth Observation Products",
                "description": "Processed Sentinel-2 products (NDVI, EVI, SAVI, True Color) generated from openEO backend",
                "license": "other",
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
                logger.info(f"Created STAC collection {collection_id}")
                SentinelFetchProcessor._collection_checked = True
            else:
                logger.error(
                    f"Failed to create STAC collection: {resp.status_code} - {resp.text}"
                )

        except requests.exceptions.RequestException as e:
            logger.warning(f"Could not connect to STAC API to check collection: {e}")
        except Exception as e:
            logger.error(f"Error ensuring STAC collection exists: {e}", exc_info=True)

    def _post_to_stac_api(self, stac_item: Dict[str, Any]) -> bool:
        """Post STAC item to STAC API

        Args:
            stac_item: STAC item to post

        Returns:
            True if successful, False otherwise, including without any request
            when STAC_PUBLISH_ENABLED is false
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
            # POST new item
            resp = requests.post(
                items_url,
                json=stac_item,
                headers={"Content-Type": "application/json"},
                timeout=self.API_TIMEOUT_LONG,
            )

            if resp.status_code in [200, 201]:
                logger.info(f"Successfully posted STAC item {item_id} to STAC API")
                return True
            elif resp.status_code == 409:
                # Item already exists, try PUT to update
                logger.info(f"STAC item {item_id} exists, updating...")
                resp = requests.put(
                    f"{items_url}/{item_id}",
                    json=stac_item,
                    headers={"Content-Type": "application/json"},
                    timeout=self.API_TIMEOUT_LONG,
                )

                if resp.ok:
                    logger.info(f"Successfully updated STAC item {item_id}")
                    return True
                else:
                    logger.error(
                        f"Failed to update STAC item: {resp.status_code} - {resp.text}"
                    )
                    return False
            else:
                logger.error(
                    f"Failed to post STAC item: {resp.status_code} - {resp.text}"
                )
                return False

        except requests.exceptions.Timeout:
            logger.error(f"Timeout posting STAC item {item_id} to STAC API")
            return False
        except requests.exceptions.RequestException as e:
            logger.error(f"Network error posting STAC item {item_id}: {e}")
            return False
        except Exception as e:
            logger.error(
                f"Unexpected error posting STAC item {item_id}: {e}", exc_info=True
            )
            return False

    def _generate_preview_url(self, asset: Dict[str, Any]) -> str:
        """Return the public TiTiler preview URL for a product asset.

        Rendered with the same band and value range as the item's own preview
        asset, so the URL handed back in the process response and the one a
        client finds in the catalog show the same image.

        Args:
            asset: Product asset holding the public href of its COG.
        """
        bidx, rescale = self._render_params(asset)
        return preview_href(asset["href"], rescale=rescale, bidx=bidx)

    def execute(
        self, data: Dict[str, Any], outputs: Optional[Any] = None
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Execute the Sentinel-2 data fetch and processing workflow

        Args:
            data: Input parameters from process request
            outputs: Optional output configuration

        Returns:
            Tuple of (mimetype, result_dict)
        """
        mimetype = "application/json"

        try:
            return mimetype, {"id": "result", "value": self._run(data)}

        except ProcessorExecuteError:
            # Re-raise our own errors without wrapping
            raise
        except (KeyError, TypeError) as e:
            logger.error("Invalid input parameters: %s", e, exc_info=True)
            raise ProcessorExecuteError(
                _("Invalid input parameters — check required fields and types.")
            )
        except (ValueError, AttributeError) as e:
            logger.error("Data validation error: %s", e, exc_info=True)
            raise ProcessorExecuteError(
                _("Data validation error — check input values.")
            )
        except Exception as e:
            logger.error(
                "Unexpected error processing Sentinel-2 data: %s", e, exc_info=True
            )
            raise ProcessorExecuteError(
                _("Unexpected error processing Sentinel-2 data.")
            )

    def _run(self, data: dict[str, Any]) -> dict[str, Any]:
        """Validate, fetch or reuse the products, publish, and build the result."""
        request = self._parse_inputs(data)
        geometry_geojson, geom_shape, area_km2 = self._resolve_geometry(request)
        farm_identifier = self._farm_identifier(geom_shape, request.cloud_mask)
        # (west, south, east, north)
        bbox: tuple[float, float, float, float] = geom_shape.bounds

        assets, all_cached = self._process_sentinel_data(
            bbox=bbox,
            geometry=geometry_geojson,
            temporal_extent=request.temporal_extent,
            output_products=request.output_products,
            aggregation_method=request.aggregation_method,
            cloud_cover_max=request.cloud_cover_max,
            farm_identifier=farm_identifier,
            cloud_mask=request.cloud_mask,
        )

        start, end = request.temporal_extent[0], request.temporal_extent[1]
        stac_item_id = f"sentinel2_{farm_identifier}_{start}_{end}"
        stac_result = self._stac_item_for(
            stac_item_id, request, geometry_geojson, bbox, assets, all_cached
        )
        return self._build_result(
            stac_item_id, stac_result, assets, bbox, request, area_km2
        )

    def _parse_inputs(self, data: dict[str, Any]) -> _SentinelRequest:
        """Read and validate the request inputs, before any expensive work.

        Raises:
            ProcessorExecuteError: On an invalid value. A missing required
                key raises KeyError, which execute() reports as invalid input.
        """
        request = _SentinelRequest(
            farm_geometry=data.get("farm_geometry"),
            farm_id=data.get("farm_id"),
            temporal_extent=data["temporal_extent"],
            output_products=data["output_products"],
            aggregation_method=data.get("aggregation_method", "median"),
            cloud_cover_max=data.get("cloud_cover_max", 20),
            cloud_mask=data.get("cloud_mask", True),
        )
        self._validate_cloud_options(request.cloud_mask, request.cloud_cover_max)
        self._validate_geometry_source(request.farm_geometry, request.farm_id)
        self._validate_temporal_extent(request.temporal_extent)
        return request

    @staticmethod
    def _validate_cloud_options(cloud_mask: Any, cloud_cover_max: float) -> None:
        """Require a boolean cloud_mask and a cloud_cover_max within 0-100."""
        if not isinstance(cloud_mask, bool):
            raise ProcessorExecuteError(
                _("'cloud_mask' must be true or false, got: {value}").format(
                    value=cloud_mask
                )
            )

        if not 0 <= cloud_cover_max <= 100:
            raise ProcessorExecuteError(
                _("'cloud_cover_max' must be between 0 and 100, got: {value}").format(
                    value=cloud_cover_max
                )
            )

    @staticmethod
    def _validate_geometry_source(
        farm_geometry: dict[str, Any] | None, farm_id: int | None
    ) -> None:
        """Require exactly one geometry source, and a positive farm_id."""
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

    @staticmethod
    def _validate_temporal_extent(temporal_extent: list[str]) -> None:
        """Require two ISO dates, the start on or before the end."""
        try:
            start_date: datetime = datetime.fromisoformat(temporal_extent[0])
            end_date: datetime = datetime.fromisoformat(temporal_extent[1])
            if start_date > end_date:
                raise ProcessorExecuteError(
                    _(
                        "Start date ({start}) must be before or equal to "
                        "end date ({end})"
                    ).format(start=temporal_extent[0], end=temporal_extent[1])
                )
        except (ValueError, IndexError) as e:
            raise ProcessorExecuteError(
                _("Invalid temporal extent format: {error}").format(error=e)
            ) from e

    def _resolve_geometry(
        self, request: _SentinelRequest
    ) -> tuple[dict[str, Any], Polygon | MultiPolygon, float]:
        """Return the stored-parcel geometry, its shape and the input's area.

        The area (km²) is that of the input outline's bounding box, checked
        before the parcel probe, which unions the outline with every BDPPAD
        parcel it overlaps.
        """
        geometry_geojson: dict[str, Any]
        if request.farm_id is not None:
            geometry_geojson = self._get_geometry_from_db(request.farm_id)
        else:
            # _parse_inputs guarantees exactly one geometry source.
            geometry_geojson = cast(dict[str, Any], request.farm_geometry)

        geom_shape: Polygon | MultiPolygon = shape(geometry_geojson)

        if not geom_shape.is_valid:
            raise ProcessorExecuteError(
                _(
                    "Invalid geometry provided. Geometry must be a valid "
                    "Polygon or MultiPolygon."
                )
            )
        if geom_shape.is_empty:
            raise ProcessorExecuteError(
                _("Empty geometry provided. Geometry must contain coordinates.")
            )

        area_km2: float = self._calculate_area_km2(geom_shape.bounds)
        if area_km2 > self.MAX_FARM_AREA_KM2:
            raise ProcessorExecuteError(
                _(
                    "Farm area ({area} km²) exceeds maximum allowed "
                    "({maximum} km²). Please use a smaller polygon or "
                    "contact administrator for async processing."
                ).format(area=f"{area_km2:.2f}", maximum=self.MAX_FARM_AREA_KM2)
            )

        geometry_geojson = self._ensure_parcel(geometry_geojson)
        return geometry_geojson, shape(geometry_geojson), area_km2

    @staticmethod
    def _farm_identifier(geom_shape: Polygon | MultiPolygon, cloud_mask: bool) -> str:
        """Name the products after the stored parcel, whatever the input.

        This way, no product built from a caller's outline before the BDPPAD
        rule is reused. Masked products get their own COG and STAC item names, so the
        unmasked ones cached before masking existed are never served for a
        masked request (and still are for cloud_mask=false).
        """
        bbox_key = "_".join(f"{v:.4f}" for v in geom_shape.bounds)
        farm_identifier = f"geom_{hashlib.md5(bbox_key.encode()).hexdigest()[:8]}"
        if cloud_mask:
            farm_identifier = f"{farm_identifier}_scl"
        return farm_identifier

    def _stac_item_for(
        self,
        stac_item_id: str,
        request: _SentinelRequest,
        geometry_geojson: dict[str, Any],
        bbox: tuple[float, float, float, float],
        assets: dict[str, dict[str, Any]],
        all_cached: bool,
    ) -> dict[str, Any]:
        """Reuse the published STAC item when its marker matches, else publish.

        The cache marker is only trusted when every requested product was
        itself served from the on-disk cache AND the marker holds exactly the
        assets this call would publish. Two things fall out of that: a call
        requesting a different product mix for the same farm/dates
        republishes, since the item's `assets` must reflect that mix; and a
        marker written before the raster-api render assets existed no longer
        matches, so the item it points at is republished with corrected hrefs
        instead of staying broken.
        """
        marker_path: Path = self._stac_marker_path(stac_item_id)
        cached_item: dict[str, Any] | None = (
            self._load_cached_stac_item(marker_path) if all_cached else None
        )
        expected_assets: set[str] = set(assets) | set(self._render_assets(assets))
        if (
            cached_item is not None
            and set(cached_item.get("assets", {})) == expected_assets
        ):
            logger.info(
                "STAC cache hit: '%s' already published with matching assets",
                stac_item_id,
            )
            return cached_item
        return self._create_stac_item(
            item_id=stac_item_id,
            geometry=geometry_geojson,
            bbox=bbox,
            temporal_extent=request.temporal_extent,
            assets=assets,
            cloud_cover_max=request.cloud_cover_max,
            marker_path=marker_path,
            cloud_mask=request.cloud_mask,
        )

    def _build_result(
        self,
        stac_item_id: str,
        stac_result: dict[str, Any],
        assets: dict[str, dict[str, Any]],
        bbox: tuple[float, float, float, float],
        request: _SentinelRequest,
        area_km2: float,
    ) -> dict[str, Any]:
        """Return the process result, with a TiTiler preview of one product."""
        preview_asset: dict[str, Any] = (
            assets.get("ndvi") or assets.get("true_color") or list(assets.values())[0]
        )
        return {
            "stac_item_id": stac_item_id,
            "stac_item": stac_result,
            "assets": {k: v["href"] for k, v in assets.items()},
            "preview_url": self._generate_preview_url(preview_asset),
            "bbox": list(bbox),
            "temporal_extent": request.temporal_extent,
            "area_km2": round(area_km2, 2),
        }

    def __repr__(self) -> str:
        return f"<SentinelFetchProcessor> {self.name}"

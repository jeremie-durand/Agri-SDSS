"""Vector and raster processing: validation, harmonization, storage and COGs."""

import subprocess
import time
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import duckdb
import fiona
import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
import shapely
import structlog
from pyproj import CRS
from pyproj.exceptions import CRSError
from rasterio.coords import BoundingBox
from rasterio.warp import transform_bounds
from shapely import get_dimensions, get_parts, make_valid
from shapely.geometry import MultiPolygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from gis_pipeline.core.config import (
    Config,
    public_cog_url,
    public_preview_url,
    public_tilejson_url,
)
from gis_pipeline.core.exceptions import RasterProcessingError, VectorProcessingError
from gis_pipeline.core.logging_setup import handle_error
from gis_pipeline.core.utils import add_process_to_logger, harmonize_name
from gis_pipeline.modules.db.duckdb_utils import DuckDBManager
from gis_pipeline.modules.db.materialize_trigger import trigger_materialize_and_notify
from gis_pipeline.modules.db.pg_utils import GIDValidator, PostGISManager
from gis_pipeline.modules.io_tools.input_data import is_ingested_layer, read_csv_file
from gis_pipeline.modules.processing.processing_stac import (
    StacApiClient,
    build_stac_collection_from_items,
    build_stac_items_from_cog,
)
from gis_pipeline.services.mapping import (
    SPLIT_MAX_VERTICES,
    SPLIT_PART_COLUMN,
    SPLIT_SOURCE_GID_COLUMN,
    AttributeNullValues,
    ColumnMappings,
    CSVDataRegistryForSourceCRS,
    NamingPatterns,
    RasterTargetCRSOverrides,
)

logger = structlog.get_logger()

# Assumed when a coordinate CSV declares no CRS by any other means.
DEFAULT_CSV_CRS = "EPSG:4326"
CSV_CRS_ASSUMED_HINT = (
    "add a sidecar .prj next to the CSV or a CSVDataRegistryForSourceCRS entry"
)

POLYGONAL_TYPES: tuple[str, ...] = ("Polygon", "MultiPolygon")
# Each halving at least halves the cut extent, so this bounds the recursion
# for degenerate input (vertices piled on one point) without limiting real data.
MAX_SPLIT_DEPTH: int = 48


def _polygonal_parts(geom: BaseGeometry) -> list[BaseGeometry]:
    """Return the non-empty polygons of geom, dropping lines and points left by a cut."""
    return [
        part
        for part in shapely.get_parts(geom)
        if part.geom_type == "Polygon" and not part.is_empty
    ]


def _halve(geom: BaseGeometry, depth: int = 0) -> list[BaseGeometry]:
    """Cut geom into pieces of at most SPLIT_MAX_VERTICES vertices.

    Each step clips the geometry to the two halves of its bounds, across the
    longer side, and recurses into each half. A cut keeps every source vertex
    and adds new ones only on the cut line, so the pieces cover the source
    exactly.
    """
    if shapely.get_num_coordinates(geom) <= SPLIT_MAX_VERTICES or (
        depth >= MAX_SPLIT_DEPTH
    ):
        return [geom]
    minx, miny, maxx, maxy = geom.bounds
    if maxx - minx >= maxy - miny:
        middle = (minx + maxx) / 2
        halves = [(minx, miny, middle, maxy), (middle, miny, maxx, maxy)]
    else:
        middle = (miny + maxy) / 2
        halves = [(minx, miny, maxx, middle), (minx, middle, maxx, maxy)]
    pieces: list[BaseGeometry] = []
    for rect in halves:
        parts = _polygonal_parts(shapely.clip_by_rect(geom, *rect))
        if parts:
            half = parts[0] if len(parts) == 1 else MultiPolygon(parts)
            pieces += _halve(half, depth + 1)
    return pieces


def _large_polygon_mask(geometries: gpd.GeoSeries) -> tuple[np.ndarray, np.ndarray]:
    """Return each feature's vertex count and the mask of polygons above the cap.

    Args:
        geometries: The layer's geometry column.

    Returns:
        The vertex counts, and True for each Polygon or MultiPolygon above
        SPLIT_MAX_VERTICES.
    """
    vertex_counts = shapely.get_num_coordinates(geometries.values)
    large = geometries.geom_type.isin(POLYGONAL_TYPES).to_numpy() & (
        vertex_counts > SPLIT_MAX_VERTICES
    )
    return vertex_counts, large


class GeoprocessingVector:
    """Validate, harmonize and clean one vector layer before it is stored."""

    def __init__(
        self,
        gdf: gpd.GeoDataFrame | pd.DataFrame,
        target_crs: int | str,
        collection_id: str,
    ) -> None:
        """Hold the layer and its target settings.

        Args:
            gdf: The layer to process; a plain DataFrame for a non-spatial table.
            target_crs: CRS the layer is reprojected to: an EPSG code, or a
                CRS string.
            collection_id: ID of the collection the layer belongs to.
        """
        self.gdf = gdf
        self.target_crs = target_crs
        self.collection_id = collection_id

    @staticmethod
    def _repair_geometry(geom: BaseGeometry | None) -> BaseGeometry | None:
        """Return a valid geometry of the same dimension, or None if unrepairable.

        make_valid resolves self-intersections without discarding area the way
        buffer(0) does, but its linework method can return a GeometryCollection
        mixing dimensions -- a repaired polygon plus the dangling lines that
        caused the invalidity. Only parts matching the input dimension are kept,
        so a polygon layer never receives stray lines or points.

        Args:
            geom: The geometry to repair.

        Returns:
            A valid geometry of the same dimension, or None if the repair left
            nothing of that dimension (caller drops these rows).
        """
        if geom is None or geom.is_empty:
            return geom

        repaired = make_valid(geom)

        dimension = get_dimensions(geom)

        if repaired.geom_type == "GeometryCollection":
            parts = [p for p in get_parts(repaired) if get_dimensions(p) == dimension]
            if not parts:
                return None
            repaired = parts[0] if len(parts) == 1 else unary_union(parts)

        if repaired.is_empty or get_dimensions(repaired) != dimension:
            return None
        return repaired

    def _find_overlapping_polygons(self, geometry_column: str) -> list[tuple[int, int]]:
        """Find overlapping polygons in a GeoDataFrame.

        Args:
            geometry_column: The name of the geometry column in the GeoDataFrame.

        Returns:
            A list of tuples, each containing the indices of overlapping polygons.

        Notes:
            This function serves also as an example of how to implement
            additional geometry checks.
        """
        logger.info("overlap_check_started")

        poly_gdf = self.gdf[self.gdf.geom_type.isin(["Polygon", "MultiPolygon"])]
        if poly_gdf.empty:
            return []

        # Reset index to align with spatial index
        poly_reset = poly_gdf.reset_index()
        original_indices = poly_reset["index"].tolist()

        sindex = poly_reset.sindex
        overlaps: list[tuple[int, int]] = []

        for reset_idx, geometry in poly_reset[geometry_column].items():
            # Use spatial index for candidates
            possible_matches = list(sindex.intersection(geometry.bounds))
            possible_matches = [idx for idx in possible_matches if idx > reset_idx]

            for other_reset_idx in possible_matches:
                other_geometry = poly_reset.at[other_reset_idx, geometry_column]
                if geometry.intersects(other_geometry):
                    # Convert back to original indices
                    orig_idx1 = original_indices[reset_idx]
                    orig_idx2 = original_indices[other_reset_idx]
                    overlaps.extend([(orig_idx1, orig_idx2), (orig_idx2, orig_idx1)])

        return overlaps

    def _rename_gdf_columns(self) -> None:
        """Normalize column names and rename the aliases of ColumnMappings.

        Names are stripped of accents, lowercased, and spaces and hyphens become
        underscores; a known alias then takes its canonical name.
        """
        logger.info("column_rename_started")

        self.gdf.columns = [
            unicodedata.normalize("NFKD", col).encode("ascii", "ignore").decode("ascii")
            for col in self.gdf.columns
        ]
        self.gdf.columns = self.gdf.columns.str.lower()
        self.gdf.columns = self.gdf.columns.str.replace(" ", "_", regex=False)
        self.gdf.columns = self.gdf.columns.str.replace("-", "_", regex=False)

        rename_map: dict[str, str] = {}

        for col in list(self.gdf.columns):
            norm = col.strip().lower()

            mapping = ColumnMappings.find(norm)
            new_name = mapping.value.canonical if mapping else norm

            if new_name != col:
                rename_map[col] = new_name

        if rename_map:
            self.gdf = self.gdf.rename(columns=rename_map)
            for old_col, new_col in rename_map.items():
                if new_col == "gid":
                    logger.info("id_column_renamed", column=old_col, canonical=new_col)
                else:
                    logger.debug("column_renamed", column=old_col, canonical=new_col)

    def _handle_null_values_in_attributes(self) -> None:
        """Replace the null tokens of AttributeNullValues with None."""
        mapping: dict[str | None, None] = {}
        for member in AttributeNullValues:
            value = member.value
            if isinstance(value, str) or value is None:
                mapping[value] = None
        self.gdf = self.gdf.replace(mapping)

    @staticmethod
    def _resolve_csv_source_crs(
        vector_file: Path, source_crs: str | None
    ) -> tuple[str, bool]:
        """Resolve the source CRS of a coordinate CSV.

        A CSV carries no projection of its own, so the CRS is resolved in
        descending order of reliability: an explicit argument, the dataset
        registry, a sidecar .prj, and finally an assumption.

        Args:
            vector_file: Path to the CSV file.
            source_crs: Explicit CRS supplied by the caller, if any.

        Returns:
            The resolved CRS and whether it had to be assumed.
        """
        if source_crs:
            return source_crs, False

        stem = vector_file.stem.lower()
        if stem in CSVDataRegistryForSourceCRS.__members__:
            return CSVDataRegistryForSourceCRS[stem].value[1], False

        prj_path = vector_file.with_suffix(".prj")
        if prj_path.is_file():
            try:
                return CRS.from_wkt(prj_path.read_text().strip()).to_string(), False
            except (CRSError, OSError) as exc:
                logger.warning(
                    "csv_prj_unreadable", path=str(vector_file), error=str(exc)
                )

        return DEFAULT_CSV_CRS, True

    @staticmethod
    def _read_csv_as_gdf(
        vector_file: Path, source_crs: str | None = None
    ) -> gpd.GeoDataFrame:
        """Read a spatial CSV file and return a GeoDataFrame of points.

        Coordinate columns are found among the ColumnMappings aliases and the
        CRS by _resolve_csv_source_crs; an assumed CRS is logged.

        Args:
            vector_file: Path to the CSV file.
            source_crs: Explicit source CRS, if known.

        Returns:
            A GeoDataFrame constructed from the CSV.

        Raises:
            ValueError: When the CSV has no longitude or no latitude column.
        """
        try:
            df = read_csv_file(vector_file=vector_file)
            df.columns = df.columns.str.lower()

            x_col = ColumnMappings.LONGITUDE.value.all_names() & set(df.columns)
            y_col = ColumnMappings.LATITUDE.value.all_names() & set(df.columns)

            resolved_crs, was_assumed = GeoprocessingVector._resolve_csv_source_crs(
                vector_file, source_crs
            )
            if was_assumed:
                logger.warning(
                    "csv_crs_assumed",
                    file=vector_file.name,
                    crs=resolved_crs,
                    hint=CSV_CRS_ASSUMED_HINT,
                )

            if not x_col or not y_col:
                raise ValueError(
                    f"CSV file does not contain valid geometry columns: {vector_file}"
                )

            return gpd.GeoDataFrame(
                df,
                geometry=gpd.points_from_xy(
                    df[next(iter(x_col))], df[next(iter(y_col))]
                ),
                crs=resolved_crs,
            )

        except Exception as e:
            logger.error("csv_read_failed", path=str(vector_file), error=str(e))
            raise

    def _accept_non_spatial_input(self) -> None:
        """Accept a plain DataFrame as a non-spatial table; reject anything else.

        Raises:
            ValueError: When the input is not a DataFrame.
        """
        if not isinstance(self.gdf, pd.DataFrame):
            error_msg = "Input must be a GeoDataFrame or a pandas DataFrame."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        logger.info("non_spatial_input_detected")
        self.gdf = self.gdf.reset_index(drop=True)
        logger.info("vector_validation_passed", kind="dataframe")

    def _validate_crs(self) -> None:
        """Require a readable CRS with an EPSG code on the GeoDataFrame.

        Raises:
            ValueError: When the CRS is missing, unreadable or has no EPSG code.
        """
        if self.gdf.crs is None:
            error_msg = "GeoDataFrame must have a CRS before processing."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        try:
            epsg_code = self.gdf.crs.to_epsg()
        except Exception:  # noqa: BLE001 - re-raised as ValueError
            error_msg = "GeoDataFrame CRS is invalid or unreadable."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        if epsg_code is None:
            error_msg = "GeoDataFrame CRS is invalid or not EPSG compatible."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

    def validate_vector_data(self) -> None:
        """Validate the input GeoDataFrame or plain DataFrame and reset its index.

        A GeoDataFrame with no column named geometry becomes a plain DataFrame,
        and an empty GeoDataFrame passes as is.

        Raises:
            ValueError: When the input is not a DataFrame, or its CRS is missing,
                unreadable or has no EPSG code.
        """
        logger.info("vector_validation_started")

        if not isinstance(self.gdf, gpd.GeoDataFrame):
            self._accept_non_spatial_input()
            return

        logger.info("geodataframe_checks_started")

        if not hasattr(self.gdf, "geometry") or "geometry" not in self.gdf.columns:
            logger.warning("geometry_column_missing")
            self.gdf = pd.DataFrame(self.gdf).reset_index(drop=True)
            return

        if self.gdf.empty:
            logger.warning("empty_geodataframe")
            return

        self._validate_crs()

        self.gdf = self.gdf.reset_index(drop=True)
        logger.info("vector_validation_passed", kind="geodataframe")

    def _cast_expected_types(self, expected_types: Mapping[str, object]) -> None:
        """Cast each listed column that the frame holds to its expected type.

        Args:
            expected_types: Column name to a pandas dtype.
        """
        for col, typ in expected_types.items():
            if col in self.gdf.columns:
                self.gdf[col] = self.gdf[col].astype(typ)

    def harmonize_gdf(
        self,
        expected_types: Mapping[str, object] | None = None,
        drop_duplicates: bool = True,
        drop_null_geoms: bool = True,
        rename_columns: bool = True,
    ) -> None:
        """Harmonise a GeoDataFrame in place.

        Duplicates and null geometries are dropped first, then columns are
        renamed, null tokens become None and the expected types are cast.

        Args:
            expected_types: Optional mapping of column names to expected types.
            drop_duplicates: Whether to drop duplicate rows. Default is True.
            drop_null_geoms: Whether to drop rows with null geometries. Default
                is True.
            rename_columns: Whether to rename columns to a standard format.
                Default is True.

        Raises:
            AttributeError: When the input has no active geometry column.
        """
        logger.info("harmonization_started")

        if any(
            [
                not isinstance(self.gdf, gpd.GeoDataFrame),
                self.gdf.geometry.name not in self.gdf.columns,
            ]
        ):
            error_msg = "Input must be a valid GeoDataFrame with a geometry column."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        if drop_duplicates:
            self.gdf = self.gdf.drop_duplicates()

        # Drop null geometries and copy BEFORE any assignment to columns
        if drop_null_geoms and self.gdf.geometry.isnull().any():
            self.gdf = self.gdf[~self.gdf.geometry.isnull()].copy()

        if rename_columns:
            self._rename_gdf_columns()

        self._handle_null_values_in_attributes()

        if expected_types:
            self._cast_expected_types(expected_types)

        logger.info("harmonization_completed")

    def _split_geometry(self, geom: BaseGeometry) -> list[BaseGeometry]:
        """Split one polygonal geometry, keeping the source's geometry type.

        A Polygon source gives one Polygon per part of each piece; a
        MultiPolygon source gives one MultiPolygon per piece. Pieces that are
        not valid go through the same repair as clean_geometries_gdf.

        Args:
            geom: The Polygon or MultiPolygon to split.

        Returns:
            The pieces; empty when no piece survives the repair.
        """
        pieces: list[BaseGeometry] = []
        for piece in _halve(geom):
            if not piece.is_valid:
                piece = self._repair_geometry(piece)
                if piece is None:
                    continue
            parts = _polygonal_parts(piece)
            if geom.geom_type == "Polygon":
                pieces += parts
            elif parts:
                pieces.append(MultiPolygon(parts))
        return pieces

    @staticmethod
    def _log_unsplit_features(
        gdf: gpd.GeoDataFrame,
        table: str,
        large: np.ndarray,
        vertex_counts: np.ndarray,
        gid_offset: int,
        reason: str,
    ) -> None:
        """Log feature_not_split for each large feature of a layer left whole.

        Args:
            gdf: The layer; its gid column is read from a shallow copy.
            table: Target table name.
            large: Mask of the features above SPLIT_MAX_VERTICES.
            vertex_counts: Vertex count of each feature.
            gid_offset: Added to the gids so a logged id is the stored gid.
            reason: chunked or column_conflict.
        """
        feature_ids = (
            GIDValidator._ensure_gid_column(gdf.copy(deep=False))["gid"].to_numpy()
            + gid_offset
        )
        for feature_id, vertices in zip(
            feature_ids[large], vertex_counts[large], strict=True
        ):
            logger.warning(
                "feature_not_split",
                table=table,
                feature=int(feature_id),
                vertices=int(vertices),
                reason=reason,
            )

    def _split_feature(
        self, geom: BaseGeometry, table: str, source_gid: int, vertices: int
    ) -> list[BaseGeometry]:
        """Split one large feature and log feature_split, and any leftover piece.

        Args:
            geom: The feature's geometry.
            table: Target table name.
            source_gid: The gid the feature would have had.
            vertices: The feature's vertex count.

        Returns:
            The pieces, or [geom] when the split gave none.
        """
        feature_pieces = self._split_geometry(geom) or [geom]
        logger.info(
            "feature_split",
            table=table,
            source_gid=int(source_gid),
            vertices=int(vertices),
            parts=len(feature_pieces),
        )
        largest_piece = max(
            (shapely.get_num_coordinates(piece) for piece in feature_pieces),
            default=0,
        )
        if largest_piece > SPLIT_MAX_VERTICES:
            logger.warning(
                "feature_split_incomplete",
                table=table,
                source_gid=int(source_gid),
                largest_piece_vertices=int(largest_piece),
                max_vertices=SPLIT_MAX_VERTICES,
            )
        return feature_pieces

    @staticmethod
    def _explode_pieces(
        gdf: gpd.GeoDataFrame,
        geometry_column: str,
        source_gids: np.ndarray,
        pieces: list[list[BaseGeometry | None]],
    ) -> gpd.GeoDataFrame:
        """Give each piece its own row, with the attributes of its feature.

        Args:
            gdf: The layer before the split, with its gid column.
            geometry_column: Name of the geometry column.
            source_gids: The gid of each feature, stored as split_source_gid.
            pieces: The pieces of each feature, in row order.

        Returns:
            One row per piece, numbered by split_part, on a fresh RangeIndex and
            without gid.
        """
        attributes = pd.DataFrame(gdf.drop(columns=[geometry_column, "gid"]))
        attributes[SPLIT_SOURCE_GID_COLUMN] = source_gids
        attributes["__pieces__"] = pieces
        exploded = attributes.explode("__pieces__")
        exploded[SPLIT_PART_COLUMN] = exploded.groupby(level=0).cumcount() + 1
        exploded = exploded.reset_index(drop=True)
        piece_geometries = exploded.pop("__pieces__")
        exploded[geometry_column] = gpd.GeoSeries(
            piece_geometries.tolist(), index=exploded.index, crs=gdf.crs
        )
        return gpd.GeoDataFrame(exploded, geometry=geometry_column, crs=gdf.crs)

    def split_large_geometries_gdf(
        self, table: str, split: bool = True, gid_offset: int = 0
    ) -> gpd.GeoDataFrame:
        """Split each polygonal feature above SPLIT_MAX_VERTICES vertices (#292).

        In a layer where at least one feature is split, every row gets
        split_source_gid (the gid it would have had) and split_part (1 for an
        unsplit feature), every attribute is copied to each piece, and gid is
        dropped so the PostGIS insert numbers the rows again from a fresh
        RangeIndex. A layer with no feature above the threshold is unchanged.

        Args:
            table: Target table name, for the logs.
            split: False for one chunk of a chunked layer: generated gids are
                offset by the source row, so pieces would collide with the next
                chunk's gids. Each large feature is then only logged.
            gid_offset: The offset insert_table_data() adds to generated gids,
                so a logged feature id is the gid stored for it.

        Returns:
            The processed GeoDataFrame, also stored in self.gdf.
        """
        gdf = self.gdf
        geometries = gdf.geometry
        vertex_counts, large = _large_polygon_mask(geometries)
        if not large.any():
            return gdf

        conflict = {SPLIT_SOURCE_GID_COLUMN, SPLIT_PART_COLUMN} & set(gdf.columns)
        if not split or conflict:
            reason = "chunked" if not split else "column_conflict"
            self._log_unsplit_features(
                gdf, table, large, vertex_counts, gid_offset, reason
            )
            return gdf

        source_gids = (
            GIDValidator._ensure_gid_column(gdf)["gid"].to_numpy() + gid_offset
        )
        pieces: list[list[BaseGeometry | None]] = [
            self._split_feature(geom, table, gid, vertices) if is_large else [geom]
            for geom, is_large, gid, vertices in zip(
                geometries, large, source_gids, vertex_counts, strict=True
            )
        ]
        self.gdf = self._explode_pieces(gdf, geometries.name, source_gids, pieces)
        return self.gdf

    def _repair_invalid_geometries(self, geometry_column: str) -> None:
        """Repair the invalid geometries in place; unrepairable ones become None.

        Args:
            geometry_column: Name of the geometry column.

        Raises:
            ValueError: When the frame has no column of that name.
        """
        if geometry_column not in self.gdf.columns:
            error_msg = f"GeoDataFrame must contain a geometry column named '{geometry_column}'."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        geometries = self.gdf[geometry_column]
        invalid_mask = geometries.notna() & ~geometries.is_valid
        invalid_count = int(invalid_mask.sum())

        if not invalid_count:
            logger.info("no_invalid_geometries")
            return

        logger.info("invalid_geometries_repairing", count=invalid_count)
        self.gdf.loc[invalid_mask, geometry_column] = self.gdf.loc[
            invalid_mask, geometry_column
        ].apply(self._repair_geometry)

        unrepaired = int(self.gdf.loc[invalid_mask, geometry_column].isna().sum())
        logger.info("invalid_geometries_repaired", count=invalid_count - unrepaired)
        if unrepaired:
            logger.warning("unrepairable_geometries_dropped", count=unrepaired)

    def clean_geometries_gdf(
        self,
        is_fix_invalid: bool = True,
        is_check_overlaps: bool = False,
    ) -> None:
        """Clean geometries in a GeoDataFrame.

        Args:
            is_fix_invalid: Whether to attempt to fix invalid geometries.
                Default is True.
            is_check_overlaps: Whether to check for overlapping polygons.
                Default is False.

        Raises:
            ValueError: When the input is not a GeoDataFrame.

        Notes:
            This function performs the following cleaning steps:
            - Fixing invalid geometries
            - Removing geometries that are still invalid after fixing
            - Checking for overlaps in polygons if applicable
        """
        logger.info("geometry_cleaning_started")

        if not isinstance(self.gdf, gpd.GeoDataFrame):
            error_msg = "Input must be a valid GeoDataFrame with a geometry column."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        geometry_column = self.gdf.geometry.name

        if is_fix_invalid:
            self._repair_invalid_geometries(geometry_column)

        null_count = int(self.gdf[geometry_column].isnull().sum())
        if null_count:
            logger.warning("null_geometries_removed", count=null_count)
            self.gdf = self.gdf[self.gdf[geometry_column].notnull()]

        if is_check_overlaps:
            overlaps = self._find_overlapping_polygons(geometry_column)
            if overlaps:
                logger.warning("overlapping_polygons_detected", pairs=overlaps)

        logger.info("geometry_cleaning_completed")

    def harmonize_crs_gdf(self) -> None:
        """Reproject the GeoDataFrame to the target CRS when it differs.

        Raises:
            ValueError: When the input is not a GeoDataFrame or has no CRS.
        """
        logger.info("crs_harmonization_started")

        if not isinstance(self.gdf, gpd.GeoDataFrame):
            error_msg = "Input must be a GeoDataFrame."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        if not self.gdf.crs:
            error_msg = "GeoDataFrame must have a CRS set before harmonizing."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        if (
            self.gdf.crs.to_string() != str(self.target_crs)
            and self.gdf.crs.to_epsg() != self.target_crs
        ):
            self.gdf = self.gdf.to_crs(self.target_crs)

    @staticmethod
    def _harmonize_name_gdf(name: str) -> str:
        """Return a harmonized, Postgres-compatible name for a GeoDataFrame table.

        Args:
            name: The source name (file stem, or stem and layer).

        Returns:
            The harmonized table name.
        """
        return harmonize_name(
            name,
            NamingPatterns.PATTERN_GDF_NAME.value,
            Config.POSTGRES_MAX_NAME_LENGTH,
        )

    @staticmethod
    def _read_vector_file(
        vector_file: Path, tables: list[tuple[str, gpd.GeoDataFrame | pd.DataFrame]]
    ) -> None:
        """Append every ingested layer of one vector file, named for its table.

        Each layer is appended as soon as it is read, so a layer that fails
        keeps the layers before it in tables.

        Args:
            vector_file: A CSV or any file fiona can list layers of.
            tables: (table name, frame) pairs, appended to in place.
        """
        if vector_file.suffix.lower() == ".csv":
            gdf = GeoprocessingVector._read_csv_as_gdf(vector_file)
            tables.append(
                (GeoprocessingVector._harmonize_name_gdf(vector_file.stem), gdf)
            )
            return

        layers = fiona.listlayers(vector_file)
        for layer in layers:
            if not is_ingested_layer(vector_file, layer):
                continue
            gdf = gpd.read_file(vector_file, layer=layer)
            if len(layers) == 1:
                gdf_name = vector_file.stem
            else:
                gdf_name = f"{vector_file.stem}_{layer.strip()}"
            tables.append((GeoprocessingVector._harmonize_name_gdf(gdf_name), gdf))

    @staticmethod
    def convert_vector_files_to_gdf(
        vector_files: list[Path],
    ) -> list[tuple[str, gpd.GeoDataFrame | pd.DataFrame]]:
        """Convert a list of vector file paths to multiple GeoDataFrames.

        A file that fails to read is logged and the rest of it skipped; the
        layers read before the failure are kept.

        Args:
            vector_files: The list of vector file paths to convert.

        Returns:
            (table name, frame) pairs, one per ingested layer.

        Raises:
            VectorProcessingError: When a file does not exist.
        """
        logger.info("vector_files_converting", count=len(vector_files))

        try:
            vector_data_gdf_list: list[tuple[str, gpd.GeoDataFrame | pd.DataFrame]] = []
            for vector_file in vector_files:
                with structlog.contextvars.bound_contextvars(file=vector_file.name):
                    if not vector_file.exists():
                        error_msg = f"Vector file does not exist: {vector_file}"
                        handle_error(
                            logger=logger, error_msg=error_msg, exc_class=ValueError
                        )

                try:
                    GeoprocessingVector._read_vector_file(
                        vector_file, vector_data_gdf_list
                    )
                # One bad file must not stop the run.
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "vector_file_read_failed", path=str(vector_file), error=str(e)
                    )

            return vector_data_gdf_list
        except VectorProcessingError:
            raise
        except Exception as e:
            raise VectorProcessingError(str(e)) from e


def _run_vector_steps(
    table: str,
    processor: GeoprocessingVector,
    gid_offset: int,
    chunk_index: int | None,
) -> None:
    """Run the per-table steps on the processor's frame, in the documented order.

    Args:
        table: Target table name.
        processor: Configured GeoprocessingVector instance.
        gid_offset: Added to generated GIDs so chunks have globally unique IDs.
        chunk_index: Set for one chunk of a chunked layer, which stays unsplit.
    """
    logger.info(
        "geodataframe_loaded",
        table=table,
        rows=len(processor.gdf),
        columns=list(processor.gdf.columns),
    )
    processor.validate_vector_data()
    processor.harmonize_gdf()
    processor.clean_geometries_gdf()
    processor.harmonize_crs_gdf()
    processor.split_large_geometries_gdf(
        table, split=chunk_index is None, gid_offset=gid_offset
    )
    logger.info("vector_table_processed", table=table)


def _write_geoparquet(
    table: str, processed_gdf: gpd.GeoDataFrame, chunk_index: int | None
) -> None:
    """Export the table to GeoParquet and, for a whole table, rebuild its .duckdb.

    Args:
        table: Target table name.
        processed_gdf: The frame just inserted into PostGIS, gids included.
        chunk_index: Set for one chunk: the part is staged under .chunks/ and
            main.py fires the trigger once all chunks are combined.
    """
    if chunk_index is not None:
        output_file_name = f".chunks/{table}/part{chunk_index:04d}"
    else:
        output_file_name = table
    DuckDBManager.save_gdf_to_geoparquet(
        gdf=processed_gdf, output_file_name=output_file_name
    )
    if chunk_index is None:
        trigger_materialize_and_notify(table)


def _process_spatial_table(
    table: str,
    processor: GeoprocessingVector,
    override_method: str = "replace",
    write_parquet: bool = True,
    gid_offset: int = 0,
    chunk_index: int | None = None,
) -> gpd.GeoDataFrame | None:
    """Validate, harmonize, and persist a spatial table to PostGIS and GeoParquet.

    Args:
        table: Target table name.
        processor: Configured GeoprocessingVector instance.
        override_method: PostGIS insert mode — 'replace' for first/only chunk,
            'append' for subsequent chunks.
        write_parquet: Whether to export GeoParquet via DuckDB.
        gid_offset: Added to generated GIDs so chunks have globally unique IDs.
        chunk_index: If set, this call is one chunk of a larger chunked
            ingestion; the GeoParquet output is staged under
            .chunks/<table>/partNNNN.parquet instead of the final
            <table>.parquet, and the materialize trigger is not fired here
            -- main.py fires it once, after finalize_chunked_geoparquet()
            combines every chunk for this table.

    Returns:
        Processed GeoDataFrame, or None if the result is empty.
    """
    _run_vector_steps(table, processor, gid_offset, chunk_index)

    processed_gdf = processor.gdf
    if processed_gdf is None or processed_gdf.empty:
        logger.warning("empty_layer_skipped", table=table)
        return None

    # insert_table_data() mutates processed_gdf["gid"] in place to apply
    # gid_offset -- the GeoParquet export below relies on that same
    # already-offset gid column, so don't add a defensive .copy() here
    # without also updating the Parquet path to apply gid_offset itself.
    with PostGISManager() as pg_manager:
        pg_manager.insert_table_data(
            gdf=processed_gdf,
            table_name=table,
            override_method=override_method,
            gid_offset=gid_offset,
        )

    if write_parquet:
        _write_geoparquet(table, processed_gdf, chunk_index)
    return processed_gdf


def _process_non_spatial_table(
    table: str, processor: GeoprocessingVector
) -> pd.DataFrame | None:
    """Rename columns and persist a non-spatial table to PostGIS and Parquet.

    Args:
        table: Target table name.
        processor: Configured GeoprocessingVector instance.

    Returns:
        Processed DataFrame, or None if the result is empty.
    """
    processor._rename_gdf_columns()
    logger.info("non_spatial_table_processed", table=table)
    processed_gdf = processor.gdf

    if processed_gdf is None or processed_gdf.empty:
        logger.warning("empty_layer_skipped", table=table)
        return None

    with PostGISManager() as pg_manager:
        pg_manager.insert_table_data(gdf=processed_gdf, table_name=table)

    DuckDBManager.save_df_to_parquet(df=processed_gdf, output_file_name=table)
    return processed_gdf


GEE_TABLE_NAME = "som_field_boundaries"
FIELD_ID_MAP_PATH = (
    Path(__file__).resolve().parents[2] / "resources" / "som_field_id_to_gid.csv"
)


def load_field_id_to_gid(path: Path = FIELD_ID_MAP_PATH) -> dict[int, int]:
    """Return the GEE FIELD_ID -> som_field_boundaries gid lookup.

    GEE numbers fields by the order of ``fields.toList()``, a block permutation
    of the shapefile row order that the platform uses as gid, so the two
    identifiers differ. The table is built by
    ``gis-pipeline/scripts/build_field_id_map.py``.

    Args:
        path: CSV with ``FIELD_ID`` and ``gid`` columns.

    Returns:
        Mapping of FIELD_ID to gid.
    """
    df = pd.read_csv(path, usecols=["FIELD_ID", "gid"])
    return dict(zip(df["FIELD_ID"].astype(int), df["gid"].astype(int), strict=True))


def get_gee_field_ids(duckdb_data_dir: str) -> set[int]:
    """Return FIELD_IDs that have GEE Sentinel-2 data from BareSoil parquet files.

    Args:
        duckdb_data_dir: Directory containing BareSoil_TOPCLI_*.parquet files.

    Returns:
        Set of FIELD_IDs with GEE data.
    """
    data_dir = Path(duckdb_data_dir)
    pattern = "BareSoil_TOPCLI_*.parquet"
    parquet_glob = str(data_dir / pattern)
    if not any(data_dir.glob(pattern)):
        logger.warning("gee_flags_no_parquet", glob=parquet_glob)
        return set()
    escaped_glob = parquet_glob.replace("'", "''")
    try:
        with duckdb.connect() as con:
            rows = con.execute(
                "SELECT DISTINCT CAST(FIELD_ID AS INTEGER) "
                f"FROM read_parquet('{escaped_glob}')"
            ).fetchall()
        return {r[0] for r in rows}
    except Exception as exc:  # noqa: BLE001 - no GEE data means no flags
        logger.warning("gee_field_ids_query_failed", error=str(exc))
        return set()


def get_gee_gid_map(duckdb_data_dir: str) -> dict[int, int]:
    """Return gid -> FIELD_ID for the fields that have GEE data.

    FIELD_IDs present in the BareSoil parquet files but missing from the lookup
    table are logged and left out.

    Args:
        duckdb_data_dir: Directory containing BareSoil_TOPCLI_*.parquet files.

    Returns:
        Mapping of som_field_boundaries gid to GEE FIELD_ID.
    """
    field_ids = get_gee_field_ids(duckdb_data_dir)
    field_id_to_gid = load_field_id_to_gid()
    unmapped = field_ids - field_id_to_gid.keys()
    if unmapped:
        logger.warning(
            "gee_field_ids_unmapped", count=len(unmapped), field_ids=sorted(unmapped)
        )
    return {field_id_to_gid[fid]: fid for fid in field_ids & field_id_to_gid.keys()}


def stamp_gee_flags_on_field_boundaries() -> None:
    """Stamp gee_field_id and has_gee_data, then refresh the GeoParquet.

    Called once after all vector tables are loaded (end of process_vector_pipeline).
    Skipped quietly when som_field_boundaries has not been ingested yet. Fully
    non-fatal: any failure is logged and does not abort the pipeline. An
    unreadable FIELD_ID lookup still stamps the columns, with no field flagged,
    so som-predict-soil reports missing GEE data instead of a missing column.
    """
    try:
        with PostGISManager() as pg_manager:
            if not pg_manager.has_table(GEE_TABLE_NAME):
                logger.info("gee_flags_table_missing", table=GEE_TABLE_NAME)
                return
            try:
                gid_to_field_id = get_gee_gid_map(Config.DUCKDB_DATA_DIR)
            except (OSError, ValueError) as exc:
                logger.error(
                    "gee_field_id_map_unreadable",
                    path=str(FIELD_ID_MAP_PATH),
                    error=str(exc),
                )
                gid_to_field_id = {}
            pg_manager.stamp_gee_flags(GEE_TABLE_NAME, gid_to_field_id)
    except Exception as exc:  # noqa: BLE001 - GEE flags are optional
        logger.warning("gee_stamp_postgis_failed", error=str(exc))
        return
    _refresh_gee_geoparquet()


def _refresh_gee_geoparquet() -> None:
    """Overwrite the GeoParquet for som_field_boundaries with the PostGIS version.

    The parquet written during the main pipeline run lacks has_gee_data because
    the column is added post-insertion. This function reads the updated table back
    from PostGIS and overwrites the parquet so both stores stay in sync.
    """
    parquet_path = Path(Config.DUCKDB_DATA_DIR) / f"{GEE_TABLE_NAME}.parquet"
    if not parquet_path.exists():
        return
    try:
        with PostGISManager() as pg_manager:
            gdf = gpd.read_postgis(
                f'SELECT * FROM "{GEE_TABLE_NAME}"',
                pg_manager.engine,
                geom_col="geometry",
            )
        DuckDBManager.save_gdf_to_geoparquet(gdf=gdf, output_file_name=GEE_TABLE_NAME)
        logger.info("gee_parquet_refreshed", rows=len(gdf))
        trigger_materialize_and_notify(GEE_TABLE_NAME)
    except Exception as exc:  # noqa: BLE001 - GEE flags are optional
        logger.warning("gee_parquet_refresh_failed", error=str(exc))


def _process_vector_table(
    table: str,
    processor: GeoprocessingVector,
    override_method: str,
    write_parquet: bool,
    gid_offset: int,
    chunk_index: int | None,
) -> None:
    """Route one table to the spatial or the non-spatial path.

    Args:
        table: Target table name.
        processor: Configured GeoprocessingVector instance.
        override_method: PostGIS insert mode, 'replace' or 'append'.
        write_parquet: Whether to export GeoParquet via DuckDB.
        gid_offset: Added to generated GIDs so chunks have globally unique IDs.
        chunk_index: Passed through to _process_spatial_table.
    """
    geometry_cols = ColumnMappings.GEOMETRY.value.all_names() & set(
        processor.gdf.columns
    )
    if geometry_cols:
        logger.info("vector_table_spatial", table=table)
        _process_spatial_table(
            table,
            processor,
            override_method=override_method,
            write_parquet=write_parquet,
            gid_offset=gid_offset,
            chunk_index=chunk_index,
        )
    else:
        logger.warning("vector_table_non_spatial", table=table)
        _process_non_spatial_table(table, processor)


def geoprocessing_vector_data(
    gdf_list: list[tuple[str, gpd.GeoDataFrame | pd.DataFrame]],
    collection_id: str,
    target_crs: int | str = Config.GLOBAL_CRS,
    override_method: str = "replace",
    write_parquet: bool = True,
    gid_offset: int = 0,
    chunk_index: int | None = None,
) -> None:
    """Process vector data and insert into PostGIS and Vector API.

    Args:
        gdf_list: List of tuples containing table names and GeoDataFrames to
            process.
        collection_id: Unique ID for the Vector collection.
        target_crs: Target CRS as an EPSG code (e.g., 4326).
        override_method: PostGIS insert mode — 'replace' for first/only chunk,
            'append' for subsequent chunks.
        write_parquet: Whether to export GeoParquet via DuckDB.
        gid_offset: Added to generated GIDs so chunks have globally unique IDs.
        chunk_index: Passed through to _process_spatial_table -- see its docstring.

    Raises:
        VectorProcessingError: When gdf_list is empty or a table fails.
    """
    add_process_to_logger(logger, "Processing Vector Data PostGIS")

    try:
        if not gdf_list:
            error_msg = "gdf_list must be a non-empty list of (table, gdf) tuples."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        logger.info("vector_tables_found", count=len(gdf_list))

        for table, gdf in gdf_list:
            logger.info("vector_table_processing", table=table)
            processor = GeoprocessingVector(gdf, target_crs, collection_id)
            _process_vector_table(
                table,
                processor,
                override_method,
                write_parquet,
                gid_offset,
                chunk_index,
            )
    except VectorProcessingError:
        raise
    except Exception as e:
        raise VectorProcessingError(str(e)) from e


def _bounds_polygon(bounds: BoundingBox) -> dict[str, Any]:
    """Return the GeoJSON Polygon of a bounding box, closed at its first corner.

    Args:
        bounds: The box, in the CRS the polygon is wanted in.

    Returns:
        A GeoJSON Polygon dict.
    """
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [bounds.left, bounds.bottom],
                [bounds.right, bounds.bottom],
                [bounds.right, bounds.top],
                [bounds.left, bounds.top],
                [bounds.left, bounds.bottom],
            ]
        ],
    }


def _stac_datetime(stored_metadata: Mapping[str, Any]) -> str:
    """Return a raster's stored datetime as the string STAC publishes.

    Args:
        stored_metadata: The raster's entry in raster_metadata.

    Returns:
        The ISO-8601 form of a date or datetime, or the stored string as is.
    """
    dt_val = stored_metadata.get("datetime", Config.DEFAULT_DATETIME)
    if hasattr(dt_val, "isoformat"):
        dt_val = dt_val.isoformat()
    return dt_val


class GeoprocessingRaster:
    """Open a batch of rasters, convert them to COGs and describe them for STAC."""

    def __init__(
        self, config: type[Config] | Config, raster_paths: list[Path] | Path
    ) -> None:
        """Open and validate the rasters, then read their metadata.

        Args:
            config: The Config class (or an instance) giving paths and limits.
            raster_paths: One raster path or a list of them.

        Raises:
            ValueError: When no raster path is given.
            RuntimeError: When no raster could be opened, or one cannot be read.
        """
        self.config = config

        # Ensure raster_paths is a list of Path objects
        if isinstance(raster_paths, Path):
            raster_paths = [raster_paths]
        self.raster_paths = [Path(p) for p in raster_paths]

        self.rasters = self._open_rasters()

        self.raster_metadata: dict[Path, dict[str, Any]] = {}
        self._analyze_and_store_metadata()
        self.harmonized_name: str | None = None

    @staticmethod
    def _open_validated_raster(raster_path: Path) -> rasterio.io.DatasetReader:
        """Open a raster that has a CRS and at least one band.

        Args:
            raster_path: Path to the raster file.

        Returns:
            The open dataset, left open for the batch.

        Raises:
            ValueError: When the raster has no CRS or no band.
        """
        with rasterio.open(raster_path) as src:
            if src.crs is None:
                raise ValueError(f"CRS is not defined: {raster_path}")
            if src.count <= 0:
                raise ValueError(f"Invalid band count: {raster_path}")

        return rasterio.open(raster_path)

    def _open_rasters(self) -> dict[Path, rasterio.io.DatasetReader]:
        """Open raster files using rasterio and validate them.

        A raster that cannot be opened, or has no CRS or no band, is logged and
        skipped.

        Returns:
            The opened datasets by path; they stay open until close_all_rasters().

        Raises:
            ValueError: When no raster path is given.
            RuntimeError: When no raster could be opened.
        """
        logger.info("rasters_opening")

        if not self.raster_paths:
            error_msg = "No raster files provided."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        rasters: dict[Path, rasterio.io.DatasetReader] = {}
        skipped: list[Path] = []
        for raster_path in self.raster_paths:
            logger.debug("raster_validating", path=str(raster_path))
            try:
                rasters[raster_path] = self._open_validated_raster(raster_path)
                logger.debug("raster_validated", path=str(raster_path))
            except Exception as e:  # noqa: BLE001 - invalid raster is skipped
                logger.warning(
                    "raster_skipped",
                    file=raster_path.name,
                    path=str(raster_path),
                    error=str(e),
                )
                skipped.append(raster_path)

        if skipped:
            logger.warning(
                "rasters_skipped", count=len(skipped), files=[p.name for p in skipped]
            )

        if not rasters:
            error_msg = "No rasters could be opened. All files failed validation."
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

        logger.info("rasters_opened", count=len(rasters))
        return rasters

    def _analyze_and_store_metadata(self) -> None:
        """Read each open raster's bounds, size, CRS and tags into raster_metadata.

        Raises:
            RuntimeError: When a raster's metadata cannot be read.
        """
        logger.info("raster_metadata_analyzing")

        for raster_path, src in self.rasters.items():
            try:
                bounds = src.bounds
                tags = dict(src.tags()) if src.tags() else {}
                datetime_value = tags.get("TIFFTAG_DATETIME", Config.DEFAULT_DATETIME)

                self.raster_metadata[raster_path] = {
                    "id": raster_path.stem,
                    "datetime": datetime_value,
                    "bbox": [bounds.left, bounds.bottom, bounds.right, bounds.top],
                    "geometry": _bounds_polygon(bounds),
                    "bands": src.count,
                    "width": src.width,
                    "height": src.height,
                    "crs": str(src.crs) if src.crs else None,
                    "epsg": src.crs.to_epsg() if src.crs else None,
                    "nodata": src.nodata,
                    "dtype": str(src.dtypes[0]) if src.dtypes else None,
                    "tags": tags,
                }

                logger.debug("raster_metadata_stored", path=str(raster_path))

            except Exception:  # noqa: BLE001 - re-raised as RuntimeError
                error_msg = f"Error analyzing raster: {raster_path}"
                handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

        logger.info("raster_metadata_analyzed", count=len(self.rasters))

    def _get_cog_creation_profile(self, profile: str) -> dict[str, str | None]:
        """Get COG creation profile with predefined options.

        Args:
            profile: Profile name ('default', 'fast', 'high_quality'); any
                other name falls back to 'default'.

        Returns:
            Dictionary with COG creation options; None means the option is
            not passed.
        """
        if profile not in ["default", "fast", "high_quality"]:
            logger.warning("cog_profile_unknown", profile=profile, fallback="default")
            profile = "default"

        profiles: dict[str, dict[str, str | None]] = {
            "default": {
                "compress": "DEFLATE",
                "num_threads": "ALL_CPUS",
                "bigtiff": "YES",
                "overviews": "AUTO",
                "blocksize": None,
                "predictor": None,
            },
            "fast": {
                "compress": "LZW",
                "num_threads": "ALL_CPUS",
                "bigtiff": "IF_SAFER",
                "overviews": "NONE",
                "blocksize": "1024",
                "predictor": None,
            },
            "high_quality": {
                "compress": "DEFLATE",
                "num_threads": "ALL_CPUS",
                "bigtiff": "YES",
                "overviews": "AUTO",
                "blocksize": "512",
                "predictor": "2",  # For continuous data
            },
        }

        return profiles.get(profile, profiles["default"])

    def _profile_creation_options(self, cog_profile: str) -> list[str]:
        """Return the profile's set options as GDAL ``-co NAME=value`` arguments.

        Args:
            cog_profile: COG creation profile name.

        Returns:
            The arguments, in the profile's order.
        """
        profile = self._get_cog_creation_profile(profile=cog_profile)
        options: list[str] = []
        for key, value in profile.items():
            if value is not None:
                options.extend(["-co", f"{key.upper()}={value}"])
        return options

    def _build_gdalwarp_command(
        self,
        input_raster_path: Path,
        output_path: Path,
        target_crs: int,
        cog_profile: str,
        reference_nodata: float | None = None,
        overwrite_existing: bool = True,
        resampling_method: str = "bilinear",
        additional_options: list[str] | None = None,
    ) -> list[str]:
        """Build gdalwarp command for COG creation.

        Args:
            input_raster_path: Path to input raster file.
            output_path: Path to output COG file.
            target_crs: Target CRS as EPSG code.
            cog_profile: COG creation profile name.
            reference_nodata: NoData value to set in the output raster.
            overwrite_existing: Whether to overwrite existing files.
            resampling_method: GDAL resampling algorithm (`-r`). Defaults to
                'bilinear', suited to continuous data (soil properties, DTM/CHM);
                pass 'near' for categorical/classified rasters.
            additional_options: Additional gdalwarp options.

        Returns:
            List of command arguments for gdalwarp.
        """
        warp_cmd = [
            "gdalwarp",
            "-t_srs",
            f"EPSG:{target_crs}",
            "-r",
            resampling_method,
            "-of",
            "COG",
        ]
        if overwrite_existing:
            warp_cmd.append("-overwrite")
        warp_cmd.extend(self._profile_creation_options(cog_profile))
        warp_cmd.append("-multi")
        if reference_nodata is not None:
            warp_cmd.extend(["-dstnodata", str(reference_nodata)])
        if additional_options:
            warp_cmd.extend(additional_options)
        warp_cmd.extend([str(input_raster_path), str(output_path)])
        return warp_cmd

    def _build_gdaltranslate_cog_command(
        self,
        input_raster_path: Path,
        output_path: Path,
        cog_profile: str,
        reference_nodata: float | None = None,
        additional_options: list[str] | None = None,
    ) -> list[str]:
        """Build a gdal_translate command for COG creation without reprojection.

        Used instead of gdalwarp when the source raster is already in the target
        CRS, since gdalwarp always resamples even for a same-CRS pass.

        Args:
            input_raster_path: Path to input raster file.
            output_path: Path to output COG file.
            cog_profile: COG creation profile name.
            reference_nodata: NoData value to set in the output raster.
            additional_options: Additional gdal_translate options.

        Returns:
            List of command arguments for gdal_translate.
        """
        translate_cmd = ["gdal_translate", "-of", "COG"]
        translate_cmd.extend(self._profile_creation_options(cog_profile))
        if reference_nodata is not None:
            translate_cmd.extend(["-a_nodata", str(reference_nodata)])
        if additional_options:
            translate_cmd.extend(additional_options)
        translate_cmd.extend([str(input_raster_path), str(output_path)])
        return translate_cmd

    def _resolve_target_crs(self, raster_path: Path, default_target_crs: int) -> int:
        """Resolve the effective target CRS for one raster.

        Args:
            raster_path: Path to the source raster file.
            default_target_crs: Batch-wide target CRS to fall back to.

        Returns:
            EPSG code this raster should be harmonized to: the matching entry
            in RasterTargetCRSOverrides if the file stem contains its keyword,
            otherwise default_target_crs.
        """
        stem_lower = raster_path.stem.lower()
        for override in RasterTargetCRSOverrides:
            keyword, crs_str = override.value
            if keyword in stem_lower:
                return int(crs_str.split(":")[1])
        return default_target_crs

    def _restore_backup_file(
        self, backup_file: Path | None, restore_path: Path
    ) -> None:
        """Restore a backup file in case of an error.

        Every failure is logged and the backup left in place.

        Args:
            backup_file: Path to the backup file, or None when none was made.
            restore_path: Path to the output file to restore.
        """
        if not backup_file or not backup_file.exists():
            return  # Nothing to restore

        if restore_path and restore_path.exists():
            try:
                restore_path.unlink()
                logger.info("existing_file_removed", path=str(restore_path))
            except OSError as e:
                logger.error(
                    "restore_unlink_failed", path=str(restore_path), error=str(e)
                )
                logger.debug("restore_unlink_traceback", exc_info=True)
                return

        try:
            backup_file.rename(restore_path)
            logger.info(
                "backup_restored", backup=str(backup_file), path=str(restore_path)
            )
        except (OSError, PermissionError) as e:
            logger.error(
                "backup_rename_failed",
                backup=str(backup_file),
                path=str(restore_path),
                error=str(e),
            )
            logger.debug("backup_rename_traceback", exc_info=True)
        except Exception as e:
            logger.exception(
                "backup_restore_failed", backup=str(backup_file), error=str(e)
            )

    def _warp_raster(
        self, warp_cmd: list[str], raster_path: Path, output_path: Path
    ) -> None:
        """Run a gdalwarp or gdal_translate command for one registered raster.

        Args:
            warp_cmd: The gdalwarp or gdal_translate arguments.
            raster_path: Path to the input raster file.
            output_path: Path to the output raster file.

        Raises:
            ValueError: When the raster is not one of this batch.
            RuntimeError: When the command exits non-zero; the message holds
                its stderr.
        """
        if raster_path not in self.raster_paths:
            error_msg = f"Raster {raster_path} not registered in the class."
            handle_error(logger=logger, error_msg=error_msg, exc_class=ValueError)

        try:
            subprocess.run(warp_cmd, check=True, capture_output=True)
            logger.info("raster_warped", path=str(output_path))

        except subprocess.CalledProcessError as e:
            stderr_text = (
                e.stderr.decode(errors="ignore")
                if isinstance(e.stderr, (bytes, bytearray))
                else str(e.stderr)
            )

            error_msg = (
                f"gdalwarp failed for {raster_path}: exit code {e.returncode}\n"
                f"STDERR:\n{stderr_text}"
            )

            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

    @staticmethod
    def _build_stac_bands(src: rasterio.DatasetReader) -> list[dict[str, str | float]]:
        """Build the STAC 1.1 ``bands`` array describing a COG asset.

        STAC only accepts a number or ``"nan"``/``"inf"``/``"-inf"`` as
        ``nodata``: an unset nodata is left out, and a non-finite one is written
        as its string, since ``_clean_metadata`` turns a float NaN into null.

        Args:
            src: Open rasterio dataset for the COG.

        Returns:
            One band object per band, in band order.
        """
        resolution = abs(src.transform[0])
        bands: list[dict[str, str | float]] = []
        for i in range(1, src.count + 1):
            band: dict[str, str | float] = {
                "name": src.descriptions[i - 1] or f"b{i}",
                "data_type": str(src.dtypes[i - 1]),
                "raster:spatial_resolution": resolution,
            }
            nodata = src.nodatavals[i - 1] if src.nodatavals else src.nodata
            if nodata is not None:
                band["nodata"] = nodata if np.isfinite(nodata) else str(nodata)
            bands.append(band)
        return bands

    @staticmethod
    def _build_stac_properties(
        src: rasterio.DatasetReader,
        crs: rasterio.crs.CRS,
        proj_transform: list[float],
        dt_val: str,
    ) -> dict[str, Any]:
        """Build the STAC ``properties`` sub-dict from an open rasterio dataset.

        Band descriptions live on the COG asset (see ``_build_stac_bands``),
        not here.

        Args:
            src: Open rasterio dataset for the COG.
            crs: CRS of the dataset.
            proj_transform: GDAL-order affine coefficients.
            dt_val: ISO-8601 datetime string.

        Returns:
            STAC properties sub-dict.
        """
        epsg = crs.to_epsg() if crs else 4326
        properties: dict[str, Any] = {
            "datetime": dt_val,
            "proj:code": f"EPSG:{epsg}" if epsg else None,
            "proj:shape": [src.height, src.width],
            "proj:transform": proj_transform,
            "source": "cog_processing",
        }
        if epsg is None:
            properties["proj:wkt2"] = crs.to_wkt(version="WKT2_2019")
        return properties

    @staticmethod
    def _render_params(
        src: rasterio.io.DatasetReader,
    ) -> tuple[int | None, str | None]:
        """Return the ``(bidx, rescale)`` TiTiler needs to render a COG.

        TiTiler encodes a 1-band COG as greyscale and a 3-band uint8 one as
        RGB, but can encode nothing else — a 6-band soil COG answers 500 — so
        any other shape renders band 1 explicitly. It also casts a float band
        straight to uint8 when given no rescale, which renders a continuous
        raster flat, so a rendered band carries its own value range, read
        downsampled since only its extremes are needed.

        NaN is not covered by the nodata mask — the soil COGs carry both — so
        non-finite pixels are dropped before taking the extremes, or a single
        NaN would publish ``rescale=nan,nan``. The rescale is None for an RGB
        composite, already displayable as-is, and whenever nothing usable is
        left: no real pixels, or a constant band, which would make rio-tiler
        divide by zero — leaving the href unrescaled rather than failing the
        whole metadata step.

        Args:
            src: Open rasterio dataset for the COG.

        Returns:
            The band index (None for a greyscale or RGB COG) and the
            ``"low,high"`` rescale, or None.
        """
        if src.count == 3 and set(src.dtypes) == {"uint8"}:
            return None, None
        bidx = None if src.count == 1 else 1
        try:
            step = max(1, max(src.height, src.width) // 1024)
            band = src.read(
                1, masked=True, out_shape=(src.height // step, src.width // step)
            )
        except (rasterio.errors.RasterioIOError, OSError) as exc:
            logger.warning("render_rescale_read_failed", file=src.name, error=str(exc))
            return bidx, None
        values = band.compressed()
        values = values[np.isfinite(values)]
        if values.size == 0:
            return bidx, None
        low, high = float(values.min()), float(values.max())
        if low == high:
            return bidx, None
        return bidx, f"{low},{high}"

    def _require_cog_inputs(
        self, original_raster_path: Path, cog_file_path: Path
    ) -> None:
        """Require stored metadata for the source raster and an existing COG file.

        Args:
            original_raster_path: Path to the original raster file.
            cog_file_path: Path to the COG file.

        Raises:
            ValueError: When the source raster has no stored metadata.
            FileNotFoundError: When the COG file does not exist.
        """
        if original_raster_path not in self.raster_metadata:
            handle_error(
                logger,
                f"No stored metadata for raster: {original_raster_path}",
                ValueError,
            )
        if not cog_file_path.exists():
            handle_error(
                logger, f"COG file {cog_file_path} does not exist.", FileNotFoundError
            )

    @staticmethod
    def _wgs84_bounds(src: rasterio.io.DatasetReader) -> BoundingBox:
        """Return the dataset's bounds in WGS84 lon/lat.

        STAC's core bbox and geometry must be WGS84 whatever the asset's CRS;
        proj:code carries the native CRS (see _build_stac_properties).

        Args:
            src: Open rasterio dataset for the COG.

        Returns:
            The bounds, reprojected when the CRS is not EPSG:4326.
        """
        crs = src.crs
        if crs and crs.to_epsg() != 4326:
            return BoundingBox(*transform_bounds(crs, "EPSG:4326", *src.bounds))
        return src.bounds

    @staticmethod
    def _proj_transform(src: rasterio.io.DatasetReader) -> list[float]:
        """Return the dataset's affine coefficients in GDAL order, as floats.

        Args:
            src: Open rasterio dataset for the COG.

        Returns:
            The GDAL-order coefficients, or the affine's own coefficients when
            GDAL order cannot be read, or [] for a non-iterable transform.
        """
        try:
            return [float(x) for x in src.transform.to_gdal()]
        except Exception:  # noqa: BLE001 - falls back to the affine tuple
            return (
                list(map(float, src.transform))
                if hasattr(src.transform, "__iter__")
                else []
            )

    @staticmethod
    def _build_cog_assets(
        cog_file_path: Path,
        cog_url: str,
        bands: list[dict[str, str | float]],
        bidx: int | None,
        rescale: str | None,
    ) -> dict[str, dict[str, Any]]:
        """Build the cog, preview and tilejson STAC assets of a COG.

        Args:
            cog_file_path: Path to the COG file.
            cog_url: Public URL of the COG.
            bands: The STAC bands of the COG asset.
            bidx: Band index for the rendered assets, or None.
            rescale: Rescale range for the rendered assets, or None.

        Returns:
            The assets by key.
        """
        return {
            "cog": {
                "href": cog_url,
                "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                "roles": ["data"],
                "title": cog_file_path.name,
                "bands": bands,
            },
            "preview": {
                "href": public_preview_url(cog_file_path, rescale=rescale, bidx=bidx),
                "type": "image/png",
                "roles": ["overview"],
                "title": "PNG preview",
            },
            "tilejson": {
                "href": public_tilejson_url(cog_file_path, rescale=rescale, bidx=bidx),
                "type": "application/json",
                "roles": ["tiles"],
                "title": "TileJSON (XYZ tiles)",
            },
        }

    def prepare_cog_metadata_for_stac(
        self, original_raster_path: Path, cog_file_path: Path
    ) -> dict[str, Any]:
        """Extract clean, STAC-compliant metadata from a Cloud Optimized GeoTIFF (COG).

        Args:
            original_raster_path: Path to the original raster file.
            cog_file_path: Path to the COG file.

        Returns:
            STAC-compliant metadata item, as a plain dict.

        Raises:
            ValueError: When the source raster has no stored metadata.
            FileNotFoundError: When the COG file does not exist.
        """
        self._require_cog_inputs(original_raster_path, cog_file_path)

        with rasterio.open(cog_file_path) as src:
            wgs84_bounds = self._wgs84_bounds(src)
            bands = self._build_stac_bands(src)
            proj_transform = self._proj_transform(src)
            dt_val = _stac_datetime(self.raster_metadata[original_raster_path])

            cog_url = public_cog_url(cog_file_path)
            bidx, rescale = self._render_params(src)
            assets = self._build_cog_assets(
                cog_file_path, cog_url, bands, bidx, rescale
            )

            return {
                "id": cog_file_path.stem,
                "geometry": _bounds_polygon(wgs84_bounds),
                "bbox": list(wgs84_bounds),
                "datetime": dt_val,
                "properties": self._build_stac_properties(
                    src=src,
                    crs=src.crs,
                    proj_transform=proj_transform,
                    dt_val=dt_val,
                ),
                "assets": assets,
                "stac_extensions": [
                    "https://stac-extensions.github.io/raster/v2.0.0/schema.json",
                    "https://stac-extensions.github.io/projection/v2.0.0/schema.json",
                ],
                "file_url": str(cog_file_path.absolute()),
                "href": cog_url,
            }

    def _harmonized_cog_path(self, raster_path: Path, output_path: Path) -> Path:
        """Return the COG path of a raster and store its harmonized name.

        Args:
            raster_path: Path to the source raster.
            output_path: Directory where the COG will be written.

        Returns:
            ``<output_path>/<harmonized name>_cog.tif``.
        """
        input_path = Path(raster_path.name)
        max_len = self.config.POSTGRES_MAX_NAME_LENGTH - len(input_path.suffix.lower())
        self.harmonized_name = harmonize_name(
            input_path.stem, NamingPatterns.PATTERN_RASTER_NAME.value, max_len
        )
        return output_path / f"{self.harmonized_name}_cog.tif"

    @staticmethod
    def _back_up_existing_cog(
        output_cog: Path, overwrite_existing: bool
    ) -> Path | None:
        """Move an existing COG aside when it must not be overwritten.

        Args:
            output_cog: Path of the COG about to be written.
            overwrite_existing: Whether the existing COG may be overwritten.

        Returns:
            The backup path, or None when no backup was made.
        """
        if output_cog.exists() and not overwrite_existing:
            timestamp = int(time.time())
            backup_file = output_cog.with_name(
                f"{output_cog.stem}_old_{timestamp}{output_cog.suffix}"
            )
            output_cog.rename(backup_file)
            logger.info("cog_backup_created", path=str(backup_file))
            return backup_file
        if output_cog.exists():
            logger.info("cog_overwriting", path=str(output_cog))
        return None

    def _build_cog_command(
        self,
        raster_path: Path,
        output_cog: Path,
        target_crs: int,
        cog_profile: str,
        reference_nodata: float | None,
        overwrite_existing: bool,
    ) -> list[str]:
        """Build gdal_translate for a raster already in its target CRS, else gdalwarp.

        Args:
            raster_path: Path to the source raster.
            output_cog: Path of the COG to write.
            target_crs: Batch-wide EPSG code, before RasterTargetCRSOverrides.
            cog_profile: COG creation profile name.
            reference_nodata: NoData value to set in the output raster.
            overwrite_existing: Whether gdalwarp may overwrite the output.

        Returns:
            The command's arguments.
        """
        effective_target_crs = self._resolve_target_crs(raster_path, target_crs)
        source_epsg = self.raster_metadata.get(raster_path, {}).get("epsg")

        if source_epsg is not None and source_epsg == effective_target_crs:
            return self._build_gdaltranslate_cog_command(
                input_raster_path=raster_path,
                output_path=output_cog,
                cog_profile=cog_profile,
                reference_nodata=reference_nodata,
            )
        return self._build_gdalwarp_command(
            input_raster_path=raster_path,
            output_path=output_cog,
            target_crs=effective_target_crs,
            cog_profile=cog_profile,
            reference_nodata=reference_nodata,
            overwrite_existing=overwrite_existing,
        )

    def _write_cog(
        self,
        raster_path: Path,
        output_cog: Path,
        target_crs: int,
        cog_profile: str,
        reference_nodata: float | None,
        overwrite_existing: bool,
    ) -> None:
        """Run the COG command for one raster and check that the COG was written.

        Args:
            raster_path: Path to the source raster.
            output_cog: Path of the COG to write.
            target_crs: Batch-wide EPSG code, before RasterTargetCRSOverrides.
            cog_profile: COG creation profile name.
            reference_nodata: NoData value to set in the output raster.
            overwrite_existing: Whether gdalwarp may overwrite the output.

        Raises:
            RuntimeError: When the command fails or writes no file.
        """
        cmd = self._build_cog_command(
            raster_path,
            output_cog,
            target_crs,
            cog_profile,
            reference_nodata,
            overwrite_existing,
        )
        self._warp_raster(warp_cmd=cmd, raster_path=raster_path, output_path=output_cog)

        if not output_cog.exists():
            error_msg = f"COG file was not created: {output_cog}"
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

        logger.info("cog_saved", path=str(output_cog))

    def _process_single_raster_to_cog(
        self,
        raster_path: Path,
        output_path: Path,
        target_crs: int,
        cog_profile: str,
        reference_nodata: float | None,
        overwrite_existing: bool,
    ) -> tuple[Path, Path]:
        """Process one raster file to COG format with backup management.

        Args:
            raster_path: Path to the source raster.
            output_path: Directory where the COG will be written.
            target_crs: EPSG code for the target CRS.
            cog_profile: COG creation profile name.
            reference_nodata: NoData value to set in the output raster.
            overwrite_existing: Whether to overwrite an existing COG.

        Returns:
            Tuple of (original_raster_path, cog_file_path).

        Raises:
            RuntimeError: If backup, warp execution or output verification fails.
        """
        output_cog = self._harmonized_cog_path(raster_path, output_path)
        backup_file = None
        try:
            backup_file = self._back_up_existing_cog(output_cog, overwrite_existing)
            self._write_cog(
                raster_path,
                output_cog,
                target_crs,
                cog_profile,
                reference_nodata,
                overwrite_existing,
            )
            if backup_file and backup_file.exists():
                backup_file.unlink()
                logger.debug("cog_backup_removed", path=str(backup_file))

            return (raster_path, output_cog)

        except Exception as e:
            error_msg = f"Unexpected error processing {raster_path}: {e}"
            logger.exception("raster_cog_failed", path=str(raster_path), error=str(e))
            self._restore_backup_file(backup_file, output_cog)
            raise RuntimeError(error_msg) from e

    @staticmethod
    def _check_raster_failures(
        harmonized_files: list[tuple[Path, Path]], processing_errors: list[str]
    ) -> None:
        """Fail the batch when every raster failed; log a partial failure.

        Args:
            harmonized_files: The (source, COG) pairs that succeeded.
            processing_errors: The message of each raster that failed.

        Raises:
            RuntimeError: When rasters failed and none succeeded.
        """
        if processing_errors and not harmonized_files:
            error_msg = "All raster processing failed."
            handle_error(
                logger=logger,
                error_msg=f"{error_msg} Errors:\n" + "\n".join(processing_errors),
                exc_class=RuntimeError,
            )
        elif processing_errors:
            logger.warning("rasters_partially_failed", count=len(processing_errors))

    def process_raster_to_cog(
        self,
        output_path: Path,
        target_crs: int | None,
        reference_nodata: float | None = None,
        overwrite_existing: bool = True,
    ) -> list[tuple[Path, Path]]:
        """Harmonize rasters and save to cog format.

        Args:
            output_path: Directory where the harmonized raster will be saved.
            target_crs: Target CRS to harmonize to; None means Config.GLOBAL_CRS.
            reference_nodata: NoData value to set in the output raster.
            overwrite_existing: Whether to overwrite existing files. Default is True.

        Returns:
            List of tuples (original_raster_path, cog_file_path).

        Raises:
            RuntimeError: When every raster fails.
        """
        if target_crs is None:
            target_crs = self.config.GLOBAL_CRS

        harmonized_files: list[tuple[Path, Path]] = []
        processing_errors: list[str] = []

        for raster_path in self.raster_paths:
            with structlog.contextvars.bound_contextvars(raster=raster_path.name):
                try:
                    harmonized_files.append(
                        self._process_single_raster_to_cog(
                            raster_path=raster_path,
                            output_path=output_path,
                            target_crs=target_crs,
                            cog_profile="default",
                            reference_nodata=reference_nodata,
                            overwrite_existing=overwrite_existing,
                        )
                    )
                except RuntimeError as e:
                    processing_errors.append(str(e))

        self._check_raster_failures(harmonized_files, processing_errors)
        return harmonized_files

    def close_all_rasters(self) -> None:
        """Close all opened raster files; a failure is logged, not raised."""
        errors: list[str] = []

        for raster in self.rasters.values():
            try:
                raster.close()
                logger.debug("raster_closed", file=raster.name)
            except Exception as e:  # noqa: BLE001 - the other rasters still get closed
                logger.error("raster_close_failed", file=raster.name, error=str(e))
                errors.append(str(e))

        if errors:
            logger.warning("rasters_close_failed", count=len(errors))

        logger.info("rasters_closed")


def _create_cog_files(
    rasters: list[Path],
    output_dir: Path,
    target_crs: int,
    processing: GeoprocessingRaster,
) -> list[tuple[Path, Path]]:
    """Convert rasters to COGs and return the (original, cog) path pairs.

    Args:
        rasters: Source raster file paths.
        output_dir: Directory for COG output files.
        target_crs: Target CRS as EPSG code.
        processing: Configured GeoprocessingRaster instance.

    Returns:
        List of (original_path, cog_path) tuples for successfully created COGs.

    Raises:
        RuntimeError: When no COG was created.
    """
    logger.info("rasters_found", count=len(rasters))
    harmonized_cog_pairs = processing.process_raster_to_cog(
        output_path=output_dir,
        target_crs=target_crs,
    )

    logger.info("cogs_created", count=len(harmonized_cog_pairs))
    for original_raster, cog_file in harmonized_cog_pairs:
        logger.info("cog_created", cog=cog_file.name, source=original_raster.name)

    if not harmonized_cog_pairs:
        error_msg = "No harmonized COG files were created successfully"
        handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

    return harmonized_cog_pairs


def _process_single_cog(
    original_raster: Path,
    cog_file: Path,
    processing: GeoprocessingRaster,
) -> dict[str, Any] | None:
    """Extract metadata from one COG and persist it to PostGIS.

    Args:
        original_raster: Path to the source raster file.
        cog_file: Path to the generated COG file.
        processing: Configured GeoprocessingRaster instance.

    Returns:
        Metadata dict, or None if processing failed.
    """
    logger.info("cog_processing", path=str(cog_file))
    if not cog_file.exists():
        logger.warning("cog_missing", path=str(cog_file))
        return None

    try:
        metadata = processing.prepare_cog_metadata_for_stac(
            original_raster_path=original_raster, cog_file_path=cog_file
        )

        with PostGISManager() as pg_manager:
            pg_manager.insert_cog_metadata(metadata=metadata, table_name="cogs")

        logger.info("cog_metadata_prepared", file=cog_file.name)
        return metadata
    except Exception as e:
        logger.warning(
            "cog_processing_failed", path=str(cog_file), error=str(e), exc_info=True
        )
        return None


def _collect_cog_metadata(
    harmonized_cog_pairs: list[tuple[Path, Path]],
    processing: GeoprocessingRaster,
) -> list[dict[str, Any]]:
    """Process all COG pairs and return successfully extracted metadata entries.

    Args:
        harmonized_cog_pairs: List of (original_path, cog_path) tuples.
        processing: Configured GeoprocessingRaster instance.

    Returns:
        List of metadata dicts for each successfully processed COG.

    Raises:
        RuntimeError: When no COG gave metadata.
    """
    all_raster_metadata = [
        metadata
        for original_raster, cog_file in harmonized_cog_pairs
        if (metadata := _process_single_cog(original_raster, cog_file, processing))
        is not None
    ]

    if not all_raster_metadata:
        error_msg = (
            f"No valid metadata was extracted from {len(harmonized_cog_pairs)} "
            "raster(s)."
        )
        handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

    return all_raster_metadata


def _publish_stac(
    all_raster_metadata: list[dict[str, Any]],
    stac_collection_id: str,
    api_url: str,
) -> None:
    """Build STAC items and collection from metadata and publish to the STAC API.

    Args:
        all_raster_metadata: List of COG metadata dicts.
        stac_collection_id: Unique ID for the STAC collection.
        api_url: URL of the STAC API.
    """
    logger.info("stac_items_creating", count=len(all_raster_metadata))

    item_raster_list = build_stac_items_from_cog(
        raster_metadata_list=all_raster_metadata, source_name="cog_processing"
    )

    stac_collection = build_stac_collection_from_items(
        items=item_raster_list,
        collection_id=stac_collection_id,
    )

    stac_client = StacApiClient(
        api_url=api_url,
        collection_id=stac_collection_id,
        stac_collection=stac_collection,
        stac_items=item_raster_list,
        logger=logger,
    )

    stac_client.post_collection()
    stac_client.upsert_items()


def geoprocessing_raster_data(
    rasters: list[Path],
    target_crs: int,
    stac_collection_id: str,
    api_url: str,
    output_dir: Path | str = Config.RASTER_COG_PATH,
) -> None:
    """Convert rasters to COGs, store their metadata and publish them to STAC.

    Each COG's metadata goes to the PostGIS cogs table, then the collection and
    items are posted to the STAC API.

    Args:
        rasters: List of raster file paths to process.
        target_crs: Target CRS as EPSG code (e.g., 4326).
        stac_collection_id: Unique ID for the STAC collection.
        api_url: URL of the STAC API.
        output_dir: Directory to save the harmonized COG files.

    Raises:
        RasterProcessingError: When there is no raster, or the batch fails.
    """
    add_process_to_logger(logger, "Processing Raster Data PostGIS")
    output_dir = Path(output_dir)

    try:
        if not rasters:
            error_msg = "No raster files found in the specified directory."
            handle_error(logger=logger, error_msg=error_msg, exc_class=RuntimeError)

        processing = GeoprocessingRaster(config=Config, raster_paths=rasters)
        try:
            harmonized_cog_pairs = _create_cog_files(
                rasters, output_dir, target_crs, processing
            )
            all_raster_metadata = _collect_cog_metadata(
                harmonized_cog_pairs, processing
            )
            _publish_stac(all_raster_metadata, stac_collection_id, api_url)
        finally:
            processing.close_all_rasters()
    except RasterProcessingError:
        raise
    except Exception as e:
        raise RasterProcessingError(str(e)) from e

import logging
import math
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import geopandas as gpd
import numpy as np
import pytest
from affine import Affine
from hyperspectral.db import UnknownTableError
from hyperspectral.emit_reader import ReflectanceWindow
from hyperspectral.emit_search import (
    EmitGranule,
    MaskNotFoundError,
    MissingCredentialsError,
    SceneFiles,
)
from hyperspectral.residue_job import (
    MAX_ENDMEMBERS,
    RESULT_COLUMNS,
    ResidueRequest,
    compute_residue,
    validate_output_name,
    validate_request,
)
from hyperspectral.scene_analysis import (
    ESTIMATORS,
    AnalysisSettings,
    InsufficientPixelsError,
    SceneEstimates,
)
from hyperspectral.unmixing import EndmemberLabels
from shapely.geometry import Polygon, box

CELL_DEG = 0.0005
WEST, NORTH = -73.0, 45.6
SHAPE = (60, 60)
JOB = "hyperspectral.residue_job"


def cells(row: int, col: int, rows: int, cols: int) -> Polygon:
    west, north = WEST + col * CELL_DEG, NORTH - row * CELL_DEG
    return box(west, north - rows * CELL_DEG, west + cols * CELL_DEG, north)


@pytest.fixture
def parcels() -> gpd.GeoDataFrame:
    """Two kept fields, one emptied by the buffer, one under cloud."""
    return gpd.GeoDataFrame(
        {
            "idanpar": [1, 2, 3, 4],
            "idpar": [11, 12, 13, 14],
            "crop_year": [2024] * 4,
            "crop": ["Maïs-grain", "Soya", "Soya", "Orge"],
            "crop_share": [100.0] * 4,
        },
        geometry=[
            cells(5, 5, 10, 10),
            cells(5, 30, 10, 10),
            cells(30, 5, 1, 1),
            cells(40, 40, 10, 10),
        ],
        crs="EPSG:4326",
    )


@pytest.fixture
def granules() -> list[EmitGranule]:
    return [
        EmitGranule(
            f"EMIT_L2A_RFL_002_202504{day}T160012_2510711_006",
            datetime(2025, 4, day, 16, tzinfo=timezone.utc),
            10.0,
            (),
        )
        for day in (9, 17)
    ]


@pytest.fixture
def estimates() -> SceneEstimates:
    usable = np.ones(SHAPE, dtype=bool)
    usable[40:50, 40:50] = False
    labels = EndmemberLabels(["residue"], ["Grass"], np.array([0.05]), 0.15)
    return SceneEstimates(
        maps={name: np.full(SHAPE, 0.5) for name in ESTIMATORS},
        usable=usable,
        endmembers=np.zeros((1, 3)),
        labels=labels,
        n_components=12,
        notes=["matched filter target: endmember 0"],
    )


@pytest.fixture
def window() -> ReflectanceWindow:
    return ReflectanceWindow(
        cube=np.zeros((*SHAPE, 3), dtype=np.float32),
        wavelengths=np.array([500.0, 1000.0, 2100.0]),
        fwhm=np.full(3, 8.0),
        transform=Affine(CELL_DEG, 0.0, WEST, 0.0, -CELL_DEG, NORTH),
        cloudy_pixels=100,
    )


def request(**overrides: object) -> ResidueRequest:
    values: dict[str, object] = {
        "parcel_table": "bdppad_demo_an_2024",
        "output_name": "emit_residue_test",
        "start": date(2025, 4, 1),
        "end": date(2025, 5, 31),
    }
    return ResidueRequest(**{**values, **overrides})  # type: ignore[arg-type]


@pytest.mark.unit
@pytest.mark.parametrize(
    "name", ["bdppad_residue", "som_field_boundaries", "emit_residue_", "emit_x"]
)
def test_output_name_needs_the_emit_residue_prefix(name: str) -> None:
    with pytest.raises(ValueError, match="emit_residue_"):
        validate_output_name(name)


@pytest.mark.mocked
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"output_name": "bdppad_x"}, "emit_residue_"),
        ({"inner_buffer_m": -10.0}, "Inner buffer"),
        ({"min_pixels": 0}, "Minimum pixel count"),
        ({"start": date(2025, 6, 1)}, "after"),
        ({"analysis": AnalysisSettings(n_endmembers=1)}, "Endmember count"),
        (
            {"analysis": AnalysisSettings(n_endmembers=MAX_ENDMEMBERS + 1)},
            "Endmember count",
        ),
        ({"analysis": AnalysisSettings(max_angle=0.0)}, "Angle threshold"),
        ({"analysis": AnalysisSettings(max_angle=3.2)}, "Angle threshold"),
    ],
)
def test_bad_options_stop_before_any_read_or_download(
    overrides: dict[str, object], message: str
) -> None:
    with (
        patch(f"{JOB}.read_parcels") as read,
        patch(f"{JOB}.search_granules") as search,
        patch(f"{JOB}.download_scene") as download,
        pytest.raises(ValueError, match=message),
    ):
        compute_residue(request(**overrides), engine=MagicMock())

    read.assert_not_called()
    search.assert_not_called()
    download.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    "analysis",
    [
        AnalysisSettings(),
        AnalysisSettings(n_endmembers=2, max_angle=math.pi),
        AnalysisSettings(n_endmembers=MAX_ENDMEMBERS, max_angle=0.25),
    ],
)
def test_options_at_their_bounds_are_accepted(analysis: AnalysisSettings) -> None:
    validate_request(request(analysis=analysis))


@pytest.mark.mocked
def test_unknown_table_stops_before_any_download() -> None:
    with (
        patch(f"{JOB}.require_credentials"),
        patch(f"{JOB}.read_parcels", side_effect=UnknownTableError("public.nope")),
        patch(f"{JOB}.search_granules") as search,
        patch(f"{JOB}.download_scene") as download,
        pytest.raises(UnknownTableError, match="nope"),
    ):
        compute_residue(request(parcel_table="nope"), engine=MagicMock())

    search.assert_not_called()
    download.assert_not_called()


@pytest.mark.mocked
def test_missing_credentials_stop_before_reading_parcels() -> None:
    with (
        patch(
            f"{JOB}.require_credentials",
            side_effect=MissingCredentialsError("EARTHDATA_PASSWORD"),
        ),
        patch(f"{JOB}.read_parcels") as read,
        pytest.raises(MissingCredentialsError),
    ):
        compute_residue(request(), engine=MagicMock())

    read.assert_not_called()


@pytest.mark.mocked
def test_run_skips_a_granule_writes_geoparquet_and_reports(
    tmp_path: Path,
    parcels: gpd.GeoDataFrame,
    granules: list[EmitGranule],
    window: ReflectanceWindow,
    estimates: SceneEstimates,
    caplog: pytest.LogCaptureFixture,
) -> None:
    scene = SceneFiles(granules[1], tmp_path / "rfl.nc", tmp_path / "mask.nc")
    with (
        patch(f"{JOB}.require_credentials"),
        patch(f"{JOB}.read_parcels", return_value=parcels),
        patch(f"{JOB}.search_granules", return_value=granules),
        patch(
            f"{JOB}.download_scene",
            side_effect=[MaskNotFoundError("No mask granule"), scene],
        ),
        patch(f"{JOB}.read_window", return_value=window),
        patch(f"{JOB}.load_reference_library"),
        patch(f"{JOB}.analyse_window", return_value=estimates),
        patch.object(gpd.GeoDataFrame, "to_postgis") as to_postgis,
        caplog.at_level(logging.INFO, logger=JOB),
    ):
        result = compute_residue(request(), engine=MagicMock(), output_dir=tmp_path)

    report = result.report
    counts = report.scenes_used[granules[1].granule_id]
    assert report.scenes_found == 2
    assert list(report.scenes_used) == [granules[1].granule_id]
    assert "No mask granule" in report.scenes_skipped[granules[0].granule_id]
    assert report.rows == counts.kept == 2
    assert counts.excluded["empty_after_buffer"] == 1
    assert counts.excluded["masked"] == 1
    assert counts.kept + sum(counts.excluded.values()) == report.parcels
    written = gpd.read_parquet(result.path)
    assert result.path == tmp_path / "emit_residue_test.parquet"
    assert list(written.columns) == [*RESULT_COLUMNS, "geometry"]
    assert list(written["idanpar"]) == [1, 2]
    assert written["cai_mean"].tolist() == [0.5, 0.5]
    to_postgis.assert_not_called()
    assert "rows kept: 2" in caplog.text
    assert "(total 4)" in caplog.text


@pytest.mark.mocked
def test_each_scene_used_adds_up(
    tmp_path: Path,
    parcels: gpd.GeoDataFrame,
    granules: list[EmitGranule],
    window: ReflectanceWindow,
    estimates: SceneEstimates,
) -> None:
    scenes = [
        SceneFiles(g, tmp_path / "rfl.nc", tmp_path / "mask.nc") for g in granules
    ]
    with (
        patch(f"{JOB}.require_credentials"),
        patch(f"{JOB}.read_parcels", return_value=parcels),
        patch(f"{JOB}.search_granules", return_value=granules),
        patch(f"{JOB}.download_scene", side_effect=scenes),
        patch(f"{JOB}.read_window", return_value=window),
        patch(f"{JOB}.load_reference_library"),
        patch(f"{JOB}.analyse_window", return_value=estimates),
    ):
        result = compute_residue(request(), engine=MagicMock(), output_dir=tmp_path)

    report = result.report
    assert len(report.scenes_used) == 2
    assert report.rows == len(result.frame) == 4
    for counts in report.scenes_used.values():
        assert counts.kept + sum(counts.excluded.values()) == report.parcels
    assert set(result.frame["granule_id"]) == {g.granule_id for g in granules}


@pytest.mark.mocked
def test_granules_off_the_parcels_or_too_cloudy_are_skipped(
    tmp_path: Path,
    parcels: gpd.GeoDataFrame,
    granules: list[EmitGranule],
    window: ReflectanceWindow,
) -> None:
    scenes = [
        SceneFiles(g, tmp_path / "rfl.nc", tmp_path / "mask.nc") for g in granules
    ]
    with (
        patch(f"{JOB}.require_credentials"),
        patch(f"{JOB}.read_parcels", return_value=parcels),
        patch(f"{JOB}.search_granules", return_value=granules),
        patch(f"{JOB}.download_scene", side_effect=scenes),
        patch(f"{JOB}.read_window", side_effect=[None, window]),
        patch(f"{JOB}.load_reference_library"),
        patch(
            f"{JOB}.analyse_window",
            side_effect=InsufficientPixelsError("too few valid non-green pixels"),
        ),
    ):
        result = compute_residue(request(), engine=MagicMock(), output_dir=tmp_path)

    skipped = result.report.scenes_skipped
    assert result.report.scenes_used == {}
    assert skipped[granules[0].granule_id] == "parcels outside the footprint"
    assert "too few valid" in skipped[granules[1].granule_id]
    assert result.path.exists()


@pytest.mark.mocked
def test_unexpected_analysis_error_is_not_hidden(
    tmp_path: Path,
    parcels: gpd.GeoDataFrame,
    granules: list[EmitGranule],
    window: ReflectanceWindow,
) -> None:
    scene = SceneFiles(granules[0], tmp_path / "rfl.nc", tmp_path / "mask.nc")
    with (
        patch(f"{JOB}.require_credentials"),
        patch(f"{JOB}.read_parcels", return_value=parcels),
        patch(f"{JOB}.search_granules", return_value=granules[:1]),
        patch(f"{JOB}.download_scene", return_value=scene),
        patch(f"{JOB}.read_window", return_value=window),
        patch(f"{JOB}.load_reference_library"),
        patch(f"{JOB}.analyse_window", side_effect=ValueError("shape mismatch")),
        pytest.raises(ValueError, match="shape mismatch"),
    ):
        compute_residue(request(), engine=MagicMock(), output_dir=tmp_path)


@pytest.mark.mocked
def test_run_without_scene_writes_an_empty_file(
    tmp_path: Path, parcels: gpd.GeoDataFrame
) -> None:
    with (
        patch(f"{JOB}.require_credentials"),
        patch(f"{JOB}.read_parcels", return_value=parcels),
        patch(f"{JOB}.search_granules", return_value=[]),
    ):
        result = compute_residue(request(), engine=MagicMock(), output_dir=tmp_path)

    assert result.report.scenes_found == 0
    assert gpd.read_parquet(result.path).empty


@pytest.mark.mocked
def test_malformed_cmr_record_fails_the_run(
    tmp_path: Path, parcels: gpd.GeoDataFrame, granules: list[EmitGranule]
) -> None:
    with (
        patch(f"{JOB}.require_credentials"),
        patch(f"{JOB}.read_parcels", return_value=parcels),
        patch(f"{JOB}.search_granules", return_value=granules),
        patch(f"{JOB}.download_scene", side_effect=KeyError("GranuleUR")),
        pytest.raises(KeyError),
    ):
        compute_residue(request(), engine=MagicMock(), output_dir=tmp_path)

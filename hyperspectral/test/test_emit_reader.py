from pathlib import Path

import h5py
import numpy as np
import pytest
from hyperspectral.emit_reader import grid_window, read_window

X0, DX, Y0, DY = -73.0, 0.01, 46.0, -0.01
ORTHO_SHAPE = (4, 6)
SENSOR_SHAPE = (5, 5)
WAVELENGTHS = np.array([500.0, 1000.0, 1400.0, 2100.0], dtype=np.float32)
GOOD = np.array([1, 1, 0, 1], dtype=np.uint8)
MASK_BANDS = [
    b"Cloud Flag",
    b"Cirrus Flag",
    b"Water Flag",
    b"Dilated Cloud Flag",
    b"SpecTf-Cloud Probability",
    b"SpecTf-Cloud Flag",
    b"SpecTf-Buffer Distance",
]
CLOUDY_SENSOR_PIXEL = (1, 1)
FILL_SENSOR_PIXEL = (2, 3)
WATER_SENSOR_PIXEL = (2, 2)


def _write_location(handle: h5py.File) -> None:
    rows, cols = np.indices(ORTHO_SHAPE)
    glt_x = np.where(cols < SENSOR_SHAPE[1], cols + 1, 0).astype(np.int32)
    glt_y = (rows + 1).astype(np.int32)
    handle.create_dataset("location/glt_x", data=glt_x)
    handle.create_dataset("location/glt_y", data=glt_y)
    handle.attrs["geotransform"] = np.array([X0, DX, 0.0, Y0, 0.0, DY])


def write_scene(
    tmp_path: Path, cloud_band: int = 0, mask_bands: list[bytes] = MASK_BANDS
) -> tuple[Path, Path]:
    reflectance_path = tmp_path / "EMIT_L2A_RFL_002_20250417T160012.nc"
    mask_path = tmp_path / "EMIT_L2A_MASK_003_20250417T160012.nc"
    rows, cols, bands = np.indices((*SENSOR_SHAPE, len(WAVELENGTHS)))
    reflectance = (rows * 100 + cols * 10 + bands).astype(np.float32)
    reflectance[FILL_SENSOR_PIXEL] = -9999.0
    with h5py.File(reflectance_path, "w") as handle:
        handle.create_dataset("reflectance", data=reflectance)
        handle.create_dataset("sensor_band_parameters/wavelengths", data=WAVELENGTHS)
        handle.create_dataset("sensor_band_parameters/fwhm", data=WAVELENGTHS / 100)
        handle.create_dataset("sensor_band_parameters/good_wavelengths", data=GOOD)
        _write_location(handle)
    mask = np.zeros((*SENSOR_SHAPE, len(mask_bands)), dtype=np.float32)
    mask[(*CLOUDY_SENSOR_PIXEL, cloud_band)] = 1.0
    mask[(*WATER_SENSOR_PIXEL, 2)] = 1.0
    with h5py.File(mask_path, "w") as handle:
        handle.create_dataset("mask", data=mask)
        handle.create_dataset(
            "sensor_band_parameters/mask_bands",
            data=np.array(mask_bands, dtype=object),
            dtype=h5py.string_dtype(),
        )
        _write_location(handle)
    return reflectance_path, mask_path


@pytest.fixture
def scene(tmp_path: Path) -> tuple[Path, Path]:
    return write_scene(tmp_path)


def bbox_of_cells(
    row_start: float, row_stop: float, col_start: float, col_stop: float
) -> tuple[float, float, float, float]:
    return (
        X0 + col_start * DX,
        Y0 + row_stop * DY,
        X0 + col_stop * DX,
        Y0 + row_start * DY,
    )


@pytest.mark.unit
def test_window_spans_the_bbox_only(scene: tuple[Path, Path]) -> None:
    window = read_window(*scene, bbox_of_cells(1.3, 2.5, 1.2, 3.5))

    assert window is not None
    assert window.cube.shape == (2, 3, 3)
    assert window.transform.c == pytest.approx(X0 + 1 * DX)
    assert window.transform.f == pytest.approx(Y0 + 1 * DY)
    np.testing.assert_array_equal(window.cube[0, 1], [120.0, 121.0, 123.0])


@pytest.mark.unit
def test_bad_bands_are_dropped_and_wavelengths_kept(scene: tuple[Path, Path]) -> None:
    window = read_window(*scene, bbox_of_cells(0, 4, 0, 5))

    assert window is not None
    np.testing.assert_array_equal(window.wavelengths, [500.0, 1000.0, 2100.0])
    np.testing.assert_array_equal(window.fwhm, [5.0, 10.0, 21.0])
    assert window.cube.shape[-1] == 3


@pytest.mark.unit
def test_cell_without_sensor_pixel_is_nan(scene: tuple[Path, Path]) -> None:
    window = read_window(*scene, bbox_of_cells(0, 4, 4, 6))

    assert window is not None
    assert not np.isnan(window.cube[0, 0]).any()
    assert np.isnan(window.cube[:, 1]).all()


@pytest.mark.unit
def test_fill_value_and_cloudy_pixel_are_nan(scene: tuple[Path, Path]) -> None:
    window = read_window(*scene, bbox_of_cells(0, 4, 0, 5))

    assert window is not None
    assert np.isnan(window.cube[FILL_SENSOR_PIXEL]).all()
    assert np.isnan(window.cube[CLOUDY_SENSOR_PIXEL]).all()
    assert window.cloudy_pixels == 1


@pytest.mark.unit
def test_water_flag_alone_does_not_mask(scene: tuple[Path, Path]) -> None:
    window = read_window(*scene, bbox_of_cells(0, 4, 0, 5))

    assert window is not None
    assert not np.isnan(window.cube[WATER_SENSOR_PIXEL]).any()


@pytest.mark.unit
def test_bbox_outside_footprint_returns_none(scene: tuple[Path, Path]) -> None:
    assert read_window(*scene, (-60.0, 10.0, -59.0, 11.0)) is None


@pytest.mark.unit
def test_grid_window_clips_to_grid() -> None:
    window = grid_window((-74.0, 45.0, -72.0, 47.0), (X0, DX, Y0, DY), ORTHO_SHAPE)

    assert window is not None
    assert (window.row_start, window.row_stop) == (0, ORTHO_SHAPE[0])
    assert (window.col_start, window.col_stop) == (0, ORTHO_SHAPE[1])


@pytest.mark.unit
@pytest.mark.parametrize(
    "flag",
    ["Cloud Flag", "Cirrus Flag", "Dilated Cloud Flag", "SpecTf-Cloud Flag"],
)
def test_each_cloud_flag_masks_its_pixel(tmp_path: Path, flag: str) -> None:
    scene_paths = write_scene(tmp_path, cloud_band=MASK_BANDS.index(flag.encode()))

    window = read_window(*scene_paths, bbox_of_cells(0, 4, 0, 5))

    assert window is not None
    assert np.isnan(window.cube[CLOUDY_SENSOR_PIXEL]).all()
    assert window.cloudy_pixels == 1


@pytest.mark.unit
def test_mask_without_an_expected_cloud_flag_raises(tmp_path: Path) -> None:
    bands = [band for band in MASK_BANDS if band != b"SpecTf-Cloud Flag"]
    scene_paths = write_scene(tmp_path, mask_bands=bands)

    with pytest.raises(ValueError, match="SpecTf-Cloud Flag"):
        read_window(*scene_paths, bbox_of_cells(0, 4, 0, 5))

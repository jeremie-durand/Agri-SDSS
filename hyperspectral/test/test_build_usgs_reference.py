import hashlib
import importlib.util
import io
import zipfile
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest
from hyperspectral.reference_library import load_reference_library

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_usgs_reference.py"


@pytest.fixture(scope="module")
def build() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_usgs_reference", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def archive_with(files: dict[str, str]) -> zipfile.ZipFile:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return zipfile.ZipFile(buffer)


@pytest.mark.unit
def test_read_column_skips_the_header_and_marks_deleted_channels(
    build: ModuleType,
) -> None:
    archive = archive_with(
        {"a.txt": " splib07a Record=1: x\n 2.5e-001\n-1.2300000e+034\n 3.0e-001\n"}
    )

    values = build.read_column(archive, "a.txt")

    np.testing.assert_array_equal(np.isnan(values), [False, True, False])
    assert values[0] == pytest.approx(0.25)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("member", "expected"),
    [
        (
            "ChapterV_Vegetation/splib07a_Grass_Golden_Dry_GDS480_ASDFRa_AREF.txt",
            "Grass_Golden_Dry_GDS480",
        ),
        (
            "ChapterO_OrganicCompounds/splib07a_Cellulose_SA-C6288_ASDHRa_AREF.txt",
            "Cellulose_SA-C6288",
        ),
        (
            "ChapterS_SoilsAndMixtures/"
            "splib07a_Kaolin-Smect_KLF511_.12Kaol_BECKb_AREF.txt",
            "Kaolin-Smect_KLF511_.12Kaol",
        ),
    ],
)
def test_library_id_drops_prefix_and_instrument(
    build: ModuleType, member: str, expected: str
) -> None:
    assert build.library_id(member) == expected


@pytest.mark.unit
def test_read_spectrum_uses_the_instrument_wavelengths(build: ModuleType) -> None:
    member = "ChapterV_Vegetation/splib07a_Leaf_X_BECKa_AREF.txt"
    archive = archive_with(
        {
            build.WAVELENGTH_FILES["BECK"]: "header\n 0.5\n 1.0\n",
            f"{build.ROOT}/{member}": "header\n 0.2\n 0.4\n",
        }
    )

    wavelengths_nm, values = build.read_spectrum(archive, member)

    np.testing.assert_allclose(wavelengths_nm, [500.0, 1000.0])
    np.testing.assert_allclose(values, [0.2, 0.4])


@pytest.mark.unit
def test_unknown_instrument_raises(build: ModuleType) -> None:
    with pytest.raises(ValueError, match="Unknown instrument"):
        build.read_spectrum(archive_with({}), "splib07a_Basalt_NIC4b_RREF.txt")


@pytest.mark.unit
def test_archive_with_another_checksum_is_rejected(
    build: ModuleType, tmp_path: Path
) -> None:
    archive = tmp_path / "splib07a.zip"
    archive.write_bytes(b"not the release")

    with pytest.raises(ValueError, match="pinned release"):
        build.check_archive(archive)


@pytest.mark.unit
def test_written_library_loads_back(
    build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    member = "ChapterV_Vegetation/splib07a_Leaf_X_BECKa_AREF.txt"
    source_nm = np.arange(400.0, 701.0, 5.0)
    archive_path = tmp_path / "splib07a.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(
            build.WAVELENGTH_FILES["BECK"],
            "header\n" + "\n".join(f"{nm / 1000:.4f}" for nm in source_nm),
        )
        archive.writestr(
            f"{build.ROOT}/{member}", "header\n" + "\n".join(["0.25"] * source_nm.size)
        )
    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    monkeypatch.setattr(build, "SPLIB07A_ASCII_SHA256", digest)
    monkeypatch.setattr(build, "SELECTION", (("green", member),))
    centres, fwhm = np.array([500.0, 600.0]), np.array([8.5, 8.5])
    output = tmp_path / "lib.csv"

    build.write_library(
        build.check_archive(archive_path), Path("g.nc"), (centres, fwhm), output
    )
    library = load_reference_library(centres, output)

    assert (library.classes, library.names) == (["green"], ["Leaf_X"])
    np.testing.assert_allclose(library.spectra, 0.25)

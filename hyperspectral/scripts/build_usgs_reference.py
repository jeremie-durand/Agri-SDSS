"""Build the USGS splib07 reference library resampled to the EMIT bands.

Run once in the container, then commit the CSV:

    docker compose exec hyperspectral python scripts/build_usgs_reference.py \
        /data/output/hyperspectral/emit/EMIT_L2A_RFL_002_20250417T160012.nc

splib07 holds no measured corn or soybean residue and no agricultural soil,
so the residue and soil classes use the closest library proxies (see the
`SELECTION` comments and docs/data/sources/EMIT.md).
"""

import argparse
import hashlib
import re
import shutil
import tempfile
import urllib.request
import zipfile
from pathlib import Path

import h5py
import numpy as np
from hyperspectral.reference_library import (
    LIBRARY_CSV,
    MAX_GAP_NM,
    densify,
    resample_gaussian,
)

SPLIB07A_ASCII_URL = (
    "https://www.sciencebase.gov/catalog/file/get/586e8c88e4b0f5ce109fccae"
    "?f=__disk__a7%2F4f%2F91%2Fa74f913e0b7d1b8123ad059e52506a02b75a2832"
)
SPLIB07A_ASCII_SHA256 = (
    "d232645740869a82aafcad5839448c50b1dc72965ce042d1374f29b7a798a91c"
)
SPLIB07_DOI = "10.5066/F7RR1WDJ"
DOWNLOAD_TIMEOUT_S = 120
MISSING_VALUE = -1.0e30
ROOT = "ASCIIdata_splib07a"
WAVELENGTH_FILES = {
    "ASD": f"{ROOT}/splib07a_Wavelengths_ASD_0.35-2.5_microns_2151_ch.txt",
    "BECK": f"{ROOT}/splib07a_Wavelengths_BECK_Beckman_0.2-3.0_microns.txt",
}
INSTRUMENT_PATTERN = re.compile(r"_(ASD|BECK)[A-Z]*[a-z]*_AREF\.txt$")

SELECTION: tuple[tuple[str, str], ...] = (
    # Dry plant matter: no crop residue in splib07, so dry grass (closest to
    # cereal straw), dried leaves and pure cellulose stand in for it.
    ("residue", "ChapterV_Vegetation/splib07a_Grass_Golden_Dry_GDS480_ASDFRa_AREF.txt"),
    ("residue", "ChapterV_Vegetation/splib07a_Oak_Oak-Leaf-2_dried_ASDFRa_AREF.txt"),
    (
        "residue",
        "ChapterV_Vegetation/splib07a_Willow_Willow-Leaves-1_dry_ASDFRa_AREF.txt",
    ),
    (
        "residue",
        "ChapterO_OrganicCompounds/splib07a_Cellulose_SA-C6288_ASDHRa_AREF.txt",
    ),
    # Bare soil: no agricultural soil in splib07, so a dry playa mud and the
    # smectite, illite and kaolinite clays of the St. Lawrence lowland soils.
    (
        "soil",
        "ChapterS_SoilsAndMixtures/splib07a_Kaolin-Smect_KLF511_.12Kaol_BECKb_AREF.txt",
    ),
    (
        "soil",
        "ChapterS_SoilsAndMixtures/splib07a_Stonewall_Playa_Dry_Mud_2001_ASDFRa_AREF.txt",
    ),
    (
        "soil",
        "ChapterS_SoilsAndMixtures/splib07a_Montmorillonite+Illite_CM37_BECKb_AREF.txt",
    ),
    ("green", "ChapterV_Vegetation/splib07a_Lawn_Grass_GDS91_green_BECKa_AREF.txt"),
    ("green", "ChapterV_Vegetation/splib07a_Maple_Leaves_DW92-1_BECKa_AREF.txt"),
    ("green", "ChapterV_Vegetation/splib07a_Oak_Oak-Leaf-1_fresh_ASDFRa_AREF.txt"),
)


def read_column(archive: zipfile.ZipFile, member: str) -> np.ndarray:
    """Read one splib07 ASCII column, missing values as NaN."""
    lines = archive.read(member).decode("ascii").splitlines()[1:]
    values = np.array([float(line) for line in lines if line.strip()])
    return np.where(values < MISSING_VALUE, np.nan, values)


def library_id(member: str) -> str:
    """Return the record name of a spectrum file, e.g. Grass_Golden_Dry_GDS480."""
    stem = Path(member).name.removeprefix("splib07a_")
    return INSTRUMENT_PATTERN.sub("", stem)


def read_spectrum(
    archive: zipfile.ZipFile, member: str
) -> tuple[np.ndarray, np.ndarray]:
    """Return the wavelengths (nm) and reflectance of one library spectrum.

    Raises:
        ValueError: The file name does not tell the instrument.
    """
    match = INSTRUMENT_PATTERN.search(member)
    if match is None:
        raise ValueError(f"Unknown instrument for {member}")
    wavelengths_nm = 1000.0 * read_column(archive, WAVELENGTH_FILES[match.group(1)])
    return wavelengths_nm, read_column(archive, f"{ROOT}/{member}")


def emit_bands(granule: Path) -> tuple[np.ndarray, np.ndarray]:
    """Return the centres and FWHM (nm) of every EMIT band of a granule."""
    with h5py.File(granule, "r") as handle:
        group = handle["sensor_band_parameters"]
        return group["wavelengths"][:].astype(float), group["fwhm"][:].astype(float)


def check_archive(archive: Path) -> Path:
    """Return the archive after checking it is the pinned splib07a release.

    Raises:
        ValueError: The SHA-256 differs, so the CSV would not be reproducible.
    """
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != SPLIB07A_ASCII_SHA256:
        raise ValueError(f"{archive.name} SHA-256 {digest} is not the pinned release")
    return archive


def download_archive(target: Path) -> Path:
    """Download the splib07a ASCII archive (~22 MB) and check its SHA-256."""
    with (
        urllib.request.urlopen(
            SPLIB07A_ASCII_URL, timeout=DOWNLOAD_TIMEOUT_S
        ) as response,
        target.open("wb") as handle,
    ):
        shutil.copyfileobj(response, handle)
    return check_archive(target)


def write_library(
    archive_path: Path,
    granule: Path,
    bands: tuple[np.ndarray, np.ndarray],
    output: Path = LIBRARY_CSV,
) -> None:
    """Resample every selected spectrum to `bands` and write the library CSV."""
    centres, fwhm = bands
    columns: dict[str, np.ndarray] = {}
    with zipfile.ZipFile(archive_path) as archive:
        for cls, member in SELECTION:
            source_nm, values = read_spectrum(archive, member)
            dense_nm, dense_values = densify(source_nm, values)
            columns[f"{cls}:{library_id(member)}"] = resample_gaussian(
                dense_nm, dense_values, centres, fwhm
            )
    header = [
        "# USGS Spectral Library Version 7 (splib07a), resampled to EMIT L2A bands",
        f"# Kokaly et al. 2017, doi:{SPLIB07_DOI}; USGS metadata: no use"
        " constraints, modifications to be described (next lines)",
        f"# Source archive: {SPLIB07A_ASCII_URL}",
        f"# Band centres and FWHM from {granule.name}; linear fill of gaps"
        f" under {MAX_GAP_NM:g} nm, 1 nm grid, Gaussian responses",
    ]
    table = np.column_stack([centres, fwhm, *columns.values()])
    names = ",".join(["wavelength_nm", "fwhm_nm", *columns])
    with output.open("w") as handle:
        handle.write("\n".join(header) + "\n" + names + "\n")
        np.savetxt(handle, table, delimiter=",", fmt="%.6g")
    print(f"Wrote {len(columns)} spectra x {len(centres)} bands to {output}")


def main() -> None:
    """Build the committed library CSV from an EMIT granule's bands."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("granule", type=Path, help="EMIT L2A RFL granule (.nc)")
    parser.add_argument("--archive", type=Path, help="Already downloaded zip")
    args = parser.parse_args()
    bands = emit_bands(args.granule)
    with tempfile.TemporaryDirectory() as scratch:
        if args.archive is not None:
            archive = check_archive(args.archive)
        else:
            archive = download_archive(Path(scratch) / "splib07a.zip")
        write_library(archive, args.granule, bands)


if __name__ == "__main__":
    main()

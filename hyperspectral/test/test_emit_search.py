import logging
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from hyperspectral.emit_search import (
    MASK_SEARCH_WINDOW,
    EarthdataLoginError,
    EmitGranule,
    MaskNotFoundError,
    MissingCredentialsError,
    download_files,
    download_scene,
    granule_from_umm,
    search_granules,
)

from hyperspectral import emit_search

BBOX = (-73.2, 45.45, -72.7, 45.8)
SECRET = "s3cret-value"
BASE_URL = "https://data.lpdaac.earthdatacloud.nasa.gov/lp-prod-protected"


def umm(
    stamp: str, cloud: float | None, kind: str = "RFL", version: str = "002"
) -> dict:
    granule_id = f"EMIT_L2A_{kind}_{version}_{stamp}"
    iso = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[9:11]}:{stamp[11:13]}:00Z"
    folder = f"{BASE_URL}/EMITL2A{kind}.{version}/{granule_id}"
    return {
        "GranuleUR": granule_id,
        "CloudCover": cloud,
        "TemporalExtent": {"RangeDateTime": {"BeginningDateTime": iso}},
        "RelatedUrls": [
            {"Type": "GET DATA", "URL": f"{folder}/{granule_id}.nc"},
            {"Type": "GET DATA", "URL": f"{folder}/EMIT_L2A_RFLUNCERT_002_{stamp}.nc"},
            {"Type": "GET DATA", "URL": f"{folder}/{granule_id}.png"},
            {
                "Type": "GET DATA VIA DIRECT ACCESS",
                "URL": f"s3://bucket/{granule_id}.nc",
            },
        ],
    }


def results(*records: dict) -> list[dict]:
    return [{"umm": record} for record in records]


@pytest.fixture
def credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EARTHDATA_USERNAME", "someone")
    monkeypatch.setenv("EARTHDATA_PASSWORD", SECRET)


@pytest.mark.unit
def test_granule_from_umm_keeps_https_netcdf_links() -> None:
    granule = granule_from_umm(umm("20250417T160012", 15))

    assert granule.granule_id == "EMIT_L2A_RFL_002_20250417T160012"
    assert granule.cloud_cover == 15.0
    assert granule.scene_key == "20250417T160012"
    assert all(url.startswith("https://") for url in granule.data_urls)
    assert all(url.endswith(".nc") for url in granule.data_urls)
    assert granule.url_with_prefix("EMIT_L2A_RFL_").endswith(
        "EMIT_L2A_RFL_002_20250417T160012.nc"
    )


@pytest.mark.mocked
def test_search_filters_months_and_cloud_and_sorts_oldest_first() -> None:
    found = results(
        umm("20251010T170000", 5),
        umm("20250417T160012", 15),
        umm("20250705T150000", 2),
        umm("20250413T170000", 45),
        umm("20250401T170000", None),
    )
    with patch.object(emit_search.earthaccess, "search_data", return_value=found):
        granules = search_granules(BBOX, date(2025, 1, 1), date(2025, 12, 31))

    assert [granule.scene_key for granule in granules] == [
        "20250417T160012",
        "20251010T170000",
    ]


@pytest.mark.mocked
def test_search_passes_criteria_to_cmr() -> None:
    with patch.object(
        emit_search.earthaccess, "search_data", return_value=[]
    ) as search:
        search_granules(BBOX, date(2025, 4, 1), date(2025, 5, 31), max_cloud=20)

    kwargs = search.call_args.kwargs
    assert (kwargs["short_name"], kwargs["version"]) == ("EMITL2ARFL", "002")
    assert kwargs["bounding_box"] == BBOX
    assert kwargs["temporal"] == ("2025-04-01T00:00:00Z", "2025-05-31T23:59:59Z")
    assert kwargs["cloud_cover"] == (0, 20)


@pytest.mark.mocked
def test_search_without_match_returns_empty_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        patch.object(emit_search.earthaccess, "search_data", return_value=[]),
        caplog.at_level(logging.INFO),
    ):
        granules = search_granules(BBOX, date(2025, 4, 1), date(2025, 5, 31))

    assert granules == []
    assert "No EMIT granule matched" in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize(
    ("bbox", "start", "end", "months", "max_cloud"),
    [
        ((-72.7, 45.45, -73.2, 45.8), date(2025, 4, 1), date(2025, 5, 1), (4,), 30),
        (BBOX, date(2025, 5, 1), date(2025, 4, 1), (4,), 30),
        (BBOX, date(2025, 4, 1), date(2025, 5, 1), (13,), 30),
        (BBOX, date(2025, 4, 1), date(2025, 5, 1), (4,), 130),
    ],
)
def test_search_rejects_invalid_criteria_before_any_call(
    bbox: tuple, start: date, end: date, months: tuple, max_cloud: float
) -> None:
    with (
        patch.object(emit_search.earthaccess, "search_data") as search,
        pytest.raises(ValueError),
    ):
        search_granules(bbox, start, end, months, max_cloud)

    search.assert_not_called()


@pytest.mark.mocked
@pytest.mark.parametrize("unset", ["EARTHDATA_USERNAME", "EARTHDATA_PASSWORD"])
def test_missing_credential_raises_before_any_network_call(
    credentials: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unset: str
) -> None:
    monkeypatch.delenv(unset)
    granule = granule_from_umm(umm("20250417T160012", 15))

    with (
        patch.object(emit_search.earthaccess, "search_data") as search,
        patch.object(emit_search.earthaccess, "login") as login,
        patch.object(emit_search.earthaccess, "download") as download,
        pytest.raises(MissingCredentialsError, match=unset) as excinfo,
    ):
        download_scene(granule, tmp_path)

    assert SECRET not in str(excinfo.value)
    assert "someone" not in str(excinfo.value)
    search.assert_not_called()
    login.assert_not_called()
    download.assert_not_called()


@pytest.mark.mocked
def test_cached_file_is_not_downloaded_again(credentials: None, tmp_path: Path) -> None:
    url = f"{BASE_URL}/x/EMIT_L2A_RFL_002_20250417T160012.nc"
    (tmp_path / "EMIT_L2A_RFL_002_20250417T160012.nc").write_bytes(b"cached")

    with (
        patch.object(emit_search.earthaccess, "login") as login,
        patch.object(emit_search.earthaccess, "download") as download,
    ):
        paths = download_files([url], tmp_path)

    assert paths == [tmp_path / "EMIT_L2A_RFL_002_20250417T160012.nc"]
    login.assert_not_called()
    download.assert_not_called()


def fake_download(urls: list[str], local_path: str, **_: object) -> list[str]:
    written: list[str] = []
    for url in urls:
        target = Path(local_path) / url.rsplit("/", 1)[-1]
        target.write_bytes(b"netcdf")
        written.append(str(target))
    return written


@pytest.mark.mocked
def test_download_scene_fetches_reflectance_and_matching_mask(
    credentials: None, tmp_path: Path
) -> None:
    granule = granule_from_umm(umm("20250417T160012", 15))
    masks = results(
        umm("20250417T155900", None, "MASK", "003"),
        umm("20250417T160012", None, "MASK", "003"),
    )

    with (
        patch.object(
            emit_search.earthaccess, "search_data", return_value=masks
        ) as search,
        patch.object(emit_search.earthaccess, "login") as login,
        patch.object(emit_search.earthaccess, "download", side_effect=fake_download),
    ):
        scene = download_scene(granule, tmp_path)

    kwargs = search.call_args.kwargs
    assert (kwargs["short_name"], kwargs["version"]) == ("EMITL2AMASK", "003")
    window_start, window_end = (datetime.fromisoformat(t) for t in kwargs["temporal"])
    assert window_start == granule.acquired_at - MASK_SEARCH_WINDOW
    assert window_end == granule.acquired_at + MASK_SEARCH_WINDOW
    login.assert_called_once_with(strategy="environment")
    assert scene.reflectance == tmp_path / "EMIT_L2A_RFL_002_20250417T160012.nc"
    assert scene.mask == tmp_path / "EMIT_L2A_MASK_003_20250417T160012.nc"
    assert scene.reflectance.exists() and scene.mask.exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        scene.mask.name,
        scene.reflectance.name,
    ]


@pytest.mark.mocked
def test_rejected_login_raises_without_showing_credentials(
    credentials: None, tmp_path: Path
) -> None:
    url = f"{BASE_URL}/x/EMIT_L2A_RFL_002_20250417T160012.nc"
    rejected = MagicMock(authenticated=False)

    with (
        patch.object(emit_search.earthaccess, "login", return_value=rejected),
        patch.object(emit_search.earthaccess, "download") as download,
        pytest.raises(EarthdataLoginError) as excinfo,
    ):
        download_files([url], tmp_path)

    download.assert_not_called()
    assert SECRET not in str(excinfo.value)
    assert "someone" not in str(excinfo.value)


@pytest.mark.mocked
def test_download_scene_without_mask_raises(credentials: None, tmp_path: Path) -> None:
    granule = granule_from_umm(umm("20250417T160012", 15))

    with (
        patch.object(emit_search.earthaccess, "search_data", return_value=[]),
        patch.object(emit_search.earthaccess, "download") as download,
        pytest.raises(MaskNotFoundError),
    ):
        download_scene(granule, tmp_path)

    download.assert_not_called()


@pytest.mark.mocked
def test_incomplete_download_raises(credentials: None, tmp_path: Path) -> None:
    url = f"{BASE_URL}/x/EMIT_L2A_RFL_002_20250417T160012.nc"

    with (
        patch.object(emit_search.earthaccess, "login"),
        patch.object(emit_search.earthaccess, "download", return_value=[]),
        pytest.raises(RuntimeError, match="Download incomplete"),
    ):
        download_files([url], tmp_path)


@pytest.mark.unit
def test_granule_without_timestamp_has_no_scene_key() -> None:
    granule = EmitGranule("bad-id", MagicMock(), None, ())

    with pytest.raises(ValueError):
        _ = granule.scene_key

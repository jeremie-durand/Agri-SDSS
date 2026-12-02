"""
Tests for the EODAG search backend of the eodag-search process.

Markers:
  @pytest.mark.unit    — pure Python logic, no I/O
  @pytest.mark.mocked  — EODataAccessGateway patched, no provider contacted
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from eodag.utils.exceptions import (
    RequestError,
    TimeOutError,
    UnsupportedProvider,
)
from eodag.utils.exceptions import ValidationError as EodagValidationError
from processes.eodag_backend import EodagBackend, EodagSearchInput
from processes.eodag_backend import search as search_module
from processes.eodag_backend.search import pc_ndvi_tilejson, to_feature
from pydantic import ValidationError
from pygeoapi.process.base import ProcessorExecuteError
from shapely.geometry import Point, box, shape

import agri_i18n

PC_ITEM_ID = "S2C_MSIL2A_20250730T153831_R011_T18TYR_20250730T210001"
BBOX: list[float] = [-72.1, 45.3, -72.0, 45.4]
FOOTPRINT: dict[str, Any] = {
    "type": "Polygon",
    "coordinates": [[[-73, 45], [-71, 45], [-71, 46], [-73, 46], [-73, 45]]],
}


def _inputs(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "location_type": "bbox",
        "bbox": BBOX,
        "start_date": "2025-07-01",
        "end_date": "2025-07-31",
    }
    data.update(overrides)
    return data


def _pc_product() -> dict[str, Any]:
    return {
        "type": "Feature",
        "id": PC_ITEM_ID,
        "geometry": FOOTPRINT,
        "properties": {
            "datetime": "2025-07-30T15:38:31.025000Z",
            "eo:cloud_cover": 12.5,
            "s2:water_percentage": 1.2,
            "platform": "sentinel-2c",
        },
        "assets": {
            "B04": {"href": "https://example.blob.core.windows.net/B04.tif"},
            "preview.png": {
                "href": "https://planetarycomputer.microsoft.com/preview.png"
            },
        },
        "links": [
            {"rel": "collection", "href": "S2_MSI_L2A.json"},
            {
                "rel": "self",
                "href": "https://planetarycomputer.microsoft.com/api/stac/v1/item",
            },
        ],
    }


def _cop_product() -> dict[str, Any]:
    return {
        "type": "Feature",
        "id": "S2C_MSIL2A_20250703T155001",
        "geometry": FOOTPRINT,
        "properties": {
            "datetime": "2025-07-03T15:50:01.025000Z",
            "eo:cloud_cover": 8.0,
            "eodag:quicklook": "https://catalogue.dataspace.copernicus.eu/ql",
            "eodag:download_link": "https://catalogue.dataspace.copernicus.eu/dl",
            "file:size": 123,
        },
        "assets": {},
        "links": [{"rel": "collection", "href": "S2_MSI_L2A.json"}],
    }


class _FakeProduct:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def as_dict(self) -> dict[str, Any]:
        return self._data


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    search_module._cache.clear()
    yield
    search_module._cache.clear()


@pytest.fixture
def gateway() -> Iterator[MagicMock]:
    with patch.object(search_module, "EODataAccessGateway") as gateway_cls:
        instance = MagicMock()
        instance.search.return_value = [_FakeProduct(_pc_product())]
        gateway_cls.return_value = instance
        yield gateway_cls


def _search(**overrides: Any) -> dict[str, Any]:
    inputs = EodagSearchInput(**_inputs(**overrides))
    polygon = inputs.polygon
    return EodagBackend().search(inputs, tuple(BBOX), polygon)


# ---------------------------------------------------------------------------
# Image configuration
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_eodag_config_dir_is_set_and_writable() -> None:
    cfg_dir = Path(os.environ["EODAG_CFG_DIR"])
    existing = cfg_dir if cfg_dir.exists() else cfg_dir.parent
    assert os.access(existing, os.W_OK)


# ---------------------------------------------------------------------------
# Input validation (French by default)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_defaults() -> None:
    inputs = EodagSearchInput(**_inputs())
    assert inputs.provider == "planetary_computer"
    assert inputs.collection == "S2_MSI_L2A"
    assert inputs.limit == 10
    assert inputs.cloud_cover_max is None


@pytest.mark.unit
def test_provider_outside_allow_list_lists_allowed_providers_in_french() -> None:
    with pytest.raises(ValidationError) as exc_info:
        EodagSearchInput(**_inputs(provider="usgs"))
    message = str(exc_info.value)
    assert "Fournisseur 'usgs' non autorisé" in message
    assert "planetary_computer, cop_dataspace, earth_search" in message


@pytest.mark.unit
def test_reversed_dates_rejected_in_french() -> None:
    with pytest.raises(ValidationError) as exc_info:
        EodagSearchInput(**_inputs(start_date="2025-08-01", end_date="2025-07-01"))
    assert "« start_date » (2025-08-01) doit être <= « end_date »" in str(
        exc_info.value
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "overrides",
    [
        {"limit": 500},
        {"limit": 0},
        {"cloud_cover_max": 101},
        {"collection": "S2 L2A; rm"},
        {"collection": ""},
        {"location_type": "bbox", "bbox": None},
    ],
)
def test_invalid_inputs_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        EodagSearchInput(**_inputs(**overrides))


# ---------------------------------------------------------------------------
# Gateway calls
# ---------------------------------------------------------------------------


@pytest.mark.mocked
def test_backend_creates_no_gateway_until_first_search(gateway: MagicMock) -> None:
    backend = EodagBackend()
    gateway.assert_not_called()
    backend.search(EodagSearchInput(**_inputs()), tuple(BBOX), None)
    backend.search(EodagSearchInput(**_inputs(limit=3)), tuple(BBOX), None)
    gateway.assert_called_once_with()


@pytest.mark.mocked
def test_bbox_search_arguments(gateway: MagicMock) -> None:
    _search(cloud_cover_max=20, limit=3, provider="cop_dataspace")
    kwargs = gateway.return_value.search.call_args.kwargs
    assert kwargs["collection"] == "S2_MSI_L2A"
    assert kwargs["start"] == "2025-07-01"
    assert kwargs["end"] == "2025-07-31T23:59:59Z"
    assert kwargs["provider"] == "cop_dataspace"
    assert kwargs["limit"] == 3
    assert kwargs["raise_errors"] is True
    assert kwargs["eo:cloud_cover"] == 20
    assert kwargs["geom"].equals(box(*BBOX))


@pytest.mark.mocked
def test_cloud_cover_omitted_when_not_set(gateway: MagicMock) -> None:
    _search()
    assert "eo:cloud_cover" not in gateway.return_value.search.call_args.kwargs


@pytest.mark.mocked
def test_point_search_uses_point_geometry(gateway: MagicMock) -> None:
    inputs = EodagSearchInput(**_inputs(location_type="point", point=[-72.0, 45.3]))
    EodagBackend().search(inputs, (-72.0, 45.3, -72.0, 45.3), None)
    geom = gateway.return_value.search.call_args.kwargs["geom"]
    assert geom.equals(Point(-72.0, 45.3))


@pytest.mark.mocked
def test_bbox_search_ignores_a_stray_point(gateway: MagicMock) -> None:
    _search(point=[-72.05, 45.35])
    geom = gateway.return_value.search.call_args.kwargs["geom"]
    assert geom.equals(box(*BBOX))


@pytest.mark.mocked
def test_polygon_search_uses_polygon_geometry(gateway: MagicMock) -> None:
    inputs = EodagSearchInput(**_inputs(location_type="polygon", polygon=FOOTPRINT))
    EodagBackend().search(inputs, (-73.0, 45.0, -71.0, 46.0), FOOTPRINT)
    geom = gateway.return_value.search.call_args.kwargs["geom"]
    assert geom.equals(shape(FOOTPRINT))


@pytest.mark.mocked
def test_identical_searches_hit_the_provider_once(gateway: MagicMock) -> None:
    first = _search()
    second = _search()
    assert first == second
    assert gateway.return_value.search.call_count == 1


@pytest.mark.mocked
def test_different_searches_are_not_shared(gateway: MagicMock) -> None:
    _search()
    _search(limit=3)
    assert gateway.return_value.search.call_count == 2


@pytest.mark.mocked
def test_empty_result_is_an_empty_feature_collection(gateway: MagicMock) -> None:
    gateway.return_value.search.return_value = []
    assert _search() == {"type": "FeatureCollection", "features": []}


# ---------------------------------------------------------------------------
# Curated features and NDVI link
# ---------------------------------------------------------------------------


CORRECTED_NDVI = "((B08-1000)-(B04-1000))/((B08-1000)+(B04-1000))"


def _tilejson_expression(url: str | None) -> str:
    assert url is not None
    return parse_qs(urlparse(url).query)["expression"][0]


@pytest.mark.unit
def test_pc_ndvi_tilejson_url() -> None:
    url = pc_ndvi_tilejson("S2_MSI_L2A", PC_ITEM_ID, 3.01)
    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://planetarycomputer.microsoft.com/api/data/v1/item/tilejson.json"
    )
    assert parse_qs(parsed.query) == {
        "collection": ["sentinel-2-l2a"],
        "item": [PC_ITEM_ID],
        "expression": ["(B08-B04)/(B08+B04)"],
        "asset_as_band": ["true"],
        "rescale": ["-1,1"],
        "colormap_name": ["rdylgn"],
    }


@pytest.mark.unit
def test_pc_ndvi_tilejson_removes_offset_from_baseline_4() -> None:
    url = pc_ndvi_tilejson("S2_MSI_L2A", PC_ITEM_ID, 5.11)
    assert _tilejson_expression(url) == CORRECTED_NDVI


@pytest.mark.unit
def test_pc_ndvi_tilejson_unsupported_collection() -> None:
    assert pc_ndvi_tilejson("S1_SAR_GRD", "any", 5.11) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("baseline", "acquired", "expected"),
    [
        ("05.11", "2025-07-30T15:38:31Z", CORRECTED_NDVI),
        (None, "2025-07-30T15:38:31Z", CORRECTED_NDVI),
        ("03.01", "2021-06-01T15:38:31Z", "(B08-B04)/(B08+B04)"),
        ("03.01", "2025-07-30T15:38:31Z", "(B08-B04)/(B08+B04)"),
        (None, "2021-06-01T15:38:31Z", "(B08-B04)/(B08+B04)"),
    ],
)
def test_pc_feature_ndvi_follows_processing_baseline(
    baseline: str | None, acquired: str, expected: str
) -> None:
    product = _pc_product()
    product["properties"]["datetime"] = acquired
    if baseline is not None:
        product["properties"]["s2:processing_baseline"] = baseline
    properties = to_feature(product, "planetary_computer", "S2_MSI_L2A")["properties"]
    assert _tilejson_expression(properties["ndvi_tilejson"]) == expected


@pytest.mark.unit
def test_pc_feature_with_baseline_and_no_datetime_keeps_ndvi() -> None:
    product = _pc_product()
    del product["properties"]["datetime"]
    product["properties"]["s2:processing_baseline"] = "05.11"
    properties = to_feature(product, "planetary_computer", "S2_MSI_L2A")["properties"]
    assert _tilejson_expression(properties["ndvi_tilejson"]) == CORRECTED_NDVI


@pytest.mark.unit
def test_pc_feature_without_baseline_or_datetime_has_no_ndvi() -> None:
    product = _pc_product()
    del product["properties"]["datetime"]
    properties = to_feature(product, "planetary_computer", "S2_MSI_L2A")["properties"]
    assert "ndvi_tilejson" not in properties


@pytest.mark.unit
def test_pc_feature_is_curated_with_ndvi_link() -> None:
    feature = to_feature(_pc_product(), "planetary_computer", "S2_MSI_L2A")
    assert feature["id"] == PC_ITEM_ID
    assert feature["geometry"] == FOOTPRINT
    assert feature["properties"] == {
        "provider": "planetary_computer",
        "collection": "S2_MSI_L2A",
        "datetime": "2025-07-30T15:38:31.025000Z",
        "cloud_cover": 12.5,
        "quicklook": "https://planetarycomputer.microsoft.com/preview.png",
        "stac_item": "https://planetarycomputer.microsoft.com/api/stac/v1/item",
        "ndvi_tilejson": pc_ndvi_tilejson("S2_MSI_L2A", PC_ITEM_ID, 4.0),
    }


@pytest.mark.unit
def test_cop_feature_has_links_and_no_ndvi() -> None:
    properties = to_feature(_cop_product(), "cop_dataspace", "S2_MSI_L2A")["properties"]
    assert properties["quicklook"] == "https://catalogue.dataspace.copernicus.eu/ql"
    assert properties["download_link"] == (
        "https://catalogue.dataspace.copernicus.eu/dl"
    )
    assert "ndvi_tilejson" not in properties
    assert "stac_item" not in properties
    assert "file:size" not in properties


@pytest.mark.unit
def test_pc_feature_of_other_collection_has_no_ndvi() -> None:
    properties = to_feature(_pc_product(), "planetary_computer", "LANDSAT_C2L2")[
        "properties"
    ]
    assert "ndvi_tilejson" not in properties


@pytest.mark.unit
def test_missing_optional_properties_stay_absent() -> None:
    product = _cop_product()
    product["properties"] = {"datetime": "2025-07-03T15:50:01Z"}
    properties = to_feature(product, "earth_search", "S2_MSI_L2A")["properties"]
    assert set(properties) == {"provider", "collection", "datetime", "cloud_cover"}


@pytest.mark.mocked
def test_search_returns_curated_feature_collection(gateway: MagicMock) -> None:
    result = _search()
    assert result["type"] == "FeatureCollection"
    assert [f["id"] for f in result["features"]] == [PC_ITEM_ID]
    assert "ndvi_tilejson" in result["features"][0]["properties"]


# ---------------------------------------------------------------------------
# Provider failures
# ---------------------------------------------------------------------------


@pytest.mark.mocked
def test_unsupported_collection_names_collection_and_provider(
    gateway: MagicMock,
) -> None:
    gateway.return_value.search.side_effect = UnsupportedProvider(
        "earth_search is not (yet) supported for S2_MSI_L2A"
    )
    with agri_i18n.use_locale("en"), pytest.raises(ProcessorExecuteError) as exc:
        _search(provider="earth_search")
    assert str(exc.value) == "Collection S2_MSI_L2A is not available on earth_search."


@pytest.mark.mocked
@pytest.mark.parametrize("error", [RequestError("Bad Request"), TimeOutError()])
def test_provider_error_is_reported_not_emptied(
    gateway: MagicMock, error: Exception
) -> None:
    gateway.return_value.search.side_effect = error
    with agri_i18n.use_locale("en"), pytest.raises(ProcessorExecuteError) as exc:
        _search(provider="cop_dataspace")
    assert str(exc.value) == "Provider cop_dataspace could not be searched."


@pytest.mark.mocked
def test_provider_error_is_translated_to_french(gateway: MagicMock) -> None:
    gateway.return_value.search.side_effect = RequestError("Bad Request")
    with pytest.raises(ProcessorExecuteError) as exc:
        _search(provider="cop_dataspace")
    assert "cop_dataspace" in str(exc.value)
    assert "fournisseur" in str(exc.value)


@pytest.mark.mocked
def test_eodag_parameter_rejection_is_invalid_inputs(gateway: MagicMock) -> None:
    gateway.return_value.search.side_effect = EodagValidationError("bad param")
    with agri_i18n.use_locale("en"), pytest.raises(ProcessorExecuteError) as exc:
        _search()
    assert str(exc.value) == "Invalid inputs: bad param"


@pytest.mark.mocked
def test_failed_search_is_not_cached(gateway: MagicMock) -> None:
    gateway.return_value.search.side_effect = [RequestError("down"), []]
    with pytest.raises(ProcessorExecuteError):
        _search()
    assert _search()["features"] == []


# ---------------------------------------------------------------------------
# Raw product search
# ---------------------------------------------------------------------------


def _search_products(**overrides: Any) -> list[dict[str, Any]]:
    kwargs: dict[str, Any] = {
        "collection": "S2_MSI_L2A",
        "provider": "planetary_computer",
        "geometry": shape(FOOTPRINT),
        "start": date(2025, 4, 1),
        "end": date(2025, 10, 31),
        "cloud_cover_max": 80,
        "limit": 51,
    }
    kwargs.update(overrides)
    return EodagBackend().search_products(**kwargs)


@pytest.mark.mocked
def test_search_products_passes_search_arguments(gateway: MagicMock) -> None:
    _search_products()
    kwargs = gateway.return_value.search.call_args.kwargs
    assert kwargs["collection"] == "S2_MSI_L2A"
    assert kwargs["provider"] == "planetary_computer"
    assert kwargs["start"] == "2025-04-01"
    assert kwargs["end"] == "2025-10-31T23:59:59Z"
    assert kwargs["limit"] == 51
    assert kwargs["raise_errors"] is True
    assert kwargs["eo:cloud_cover"] == 80
    assert kwargs["geom"].equals(shape(FOOTPRINT))


@pytest.mark.mocked
def test_search_products_omits_cloud_cover_when_not_set(gateway: MagicMock) -> None:
    _search_products(cloud_cover_max=None)
    assert "eo:cloud_cover" not in gateway.return_value.search.call_args.kwargs


@pytest.mark.mocked
def test_search_products_returns_raw_dicts(gateway: MagicMock) -> None:
    product = _pc_product()
    product["properties"]["s2:processing_baseline"] = 5.11
    gateway.return_value.search.return_value = [_FakeProduct(product)]
    assert _search_products() == [product]


@pytest.mark.mocked
def test_search_products_maps_provider_errors(gateway: MagicMock) -> None:
    gateway.return_value.search.side_effect = RequestError("down")
    with agri_i18n.use_locale("en"), pytest.raises(ProcessorExecuteError) as exc:
        _search_products()
    assert str(exc.value) == "Provider planetary_computer could not be searched."

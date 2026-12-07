"""
Tests for the vegetation series backend of the vegetation-indices process.

Markers:
  @pytest.mark.unit    — pure Python logic, no I/O
  @pytest.mark.mocked  — EODAG and Planetary Computer patched, nothing contacted
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import date, datetime, timezone
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from processes.vegetation_backend import (
    VegetationIndicesInput,
    VegetationSeriesBackend,
    pc_data,
)
from processes.vegetation_backend import series as series_module
from processes.vegetation_backend.models import geodesic_area_m2
from processes.vegetation_backend.series import unusable_pct
from processes.vegetation_index_utils import build_expression, parse_baseline
from pydantic import ValidationError
from pygeoapi.process.base import ProcessorExecuteError
from shapely.geometry import Polygon, shape

import agri_i18n

PC_ITEM_ID = "S2C_MSIL2A_20250730T153831_R011_T18TYR_20250730T210001"
RAW_NDVI = "(B08-B04)/(B08+B04)"
CORRECTED_NDVI = "((B08-1000)-(B04-1000))/((B08-1000)+(B04-1000))"
PARCEL: dict[str, Any] = {
    "type": "Polygon",
    "coordinates": [
        [
            [-71.95, 45.40],
            [-71.94, 45.40],
            [-71.94, 45.407],
            [-71.95, 45.407],
            [-71.95, 45.40],
        ]
    ],
}
EXPECTED_PIXELS: float = geodesic_area_m2(shape(PARCEL)) / 100


def _inputs(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "polygon": PARCEL,
        "start_date": "2025-04-01",
        "end_date": "2025-10-31",
    }
    data.update(overrides)
    return data


def _product(item_id: str, when: str, baseline: Any = 5.11) -> dict[str, Any]:
    properties: dict[str, Any] = {"datetime": when}
    if baseline is not None:
        properties["s2:processing_baseline"] = baseline
    return {"type": "Feature", "id": item_id, "properties": properties}


def _stats_body(
    expression: str = CORRECTED_NDVI, counts: list[float] | None = None
) -> dict[str, Any]:
    """Body modelled on the live 2026-12-01 answer over the test rectangle."""
    scl_counts = counts or [0, 0, 0, 0, 1084, 4937, 24, 0, 0, 0, 0, 0]
    return {
        "type": "Feature",
        "properties": {
            "statistics": {
                expression: {
                    "min": -0.0938,
                    "max": 0.8889,
                    "mean": 0.3469,
                    "median": 0.3463,
                    "valid_pixels": 6045.0,
                },
                "SCL": {
                    "mean": 4.82,
                    "histogram": [scl_counts, [float(i) for i in range(13)]],
                    "valid_pixels": sum(scl_counts),
                },
            }
        },
    }


def _clear_counts(total: float = EXPECTED_PIXELS) -> list[float]:
    return [0, 0, 0, 0, 0, total, 0, 0, 0, 0, 0, 0]


def _response(status: int, body: Any = None, headers: Any = None) -> MagicMock:
    response = MagicMock()
    response.status_code = status
    response.headers = headers or {}
    response.json.return_value = body
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(f"{status}")
    else:
        response.raise_for_status.return_value = None
    return response


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    series_module._cache.clear()
    yield
    series_module._cache.clear()


@pytest.fixture
def no_sleep() -> Iterator[MagicMock]:
    with patch.object(pc_data.time, "sleep") as sleep:
        yield sleep


# ---------------------------------------------------------------------------
# Input validation (French by default)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_defaults() -> None:
    inputs = VegetationIndicesInput(**_inputs())
    assert inputs.index == "ndvi"
    assert inputs.max_cloud_pct == 10
    assert inputs.start_date == date(2025, 4, 1)


@pytest.mark.unit
def test_multipolygon_accepted() -> None:
    multi = {"type": "MultiPolygon", "coordinates": [PARCEL["coordinates"]]}
    assert VegetationIndicesInput(**_inputs(polygon=multi)).polygon == multi


@pytest.mark.unit
def test_reversed_dates_rejected_in_french() -> None:
    with pytest.raises(ValidationError) as exc_info:
        VegetationIndicesInput(
            **_inputs(start_date="2025-08-01", end_date="2025-07-01")
        )
    assert "« start_date » (2025-08-01) doit être <= « end_date » (2025-07-01)" in (
        str(exc_info.value)
    )


@pytest.mark.unit
def test_span_over_366_days_rejected_in_french() -> None:
    with pytest.raises(ValidationError) as exc_info:
        VegetationIndicesInput(
            **_inputs(start_date="2024-04-01", end_date="2025-05-05")
        )
    assert "366 jours" in str(exc_info.value)


@pytest.mark.unit
def test_point_rejected_in_french() -> None:
    with pytest.raises(ValidationError) as exc_info:
        VegetationIndicesInput(
            **_inputs(polygon={"type": "Point", "coordinates": [-71.9, 45.4]})
        )
    assert "MultiPolygon GeoJSON" in str(exc_info.value)


@pytest.mark.unit
def test_self_intersecting_ring_rejected_in_french() -> None:
    bowtie = {
        "type": "Polygon",
        "coordinates": [
            [
                [-71.95, 45.40],
                [-71.94, 45.407],
                [-71.94, 45.40],
                [-71.95, 45.407],
                [-71.95, 45.40],
            ]
        ],
    }
    with pytest.raises(ValidationError) as exc_info:
        VegetationIndicesInput(**_inputs(polygon=bowtie))
    assert "géométrie valide" in str(exc_info.value)


@pytest.mark.unit
def test_parcel_over_10_km2_rejected_in_french() -> None:
    big = {
        "type": "Polygon",
        "coordinates": [
            [
                [-72.0, 45.4],
                [-71.95, 45.4],
                [-71.95, 45.43],
                [-72.0, 45.43],
                [-72.0, 45.4],
            ]
        ],
    }
    with pytest.raises(ValidationError) as exc_info:
        VegetationIndicesInput(**_inputs(polygon=big))
    assert "La superficie de la ferme" in str(exc_info.value)
    assert "(10.0 km²)" in str(exc_info.value)


@pytest.mark.unit
def test_opposite_winding_parts_cannot_bypass_the_area_cap() -> None:
    ccw = [
        [-72.0, 45.4],
        [-71.95, 45.4],
        [-71.95, 45.43],
        [-72.0, 45.43],
        [-72.0, 45.4],
    ]
    cw = [[-71.9, 45.4], [-71.9, 45.43], [-71.85, 45.43], [-71.85, 45.4], [-71.9, 45.4]]
    multi = {"type": "MultiPolygon", "coordinates": [[ccw], [cw]]}
    with pytest.raises(ValidationError) as exc_info:
        VegetationIndicesInput(**_inputs(polygon=multi))
    assert "La superficie de la ferme" in str(exc_info.value)


@pytest.mark.unit
def test_area_ignores_ring_orientation() -> None:
    reversed_parcel = {
        "type": "Polygon",
        "coordinates": [PARCEL["coordinates"][0][::-1]],
    }
    assert geodesic_area_m2(shape(reversed_parcel)) == pytest.approx(
        geodesic_area_m2(shape(PARCEL))
    )
    assert geodesic_area_m2(shape(PARCEL)) == pytest.approx(608_000, rel=0.01)


@pytest.mark.unit
def test_area_subtracts_a_hole_wound_like_the_exterior() -> None:
    outer = [(-71.95, 45.40), (-71.94, 45.40), (-71.94, 45.407), (-71.95, 45.407)]
    hole = [(-71.948, 45.402), (-71.942, 45.402), (-71.942, 45.405), (-71.948, 45.405)]
    holed = Polygon(outer, [hole])
    expected = geodesic_area_m2(Polygon(outer)) - geodesic_area_m2(Polygon(hole))
    assert geodesic_area_m2(holed) == pytest.approx(expected, rel=1e-6)


@pytest.mark.unit
def test_unknown_index_lists_allowed_in_french() -> None:
    with pytest.raises(ValidationError) as exc_info:
        VegetationIndicesInput(**_inputs(index="evi"))
    message = str(exc_info.value)
    assert "'evi'" in message
    assert "ndvi" in message
    assert "Indice" in message


@pytest.mark.unit
@pytest.mark.parametrize("value", [-1, 101])
def test_max_cloud_pct_bounds(value: float) -> None:
    with pytest.raises(ValidationError):
        VegetationIndicesInput(**_inputs(max_cloud_pct=value))


# ---------------------------------------------------------------------------
# Index expressions and the offset correction
# ---------------------------------------------------------------------------

SUMMER_2025 = datetime(2025, 7, 30, tzinfo=timezone.utc)
SUMMER_2021 = datetime(2021, 6, 1, tzinfo=timezone.utc)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("baseline", "acquired", "expression"),
    [
        (5.11, SUMMER_2025, CORRECTED_NDVI),
        ("05.11", SUMMER_2025, CORRECTED_NDVI),
        (None, SUMMER_2025, CORRECTED_NDVI),
        ("03.01", SUMMER_2025, RAW_NDVI),
        (None, SUMMER_2021, RAW_NDVI),
    ],
)
def test_expression_follows_baseline(
    baseline: Any, acquired: datetime, expression: str
) -> None:
    assert build_expression("ndvi", parse_baseline(baseline, acquired)) == expression


# ---------------------------------------------------------------------------
# Planetary Computer data API client
# ---------------------------------------------------------------------------


@pytest.mark.mocked
def test_scene_statistics_request_and_parsing() -> None:
    session = MagicMock()
    session.post.return_value = _response(200, _stats_body())
    feature = pc_data.parcel_feature(PARCEL)

    stats = pc_data.scene_statistics(session, PC_ITEM_ID, CORRECTED_NDVI, feature)

    url = session.post.call_args.args[0]
    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://planetarycomputer.microsoft.com/api/data/v1/item/statistics"
    )
    assert parse_qs(parsed.query) == {
        "collection": ["sentinel-2-l2a"],
        "item": [PC_ITEM_ID],
        "expression": [f"{CORRECTED_NDVI};SCL"],
        "asset_as_band": ["true"],
        "histogram_bins": ["12"],
        "histogram_range": ["0,12"],
    }
    assert session.post.call_args.kwargs["json"] == {
        "type": "Feature",
        "properties": {},
        "geometry": PARCEL,
    }
    assert (stats.mean, stats.median, stats.minimum, stats.maximum) == (
        0.3469,
        0.3463,
        -0.0938,
        0.8889,
    )
    assert {k: v for k, v in stats.scl_counts.items() if v} == {
        4: 1084,
        5: 4937,
        6: 24,
    }


@pytest.mark.mocked
def test_scene_statistics_retries_429_once(no_sleep: MagicMock) -> None:
    session = MagicMock()
    session.post.side_effect = [
        _response(429, headers={"Retry-After": "30"}),
        _response(200, _stats_body()),
    ]
    pc_data.scene_statistics(session, PC_ITEM_ID, CORRECTED_NDVI, {})
    assert session.post.call_count == 2
    no_sleep.assert_called_once_with(5.0)


@pytest.mark.mocked
def test_scene_statistics_does_not_retry_500(no_sleep: MagicMock) -> None:
    session = MagicMock()
    session.post.return_value = _response(500)
    with pytest.raises(pc_data.SceneStatisticsError):
        pc_data.scene_statistics(session, PC_ITEM_ID, CORRECTED_NDVI, {})
    assert session.post.call_count == 1
    no_sleep.assert_not_called()


@pytest.mark.mocked
def test_scene_statistics_malformed_body_is_an_error() -> None:
    session = MagicMock()
    session.post.return_value = _response(200, {"properties": {}})
    with pytest.raises(pc_data.SceneStatisticsError):
        pc_data.scene_statistics(session, PC_ITEM_ID, CORRECTED_NDVI, {})


@pytest.mark.unit
def test_image_url() -> None:
    url = pc_data.image_url(PC_ITEM_ID, CORRECTED_NDVI, "ndvi")
    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://planetarycomputer.microsoft.com/api/data/v1/item/feature.png"
    )
    assert parse_qs(parsed.query) == {
        "collection": ["sentinel-2-l2a"],
        "item": [PC_ITEM_ID],
        "expression": [CORRECTED_NDVI],
        "asset_as_band": ["true"],
        "rescale": ["-1,1"],
        "colormap_name": ["rdylgn"],
        "dst_crs": ["epsg:4326"],
    }


# ---------------------------------------------------------------------------
# Unusable share
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_unusable_share_counts_cloud_classes() -> None:
    counts = {5: 75.0, 8: 15.0, 3: 10.0}
    assert unusable_pct(counts, 100) == 25.0


@pytest.mark.unit
def test_missing_pixels_count_as_unusable() -> None:
    assert unusable_pct({4: 50.0}, 100) == 50.0


@pytest.mark.unit
def test_unusable_share_is_clamped() -> None:
    assert unusable_pct({4: 120.0}, 100) == 0.0
    assert unusable_pct({}, 0) == 100.0


# ---------------------------------------------------------------------------
# Series
# ---------------------------------------------------------------------------


class TestSeries:
    @pytest.fixture
    def eodag(self) -> MagicMock:
        backend = MagicMock()
        backend.search_products.return_value = []
        return backend

    @pytest.fixture
    def stats(self) -> Iterator[MagicMock]:
        with patch.object(series_module, "scene_statistics") as mock:
            yield mock

    def _run(self, eodag: MagicMock, **overrides: Any) -> dict[str, Any]:
        inputs = VegetationIndicesInput(**_inputs(**overrides))
        return VegetationSeriesBackend(eodag).series(inputs)

    @staticmethod
    def _stats(counts: list[float] | None = None) -> pc_data.SceneStatistics:
        values = counts or _clear_counts()
        return pc_data.SceneStatistics(
            mean=0.34691,
            median=0.34626,
            minimum=-0.09384,
            maximum=0.88889,
            scl_counts={i: float(c) for i, c in enumerate(values)},
        )

    @pytest.mark.mocked
    def test_search_arguments(self, eodag: MagicMock, stats: MagicMock) -> None:
        self._run(eodag)
        kwargs = eodag.search_products.call_args.kwargs
        assert kwargs["provider"] == "planetary_computer"
        assert kwargs["collection"] == "S2_MSI_L2A"
        assert kwargs["cloud_cover_max"] == 80
        assert kwargs["limit"] == 51
        assert kwargs["start"] == date(2025, 4, 1)
        assert kwargs["end"] == date(2025, 10, 31)
        assert kwargs["geometry"].equals(shape(PARCEL))

    @pytest.mark.mocked
    def test_no_product_is_an_empty_series(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        result = self._run(eodag)
        assert result["scenes"] == []
        assert result["truncated"] is False
        assert result["skipped"] == {"cloudy": 0, "duplicate_date": 0, "failed": 0}
        stats.assert_not_called()

    @pytest.mark.mocked
    def test_clear_scene_entry(self, eodag: MagicMock, stats: MagicMock) -> None:
        eodag.search_products.return_value = [
            _product(PC_ITEM_ID, "2025-07-30T15:38:31.024000Z")
        ]
        stats.return_value = self._stats()

        result = self._run(eodag)

        _session, item_id, expression, feature = stats.call_args.args
        assert (item_id, expression) == (PC_ITEM_ID, CORRECTED_NDVI)
        assert json.loads(json.dumps(feature)) == {
            "type": "Feature",
            "properties": {},
            "geometry": PARCEL,
        }
        assert result["index"] == "ndvi"
        assert result["bbox"] == pytest.approx([-71.95, 45.40, -71.94, 45.407])
        [scene] = result["scenes"]
        assert scene == {
            "date": "2025-07-30",
            "datetime": "2025-07-30T15:38:31.024000Z",
            "item_id": PC_ITEM_ID,
            "processing_baseline": 5.11,
            "mean": 0.3469,
            "median": 0.3463,
            "min": -0.0938,
            "max": 0.8889,
            "unusable_pct": 0.0,
            "image_url": pc_data.image_url(PC_ITEM_ID, CORRECTED_NDVI, "ndvi"),
        }

    @pytest.mark.mocked
    def test_scenes_sorted_by_date(self, eodag: MagicMock, stats: MagicMock) -> None:
        eodag.search_products.return_value = [
            _product("S2B_late", "2025-09-10T15:40:00Z"),
            _product("S2C_early", "2025-05-02T15:40:00Z"),
        ]
        stats.return_value = self._stats()
        dates = [s["date"] for s in self._run(eodag)["scenes"]]
        assert dates == ["2025-05-02", "2025-09-10"]

    @pytest.mark.mocked
    def test_51_products_are_truncated_to_50(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            _product(f"S2_{i}", f"2025-{4 + i // 28:02d}-{1 + i % 28:02d}T15:00:00Z")
            for i in range(51)
        ]
        stats.return_value = self._stats()
        result = self._run(eodag)
        assert stats.call_count == 50
        assert result["truncated"] is True
        assert len(result["scenes"]) == 50

    @pytest.mark.mocked
    def test_cloudy_scene_dropped(self, eodag: MagicMock, stats: MagicMock) -> None:
        eodag.search_products.return_value = [
            _product("S2_cloudy", "2025-07-01T15:00:00Z")
        ]
        total = EXPECTED_PIXELS
        stats.return_value = self._stats(
            [0, 0, 0, 0.10 * total, 0, 0.75 * total, 0, 0, 0.15 * total, 0, 0, 0]
        )
        result = self._run(eodag)
        assert result["scenes"] == []
        assert result["skipped"]["cloudy"] == 1

    @pytest.mark.mocked
    def test_threshold_is_an_input(self, eodag: MagicMock, stats: MagicMock) -> None:
        eodag.search_products.return_value = [
            _product("S2_hazy", "2025-07-01T15:00:00Z")
        ]
        total = EXPECTED_PIXELS
        stats.return_value = self._stats(
            [0, 0, 0, 0, 0, 0.8 * total, 0, 0, 0.2 * total, 0, 0, 0]
        )
        result = self._run(eodag, max_cloud_pct=30)
        assert result["scenes"][0]["unusable_pct"] == 20.0

    @pytest.mark.mocked
    def test_half_covered_parcel_is_unusable(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            _product("S2_edge", "2025-07-01T15:00:00Z")
        ]
        stats.return_value = self._stats(_clear_counts(EXPECTED_PIXELS / 2))
        result = self._run(eodag)
        assert result["scenes"] == []
        assert result["skipped"]["cloudy"] == 1

    @pytest.mark.mocked
    def test_one_scene_per_date_keeps_the_clearest(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            _product("S2C_T18TYR", "2025-07-30T15:38:31Z"),
            _product("S2C_T19TCL", "2025-07-30T15:38:45Z"),
        ]
        total = EXPECTED_PIXELS
        hazy = self._stats([0, 0, 0, 0, 0, 0.95 * total, 0, 0, 0.05 * total] + [0] * 3)

        def by_item(
            _session: Any, item_id: str, _expr: str, _feature: Any
        ) -> pc_data.SceneStatistics:
            return hazy if item_id == "S2C_T18TYR" else self._stats()

        stats.side_effect = by_item
        result = self._run(eodag)
        assert [s["item_id"] for s in result["scenes"]] == ["S2C_T19TCL"]
        assert result["skipped"]["duplicate_date"] == 1

    @pytest.mark.mocked
    def test_one_failing_scene_is_skipped(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            _product(f"S2_{i}", f"2025-07-{1 + i:02d}T15:00:00Z") for i in range(20)
        ]

        def fail_one(
            _session: Any, item_id: str, _expr: str, _feature: Any
        ) -> pc_data.SceneStatistics:
            if item_id == "S2_7":
                raise pc_data.SceneStatisticsError("500")
            return self._stats()

        stats.side_effect = fail_one
        result = self._run(eodag)
        assert len(result["scenes"]) == 19
        assert result["skipped"]["failed"] == 1

    @pytest.mark.mocked
    def test_every_scene_failing_is_an_error(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            _product("S2_a", "2025-07-01T15:00:00Z"),
            _product("S2_b", "2025-07-06T15:00:00Z"),
        ]
        stats.side_effect = pc_data.SceneStatisticsError("500")
        with agri_i18n.use_locale("en"), pytest.raises(ProcessorExecuteError) as exc:
            self._run(eodag)
        assert str(exc.value) == (
            "Planetary Computer could not compute statistics for this parcel."
        )

    @pytest.mark.mocked
    def test_every_scene_failing_is_reported_in_french(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [_product("S2_a", "2025-07-01T15:00:00Z")]
        stats.side_effect = pc_data.SceneStatisticsError("500")
        with pytest.raises(ProcessorExecuteError) as exc:
            self._run(eodag)
        assert "Planetary Computer" in str(exc.value)
        assert "parcelle" in str(exc.value)

    @pytest.mark.mocked
    def test_search_failure_propagates(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.side_effect = ProcessorExecuteError(
            "Provider planetary_computer could not be searched."
        )
        with pytest.raises(ProcessorExecuteError, match="planetary_computer"):
            self._run(eodag)

    @pytest.mark.mocked
    def test_repeated_series_is_cached(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [_product("S2_a", "2025-07-01T15:00:00Z")]
        stats.return_value = self._stats()
        first = self._run(eodag)
        second = self._run(eodag)
        assert first == second
        assert eodag.search_products.call_count == 1
        assert stats.call_count == 1

    @pytest.mark.mocked
    def test_pre_offset_scene_uses_raw_expression(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            _product("S2A_2021", "2021-07-01T15:00:00Z", baseline="03.01")
        ]
        stats.return_value = self._stats()
        self._run(eodag, start_date="2021-04-01", end_date="2021-10-31")
        assert stats.call_args.args[2] == RAW_NDVI

    @pytest.mark.mocked
    def test_partial_series_is_not_cached(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            _product("S2_a", "2025-07-01T15:00:00Z"),
            _product("S2_b", "2025-07-06T15:00:00Z"),
        ]
        stats.side_effect = [
            pc_data.SceneStatisticsError("503"),
            self._stats(),
            self._stats(),
            self._stats(),
        ]
        assert self._run(eodag)["skipped"]["failed"] == 1
        assert self._run(eodag)["skipped"]["failed"] == 0
        assert eodag.search_products.call_count == 2

    @pytest.mark.mocked
    def test_product_without_datetime_counts_as_failed(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        broken = _product("S2_broken", "2025-07-01T15:00:00Z")
        del broken["properties"]["datetime"]
        eodag.search_products.return_value = [
            broken,
            _product("S2_ok", "2025-07-06T15:00:00Z"),
        ]
        stats.return_value = self._stats()
        result = self._run(eodag)
        assert [s["item_id"] for s in result["scenes"]] == ["S2_ok"]
        assert result["skipped"]["failed"] == 1
        assert stats.call_count == 1

    @pytest.mark.mocked
    def test_only_unparseable_products_is_an_error(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            {"type": "Feature", "id": "S2_x", "properties": {}}
        ]
        with pytest.raises(ProcessorExecuteError):
            self._run(eodag)

    @pytest.mark.mocked
    def test_naive_datetime_and_missing_baseline(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            _product("S2_naive", "2025-07-01T15:00:00", baseline=None)
        ]
        stats.return_value = self._stats()
        [scene] = self._run(eodag)["scenes"]
        assert scene["datetime"] == "2025-07-01T15:00:00Z"
        assert scene["processing_baseline"] is None
        assert stats.call_args.args[2] == CORRECTED_NDVI

    @pytest.mark.mocked
    def test_low_pixel_coverage_is_logged(
        self,
        eodag: MagicMock,
        stats: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        eodag.search_products.return_value = [
            _product("S2_coarse", "2025-07-01T15:00:00Z")
        ]
        stats.return_value = self._stats(_clear_counts(EXPECTED_PIXELS / 4))
        with caplog.at_level("WARNING", logger=series_module.__name__):
            self._run(eodag)
        assert "S2_coarse" in caplog.text
        assert "10 m grid" in caplog.text

    @pytest.mark.mocked
    def test_scene_past_the_deadline_counts_as_failed(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            _product("S2_slow", "2025-07-01T15:00:00Z"),
            _product("S2_fast", "2025-07-06T15:00:00Z"),
        ]
        release = threading.Event()

        def slow_one(
            _session: Any, item_id: str, _expr: str, _feature: Any
        ) -> pc_data.SceneStatistics:
            if item_id == "S2_slow":
                release.wait(timeout=5)
            return self._stats()

        stats.side_effect = slow_one
        try:
            with patch.object(series_module, "SERIES_DEADLINE_SECONDS", 0.2):
                result = self._run(eodag)
        finally:
            release.set()
        assert [s["item_id"] for s in result["scenes"]] == ["S2_fast"]
        assert result["skipped"]["failed"] == 1

    @pytest.mark.mocked
    def test_offset_datetime_is_converted_to_utc(
        self, eodag: MagicMock, stats: MagicMock
    ) -> None:
        eodag.search_products.return_value = [
            _product("S2_offset", "2025-07-01T23:30:00-02:00")
        ]
        stats.return_value = self._stats()
        [scene] = self._run(eodag)["scenes"]
        assert scene["date"] == "2025-07-02"
        assert scene["datetime"] == "2025-07-02T01:30:00Z"

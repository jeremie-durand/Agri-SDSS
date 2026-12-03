"""
Tests for the pavics-indicators backend: dataset registry, input model and chain.

Markers:
  @pytest.mark.unit    — pure Python logic, no I/O
  @pytest.mark.mocked  — the Finch client is replaced by a fake, nothing contacted
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest
from processes.finch_backend import chain as chain_module
from processes.finch_backend import datasets as datasets_module
from processes.finch_backend.chain import (
    PavicsIndicatorsBackend,
    choose_reduction,
    parse_indicator_csv,
)
from processes.finch_backend.client import (
    FinchGeoJSON,
    FinchReference,
    FinchStepResult,
)
from processes.finch_backend.datasets import (
    FinchDatasets,
    get_finch_datasets,
    load_finch_datasets,
)
from processes.finch_backend.models import PavicsIndicatorsInput
from processes.weather_backend import pavics_backend
from pydantic import ValidationError
from pygeoapi.process.base import ProcessorExecuteError

THREDDS: str = "https://pavics.ouranos.ca/twitcher/ows/proxy/thredds/dodsC"
FINCH_URL: str = "https://pavics.ouranos.ca/twitcher/ows/proxy/finch"
CMIP6_TAIESM1_SSP245: str = (
    f"{THREDDS}/datasets/simulations/bias_adjusted/cmip6/ouranos/ESPO-G/"
    "ESPO-G6-R2v1.0.0/day_ESPO-G6-R2_v1.0.0_CMIP6_ScenarioMIP_NAM_AS-RCEC_TaiESM1_"
    "ssp245_r1i1p1f1_19500101-21001231.ncml"
)
GDD_CSV: str = (
    "lat,lon,time,region,growing_degree_days\n"
    "45.4,-71.9,2020-01-01 00:00:00,0,2281.38961\n"
    "45.4,-71.9,2021-01-01 00:00:00,0,2390.1\n"
    "45.4,-71.9,2022-01-01 00:00:00,0,\n"
)
POINT: list[float] = [-71.9, 45.4]
FIELD_2HA: dict[str, Any] = {
    "type": "Polygon",
    "coordinates": [
        [
            [-71.9009, 45.39936],
            [-71.8991, 45.39936],
            [-71.8991, 45.40064],
            [-71.9009, 45.40064],
            [-71.9009, 45.39936],
        ]
    ],
}
FARM_30KM_BBOX: tuple[float, float, float, float] = (-72.1, 45.2, -71.7, 45.6)


class FakeFinch:
    """Stand-in for FinchClient that records every step."""

    url: str = FINCH_URL

    def __init__(self, csv_text: str = GDD_CSV) -> None:
        self.steps: list[tuple[str, dict[str, Any]]] = []
        self.csv_text = csv_text
        self.downloads: list[str] = []

    def new_deadline(self) -> float:
        return 540.0

    def run_step(
        self, process: str, inputs: dict[str, Any], deadline: float
    ) -> FinchStepResult:
        self.steps.append((process, inputs))
        n = len(self.steps)
        base = f"https://pavics.ouranos.ca/wpsoutputs/finch/job-{n}"
        return FinchStepResult(
            process,
            f"{base}.xml",
            {"output": f"{base}/out", "output_log": f"{base}/log"},
        )

    def download_csv(self, url: str, deadline: float) -> str:
        self.downloads.append(url)
        return self.csv_text


@pytest.fixture(autouse=True)
def clear_cache() -> None:
    chain_module._cache.clear()


@pytest.fixture
def finch() -> FakeFinch:
    return FakeFinch()


@pytest.fixture
def backend(finch: FakeFinch) -> PavicsIndicatorsBackend:
    return PavicsIndicatorsBackend(client=finch)  # type: ignore[arg-type]


def _inputs(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "location_type": "point",
        "point": POINT,
        "dataset": "era5_land",
        "indicator": "growing_degree_days",
        "start_date": "2020-01-01",
        "end_date": "2022-12-31",
    }
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# Dataset registry
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("key", "path"),
    [
        ("era5_land", "datasets/reanalyses/day_ERA5-Land_NAM.ncml"),
        ("rdrs_v2_1", "datasets/reanalyses/day_NAM_GovCan_CaSR_v21_1980-2018.ncml"),
        ("casr_v3_2", "datasets/reanalyses/day_NAM_GovCan_CaSR_v32_1968-2024.ncml"),
        (
            "nrcanmet_v2022",
            "datasets/gridded_obs/NRCAN/"
            "day_NAM_GovCan_NRCanMET-daily_v2022_1949-2020.ncml",
        ),
    ],
)
def test_dataset_resolves_to_public_opendap_url(key: str, path: str) -> None:
    assert get_finch_datasets().opendap_url(key) == f"{THREDDS}/{path}"


@pytest.mark.unit
def test_cmip6_url_uses_scenario_and_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLIMATE_PAVICS_TDS_BASE_URL", "http://internal-mirror")
    load_finch_datasets.cache_clear()

    url = get_finch_datasets().opendap_url(
        "cmip6_espo_g6_r2", scenario="ssp245", model="TaiESM1"
    )

    load_finch_datasets.cache_clear()
    assert url == CMIP6_TAIESM1_SSP245


@pytest.mark.unit
def test_cmip6_model_without_the_scenario_is_rejected() -> None:
    with pytest.raises(ProcessorExecuteError, match="NESM3"):
        get_finch_datasets().opendap_url(
            "cmip6_espo_g6_r2", scenario="ssp370", model="NESM3"
        )


@pytest.mark.unit
def test_every_dataset_has_a_positive_cell_size_and_a_period() -> None:
    datasets = get_finch_datasets().datasets

    assert set(datasets) == {
        "era5_land",
        "rdrs_v2_1",
        "casr_v3_2",
        "nrcanmet_v2022",
        "cmip6_espo_g6_r2",
    }
    for dataset in datasets.values():
        assert dataset.cell_size_deg > 0
        assert dataset.start < dataset.end
    assert datasets["nrcanmet_v2022"].variables == {"tasmin", "tasmax", "pr"}
    assert datasets["rdrs_v2_1"].end.isoformat() == "2018-12-31"


@pytest.mark.unit
def test_unknown_registry_is_refused() -> None:
    config = {
        "thredds_base": "https://pavics.ouranos.ca/twitcher/ows/proxy/thredds",
        "datasets": {
            "x": {
                "title": "X",
                "registry": "other",
                "variables": ["tas"],
                "cell_size_deg": 0.1,
            }
        },
    }

    with pytest.raises(ValueError, match="unknown registry"):
        FinchDatasets(config, {}, {})


# ---------------------------------------------------------------------------
# Input model (French by default)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_unknown_indicator_rejected() -> None:
    with pytest.raises(ValidationError) as exc:
        PavicsIndicatorsInput(**_inputs(indicator="humidex"))

    assert exc.value.errors()[0]["loc"] == ("indicator",)


@pytest.mark.unit
def test_cmip6_without_scenario_rejected_in_french() -> None:
    with pytest.raises(ValidationError) as exc:
        PavicsIndicatorsInput(**_inputs(dataset="cmip6_espo_g6_r2", model="TaiESM1"))

    assert "sont requis pour le jeu de données cmip6_espo_g6_r2" in str(exc.value)


@pytest.mark.unit
def test_reversed_dates_rejected_in_french() -> None:
    with pytest.raises(ValidationError) as exc:
        PavicsIndicatorsInput(**_inputs(start_date="2022-01-01", end_date="2021-01-01"))

    assert "doit être <=" in str(exc.value)


@pytest.mark.unit
def test_period_outside_rdrs_rejected_with_its_range() -> None:
    with pytest.raises(ValidationError) as exc:
        PavicsIndicatorsInput(
            **_inputs(
                dataset="rdrs_v2_1", start_date="2020-01-01", end_date="2021-12-31"
            )
        )

    assert (
        "La période doit être comprise dans l’étendue de rdrs_v2_1, "
        "1980-01-01 à 2018-12-31."
    ) in str(exc.value)


@pytest.mark.unit
def test_thresh_refused_for_an_indicator_without_one() -> None:
    with pytest.raises(ValidationError) as exc:
        PavicsIndicatorsInput(**_inputs(indicator="prcptot", thresh=1.0))

    assert "L’indicateur prcptot n’accepte pas de « thresh »." in str(exc.value)


@pytest.mark.unit
def test_freq_refused_for_corn_heat_units() -> None:
    with pytest.raises(ValidationError) as exc:
        PavicsIndicatorsInput(**_inputs(indicator="corn_heat_units", freq="MS"))

    assert "L’indicateur corn_heat_units n’accepte pas de « freq »." in str(exc.value)


@pytest.mark.unit
def test_scenario_and_model_dropped_outside_cmip6() -> None:
    validated = PavicsIndicatorsInput(**_inputs(scenario="ssp245", model="TaiESM1"))

    assert validated.scenario is None
    assert validated.model is None


# ---------------------------------------------------------------------------
# Reduction choice
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_sub_cell_box_reduces_to_its_centre() -> None:
    dataset = get_finch_datasets().get("era5_land")

    reduction = choose_reduction((-71.95, 45.35, -71.9, 45.4), dataset)

    assert reduction.method == "gridpoint"
    assert reduction.lon == pytest.approx(-71.925)
    assert reduction.lat == pytest.approx(45.375)


@pytest.mark.unit
def test_box_larger_than_a_cell_is_averaged() -> None:
    dataset = get_finch_datasets().get("era5_land")

    reduction = choose_reduction(FARM_30KM_BBOX, dataset)

    assert reduction.method == "bbox_average"
    assert reduction.bbox == FARM_30KM_BBOX


@pytest.mark.unit
def test_rotated_grid_scales_longitude_extent_by_latitude() -> None:
    rotated = get_finch_datasets().get("casr_v3_2")
    regular = get_finch_datasets().get("nrcanmet_v2022")
    box = (-71.95, 45.4, -71.85, 45.45)

    assert choose_reduction(box, rotated).method == "gridpoint"
    assert choose_reduction(box, regular).method == "bbox_average"


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_csv_gives_one_value_per_period_with_nan_as_null() -> None:
    assert parse_indicator_csv(GDD_CSV, "growing_degree_days") == [
        {"period_start": "2020-01-01", "value": 2281.3896},
        {"period_start": "2021-01-01", "value": 2390.1},
        {"period_start": "2022-01-01", "value": None},
    ]


@pytest.mark.unit
def test_csv_value_column_found_by_indicator_name_next_to_extra_columns() -> None:
    csv_text = (
        "geom,time,lat,lon,name,growing_degree_days\n"
        "0,2020-01-01,45.4,-71.9,field,1500.5\n"
    )

    assert parse_indicator_csv(csv_text, "growing_degree_days") == [
        {"period_start": "2020-01-01", "value": 1500.5}
    ]


@pytest.mark.unit
def test_csv_value_column_found_by_elimination_on_a_rotated_grid() -> None:
    csv_text = "rlat,rlon,rotated_pole,crs,geom,time,chu\n1,2,0,0,0,2050-05-01,12.25\n"

    assert parse_indicator_csv(csv_text, "corn_heat_units") == [
        {"period_start": "2050-05-01", "value": 12.25}
    ]


@pytest.mark.unit
def test_csv_without_a_single_value_column_is_refused() -> None:
    with pytest.raises(ProcessorExecuteError) as exc:
        parse_indicator_csv("lat,lon,time,a,b\n45,-71,2020-01-01,1,2\n", "frost_days")

    assert str(exc.value) == "Le résultat de l’indicateur PAVICS n’a pas pu être lu."


# ---------------------------------------------------------------------------
# Chain
# ---------------------------------------------------------------------------


@pytest.mark.mocked
def test_point_on_era5_land_runs_without_tg(
    backend: PavicsIndicatorsBackend, finch: FakeFinch
) -> None:
    validated = PavicsIndicatorsInput(**_inputs())
    point = {"type": "Point", "coordinates": POINT}

    feature = backend.compute(validated, (*POINT, *POINT), point)

    assert [process for process, _ in finch.steps] == [
        "subset_gridpoint",
        "growing_degree_days",
    ]
    subset = finch.steps[0][1]
    assert subset["resource"] == FinchReference(
        f"{THREDDS}/datasets/reanalyses/day_ERA5-Land_NAM.ncml"
    )
    assert (subset["lon"], subset["lat"], subset["variable"]) == (
        "-71.9",
        "45.4",
        "tas",
    )
    indicator = finch.steps[1][1]
    assert indicator["tas"] == FinchReference(
        "https://pavics.ouranos.ca/wpsoutputs/finch/job-1/out"
    )
    assert indicator["output_format"] == "csv"
    assert indicator["check_missing"] == "skip"
    assert "thresh" not in indicator
    properties = feature["properties"]
    assert feature["geometry"] == point
    assert properties["units"] == "K days"
    assert properties["reduction"] == "gridpoint"
    assert properties["parameters"]["freq"] == "YS"
    assert [v["period_start"] for v in properties["values"]] == [
        "2020-01-01",
        "2021-01-01",
        "2022-01-01",
    ]
    assert finch.downloads == ["https://pavics.ouranos.ca/wpsoutputs/finch/job-2/out"]


@pytest.mark.mocked
def test_large_box_on_nrcanmet_averages_the_box_and_derives_tas(
    backend: PavicsIndicatorsBackend, finch: FakeFinch
) -> None:
    validated = PavicsIndicatorsInput(
        **_inputs(
            location_type="bbox",
            point=None,
            bbox=list(FARM_30KM_BBOX),
            dataset="nrcanmet_v2022",
            start_date="2015-01-01",
            end_date="2016-12-31",
            thresh=5,
        )
    )

    feature = backend.compute(validated, FARM_30KM_BBOX, {"type": "Polygon"})

    assert [process for process, _ in finch.steps] == [
        "average_polygon",
        "average_polygon",
        "tg",
        "growing_degree_days",
    ]
    assert [inputs["variable"] for _, inputs in finch.steps[:2]] == [
        "tasmin",
        "tasmax",
    ]
    shape = finch.steps[0][1]["shape"]
    assert isinstance(shape, FinchGeoJSON)
    assert shape.data["features"][0]["geometry"]["coordinates"] == [
        [[-72.1, 45.2], [-71.7, 45.2], [-71.7, 45.6], [-72.1, 45.6], [-72.1, 45.2]]
    ]
    assert finch.steps[2][1] == {
        "tasmin": FinchReference(
            "https://pavics.ouranos.ca/wpsoutputs/finch/job-1/out"
        ),
        "tasmax": FinchReference(
            "https://pavics.ouranos.ca/wpsoutputs/finch/job-2/out"
        ),
    }
    assert finch.steps[3][1]["tas"] == FinchReference(
        "https://pavics.ouranos.ca/wpsoutputs/finch/job-3/out"
    )
    assert finch.steps[3][1]["thresh"] == "5.0 degC"
    assert feature["properties"]["reduction"] == "bbox_average"


@pytest.mark.mocked
def test_two_hectare_field_calls_subset_gridpoint_and_never_sends_its_outline(
    backend: PavicsIndicatorsBackend, finch: FakeFinch
) -> None:
    validated = PavicsIndicatorsInput(
        **_inputs(location_type="polygon", point=None, polygon=FIELD_2HA)
    )
    bbox = (-71.9009, 45.39936, -71.8991, 45.40064)

    feature = backend.compute(validated, bbox, FIELD_2HA)

    processes = [process for process, _ in finch.steps]
    assert "average_polygon" not in processes
    assert processes[0] == "subset_gridpoint"
    assert float(finch.steps[0][1]["lon"]) == pytest.approx(-71.9)
    assert float(finch.steps[0][1]["lat"]) == pytest.approx(45.4)
    sent = json.dumps(
        [
            {k: getattr(v, "data", getattr(v, "href", v)) for k, v in inputs.items()}
            for _, inputs in finch.steps
        ]
    )
    assert "45.39936" not in sent
    assert feature["geometry"] == FIELD_2HA


@pytest.mark.mocked
def test_provenance_lists_every_step_in_order(
    backend: PavicsIndicatorsBackend,
) -> None:
    validated = PavicsIndicatorsInput(
        **_inputs(
            dataset="cmip6_espo_g6_r2",
            scenario="ssp245",
            model="TaiESM1",
            indicator="corn_heat_units",
            start_date="2050-01-01",
            end_date="2050-12-31",
        )
    )

    feature = backend.compute(validated, (*POINT, *POINT), {"type": "Point"})

    provenance = feature["properties"]["provenance"]
    assert provenance["finch_url"] == FINCH_URL
    assert [step["process"] for step in provenance["steps"]] == [
        "subset_gridpoint",
        "subset_gridpoint",
        "corn_heat_units",
    ]
    assert provenance["steps"][0] == {
        "process": "subset_gridpoint",
        "status_url": "https://pavics.ouranos.ca/wpsoutputs/finch/job-1.xml",
        "outputs": {
            "output": "https://pavics.ouranos.ca/wpsoutputs/finch/job-1/out",
            "output_log": "https://pavics.ouranos.ca/wpsoutputs/finch/job-1/log",
        },
    }
    assert feature["properties"]["parameters"]["freq"] is None
    assert feature["properties"]["parameters"]["model"] == "TaiESM1"


@pytest.mark.mocked
def test_cmip6_reduction_reads_the_model_file(
    backend: PavicsIndicatorsBackend, finch: FakeFinch
) -> None:
    validated = PavicsIndicatorsInput(
        **_inputs(
            dataset="cmip6_espo_g6_r2",
            scenario="ssp245",
            model="TaiESM1",
            indicator="frost_days",
            start_date="2050-01-01",
            end_date="2050-12-31",
        )
    )

    backend.compute(validated, (*POINT, *POINT), {"type": "Point"})

    assert finch.steps[0][1]["resource"] == FinchReference(CMIP6_TAIESM1_SSP245)


@pytest.mark.mocked
def test_cache_hit_makes_no_remote_call_and_keeps_provenance(
    backend: PavicsIndicatorsBackend, finch: FakeFinch
) -> None:
    validated = PavicsIndicatorsInput(**_inputs())
    first = backend.compute(validated, (*POINT, *POINT), {"type": "Point"})
    calls = len(finch.steps)

    second = backend.compute(validated, (*POINT, *POINT), {"type": "Point"})

    assert len(finch.steps) == calls
    assert second["properties"]["provenance"] == first["properties"]["provenance"]


@pytest.mark.mocked
def test_failed_step_is_not_cached(backend: PavicsIndicatorsBackend) -> None:
    validated = PavicsIndicatorsInput(**_inputs())
    error = ProcessorExecuteError("Finch failed")

    def fail(*args: Any) -> FinchStepResult:
        raise error

    backend.client.run_step = fail  # type: ignore[method-assign]
    with pytest.raises(ProcessorExecuteError):
        backend.compute(validated, (*POINT, *POINT), {"type": "Point"})

    assert (
        chain_module._cache.get(
            chain_module._cache_key(
                validated,
                choose_reduction((*POINT, *POINT), backend.datasets.get("era5_land")),
            )
        )
        is None
    )


LARGE_FIELD: dict[str, Any] = {
    "type": "Polygon",
    "coordinates": [
        [
            [-72.13, 45.21],
            [-71.71, 45.24],
            [-71.77, 45.58],
            [-71.95, 45.47],
            [-72.08, 45.61],
            [-72.13, 45.21],
        ]
    ],
}


@pytest.mark.mocked
def test_large_polygon_on_nrcanmet_sends_only_its_bbox_rectangle(
    backend: PavicsIndicatorsBackend, finch: FakeFinch
) -> None:
    validated = PavicsIndicatorsInput(
        **_inputs(
            location_type="polygon",
            point=None,
            polygon=LARGE_FIELD,
            dataset="nrcanmet_v2022",
            start_date="2015-01-01",
            end_date="2016-12-31",
        )
    )
    bbox = (-72.13, 45.21, -71.71, 45.61)

    feature = backend.compute(validated, bbox, LARGE_FIELD)

    assert [process for process, _ in finch.steps] == [
        "average_polygon",
        "average_polygon",
        "tg",
        "growing_degree_days",
    ]
    for _, inputs in finch.steps[:2]:
        assert inputs["shape"].data["features"][0]["geometry"]["coordinates"] == [
            [
                [-72.13, 45.21],
                [-71.71, 45.21],
                [-71.71, 45.61],
                [-72.13, 45.61],
                [-72.13, 45.21],
            ]
        ]
    sent = json.dumps(
        [
            {k: getattr(v, "data", getattr(v, "href", v)) for k, v in inputs.items()}
            for _, inputs in finch.steps
        ]
    )
    for lon, lat in LARGE_FIELD["coordinates"][0][1:-1]:
        assert f"[{lon}, {lat}]" not in sent
    assert feature["geometry"] == LARGE_FIELD
    assert feature["properties"]["reduction"] == "bbox_average"


@pytest.mark.unit
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_non_finite_thresh_rejected(value: float) -> None:
    with pytest.raises(ValidationError):
        PavicsIndicatorsInput(**_inputs(thresh=value))


class _FakeDate(date):
    current: date = date(2026, 12, 3)

    @classmethod
    def today(cls) -> date:
        return cls.current


@pytest.mark.unit
def test_era5_land_rolling_end_follows_the_current_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(datasets_module, "date", _FakeDate)
    monkeypatch.setattr(pavics_backend, "date", _FakeDate)
    load_finch_datasets.cache_clear()

    _FakeDate.current = date(2026, 12, 3)
    first_end = get_finch_datasets().get("era5_land").end
    _FakeDate.current = date(2027, 4, 15)
    later_end = get_finch_datasets().get("era5_land").end

    load_finch_datasets.cache_clear()
    assert first_end == date(2026, 9, 4)
    assert later_end == date(2027, 1, 15)

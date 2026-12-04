"""
OGC API Processes metadata for the pavics-indicators process.
"""

from typing import Any

from .climate_backend.models import CMIPModel
from .finch_backend.models import INDICATORS

DATASETS: list[str] = [
    "era5_land",
    "rdrs_v2_1",
    "casr_v3_2",
    "nrcanmet_v2022",
    "cmip6_espo_g6_r2",
]

PROCESS_METADATA: dict[str, Any] = {
    "version": "1.0.0",
    "id": "pavics-indicators",
    "title": {
        "en": "Agro-Climate Indicators Computed by Finch on PAVICS",
        "fr": "Indicateurs agroclimatiques calculés par Finch sur PAVICS",
    },
    "description": {
        "en": (
            "Experimental: not yet validated against a live Finch run. "
            "Computes an agro-climate indicator (xclim, run by the Finch service of "
            "PAVICS/Ouranos next to the THREDDS data) for a location, dataset and "
            "period, and returns one value per period with the units and the "
            "provenance of every remote step (Finch process, status document and "
            "outputs; Finch removes these documents within about two days). A "
            "point uses its grid cell; an area uses the average over its bounding "
            "box, or the cell at the box centre when the box is smaller than one "
            "grid cell. Only points and bounding boxes are sent to PAVICS, never "
            "a field outline. A period only partly covered by the request is "
            "computed on the requested days. corn_heat_units returns daily "
            "values; the other indicators one value per freq period (YS yearly by "
            "default, MS monthly). Values follow xclim and can differ from "
            "climate-indicators. A run takes from tens of seconds to minutes: use "
            "async execution (Prefer: respond-async)."
        ),
        "fr": (
            "Expérimental : pas encore validé par une exécution réelle sur Finch. "
            "Calcule un indicateur agroclimatique (xclim, exécuté par le service "
            "Finch de PAVICS/Ouranos à côté des données THREDDS) pour un lieu, un "
            "jeu de données et une période, et retourne une valeur par période "
            "avec les unités et la provenance de chaque étape distante (processus "
            "Finch, document d’état et sorties ; Finch supprime ces documents en "
            "environ deux jours). Un point utilise sa cellule de grille ; une zone "
            "utilise la moyenne sur son rectangle englobant, ou la cellule au "
            "centre de ce rectangle lorsqu’il est plus petit qu’une cellule. Seuls "
            "des points et des rectangles englobants sont envoyés à PAVICS, jamais "
            "le contour d’un champ. Une période couverte en partie par la requête "
            "est calculée sur les jours demandés. corn_heat_units retourne des "
            "valeurs quotidiennes ; les autres indicateurs une valeur par période "
            "freq (YS annuelle par défaut, MS mensuelle). Les valeurs suivent xclim "
            "et peuvent différer de climate-indicators. Une exécution dure de "
            "quelques dizaines de secondes à quelques minutes : utilisez "
            "l’exécution asynchrone (Prefer: respond-async)."
        ),
    },
    "keywords": [
        "climate indicators",
        "agroclimate",
        "xclim",
        "Finch",
        "PAVICS",
        "Ouranos",
    ],
    "links": [
        {
            "type": "text/html",
            "rel": "about",
            "title": "Finch documentation",
            "href": "https://pavics-sdi.readthedocs.io/projects/finch/en/latest/",
        }
    ],
    "jobControlOptions": ["sync-execute", "async-execute"],
    "outputTransmission": ["value"],
    "inputs": {
        "location_type": {
            "title": "Location type",
            "description": "Type of location: farm_id, point, bbox, or polygon.",
            "schema": {
                "type": "string",
                "enum": ["farm_id", "point", "bbox", "polygon"],
            },
        },
        "farm_id": {
            "title": "Farm ID",
            "description": (
                "Database farm identifier (required when location_type is farm_id)."
            ),
            "schema": {"type": "string"},
            "minOccurs": 0,
        },
        "point": {
            "title": "Point",
            "description": (
                "[lon, lat] in EPSG:4326 (required when location_type is point)."
            ),
            "schema": {
                "type": "array",
                "items": {"type": "number"},
                "minItems": 2,
                "maxItems": 2,
            },
            "minOccurs": 0,
        },
        "bbox": {
            "title": "Bounding box",
            "description": (
                "[minx, miny, maxx, maxy] in EPSG:4326 "
                "(required when location_type is bbox)."
            ),
            "schema": {
                "type": "array",
                "items": {"type": "number"},
                "minItems": 4,
                "maxItems": 4,
            },
            "minOccurs": 0,
        },
        "polygon": {
            "title": "Polygon",
            "description": (
                "GeoJSON Polygon geometry (required when location_type is polygon). "
                "Only its bounding box is sent to PAVICS."
            ),
            "schema": {"type": "object"},
            "minOccurs": 0,
        },
        "dataset": {
            "title": "Dataset",
            "description": (
                "era5_land (1950–about 3 months ago), rdrs_v2_1 (CaSR v2.1, "
                "1980–2018), casr_v3_2 (1968–2024), nrcanmet_v2022 (1949–2020), "
                "cmip6_espo_g6_r2 (projections 1950–2100, needs scenario and model)."
            ),
            "schema": {"type": "string", "enum": DATASETS},
        },
        "indicator": {
            "title": "Indicator",
            "description": "xclim indicator computed by Finch.",
            "schema": {"type": "string", "enum": list(INDICATORS)},
        },
        "start_date": {
            "title": "Start date",
            "description": "Start of the period (YYYY-MM-DD, inclusive).",
            "schema": {"type": "string", "format": "date"},
        },
        "end_date": {
            "title": "End date",
            "description": "End of the period (YYYY-MM-DD, inclusive).",
            "schema": {"type": "string", "format": "date"},
        },
        "scenario": {
            "title": "Emissions scenario",
            "description": "CMIP6 scenario (required for cmip6_espo_g6_r2).",
            "schema": {"type": "string", "enum": ["ssp245", "ssp370", "ssp585"]},
            "minOccurs": 0,
        },
        "model": {
            "title": "CMIP6 model",
            "description": "CMIP6 model (required for cmip6_espo_g6_r2).",
            "schema": {"type": "string", "enum": [m.value for m in CMIPModel]},
            "minOccurs": 0,
        },
        "thresh": {
            "title": "Threshold",
            "description": (
                "Indicator threshold: degC for the temperature indicators, mm/day "
                "for wetdays. Not accepted by corn_heat_units and prcptot. Finch's "
                "default applies when omitted."
            ),
            "schema": {"type": "number"},
            "minOccurs": 0,
        },
        "freq": {
            "title": "Period",
            "description": (
                "YS (yearly, default) or MS (monthly). Not accepted by "
                "corn_heat_units."
            ),
            "schema": {"type": "string", "enum": ["YS", "MS"]},
            "minOccurs": 0,
        },
    },
    "outputs": {
        "result": {
            "title": "Indicator values",
            "description": (
                "GeoJSON Feature: the requested location, with the dataset, "
                "indicator, parameters, units, one value per period "
                "(period_start, value) and the provenance of the Finch steps."
            ),
            "schema": {"type": "object", "contentMediaType": "application/geo+json"},
        }
    },
    "example": {
        "inputs": {
            "location_type": "point",
            "point": [-71.9, 45.4],
            "dataset": "era5_land",
            "indicator": "growing_degree_days",
            "start_date": "2020-01-01",
            "end_date": "2022-12-31",
        }
    },
}

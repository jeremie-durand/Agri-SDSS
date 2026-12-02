"""
OGC API Processes metadata for the vegetation-indices process.
"""

from typing import Any

PROCESS_METADATA: dict[str, Any] = {
    "version": "1.0.0",
    "id": "vegetation-indices",
    "title": {
        "en": "Parcel Vegetation Index Series (Sentinel-2, Planetary Computer)",
        "fr": "Série d’indice de végétation d’une parcelle (Sentinel-2, Planetary "
        "Computer)",
    },
    "description": {
        "en": (
            "Computes a vegetation index (NDVI) over one parcel for each clear "
            "Sentinel-2 L2A scene in a date range. Scenes are found on Microsoft "
            "Planetary Computer through EODAG, and the statistics are computed by "
            "the Planetary Computer data API: Agri-SDSS downloads no imagery. A "
            "scene is kept when at most max_cloud_pct % of the parcel's pixels are "
            "no data, saturated, cloud, cloud shadow, cirrus or snow (scene "
            "classification), and one scene is kept per date. Each scene carries "
            "the mean, median, minimum and maximum of the index, and an image_url "
            "to which the parcel can be POSTed as a GeoJSON Feature to get the "
            "parcel-clipped index PNG. Processing baseline 04.00 and later scenes "
            "are corrected for the 1000 DN reflectance offset. At most 50 scenes "
            "are processed per request. Only BDPPAD parcels are accepted: the polygon "
            "must match one parcel of a BDPPAD collection, and the stored parcel "
            "outline is used in its place."
        ),
        "fr": (
            "Calcule un indice de végétation (NDVI) sur une parcelle pour chaque "
            "scène Sentinel-2 L2A dégagée d’une période. Les scènes sont trouvées "
            "sur Microsoft Planetary Computer par EODAG et les statistiques sont "
            "calculées par l’API de données de Planetary Computer : Agri-SDSS ne "
            "télécharge aucune image. Une scène est retenue lorsqu’au plus "
            "max_cloud_pct % des pixels de la parcelle sont sans donnée, saturés, "
            "nuageux, dans l’ombre d’un nuage, sous des cirrus ou enneigés "
            "(classification de scène), et une seule scène est retenue par date. "
            "Chaque scène porte la moyenne, la médiane, le minimum et le maximum "
            "de l’indice, et une image_url à laquelle la parcelle peut être "
            "envoyée (POST d’une Feature GeoJSON) pour obtenir l’image PNG de "
            "l’indice découpée à la parcelle. Les scènes de version de traitement "
            "04.00 et plus sont corrigées du décalage de réflectance de 1000. Au "
            "plus 50 scènes sont traitées par requête. Seules les parcelles BDPPAD "
            "sont acceptées : le polygone doit correspondre à une parcelle d’une "
            "collection BDPPAD, dont le contour enregistré est utilisé à sa place."
        ),
    },
    "keywords": [
        "NDVI",
        "vegetation index",
        "Sentinel-2",
        "Planetary Computer",
        "parcel",
    ],
    "links": [
        {
            "type": "text/html",
            "rel": "about",
            "title": "Planetary Computer data API",
            "href": "https://planetarycomputer.microsoft.com/api/data/v1/docs",
        }
    ],
    "jobControlOptions": ["sync-execute", "async-execute"],
    "outputTransmission": ["value"],
    "inputs": {
        "polygon": {
            "title": "Parcel polygon",
            "description": (
                "Outline of one BDPPAD parcel, as a GeoJSON Polygon or "
                "MultiPolygon in EPSG:4326, at most 10 km². Any other polygon "
                "is refused, and the stored parcel outline is what is sent to "
                "Microsoft Planetary Computer."
            ),
            "schema": {"type": "object"},
        },
        "start_date": {
            "title": "Start date",
            "description": "Start of the acquisition range (YYYY-MM-DD, inclusive).",
            "schema": {"type": "string", "format": "date"},
        },
        "end_date": {
            "title": "End date",
            "description": (
                "End of the acquisition range (YYYY-MM-DD, inclusive), at most "
                "366 days after start_date."
            ),
            "schema": {"type": "string", "format": "date"},
        },
        "index": {
            "title": "Index",
            "description": "Vegetation index to compute.",
            "schema": {"type": "string", "enum": ["ndvi"], "default": "ndvi"},
            "minOccurs": 0,
        },
        "max_cloud_pct": {
            "title": "Maximum unusable share",
            "description": (
                "Drop scenes where more than this percentage of the parcel's "
                "pixels are no data, saturated, cloud, cloud shadow, cirrus or "
                "snow (default 10)."
            ),
            "schema": {"type": "number", "minimum": 0, "maximum": 100, "default": 10},
            "minOccurs": 0,
        },
    },
    "outputs": {
        "result": {
            "title": "Vegetation index series",
            "description": (
                "JSON object with index, start_date, end_date, max_cloud_pct, bbox "
                "(parcel bounds, [minx, miny, maxx, maxy]), truncated, skipped "
                "(cloudy, duplicate_date, failed counts) and scenes, sorted by "
                "date. Each scene has date, datetime, item_id, "
                "processing_baseline, mean, median, min, max, unusable_pct and "
                "image_url."
            ),
            "schema": {"type": "object", "contentMediaType": "application/json"},
        }
    },
    "example": {
        "inputs": {
            "polygon": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [-72.75064, 45.801108],
                        [-72.753289, 45.799216],
                        [-72.753851, 45.799566],
                        [-72.751144, 45.801491],
                        [-72.75064, 45.801108],
                    ]
                ],
            },
            "start_date": "2025-04-01",
            "end_date": "2025-10-31",
            "index": "ndvi",
            "max_cloud_pct": 10,
        }
    },
}

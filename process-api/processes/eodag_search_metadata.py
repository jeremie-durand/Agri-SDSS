"""
OGC API Processes metadata for the eodag-search process.
"""

from typing import Any

PROCESS_METADATA: dict[str, Any] = {
    "version": "1.0.0",
    "id": "eodag-search",
    "title": {
        "en": "Earth Observation Product Search (EODAG)",
        "fr": "Recherche de produits d’observation de la Terre (EODAG)",
    },
    "description": {
        "en": (
            "Searches Earth observation products (Sentinel, Landsat and any other "
            "EODAG collection) over an area and date range on one public provider: "
            "Microsoft Planetary Computer (default), Copernicus Data Space or "
            "Earth Search. Returns a GeoJSON FeatureCollection with one Feature per "
            "product (footprint, date, cloud cover, quicklook, download and STAC "
            "links when available). Planetary Computer Sentinel-2 L2A products also "
            "carry an NDVI TileJSON link rendered by the Planetary Computer data "
            "API; nothing is downloaded or computed by Agri-SDSS. A polygon or "
            "farm_id outline must match a BDPPAD parcel, which is searched in its "
            "place; point and bbox locations are sent as given."
        ),
        "fr": (
            "Recherche des produits d’observation de la Terre (Sentinel, Landsat et "
            "toute autre collection EODAG) sur une zone et une période auprès d’un "
            "fournisseur public : Microsoft Planetary Computer (par défaut), "
            "Copernicus Data Space ou Earth Search. Retourne une FeatureCollection "
            "GeoJSON avec une entité par produit (emprise, date, couverture "
            "nuageuse, aperçu, liens de téléchargement et STAC lorsque disponibles). "
            "Les produits Sentinel-2 L2A de Planetary Computer incluent aussi un "
            "lien TileJSON NDVI calculé par l’API de données de Planetary Computer; "
            "Agri-SDSS ne télécharge ni ne calcule aucune image. Un contour "
            "polygon ou farm_id doit correspondre à une parcelle BDPPAD, qui est "
            "recherchée à sa place; les emplacements point et bbox sont envoyés "
            "tels quels."
        ),
    },
    "keywords": [
        "EODAG",
        "earth observation",
        "Sentinel-2",
        "NDVI",
        "Planetary Computer",
        "Copernicus",
    ],
    "links": [
        {
            "type": "text/html",
            "rel": "about",
            "title": "EODAG providers",
            "href": "https://eodag.readthedocs.io/en/stable/providers.html",
        }
    ],
    "jobControlOptions": ["sync-execute", "async-execute"],
    "outputTransmission": ["value"],
    "inputs": {
        "location_type": {
            "title": "Location type",
            "description": "Type of spatial filter: farm_id, point, bbox, or polygon.",
            "schema": {
                "type": "string",
                "enum": ["farm_id", "point", "bbox", "polygon"],
            },
        },
        "farm_id": {
            "title": "Farm ID",
            "description": (
                "Database farm identifier (required when location_type is farm_id). "
                "The farm outline must match a BDPPAD parcel, which is searched "
                "in its place."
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
                "It must match a BDPPAD parcel, which is searched in its place; "
                "any other outline is refused."
            ),
            "schema": {"type": "object"},
            "minOccurs": 0,
        },
        "provider": {
            "title": "Provider",
            "description": (
                "EODAG provider to search. Only providers whose search needs no "
                "account are allowed. NDVI links are only added for "
                "planetary_computer."
            ),
            "schema": {
                "type": "string",
                "enum": ["planetary_computer", "cop_dataspace", "earth_search"],
                "default": "planetary_computer",
            },
            "minOccurs": 0,
        },
        "collection": {
            "title": "Collection",
            "description": (
                "EODAG collection id, e.g. S2_MSI_L2A, S2_MSI_L1C, S1_SAR_GRD, "
                "LANDSAT_C2L2. Not every provider offers every collection."
            ),
            "schema": {
                "type": "string",
                "pattern": "^[A-Za-z0-9_.-]{1,64}$",
                "default": "S2_MSI_L2A",
            },
            "minOccurs": 0,
        },
        "start_date": {
            "title": "Start date",
            "description": "Start of the acquisition range (YYYY-MM-DD, inclusive).",
            "schema": {"type": "string", "format": "date"},
        },
        "end_date": {
            "title": "End date",
            "description": "End of the acquisition range (YYYY-MM-DD, inclusive).",
            "schema": {"type": "string", "format": "date"},
        },
        "cloud_cover_max": {
            "title": "Maximum cloud cover",
            "description": "Drop products with a cloud cover above this percentage.",
            "schema": {"type": "number", "minimum": 0, "maximum": 100},
            "minOccurs": 0,
        },
        "limit": {
            "title": "Product limit",
            "description": "Maximum number of products to return (1–50, default 10).",
            "schema": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "default": 10,
            },
            "minOccurs": 0,
        },
    },
    "outputs": {
        "result": {
            "title": "Products FeatureCollection",
            "description": (
                "GeoJSON FeatureCollection. Each Feature is one product: its "
                "footprint as geometry, and the properties provider, collection, "
                "datetime and cloud_cover, plus quicklook, download_link, "
                "stac_item and ndvi_tilejson when available."
            ),
            "schema": {"type": "object", "contentMediaType": "application/geo+json"},
        }
    },
    "example": {
        "inputs": {
            "location_type": "bbox",
            "bbox": [-72.1, 45.3, -72.0, 45.4],
            "provider": "planetary_computer",
            "collection": "S2_MSI_L2A",
            "start_date": "2025-07-01",
            "end_date": "2025-07-31",
            "cloud_cover_max": 20,
            "limit": 5,
        }
    },
}

// Must match rolling_lag_days of era5_land in process-api/config/weather_datasets.yaml:
// pavics-indicators rejects an end date later than today minus this lag.
export const ERA5_LAND_LAG_DAYS = 90;
export const GDD_BASE_DEGC = 5;
// Annual base-5 totals on Quebec farmland fall well inside this band. A Finch
// value outside it means its result was misread: kelvin taken as °C, or a
// single month or partial period taken as the year.
export const GDD_PLAUSIBLE_MIN = 500;
export const GDD_PLAUSIBLE_MAX = 4000;

export class ImplausibleGddError extends Error {
    constructor(value) {
        super("implausible Finch growing degree days: " + value);
        this.name = "ImplausibleGddError";
        this.value = value;
    }
}

export function gddYear(today) {
    const lastAvailable = new Date(today.getTime() - ERA5_LAND_LAG_DAYS * 86400000);
    return String(lastAvailable.getFullYear() - 1);
}

export function pickGddValue(values, year) {
    const entry = (values || []).find(function(v) {
        return v && String(v.period_start || "").startsWith(year) && v.value != null;
    });
    return entry ? entry.value : null;
}

function _finchBody(geom, year) {
    return {
        inputs: {
            location_type: "polygon",
            polygon: geom,
            dataset: "era5_land",
            indicator: "growing_degree_days",
            thresh: GDD_BASE_DEGC,
            start_date: year + "-01-01",
            end_date: year + "-12-31",
        },
    };
}

export function ringCentre(geom) {
    const ring = geom.type === "MultiPolygon" ? geom.coordinates[0][0] : geom.coordinates[0];
    const n = ring.length - 1;
    let sumX = 0;
    let sumY = 0;
    for (let i = 0; i < n; i++) {
        sumX += ring[i][0];
        sumY += ring[i][1];
    }
    return [sumX / n, sumY / n];
}

// climate-indicators cannot clip ERA5-Land to a parcel smaller than one grid
// cell, so the fallback reads the cell under the parcel centre.
function _localBody(geom, year) {
    return {
        inputs: {
            location_type: "point",
            point: ringCentre(geom),
            dataset: "era5_land",
            indicator: "gdd",
            base_temp: GDD_BASE_DEGC,
            start_date: year + "-01-01",
            end_date: year + "-12-31",
        },
    };
}

// Tries pavics-indicators (Finch on PAVICS) first; when it fails or gives no
// plausible total, computes the same total locally with climate-indicators.
// Resolves to { value, source } with source "finch" or "local", to null when
// onFallback returns false, or throws the local error.
export async function fetchGdd(runJob, geom, year, onFallback) {
    try {
        const data = await runJob("pavics-indicators", _finchBody(geom, year));
        const feature = data.value || data;
        const value = pickGddValue(feature && feature.properties && feature.properties.values, year);
        if (!(value >= GDD_PLAUSIBLE_MIN && value <= GDD_PLAUSIBLE_MAX)) throw new ImplausibleGddError(value);
        return { value: value, source: "finch" };
    } catch (finchError) {
        if (onFallback && onFallback(finchError) === false) return null;
    }
    const data = await runJob("climate-indicators", _localBody(geom, year));
    const feature = data.value || data;
    const result = feature && feature.properties && feature.properties.result;
    const hasData = result && (result.daily_gdd || []).some((v) => v != null);
    return { value: hasData && result.total_gdd != null ? result.total_gdd : null, source: "local" };
}

// Must match rolling_lag_days of era5_land in process-api/config/weather_datasets.yaml:
// pavics-indicators rejects an end date later than today minus this lag.
export const ERA5_LAND_LAG_DAYS = 90;
export const GDD_BASE_DEGC = 5;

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

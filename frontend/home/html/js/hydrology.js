import { resetFlowpathPanel, setFlowpathAllowed } from './flowpath.js';
import { ringCentre } from './gdd.js';
import { apiFetch } from './utils.js';
import { awaitsExactOutline } from './vegetation.js';

const RAIN_DAYS = 30;
const WATER_COLOR = '#0284c7';
const WATER_PAD_M = 300;
const METRES_PER_DEGREE = 111320;
const DRAINAGE_CLASSES = ['Excessif', 'Bon', 'Imparfait', 'Mauvais', 'Très mauvais'];
const DRAINAGE_MATCH_ORDER = [...DRAINAGE_CLASSES].sort((a, b) => b.length - a.length);
const DRAINAGE_COLORS = {
    'Excessif': '#d97706',
    'Bon': '#16a34a',
    'Imparfait': '#facc15',
    'Mauvais': '#3b82f6',
    'Très mauvais': '#1e3a8a',
    'Autre': '#9ca3af',
};

let leafletMap = null;
let getContext = () => ({});
let deps = defaultDeps();
let feature = null;
let collectionId = null;
let statusState = null;
let panelToken = 0;
let loadedToken = null;
let water = null;
let rain = null;
let drainage = null;
let waterLayer = null;
let rainChart = null;

async function postProcess(processId, inputs) {
    const r = await apiFetch(`/process-api/processes/${processId}/execution?f=json`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ inputs }),
    });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return (await r.json()).value;
}

async function fetchWater(box) {
    const r = await apiFetch(`/vector-api/postgis/collections/public.grhq_water_union/items?f=geojson&limit=500&bbox=${box.join(',')}`);
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.json();
}

function defaultDeps() {
    return {
        postProcess,
        fetchWater,
        turf: globalThis.turf,
        makeChart: (canvas, config) => new Chart(canvas, config),
        today: () => new Date(),
    };
}

function _locale() {
    return window.lang === 'fr' ? 'fr-CA' : 'en-CA';
}

export function formatDistance(metres, lang) {
    const locale = lang === 'fr' ? 'fr-CA' : 'en-CA';
    if (Math.round(metres) < 1000) return `${Math.round(metres).toLocaleString(locale)} m`;
    const km = (metres / 1000).toLocaleString(locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return `${km} km`;
}

export function rainPeriod(today) {
    const day = offset => new Date(Date.UTC(today.getFullYear(), today.getMonth(), today.getDate() - offset))
        .toISOString().slice(0, 10);
    return { start_date: day(RAIN_DAYS), end_date: day(1) };
}

function _coords(geometry) {
    const out = [];
    const walk = c => {
        if (typeof c[0] === 'number') out.push(c);
        else c.forEach(walk);
    };
    walk(geometry.coordinates);
    return out;
}

export function waterBox(geometry, nearestPoint, padM) {
    const points = [..._coords(geometry), nearestPoint];
    const lons = points.map(p => p[0]);
    const lats = points.map(p => p[1]);
    const [s, n] = [Math.min(...lats), Math.max(...lats)];
    const padLat = padM / METRES_PER_DEGREE;
    const padLon = padM / (METRES_PER_DEGREE * Math.cos((s + n) / 2 * Math.PI / 180));
    return [Math.min(...lons) - padLon, s - padLat, Math.max(...lons) + padLon, n + padLat];
}

function _dist2(a, b) {
    const dx = (a[0] - b[0]) * Math.cos(b[1] * Math.PI / 180);
    const dy = a[1] - b[1];
    return dx * dx + dy * dy;
}

export function nearestStationWithData(features, centre, variable) {
    const sorted = (features || []).slice().sort((a, b) =>
        _dist2(a.geometry.coordinates, centre) - _dist2(b.geometry.coordinates, centre));
    for (const station of sorted) {
        const data = (station.properties && station.properties.data) || {};
        const values = data[variable] || [];
        const reported = values.filter(v => v != null);
        if (reported.length > 0) {
            return {
                station,
                dates: data.time || [],
                values,
                total: reported.reduce((sum, v) => sum + v, 0),
                count: reported.length,
            };
        }
    }
    return null;
}

function drainageClassOf(symbole) {
    const label = String(symbole || '').trim().toLowerCase();
    const match = DRAINAGE_MATCH_ORDER.find(name => {
        const word = name.toLowerCase();
        return label === word || label.endsWith(' ' + word);
    });
    return match || 'Autre';
}

export function drainageShares(classes) {
    const sums = new Map();
    (classes || []).forEach(c => {
        const name = drainageClassOf(c.symbole);
        sums.set(name, (sums.get(name) || 0) + (Number(c.share_pct) || 0));
    });
    return [...DRAINAGE_CLASSES, 'Autre']
        .filter(name => sums.get(name) > 0)
        .map(name => ({ name, share: sums.get(name) }));
}

function _tL() { return (window.T && window.T[window.lang]) || {}; }

function el(id) {
    return document.getElementById(id);
}

function renderStatus() {
    const node = el('somHydroStatus');
    if (!node) return;
    node.textContent = statusState ? (_tL()[statusState.key] || '') : '';
    node.className = statusState && statusState.error ? 'som-field__status error' : 'som-field__status';
}

function _setHydroStatus(key, error = false) {
    statusState = key ? { key, error } : null;
    renderStatus();
}

function _setSectionStatus(key, section, error = false) {
    section.status = key ? { key, error } : null;
}

function renderSectionStatus(id, section) {
    const node = el(id);
    if (!node) return;
    const status = section && section.status;
    node.textContent = status ? (_tL()[status.key] || '') : '';
    node.className = status && status.error ? 'som-field__status error' : 'som-field__status';
}

function renderWater() {
    const value = el('somHydroWaterValue');
    renderSectionStatus('somHydroWaterStatus', water);
    if (!value) return;
    value.textContent = water && water.data ? formatDistance(water.data.distance_m, window.lang) : '';
}

function drawWaterLine(data) {
    const from = [data.parcel_point[1], data.parcel_point[0]];
    const to = [data.nearest_point[1], data.nearest_point[0]];
    const marker = { radius: 4, color: WATER_COLOR, fillColor: WATER_COLOR, fillOpacity: 1, weight: 1 };
    waterLayer = L.layerGroup([
        L.polyline([from, to], { color: WATER_COLOR, weight: 2, dashArray: '6 6' }),
        L.circleMarker(from, marker),
        L.circleMarker(to, marker),
    ]).addTo(leafletMap);
}

function _clipFeature(feature, box, turf) {
    try {
        return turf.bboxClip(feature, box);
    } catch (err) {
        console.warn('GRHQ water feature skipped:', err);
        return null;
    }
}

export function clipWater(features, box, turf) {
    return (features || [])
        .filter(f => f && f.geometry)
        .map(f => _clipFeature(f, box, turf))
        .filter(f => f && _coords(f.geometry).length > 0);
}

function _waterStyle(feature) {
    const type = feature.geometry.type;
    if (type === 'Polygon' || type === 'MultiPolygon') {
        return { stroke: false, fillColor: WATER_COLOR, fillOpacity: 0.3 };
    }
    return { color: WATER_COLOR, weight: 1.5, opacity: 0.8 };
}

function loadWaterNetwork(polygon, nearestPoint) {
    const token = panelToken;
    const box = waterBox(polygon, nearestPoint, WATER_PAD_M);
    deps.fetchWater(box).then(collection => {
        if (token !== panelToken || !waterLayer) return;
        const features = (collection && collection.features) || [];
        if (collection && collection.numberMatched > features.length) {
            console.warn('GRHQ water skipped: %s of %s features returned', features.length, collection.numberMatched);
            return;
        }
        const clipped = clipWater(features, box, deps.turf);
        if (clipped.length === 0) return;
        waterLayer.addLayer(L.geoJSON({ type: 'FeatureCollection', features: clipped }, {
            style: _waterStyle,
            interactive: false,
        }));
    }).catch(err => console.warn('GRHQ water fetch failed:', err));
}

function destroyRainChart() {
    if (rainChart) rainChart.destroy();
    rainChart = null;
}

function renderRain() {
    const tL = _tL();
    const value = el('somHydroRainValue');
    renderSectionStatus('somHydroRainStatus', rain);
    destroyRainChart();
    const chosen = rain && rain.data;
    const wrap = el('somHydroRainChartWrap');
    if (wrap) wrap.hidden = !chosen;
    if (value) {
        value.textContent = chosen
            ? `${chosen.total.toLocaleString(_locale(), { maximumFractionDigits: 1 })} mm — `
                + `${chosen.station.properties.station_name || chosen.station.properties.station_id || '?'} — `
                + `${chosen.count}/${RAIN_DAYS} ${tL['hydro-rain-days']}`
            : '';
    }
    if (!chosen) return;
    rainChart = deps.makeChart(el('somHydroRainChart'), {
        type: 'bar',
        data: {
            labels: chosen.dates.map(d => String(d).slice(5, 10)),
            datasets: [{ label: tL['hydro-rain-axis'], data: chosen.values, backgroundColor: WATER_COLOR }],
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: { legend: { display: false } },
            scales: { y: { beginAtZero: true, title: { display: true, text: tL['hydro-rain-axis'] } } },
        },
    });
}

function renderDrainage() {
    const tL = _tL();
    const names = {
        'Excessif': tL['hydro-drain-excessif'],
        'Bon': tL['hydro-drain-bon'],
        'Imparfait': tL['hydro-drain-imparfait'],
        'Mauvais': tL['hydro-drain-mauvais'],
        'Très mauvais': tL['hydro-drain-tres-mauvais'],
        'Autre': tL['hydro-drain-autre'],
    };
    renderSectionStatus('somHydroDrainStatus', drainage);
    const shares = (drainage && drainage.data) || [];
    const pct = share => `${share.toLocaleString(_locale(), { maximumFractionDigits: 1 })} %`;
    const bar = el('somHydroDrainBar');
    const list = el('somHydroDrainList');
    if (bar) {
        bar.hidden = shares.length === 0;
        bar.innerHTML = shares.map(s =>
            `<span class="som-hydro-drain__seg" style="width:${s.share}%;background:${DRAINAGE_COLORS[s.name]}" title="${names[s.name]} ${pct(s.share)}"></span>`).join('');
    }
    if (list) {
        list.innerHTML = shares.map(s =>
            `<li><span class="som-flowpath-swatch" style="background:${DRAINAGE_COLORS[s.name]}"></span>${names[s.name]} ${pct(s.share)}</li>`).join('');
    }
}

function renderAll() {
    renderStatus();
    renderWater();
    renderRain();
    renderDrainage();
}

function clearSections() {
    loadedToken = null;
    water = null;
    rain = null;
    drainage = null;
    if (waterLayer && leafletMap) leafletMap.removeLayer(waterLayer);
    waterLayer = null;
    ['somHydroWater', 'somHydroRain', 'somHydroDrainage'].forEach(id => {
        const node = el(id);
        if (node) node.hidden = true;
    });
    renderWater();
    renderRain();
    renderDrainage();
}

function loadSection(section, processId, inputs, onValue, render) {
    const token = panelToken;
    _setSectionStatus('hydro-loading', section);
    render();
    deps.postProcess(processId, inputs).then(value => {
        if (token !== panelToken) return;
        onValue(value);
        render();
    }).catch(() => {
        if (token !== panelToken) return;
        _setSectionStatus('hydro-error', section, true);
        render();
    });
}

function loadWater(section, polygon) {
    loadSection(section, 'water-distance', { location_type: 'polygon', polygon }, value => {
        if (!value || value.distance_m == null) {
            _setSectionStatus('hydro-water-none', section);
            return;
        }
        _setSectionStatus(null, section);
        section.data = value;
        drawWaterLine(value);
        loadWaterNetwork(polygon, value.nearest_point);
    }, renderWater);
}

function loadRain(section, polygon) {
    loadSection(section, 'msc-observations', {
        location_type: 'polygon',
        polygon,
        collection: 'climate-daily',
        variables: ['pr'],
        ...rainPeriod(deps.today()),
    }, value => {
        const chosen = nearestStationWithData(value && value.features, ringCentre(polygon), 'pr');
        if (chosen) _setSectionStatus(null, section);
        else _setSectionStatus('hydro-rain-none', section);
        section.data = chosen;
    }, renderRain);
}

function loadDrainage(section, polygon) {
    loadSection(section, 'pedo-coverage', { location_type: 'polygon', polygon }, value => {
        const shares = value && value.source != null ? drainageShares(value.classes) : [];
        if (shares.length > 0) _setSectionStatus(null, section);
        else _setSectionStatus('hydro-drain-none', section);
        section.data = shares;
    }, renderDrainage);
}

function failed(section) {
    return !!(section && section.status && section.status.key === 'hydro-error');
}

function loadSections() {
    const polygon = feature.geometry;
    if (loadedToken === panelToken) {
        if (failed(water)) loadWater(water, polygon);
        if (failed(rain)) loadRain(rain, polygon);
        if (failed(drainage)) loadDrainage(drainage, polygon);
        return;
    }
    loadedToken = panelToken;
    ['somHydroWater', 'somHydroRain', 'somHydroDrainage'].forEach(id => {
        const node = el(id);
        if (node) node.hidden = false;
    });
    water = { status: null, data: null };
    rain = { status: null, data: null };
    drainage = { status: null, data: null };
    loadWater(water, polygon);
    loadRain(rain, polygon);
    loadDrainage(drainage, polygon);
}

function setSectionsEnabled(enabled) {
    setFlowpathAllowed(enabled);
}

function onOutlineSettled() {
    const panel = el('somPanelHydro');
    if (panel && !panel.hidden) showHydrologyTab();
}

export function hasExactOutline(parcel) {
    return !!(parcel && parcel.geometry && !parcel.approximate);
}

function adoptCurrentParcel() {
    const context = getContext();
    const parcel = context.feature || null;
    const parcelCollection = context.collectionId || null;
    if (parcel === feature && parcelCollection === collectionId) return false;
    panelToken += 1;
    feature = parcel;
    collectionId = parcelCollection;
    clearSections();
    return true;
}

export function initHydrologyTab(mapInstance, contextGetter, dependencies = {}) {
    leafletMap = mapInstance;
    getContext = contextGetter;
    deps = { ...defaultDeps(), ...dependencies };
    window.addEventListener('sdss-lang-change', renderAll);
    window.addEventListener('sdss-parcel-outline', onOutlineSettled);
}

export function showHydrologyTab() {
    const awaitingOutline = statusState && statusState.key === 'hydro-status-outline-loading';
    if (!adoptCurrentParcel() && statusState && !awaitingOutline) return;
    if (!feature) return;
    if (awaitsExactOutline(feature)) {
        _setHydroStatus('hydro-status-outline-loading');
        setSectionsEnabled(true);
        return;
    }
    if (!hasExactOutline(feature)) {
        if ((collectionId || '').startsWith('aac_')) _setHydroStatus('hydro-status-aac', true);
        else _setHydroStatus('hydro-status-approximate', true);
        setSectionsEnabled(false);
        return;
    }
    _setHydroStatus(null);
    setSectionsEnabled(true);
    loadSections();
}

export function resetHydrologyPanel() {
    panelToken += 1;
    feature = null;
    collectionId = null;
    _setHydroStatus(null);
    setSectionsEnabled(true);
    clearSections();
    resetFlowpathPanel();
}

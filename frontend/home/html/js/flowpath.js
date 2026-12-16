import { runProcessJob } from './utils.js';
import { awaitsExactOutline } from './vegetation.js';

const LS_CLASSES = [
    { label: '0–1', color: [26, 152, 80], range: [0, 26] },
    { label: '1–2', color: [166, 217, 106], range: [26, 51] },
    { label: '2–5', color: [254, 224, 139], range: [51, 128] },
    { label: '5–10', color: [244, 109, 67], range: [128, 255] },
    { label: '>10', color: [165, 0, 38], range: [255, 256] },
];

const SLOPE_CLASSES = [
    { label: '0–2 %', color: [26, 152, 80], range: [0, 26] },
    { label: '2–5 %', color: [166, 217, 106], range: [26, 64] },
    { label: '5–9 %', color: [254, 224, 139], range: [64, 115] },
    { label: '9–15 %', color: [244, 109, 67], range: [115, 191] },
    { label: '>15 %', color: [165, 0, 38], range: [191, 256] },
];

const SCA_BLUES = [[158, 202, 225], [66, 146, 198], [33, 113, 181], [8, 48, 107]];
const SCA_MAX_LOG = 4;
const DEFAULT_THRESHOLD = 2;
const DEFAULT_DEBOUNCE_MS = 200;
const DISPLAY_PARAMS = ['expression', 'rescale', 'colormap', 'colormap_name', 'algorithm', 'algorithm_params', 'bidx'];
const HILLSHADE_PARAMS = { azimuth: 315, angle_altitude: 45, buffer: 3, z_exaggeration: 3 };
const CONTOUR_SCALE = 20;

const FLOW_LAYERS = ['sca', 'ls', 'slope', 'relief'];
const LAYER_ASSET = { sca: 'sca', ls: 'ls', slope: 'slope', relief: 'filled_dtm' };

let leafletMap = null;
let runJob = runProcessJob;
let getContext = () => ({});
let debounceMs = DEFAULT_DEBOUNCE_MS;
let overlay = null;
let scaLayer = null;
let scaTileUrl = null;
let result = null;
let layerFailed = false;
let activeLayer = 'sca';
let threshold = DEFAULT_THRESHOLD;
let thresholdTimer = null;
let summary = null;
let statusState = null;
let running = false;
let allowed = true;
let panelToken = 0;
let layerToken = 0;

function _tL() { return (window.T && window.T[window.lang]) || {}; }

function _setFlowStatus(key, error = false, detail = '') {
    statusState = key ? { key, error, detail } : null;
    renderStatus();
}

function el(id) {
    return document.getElementById(id);
}

function classColormap(classes) {
    return JSON.stringify(classes.map(c => [c.range, [...c.color, 255]]));
}

const toRescaled = value => Math.round(value * 255 / SCA_MAX_LOG * 100) / 100;

export function scaThresholdColormap(logThreshold) {
    const start = Math.min(Math.max(logThreshold, 0), SCA_MAX_LOG);
    const step = (SCA_MAX_LOG - start) / SCA_BLUES.length;
    const entries = [[[0, toRescaled(start)], [0, 0, 0, 0]]];
    SCA_BLUES.forEach((color, i) => {
        const upper = i === SCA_BLUES.length - 1 ? 256 : toRescaled(start + step * (i + 1));
        entries.push([[toRescaled(start + step * i), upper], [...color, 255]]);
    });
    return JSON.stringify(entries);
}

function layerDisplayParams(layer, logThreshold = DEFAULT_THRESHOLD) {
    if (layer === 'sca') {
        return { expression: 'log10(b1)', rescale: `0,${SCA_MAX_LOG}`, colormap: scaThresholdColormap(logThreshold) };
    }
    if (layer === 'slope') return { rescale: '0,20', colormap: classColormap(SLOPE_CLASSES) };
    if (layer === 'relief') return { algorithm: 'hillshade', algorithm_params: JSON.stringify(HILLSHADE_PARAMS) };
    return { rescale: '0,10', colormap: classColormap(LS_CLASSES) };
}

const CONTOUR_PARAMS = {
    expression: `b1*${CONTOUR_SCALE}`,
    algorithm: 'contours',
    algorithm_params: JSON.stringify({ increment: CONTOUR_SCALE, thickness: 1 }),
};

export function flowTileJsonUrl(href, layer, logThreshold = DEFAULT_THRESHOLD, origin = window.location.origin) {
    const url = new URL(href, origin);
    DISPLAY_PARAMS.forEach(name => url.searchParams.delete(name));
    Object.entries(layerDisplayParams(layer, logThreshold)).forEach(([name, value]) => url.searchParams.set(name, value));
    return `${url.pathname}?${url.searchParams.toString()}`;
}

function withTileParams(tileUrl, params, drop = []) {
    const [base, query = ''] = tileUrl.split('?');
    const search = new URLSearchParams(query);
    drop.forEach(name => search.delete(name));
    Object.entries(params).forEach(([name, value]) => search.set(name, value));
    return `${base}?${search.toString()}`;
}

export function thresholdLabel(logThreshold, lang = window.lang) {
    const metres = Number((10 ** logThreshold).toPrecision(2));
    return `${metres.toLocaleString(lang === 'en' ? 'en-CA' : 'fr-CA')} m`;
}

function formatNumber(value, digits) {
    if (value == null) return '—';
    return (+value).toLocaleString(window.lang === 'en' ? 'en-CA' : 'fr-CA', {
        minimumFractionDigits: digits, maximumFractionDigits: digits,
    });
}

function renderStatus() {
    const status = el('somFlowpathStatus');
    if (!statusState) {
        status.textContent = '';
        status.className = 'som-field__status';
        return;
    }
    const tL = _tL();
    const message = statusState.detail || tL[statusState.key] || '';
    status.textContent = statusState.error
        ? `${tL['flowpath-error'] || ''}${tL['flowpath-sep'] || ''}${message}`
        : message;
    status.className = statusState.error ? 'som-field__status error' : 'som-field__status';
}

function legendClasses(layer) {
    if (layer === 'relief') return '';
    if (layer === 'sca') {
        const swatches = SCA_BLUES.map(color =>
            `<span class="som-flowpath-swatch som-flowpath-swatch--wide" style="background:rgb(${color.join(',')})"></span>`
        ).join('');
        return `<span class="som-flowpath-class">${thresholdLabel(threshold)}</span>${swatches}<span class="som-flowpath-class">${thresholdLabel(SCA_MAX_LOG)}</span>`;
    }
    const classes = layer === 'slope' ? SLOPE_CLASSES : LS_CLASSES;
    return classes.map(c =>
        `<span class="som-flowpath-class"><span class="som-flowpath-swatch" style="background:rgb(${c.color.join(',')})"></span>${c.label}</span>`
    ).join('');
}

function legendTitle(tL, layer) {
    if (layer === 'sca') return tL['flowpath-legend-sca'] || '';
    if (layer === 'slope') return tL['flowpath-legend-slope'] || '';
    if (layer === 'relief') return tL['flowpath-legend-relief'] || '';
    return tL['flowpath-legend'] || '';
}

function renderLegend() {
    const legend = el('somFlowpathLegend');
    const remove = el('somFlowpathRemove');
    legend.hidden = !result;
    remove.hidden = !result;
    remove.disabled = running;
    el('somFlowpathLayers').hidden = !result;
    el('somFlowpathThresholdRow').hidden = !result || activeLayer !== 'sca';
    if (!result) return;
    const tL = _tL();
    el('somFlowpathLayerLabel').textContent = tL['flowpath-layer'] || '';
    el('somFlowpathLayer').value = layerFailed ? '' : activeLayer;
    el('somFlowpathThresholdTitle').textContent = tL['flowpath-threshold'] || '';
    el('somFlowpathThreshold').value = String(threshold);
    el('somFlowpathThresholdValue').textContent = thresholdLabel(threshold);
    el('somFlowpathLegendTitle').textContent = legendTitle(tL, activeLayer);
    el('somFlowpathClasses').innerHTML = legendClasses(activeLayer);
    el('somFlowpathSummary').textContent = summary
        ? `${tL['flowpath-slope'] || ''}${tL['flowpath-sep'] || ''}${formatNumber(summary.slope?.mean_percent, 1)} % · ${tL['flowpath-ls'] || ''}${tL['flowpath-sep'] || ''}${formatNumber(summary.ls?.mean, 2)}`
        : '';
}

function renderText() {
    const tL = _tL();
    el('somFlowpathTitle').textContent = tL['flowpath-title'] || '';
    el('somFlowpathRun').textContent = tL['flowpath-run'] || '';
    el('somFlowpathRemove').textContent = tL['flowpath-remove'] || '';
    renderStatus();
    renderLegend();
}

function renderRunButton() {
    el('somFlowpathRun').disabled = !allowed || running;
}

export function setFlowpathAllowed(isAllowed) {
    allowed = isAllowed;
    renderRunButton();
}

function clearOverlay() {
    layerToken += 1;
    clearTimeout(thresholdTimer);
    thresholdTimer = null;
    if (overlay && leafletMap) leafletMap.removeLayer(overlay);
    overlay = null;
    scaLayer = null;
    scaTileUrl = null;
}

function clearResult() {
    clearOverlay();
    result = null;
    summary = null;
    layerFailed = false;
    activeLayer = 'sca';
    threshold = DEFAULT_THRESHOLD;
    statusState = null;
    renderStatus();
    renderLegend();
}

export function resetFlowpathPanel() {
    panelToken += 1;
    running = false;
    clearResult();
}

export function removeFlowpathLayer() {
    clearResult();
}

async function fetchTileUrl(url) {
    const response = await fetch(url);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const tilejson = await response.json();
    const tileUrl = tilejson.tiles && tilejson.tiles[0];
    if (!tileUrl) throw new Error(_tL()['flowpath-no-tiles']);
    return tileUrl;
}

function tileOptions(extra = {}) {
    const options = { zIndex: 650, opacity: 0.8, maxZoom: 22, ...extra };
    const bbox = result && result.bbox;
    if (Array.isArray(bbox) && bbox.length === 4) {
        options.bounds = L.latLngBounds([bbox[1], bbox[0]], [bbox[3], bbox[2]]);
    }
    return options;
}

async function showLayer(layer) {
    clearOverlay();
    activeLayer = layer;
    layerFailed = false;
    renderLegend();
    const token = panelToken;
    const layerAtStart = layerToken;
    const isCurrent = () => token === panelToken && layerAtStart === layerToken;
    const href = result.assets && result.assets[LAYER_ASSET[layer]] && result.assets[LAYER_ASSET[layer]].tilejson;
    try {
        if (!href) throw new Error(_tL()['flowpath-no-tiles']);
        const tileUrl = await fetchTileUrl(flowTileJsonUrl(href, layer, threshold));
        if (!isCurrent()) return;
        if (layer === 'relief') {
            const contourUrl = withTileParams(tileUrl, CONTOUR_PARAMS, DISPLAY_PARAMS);
            overlay = L.layerGroup([
                L.tileLayer(tileUrl, tileOptions()),
                L.tileLayer(contourUrl, tileOptions({ zIndex: 651, opacity: 0.4 })),
            ]);
        } else if (layer === 'sca') {
            scaTileUrl = withTileParams(tileUrl, { colormap: scaThresholdColormap(threshold) });
            overlay = L.tileLayer(scaTileUrl, tileOptions());
            scaLayer = overlay;
        } else {
            overlay = L.tileLayer(tileUrl, tileOptions());
        }
        overlay.addTo(leafletMap);
        statusState = null;
        renderStatus();
    } catch (e) {
        if (!isCurrent()) return;
        layerFailed = true;
        _setFlowStatus('flowpath-error', true, e.message);
        renderLegend();
    }
}

function selectLayer(event) {
    const layer = event.target.value;
    if (!result || !FLOW_LAYERS.includes(layer) || (layer === activeLayer && !layerFailed)) return;
    showLayer(layer);
}

function moveThreshold(event) {
    const value = Number(event.target.value);
    if (!Number.isFinite(value)) return;
    threshold = value;
    el('somFlowpathThresholdValue').textContent = thresholdLabel(threshold);
    if (result && activeLayer === 'sca') el('somFlowpathClasses').innerHTML = legendClasses('sca');
    clearTimeout(thresholdTimer);
    thresholdTimer = setTimeout(() => {
        thresholdTimer = null;
        if (!scaLayer) return;
        scaTileUrl = withTileParams(scaTileUrl, { colormap: scaThresholdColormap(threshold) });
        scaLayer.setUrl(scaTileUrl);
    }, debounceMs);
}

export async function runFlowpath() {
    if (running) return;
    const context = getContext();
    const feature = context.feature;
    if (!feature || !feature.geometry) {
        _setFlowStatus('flowpath-no-field', true);
        return;
    }
    if (awaitsExactOutline(feature)) {
        _setFlowStatus('flowpath-outline-pending', true);
        return;
    }
    if (feature.approximate) {
        if ((context.collectionId || '').startsWith('aac_')) _setFlowStatus('flowpath-aac-unsupported', true);
        else _setFlowStatus('flowpath-approximate', true);
        return;
    }
    const token = panelToken;
    const isCurrent = () => token === panelToken;
    running = true;
    renderRunButton();
    _setFlowStatus('flowpath-loading');
    renderLegend();
    try {
        const data = await runJob('lidar-flowpath', { inputs: { location_type: 'polygon', polygon: feature.geometry } });
        if (!isCurrent()) return;
        clearResult();
        result = { assets: data.assets || {}, bbox: data.bbox };
        summary = data.summary || null;
        _setFlowStatus('flowpath-loading');
        await showLayer('sca');
    } catch (e) {
        if (isCurrent()) _setFlowStatus('flowpath-error', true, e.message);
    } finally {
        if (isCurrent()) {
            running = false;
            renderRunButton();
        }
        renderStatus();
        renderLegend();
    }
}

export function initFlowpathSection(mapInstance, jobRunner = runProcessJob, contextGetter = () => ({}), options = {}) {
    leafletMap = mapInstance;
    runJob = jobRunner;
    getContext = contextGetter;
    debounceMs = options.debounceMs ?? DEFAULT_DEBOUNCE_MS;
    el('somFlowpathRun').addEventListener('click', runFlowpath);
    el('somFlowpathRemove').addEventListener('click', removeFlowpathLayer);
    el('somFlowpathLayer').addEventListener('change', selectLayer);
    el('somFlowpathThreshold').addEventListener('input', moveThreshold);
    window.addEventListener('sdss-lang-change', renderText);
    const langToggle = el('langToggle');
    if (langToggle) langToggle.addEventListener('click', renderText);
    renderText();
}

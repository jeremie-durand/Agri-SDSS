import { runProcessJob } from './utils.js';
import { awaitsExactOutline } from './vegetation.js';

const LS_CLASSES = [
    { label: '0–1', color: [26, 152, 80], range: [0, 26] },
    { label: '1–2', color: [166, 217, 106], range: [26, 51] },
    { label: '2–5', color: [254, 224, 139], range: [51, 128] },
    { label: '5–10', color: [244, 109, 67], range: [128, 255] },
    { label: '>10', color: [165, 0, 38], range: [255, 256] },
];

let leafletMap = null;
let runJob = runProcessJob;
let getContext = () => ({});
let overlay = null;
let summary = null;
let statusState = null;
let running = false;
let allowed = true;
let panelToken = 0;

function _tL() { return (window.T && window.T[window.lang]) || {}; }

function _setFlowStatus(key, error = false, detail = '') {
    statusState = key ? { key, error, detail } : null;
    renderStatus();
}

function el(id) {
    return document.getElementById(id);
}

function sameOriginTileJsonUrl(href) {
    const url = new URL(href, window.location.origin);
    const params = url.searchParams;
    params.set('rescale', '0,10');
    params.set('colormap', JSON.stringify(LS_CLASSES.map(c => [c.range, [...c.color, 255]])));
    return `${url.pathname}?${params.toString()}`;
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

function renderLegend() {
    const legend = el('somFlowpathLegend');
    const remove = el('somFlowpathRemove');
    legend.hidden = !overlay;
    remove.hidden = !overlay;
    remove.disabled = running;
    if (!overlay) return;
    const tL = _tL();
    el('somFlowpathLegendTitle').textContent = tL['flowpath-legend'] || '';
    el('somFlowpathClasses').innerHTML = LS_CLASSES.map(c =>
        `<span class="som-flowpath-class"><span class="som-flowpath-swatch" style="background:rgb(${c.color.join(',')})"></span>${c.label}</span>`
    ).join('');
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

export function resetFlowpathPanel() {
    panelToken += 1;
    running = false;
    if (overlay && leafletMap) leafletMap.removeLayer(overlay);
    overlay = null;
    summary = null;
    statusState = null;
    renderStatus();
    renderLegend();
}

export function removeFlowpathLayer() {
    if (overlay) leafletMap.removeLayer(overlay);
    overlay = null;
    summary = null;
    statusState = null;
    renderStatus();
    renderLegend();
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
        const href = data.assets && data.assets.ls && data.assets.ls.tilejson;
        if (!href) throw new Error(_tL()['flowpath-no-tiles']);
        const response = await fetch(sameOriginTileJsonUrl(href));
        if (!isCurrent()) return;
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const tilejson = await response.json();
        if (!isCurrent()) return;
        const tileUrl = tilejson.tiles && tilejson.tiles[0];
        if (!tileUrl) throw new Error(_tL()['flowpath-no-tiles']);
        const options = { zIndex: 650, opacity: 0.8, maxZoom: 22 };
        if (Array.isArray(data.bbox) && data.bbox.length === 4) {
            options.bounds = L.latLngBounds([data.bbox[1], data.bbox[0]], [data.bbox[3], data.bbox[2]]);
        }
        if (overlay) leafletMap.removeLayer(overlay);
        overlay = L.tileLayer(tileUrl, options).addTo(leafletMap);
        summary = data.summary || null;
        statusState = null;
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

export function initFlowpathSection(mapInstance, jobRunner = runProcessJob, contextGetter = () => ({})) {
    leafletMap = mapInstance;
    runJob = jobRunner;
    getContext = contextGetter;
    el('somFlowpathRun').addEventListener('click', runFlowpath);
    el('somFlowpathRemove').addEventListener('click', removeFlowpathLayer);
    window.addEventListener('sdss-lang-change', renderText);
    const langToggle = el('langToggle');
    if (langToggle) langToggle.addEventListener('click', renderText);
    renderText();
}

import { findParcelAtPoint, pickParcelUnderField, runProcessJob } from './utils.js';

export const VEG_MAX_CLOUD_PCT = 10;
const PUBLIC_PARCEL_PREFIX = 'bdppad';

let leafletMap = null;
let runJob = runProcessJob;
let getContext = () => ({});
let locateParcel = null;
let feature = null;
let collectionId = null;
let outline = null;
let seriesMemo = new Map();
let imageMemo = new Map();
let currentSeries = null;
let chart = null;
let overlay = null;
let seriesStatus = null;
let imageStatus = null;
let panelToken = 0;
let selectToken = 0;

export function isPublicParcelCollection(id) {
    return typeof id === 'string' && id.startsWith(PUBLIC_PARCEL_PREFIX);
}

function _tL() { return (window.T && window.T[window.lang]) || {}; }

function el(id) {
    return document.getElementById(id);
}

function isoDate(date) {
    const pad = n => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

export const MIN_FIELD_SHARE = 0.5;

function _yearOf(collectionId) {
    const match = /_(?:an_)?(20\d{2})(?:_|$)/.exec(collectionId);
    return match ? match[1] : null;
}

export function bdppadCollectionForYear(collectionIds, year) {
    const ids = (collectionIds || []).filter(isPublicParcelCollection);
    const sameYear = ids.find(function(id) { return _yearOf(id) === String(year); });
    if (sameYear) return sameYear;
    return ids.slice().sort(function(a, b) {
        return (_yearOf(b) || '').localeCompare(_yearOf(a) || '');
    })[0] || null;
}

const POINT_SEARCH_PAD = 0.0002;

// A click box (AAC cell, or a map feature whose exact outline never came) is
// not a field: take the BDPPAD parcel under the click instead.
async function parcelAtClick(collectionId, lngLat, fetchItems, turfLib) {
    const [lng, lat] = lngLat;
    const bbox = [lng - POINT_SEARCH_PAD, lat - POINT_SEARCH_PAD, lng + POINT_SEARCH_PAD, lat + POINT_SEARCH_PAD];
    const parcel = findParcelAtPoint(await fetchItems(collectionId, bbox), lng, lat, turfLib);
    return parcel ? parcel.geometry : null;
}

// Only a BDPPAD outline may be sent to an external provider: a BDPPAD feature
// is its own outline, any other field is replaced by the BDPPAD parcel under it.
export async function bdppadOutlineFor(options) {
    const { collectionId, feature, collectionIds, year, fetchItems, turfLib } = options;
    if (!feature || !feature.geometry) return null;
    const ownParcel = isPublicParcelCollection(collectionId);
    if (feature.approximate) {
        if (!feature.clickPoint) return null;
        const searchId = ownParcel ? collectionId : bdppadCollectionForYear(collectionIds, year);
        return searchId ? parcelAtClick(searchId, feature.clickPoint, fetchItems, turfLib) : null;
    }
    if (ownParcel) return feature.geometry;
    const bdppadId = bdppadCollectionForYear(collectionIds, year);
    if (!bdppadId) return null;
    const field = { type: 'Feature', properties: {}, geometry: feature.geometry };
    const parcels = await fetchItems(bdppadId, turfLib.bbox(field));
    const parcel = pickParcelUnderField(field, parcels, turfLib, MIN_FIELD_SHARE);
    return parcel ? parcel.geometry : null;
}

// True only while vector.js is still fetching the clicked feature's exact outline.
export function awaitsExactOutline(feature) {
    return !!(feature && feature.approximate && feature.outlinePending);
}

// The SOM panel's NDVI: the stored-product search and the sentinel-fetch job
// only ever receive a BDPPAD outline. Returns { outline: null } when there is none.
export async function parcelNdviItem(options) {
    const { startDate, endDate, searchStac, runJob, onJobStart } = options;
    const outline = await bdppadOutlineFor(options);
    if (!outline) return { outline: null, item: null };
    const cached = await searchStac(outline);
    if (cached) return { outline, item: cached };
    if (onJobStart) onJobStart();
    const data = await runJob('sentinel-fetch', {
        inputs: {
            farm_geometry: outline,
            temporal_extent: [startDate, endDate],
            output_products: ['ndvi'],
            aggregation_method: 'median',
            cloud_cover_max: 20
        }
    });
    return { outline, item: (data.value && data.value.stac_item) || null };
}

export function defaultSeason(today) {
    const year = today.getFullYear();
    if (today < new Date(year, 3, 1)) {
        return { start: `${year - 1}-04-01`, end: `${year - 1}-10-31` };
    }
    const seasonEnd = new Date(year, 9, 31);
    return { start: `${year}-04-01`, end: isoDate(today < seasonEnd ? today : seasonEnd) };
}

function renderStatus(elementId, state) {
    const node = el(elementId);
    if (!node) return;
    if (!state) {
        node.textContent = '';
        node.className = 'som-field__status';
        return;
    }
    const text = _tL()[state.key] || '';
    node.textContent = state.detail ? `${text} ${state.detail}` : text;
    node.className = state.error ? 'som-field__status error' : 'som-field__status';
}

function renderSource() {
    const node = el('somVegSource');
    if (node) node.textContent = (_tL()['veg-source'] || '').replace('{pct}', String(VEG_MAX_CLOUD_PCT));
}

function _setVegStatus(key, detail = '', error = false) {
    seriesStatus = key ? { key, detail, error } : null;
    renderStatus('somVegStatus', seriesStatus);
}

function _setVegImageStatus(key, detail = '', error = false) {
    imageStatus = key ? { key, detail, error } : null;
    renderStatus('somVegImageStatus', imageStatus);
}

function removeOverlay() {
    if (overlay && leafletMap) leafletMap.removeLayer(overlay);
    overlay = null;
    el('somVegRemoveOverlay').hidden = true;
}

function destroyChart() {
    if (chart) chart.destroy();
    chart = null;
}

function formatStat(value) {
    return value == null ? '—' : Number(value).toFixed(3);
}

function showStats(scene) {
    el('somVegMean').textContent = formatStat(scene.mean);
    el('somVegMedian').textContent = formatStat(scene.median);
    el('somVegMin').textContent = formatStat(scene.min);
    el('somVegMax').textContent = formatStat(scene.max);
    el('somVegUnusable').textContent = scene.unusable_pct == null ? '—' : `${scene.unusable_pct} %`;
    el('somVegSceneId').textContent = scene.item_id;
    const hasBaseline = scene.processing_baseline != null;
    el('somVegBaseline').textContent = hasBaseline ? Number(scene.processing_baseline).toFixed(2) : '';
    el('somVegBaselineWrap').hidden = !hasBaseline;
}

async function requestImage(scene, geometry) {
    const response = await fetch(scene.image_url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ type: 'Feature', properties: {}, geometry }),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return URL.createObjectURL(await response.blob());
}

function fetchImage(scene) {
    if (!isPublicParcelCollection(collectionId)) {
        return Promise.reject(new Error('not a BDPPAD parcel'));
    }
    const memo = imageMemo;
    if (!memo.has(scene.item_id)) {
        const pending = requestImage(scene, outline);
        pending.catch(() => {
            if (memo.get(scene.item_id) === pending) memo.delete(scene.item_id);
        });
        memo.set(scene.item_id, pending);
    }
    return memo.get(scene.item_id);
}

function revokeImages(memo) {
    memo.forEach(pending => pending.then(url => URL.revokeObjectURL(url), () => {}));
}

function clearMemos() {
    revokeImages(imageMemo);
    imageMemo = new Map();
    seriesMemo = new Map();
}

async function selectScene(index) {
    const series = currentSeries;
    const scene = series && series.scenes[index];
    if (!scene) return;
    const token = panelToken;
    const request = ++selectToken;
    const isCurrent = () => token === panelToken && request === selectToken;
    el('somVegDate').value = String(index);
    el('somVegDetail').hidden = false;
    showStats(scene);
    el('somVegImageWrap').hidden = true;
    removeOverlay();
    _setVegImageStatus('veg-status-image-loading');
    try {
        const url = await fetchImage(scene);
        if (!isCurrent() || currentSeries !== series) return;
        el('somVegImage').src = url;
        el('somVegImageWrap').hidden = false;
        removeOverlay();
        const [w, s, e, n] = series.bbox;
        overlay = L.imageOverlay(url, [[s, w], [n, e]], { className: 'veg-overlay', opacity: 0.85 });
        if (leafletMap) overlay.addTo(leafletMap);
        el('somVegRemoveOverlay').hidden = false;
        _setVegImageStatus(null);
    } catch (err) {
        if (!isCurrent()) return;
        _setVegImageStatus('veg-status-image-failed', err.message, true);
    }
}

function drawSeries(series) {
    currentSeries = series;
    destroyChart();
    const select = el('somVegDate');
    select.innerHTML = '';
    el('somVegTruncated').hidden = !series.truncated;
    if (!series.scenes.length) {
        selectToken += 1;
        removeOverlay();
        el('somVegResults').hidden = true;
        el('somVegDetail').hidden = true;
        el('somVegImageWrap').hidden = true;
        _setVegImageStatus(null);
        _setVegStatus('veg-status-empty');
        return;
    }
    _setVegStatus(null);
    series.scenes.forEach((scene, i) => {
        const option = document.createElement('option');
        option.value = String(i);
        option.textContent = scene.date;
        select.appendChild(option);
    });
    el('somVegResults').hidden = false;
    chart = new Chart(el('somVegChart'), {
        type: 'line',
        data: {
            labels: series.scenes.map(scene => scene.date),
            datasets: [{
                label: 'NDVI',
                data: series.scenes.map(scene => scene.mean),
                borderColor: '#4ade80',
                backgroundColor: '#4ade80',
                pointRadius: 4,
                pointHoverRadius: 6,
            }],
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            onClick: (_event, elements) => {
                if (elements.length) selectScene(elements[0].index);
            },
            plugins: { legend: { display: false } },
            scales: { y: { min: -1, max: 1 } },
        },
    });
    selectScene(series.scenes.length - 1);
}

function adoptCurrentParcel() {
    const context = getContext();
    const parcel = context.feature || null;
    const parcelCollection = context.collectionId || null;
    if (parcel === feature && parcelCollection === collectionId) return;
    panelToken += 1;
    selectToken += 1;
    removeOverlay();
    destroyChart();
    clearMemos();
    currentSeries = null;
    feature = parcel;
    collectionId = parcelCollection;
    outline = null;
    el('somVegResults').hidden = true;
    el('somVegDetail').hidden = true;
    el('somVegImageWrap').hidden = true;
    el('somVegRun').disabled = false;
    _setVegStatus(null);
    _setVegImageStatus(null);
}

async function runSeries() {
    adoptCurrentParcel();
    if (!feature || !feature.geometry) return;
    if (el('somVegRun').disabled) return;
    if ((collectionId || '').startsWith('aac_')) {
        _setVegStatus('veg-status-aac', '', true);
        return;
    }
    if (!isPublicParcelCollection(collectionId)) {
        _setVegStatus('veg-status-not-bdppad', '', true);
        return;
    }
    if (!outline) {
        if (!feature.approximate) {
            outline = feature.geometry;
        } else if (awaitsExactOutline(feature) || !locateParcel) {
            _setVegStatus('veg-status-approximate', '', true);
            return;
        } else {
            const token = panelToken;
            const button = el('somVegRun');
            button.disabled = true;
            _setVegStatus('veg-status-running');
            const found = await Promise.resolve()
                .then(() => locateParcel(collectionId, feature))
                .catch(() => null);
            if (token !== panelToken) return;
            button.disabled = false;
            if (!found) {
                _setVegStatus('veg-status-no-outline', '', true);
                return;
            }
            outline = found;
        }
    }
    const start = el('somVegStart').value;
    const end = el('somVegEnd').value;
    const memoKey = `${start}|${end}`;
    if (seriesMemo.has(memoKey)) {
        drawSeries(seriesMemo.get(memoKey));
        return;
    }
    const token = panelToken;
    const button = el('somVegRun');
    button.disabled = true;
    _setVegStatus('veg-status-running');
    try {
        const data = await runJob('vegetation-indices', {
            inputs: {
                polygon: outline,
                start_date: start,
                end_date: end,
                max_cloud_pct: VEG_MAX_CLOUD_PCT,
            },
        });
        if (token !== panelToken) return;
        const series = data && data.value && data.value.scenes ? data.value : data;
        seriesMemo.set(memoKey, series);
        drawSeries(series);
    } catch (err) {
        if (token !== panelToken) return;
        _setVegStatus('veg-status-failed', err.message, true);
    } finally {
        if (token === panelToken) button.disabled = false;
    }
}

// parcelLocator(collectionId, feature) resolves a click box whose exact
// outline never came to the stored BDPPAD parcel under the click, or null.
export function initVegetationTab(mapInstance, contextGetter, jobRunner = runProcessJob, parcelLocator = null) {
    leafletMap = mapInstance;
    getContext = contextGetter;
    runJob = jobRunner;
    locateParcel = parcelLocator;
    renderSource();
    el('somVegRun').addEventListener('click', runSeries);
    el('somVegDate').addEventListener('change', event => selectScene(Number(event.target.value)));
    el('somVegRemoveOverlay').addEventListener('click', removeOverlay);
    window.addEventListener('sdss-lang-change', () => {
        renderSource();
        renderStatus('somVegStatus', seriesStatus);
        renderStatus('somVegImageStatus', imageStatus);
    });
}

export function showVegetationTab() {
    const context = getContext();
    const unchanged = context.feature === feature && (context.collectionId || null) === collectionId;
    if (unchanged && (seriesMemo.size || seriesStatus)) return;
    runSeries();
}

export function resetVegetationPanel() {
    panelToken += 1;
    selectToken += 1;
    removeOverlay();
    destroyChart();
    clearMemos();
    currentSeries = null;
    feature = null;
    collectionId = null;
    outline = null;
    const season = defaultSeason(new Date());
    el('somVegStart').value = season.start;
    el('somVegEnd').value = season.end;
    el('somVegRun').disabled = false;
    el('somVegDate').innerHTML = '';
    el('somVegResults').hidden = true;
    el('somVegTruncated').hidden = true;
    el('somVegDetail').hidden = true;
    el('somVegImageWrap').hidden = true;
    el('somVegImage').removeAttribute('src');
    _setVegStatus(null);
    _setVegImageStatus(null);
}

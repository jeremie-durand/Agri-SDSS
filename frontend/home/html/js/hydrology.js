import { resetFlowpathPanel, setFlowpathAllowed } from './flowpath.js';
import { runProcessJob } from './utils.js';
import { awaitsExactOutline } from './vegetation.js';

let leafletMap = null;
let getContext = () => ({});
let deps = { runJob: runProcessJob };
let feature = null;
let collectionId = null;
let statusState = null;
let panelToken = 0;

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
    return true;
}

export function initHydrologyTab(mapInstance, contextGetter, dependencies = {}) {
    leafletMap = mapInstance;
    getContext = contextGetter;
    deps = { runJob: runProcessJob, ...dependencies };
    window.addEventListener('sdss-lang-change', renderStatus);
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
}

export function resetHydrologyPanel() {
    panelToken += 1;
    feature = null;
    collectionId = null;
    _setHydroStatus(null);
    setSectionsEnabled(true);
    ['somHydroWater', 'somHydroRain', 'somHydroDrainage'].forEach(id => {
        const node = el(id);
        if (node) node.hidden = true;
    });
    resetFlowpathPanel();
}

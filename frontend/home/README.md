# Home Frontend

The unified entry point for Agri-SDSS. A static nginx frontend that serves the Leaflet map, proxies all sub-applications (STAC Browser, AI Chatbot) under a single origin, and bridges API traffic to backend services.

---

## Overview

**Home** is the single URL users visit. It provides:

- **Interactive map**: Leaflet-based map with vector parcels, raster overlays, SOM analysis, and STAC item visualization
- **Unified navigation**: A shared nav bar injected into every sub-application (STAC Browser, Chatbot) via nginx `sub_filter`
- **Reverse proxy**: Routes `/stac/`, `/chatbot/`, `/stac-api/`, `/vector-api/`, `/raster-api/`, `/process-api/` to the appropriate services — no CORS issues for the browser
- **COG downloads**: `/cog/<file>.tif` serves the raster files referenced by STAC asset hrefs directly as static files, with byte-range support
- **Chatbot bridge**: `chatbot-bridge.js` injected into the chatbot page to fit its layout, rewrite the greeting and turn an `AGRI_SDSS_CONTEXT` message into an analysis prompt
- **Bilingual interface**: EN / FR language toggle across all pages

**Key Features:**

- Single-origin access to all Agri-SDSS services
- Vanilla JS ES modules — no build step required
- Service Worker (`leaflet-offline-sw.js`) for offline raster tile caching
- Entrypoint script patches nginx config at container startup from environment variables

---

## Architecture

```mermaid
graph TD
    User -->|:443, :80→443| Caddy[Caddy] -->|:8080, internal| Home[Home nginx]

    Home -->|/| Map[map.html<br/>Leaflet map]
    Home -->|/services| Services[index.html<br/>Services overview]
    Home -->|/data| Data[data.html<br/>Data catalog]
    Home -->|/stac/| STAC[stac-browser<br/>:8080]
    Home -->|/chatbot/| Chatbot[chatbot-frontend<br/>:3001]

    Home -->|/stac-api/| StacAPI[stac-api<br/>:8081]
    Home -->|/vector-api/| VectorAPI[vector-api<br/>:8083]
    Home -->|/raster-api/| RasterAPI[raster-api<br/>:8082]
    Home -->|/process-api/| PyGeoAPI[process-api<br/>:5000]
    Home -->|/api, /sdss| ChatbotAPI[chatbot-backend<br/>:8000]

```

**Request flow:**

1. **User opens** `https://<host>` (Caddy, the public entry point on :443) → proxied to `home:8080` → nginx serves `map.html`
2. **Map loads** → fetches vector collections from `/vector-api/`, STAC items from `/stac-api/`, tiles from `/raster-api/`
3. **User navigates to `/stac/`** → nginx proxies to stac-browser and injects the shared nav bar
4. **User opens `/chatbot/`** → nginx proxies to chatbot frontend and injects both `chatbot-bridge.js` and the nav bar
5. **Chatbot bridge** turns an `AGRI_SDSS_CONTEXT` message (parcel click) into an analysis prompt in the chatbot. The map's own chat panel (`chat.js`) zooms the map and adds tile layers itself

---

## Quick Start

```bash
# Start the full stack (recommended)
docker compose up -d

# Home frontend only (requires backend services to be reachable)
docker compose up -d home
```

`home` publishes no host port — it is reachable only via Caddy (`expose: "8080"` in
`docker-compose.yml`, no `ports:` mapping). This is deliberate: Caddy carries the
rate-limit zones and security headers, and is the intended single entry point.
There is no `HOME_PORT` variable to change this.

Once running, access (through Caddy):

- **Map**: `https://<host>`
- **Services**: `https://<host>/services`
- **Data catalog**: `https://<host>/data`
- **STAC Browser**: `https://<host>/stac/`
- **AI Assistant**: `https://<host>/chatbot/`

For debugging, reach `home` directly from inside `eoapi-network`, bypassing Caddy:

```bash
docker run --rm --network eoapi-network curlimages/curl:latest -sI http://home:8080/
```

---

## Configuration

The nginx config is generated at container startup by `scripts/entrypoint.sh`. Three
backend ports are patched in at startup from environment variables:

```bash
STAC_API_PORT=8081           # stac-api container port
RASTER_API_PORT=8082         # raster-api container port
VECTOR_API_PORT=8083         # vector-api container port
```

The other proxy targets are fixed in the script: `stac-browser:8080`,
`chatbot-frontend:3001`, `chatbot-backend:8000` and `process-api:5000`. Changing
one of those ports means editing `entrypoint.sh` and rebuilding.

These are all container-internal ports used to build the proxy targets in the
generated nginx config — none of them is a host-side port for `home` itself.
`home` has no `HOME_PORT`; see [Quick Start](#quick-start) for how it is
actually reached.

### Dataset identity

The map's dataset identity is runtime configuration, not source code. Set these in `.env`:

| Variable | Default | Effect |
| --- | --- | --- |
| `PRIMARY_COLLECTION_PREFIX` | `bdppad` | Collection id prefix treated as the primary vector dataset; other collections are listed separately |
| `MAP_CENTER_LAT` | `46.8139` | Initial map latitude |
| `MAP_CENTER_LON` | `-71.2080` | Initial map longitude |
| `MAP_ZOOM` | `6` | Initial zoom level |

`scripts/entrypoint.sh` writes these into `/runtime-config.js` at container start, and
`js/config.js` merges them over its defaults.

Changing a value needs only a recreate:

```bash
docker compose up -d --force-recreate home
```

`entrypoint.sh` itself is baked into the image rather than mounted, so a change to the
script — as opposed to the variables — needs `docker compose up -d --build home`.

The SOM raster panels read their COG basenames from `somRasterBasenames` in `js/config.js`.
Those are still edited in source: they are tied to the SIIGSOL soil dataset the SOM analysis
expects, so changing them only makes sense alongside replacing that analysis.

### Customization

To change a proxy route or add a new one:

1. Edit `scripts/entrypoint.sh` — the nginx config is generated there as a heredoc
2. Validate it: `make lint-nginx`
3. Rebuild the container: `docker compose up -d --build home`

---

## Features

### Leaflet Map (`map.html`)

The main page. Modules loaded via ES imports from `html/js/`:

| Module | Role |
| -------- | ------ |
| `app.js` | Entry point — wires map events, basemap switcher, nav buttons |
| `state.js` | Shared Leaflet map instance and layer registry |
| `vector.js` | BDPPAD parcel years from PostGIS `public.bdppad*` collections, drawn as MVT tiles; the exact clicked-parcel geometry comes from `/vector-api/parquet/collections/<id>/items` |
| `som.js` | SOM analysis panel |
| `flowpath.js` | Flow-path and LS overlay in the SOM panel (`lidar-flowpath` process) |
| `vegetation.js` | Vegetation properties tab of the SOM modal: parcel NDVI series chart (`vegetation-indices` process), per-date statistics and the clipped NDVI image overlay from Planetary Computer |
| `aac.js` | Agriculture Canada crop layer (proxied via `/aac-identify/`) |
| `grhq.js` | GRHQ hydrological network layer |
| `data-catalog.js` | `/data` page: renders `catalog.json` (curated metadata) joined with live API collection lists |
| `chat.js` | Chat panel toggle |
| `chatbot-bridge.js` | `AGRI_SDSS_CONTEXT` banner, analyse prompt, layout fit and greeting override in the chatbot page |
| `nav-inject.js` | Shared nav bar injected into STAC Browser and Chatbot |

### Unified Navigation

`nav-inject.js` is served at `/sdss-nav.js` and injected into every sub-application via nginx `sub_filter`:

- Injected into STAC Browser HTML (`<body>`)
- Injected into Chatbot HTML (`<body>`)
- Provides EN/FR language toggle and links to all pages

### Chatbot ↔ Map Bridge

`chatbot-bridge.js` is injected into the chatbot page via `sub_filter`. It:

- Listens for `AGRI_SDSS_CONTEXT` postMessages. The map does not send them at the moment:
  `sendFeatureContext` in `chat.js` is a stub and its callers are commented out
- Enriches the context with live parcel data and STAC collections, then injects an analysis prompt into the chatbot,
  only for open-data collections (`PUBLIC_COLLECTION_PREFIXES`: `bdppad`, `grhq`,
  `couverture_pedo`, `irda_`, `arda_`, `courbes_`, `stations_hydrometriques`). The
  prompt goes to an external LLM, so any other collection fetches and injects nothing
  and the banner says the layer is not public
- Leaves the chatbot's own requests alone and posts nothing to a parent window. No
  page frames the chatbot, so moving the map or adding tile layers from a reply is
  the job of the map's own chat panel (`chat.js`)
- Fits the chatbot layout under the shared nav: it subtracts `--sdss-nav-height`
  (set by `nav-inject.js`) from the upstream full-height containers, so the page
  itself never scrolls

---

## Proxy Routes

| Path | Proxied To | Notes |
| ------ | ----------- | ------- |
| `/stac/` | `stac-browser:8080/stac/` | Prefix kept (`SB_pathPrefix`); `sub_filter` injects nav |
| `/chatbot/` | `chatbot-frontend:3001` | `sub_filter` injects chatbot-bridge.js and nav |
| `/api/*` and `/{pc_collections_metadata,pc_rendering_config,stac_collections}.json` | `chatbot-backend:8000` | Chatbot SPA uses `window.location.origin` as base URL; nothing else is proxied to the backend. Mirrored in `chatbot/overrides/frontend/nginx.conf` |
| `/sdss/` | `chatbot-backend:8000` | SDSS spatial process routes |
| `/stac-api/` | `stac-api` | Read-only: `GET`/`HEAD`/`OPTIONS`, plus `POST` on `/stac-api/search`; writes get 403 |
| `/vector-api/` | `vector-api` | Used by chatbot-bridge.js and map; `/vector-api/parquet/collections/{id}/invalidate` gets 403 (internal callers only) |
| `/raster-api/` | `raster-api` | Used for tile overlays |
| `/process-api/` | `process-api:5000` | 630s read timeout for long-running processes |
| `/process-api/jobs/` | `process-api:5000/jobs/` | Job status and results by id only: the bare listing answers 404, non-read methods 405 |
| `/aac-identify/` | `agriculture.canada.ca` | CORS proxy for AAC imagery service |
| `/cog/<file>.tif` | static file, `./data/output/raster_cog` | STAC asset hrefs published by process-api and gis-pipeline. Raster extensions only (`.tif`/`.tiff`) — the same directory holds `*.stac.json` publish markers, which the regex excludes. Byte-range capable (native nginx `Range` handling, so GDAL `/vsicurl` reads only the tiles it needs); `Cache-Control: public, max-age=0, must-revalidate` |

The map runs `sentinel-fetch`, `lidar-fetch`, `lidar-flowpath`,
`som-predict-soil` and `pavics-indicators` (growing degree days auto-fill) as
async jobs through `runProcessJob(processId, body)` in
`js/utils.js`. It posts with `Prefer: respond-async`, polls the same-origin
`/process-api/jobs/<id>` path from the `Location` header every 3 s, then
fetches `…/results` and resolves to the same body as a sync call. A failed job throws its message, and polling
stops after 35 min. A `429`, `502`, `503` or `504` while polling is retried
(after `Retry-After` when given), since the job keeps running. A sync `200`
answer is returned as is. Water, pedo, field-match and precipitation
(`msc-observations`) calls stay synchronous. When `pavics-indicators` fails, or
returns no growing degree days total in 500–4000 °C·d, the auto-fill falls back to
`climate-indicators` (sync only) at the parcel centre, through the same
`runProcessJob`.

---

## Rules

### Nginx config rules

- The whole server block is a single-quoted heredoc in `scripts/entrypoint.sh`,
  so `$host`, `$remote_addr` and the like stay nginx variables. Shell values
  cannot be expanded inside it. Ports are patched afterwards with `sed`, which
  rewrites the placeholder `http://<svc>:8080/`. Only stac-api, vector-api and
  raster-api are patched. The stac-browser (8080), chatbot (3001/8000) and
  process-api (5000) targets are literal. Changing one of those means editing
  the script. Compose still passes `STAC_BROWSER_PORT`, `PROCESS_API_PORT`,
  `HOST_PROTOCOL` and `HOST_URL` to `home`, but nothing reads them.
- `/stac-api/` is **read-only**: `limit_except GET OPTIONS`, with a separate
  exact `location = /stac-api/search` that also allows `POST`. Keep it
  that strict; add an exact-match location for any new read-only `POST`. See
  [stac-api/CLAUDE.md](../../stac-api/CLAUDE.md#security).
- `/vector-api/parquet/collections/{id}/invalidate` answers 403 through a
  regex location, which nginx prefers to the `/vector-api/` prefix: only gis-pipeline and
  `scripts/build_duckdb_spatial_index.py` call it, on the internal URL. The
  rest of `/vector-api/`, `POST /vector-api/pedo-properties` included, stays
  public. `make smoke-browser-pages` probes both 403 rules, and that
  `POST /vector-api/pedo-properties` still reaches vector-api (422).
- The chatbot backend is proxied only for `/api/*`, `/sdss/*` and a few root
  JSON documents. `chatbot/overrides/frontend/nginx.conf` mirrors these blocks
  and their timeouts, so change both together.
- Timeouts are sized to the backends: `/api` and `/sdss` 600 s (LLM tool
  loops), `/process-api/` 630 s (gunicorn 600 s + margin), `/vector-api/`
  120 s. `/aac-identify/` connects within 10 s, reads within 30 s and
  never retries another address of the host, so an unreachable
  agriculture.canada.ca answers 504 within 40 s instead of hanging the map and
  outlasting `make smoke-browser-pages`'s client timeout.
- `/process-api/jobs` and `/process-api/jobs/` answer `404`, and
  `/process-api/jobs/…` admits only `GET`, `HEAD` and `OPTIONS` (`405`
  otherwise). A job id is the only key to a job's inputs and results, so
  keep the listing and `DELETE` closed to the public.
- `/cog/<file>.tif` is served statically from `./data/output/raster_cog`,
  mounted at `/usr/share/nginx/cog`. The regex admits only `.tif`/`.tiff`, and
  the location is rate-limited. The route string and the mount are one of the
  [`/cog` copies](../../.claude/rules/python.md#cross-service-contracts), so run
  `make test-repo-consistency` after touching
  either.
- **CORS has one owner per location**, because browsers reject a response with
  two `Access-Control-Allow-Origin` values. stac-api (`CORS_ORIGINS`),
  vector-api (`VECTOR_API_CORS_ORIGINS`) and raster-api (TiTiler) set their own,
  so nginx adds none on `/stac-api/`, `/vector-api/` or `/raster-api/`. nginx
  owns it (`*`) on `/process-api/` and `/cog/`, whose upstreams send none, and
  on `/aac-identify/`, where `proxy_hide_header` drops the origin ArcGIS
  reflects. `make smoke-browser-pages` fails on any duplicate.
- **Redirects stay relative and prefixed.** `absolute_redirect off` keeps
  nginx's own slash redirects (`/stac-api` → `/stac-api/`) from advertising
  `http://` and port 8080 behind Caddy. vector-api has no `root_path`, so
  `proxy_redirect` on `/vector-api/` puts the prefix back into its slash
  redirects. `make smoke-browser-pages` follows each one.
- `sub_filter` needs uncompressed upstream bodies. Keep
  `proxy_set_header Accept-Encoding ""` on every location that uses it.

### Front-end code rules

- Security headers and CSP come from Caddy. A new CDN script on a home page
  must be allowed in `caddy/Caddyfile`'s site policy, which lists unpkg, cdnjs
  and jsdelivr. The API paths have their own, wider policy (see
  [caddy/CLAUDE.md](../../caddy/CLAUDE.md#security-headers)).
- Map entry point: `map.html` loads the vendored and CDN libraries, then
  `/runtime-config.js`, then `js/app.js` as a module. `config.js` merges
  `window.AGRI_CONFIG` over its defaults, and `state.js` holds the shared
  map instance and API bases.
- `chart.umd.min.js` and `turf.min.js` are vendored minified builds. Always
  replace them wholesale, leaving their content untouched. `turf.min.js` is
  `@turf/turf` 7.4.0 from
  jsDelivr (`sha256-XbXdpQIQ+g8lOUZyODukoub83jyela4OIdYtMn/GbQU=`). A
  replacement must be free of `eval` and `new Function`: Caddy's CSP has no
  `'unsafe-eval'`, so such a build loads half-initialised in the browser.
  `test/vendored-csp.test.mjs` checks this.
- `data-catalog.js` drives `/data` from `catalog.json` plus the live
  collection lists.
- `leaflet-offline-sw.js` caches only `/raster-api/` tiles. Keep other APIs out
  of its cache.
- `somRasterBasenames` in `config.js` must match the SIIGSOL COG file names
  gis-pipeline produces.

### Chatbot bridge rules

- `chatbot-bridge.js` runs **inside the chatbot page** (injected into
  `<head>`) and receives `AGRI_SDSS_CONTEXT`. Keep it from wrapping `fetch` or
  `XMLHttpRequest` and from posting to `window.parent`: no page frames the
  chatbot, and the map's own chat panel (`chat.js`) moves the map and adds tile
  layers. `test/chatbot-analyse.test.mjs` checks both.
- It depends on the chatbot's DOM, so re-check it after every
  `CHATBOT_VERSION` bump.
- The `/chatbot/` location hides upstream `X-Frame-Options` and sets
  `SAMEORIGIN` so only same-origin pages can frame it. Keep both.

---

## Development

### Editing Static Files

The HTML, CSS, and JS files in `html/` are served directly by nginx — no build step.
`html/js/` and `html/css/` are bind-mounted read-only directories, so edits are live:
hard-refresh the browser. `map.html`, `data.html`, `about.html` and `report-bug.html`
are bind-mounted one file at a time: the container keeps the old file once `git pull`
or an editor replaces it on disk, so run `docker compose restart home`. `index.html` is
baked into the image (as `index.html.template`), so it needs a rebuild:

```bash
docker compose up -d --build home
```

### Editing the Nginx Config

The nginx server block is generated by `scripts/entrypoint.sh` using a heredoc. Edit the heredoc, then rebuild.

---

## Testing

`make test-home` runs `test/` with Node's test runner in a pinned
`node:24.22.2-alpine` container (no `package.json`); `make test-all` (CI) runs
it too. It links every non-minified `.js` file of `html/js` with the real ES
module linker without running any of them, so an import of a missing export
or module fails the test the way it blanks the map in the browser.

It does not check behaviour, apart from a few small tests:

- `map-i18n.test.mjs`: every key is in both languages, and every
  `data-i18n*` attribute, `_tL()['key']`-style lookup and literal
  `_set…Status('key')` call in `html/js` uses a key the dictionary has.
- `map-zoom.test.mjs`: `formatZoom`.
- `gdd.test.mjs`: `gddYear` respects the ERA5-Land 90-day lag,
  `pickGddValue` returns only the requested year, and `fetchGdd` falls back
  from `pavics-indicators` to `climate-indicators` at the parcel centre when
  Finch fails or gives no total in 500–4000 °C·d.
- `vegetation-season.test.mjs`: `defaultSeason` gives the latest growing
  season, April 1 to October 31 or today.
- `vegetation-panel.test.mjs`: the vegetation tab, on a fake DOM with an
  injected job runner: one job per date range, nothing while a parcel's exact
  outline is loading, the stored parcel under the click once that lookup has
  ended without it, late answers for a previous parcel or date dropped, a
  single overlay, the cloud threshold it sends matches its source line, and
  the BDPPAD-only gate: nothing is sent for a parcel of another collection.
- `parcel-match.test.mjs`: `findParcelAtPoint` returns the parcel containing
  the click or `null`, never a neighbour, with the vendored turf.
- `bdppad-outline.test.mjs`: the SOM panel's NDVI outline. A BDPPAD feature
  is sent as is, any other field is replaced by the BDPPAD parcel covering at
  least half of it, or nothing is sent. A click box, from an AAC cell or a
  feature whose exact outline never came, is replaced by the BDPPAD parcel
  under the click, and only a pending outline lookup asks for a retry.
- `chatbot-analyse.test.mjs`: `chatbot-bridge.js` in a sandbox. The
  "Analyse" button injects a prompt for a BDPPAD parcel, and fetches and
  injects nothing for a collection outside its public list. The bridge leaves
  `fetch` and `XMLHttpRequest` as it found them and posts nothing to its parent
  window.
- `chatbot-layout.test.mjs`: `nav-inject.js` publishes `--sdss-nav-height`,
  and `chatbot-bridge.js` reads it and overrides the upstream full-height
  containers.
- `info-pages.test.mjs`: `welcome-modal.js` in a sandbox. The popup opens
  until it is dismissed by button, backdrop or Escape, ignores the old
  per-version key and shows no version number. `report-bug.html` shows no
  version number outside `src` and `href` attributes and no
  "Version actuelle" or "Current version" text, and every `data-i18n` key it
  uses exists in `T.en` and `T.fr`. `about.html` passes the same two checks
  and mentions "suivi des cultures" in French and "crop monitoring" in
  English.
- `vendored-csp.test.mjs`: no `eval` or `Function` in `html/js/*.min.js`, and
  turf exposes the functions the map calls.

## Troubleshooting

### Sub-application not loading

```bash
# Check that the target service is running
docker compose ps

# Check home nginx logs
docker compose logs home

# Verify proxy config was generated correctly
docker compose exec home cat /etc/nginx/conf.d/default.conf
```

### Nav bar not appearing in STAC Browser or Chatbot

```bash
# Verify sub_filter is working — check that nav injection is in the served HTML
curl -s https://<host>/stac/ | grep sdss-nav.js
```

### Chatbot bridge not loaded

If the chatbot page lacks the Agri-SDSS greeting or the layout fit under the nav, confirm `sub_filter` injected `chatbot-bridge.js`:

```bash
curl -s https://<host>/chatbot/ | grep chatbot-bridge.js
```

### 502 on every API route after recreating a backend

nginx resolves each `proxy_pass` hostname once, at startup, so a recreated backend
container (new IP) is unreachable until `home` restarts:

```bash
docker compose restart home
```

### Environment variable not applied

The entrypoint reads its variables at startup — a rebuild is not needed, but the
container must be recreated to pick up new values:

```bash
docker compose up -d --force-recreate home
```

---

## Technology Stack

- **[nginx:alpine](https://hub.docker.com/_/nginx)** — Web server and reverse proxy
- **[Leaflet](https://leafletjs.com/)** — Interactive map
- **Vanilla JS (ES modules)** — No framework, no build step
- **[Docker](https://www.docker.com/)** — Containerization

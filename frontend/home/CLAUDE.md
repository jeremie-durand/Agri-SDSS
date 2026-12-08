# CLAUDE.md — frontend/home

Service guide for `home`. It specializes the [root CLAUDE.md](../../CLAUDE.md)
and wins wherever the two differ; everything the root file says still applies
unless overridden here.

## Service Overview

`nginx:alpine` on port 8080 (`expose:` only; Caddy is the only way in). It has
three jobs:

1. **Static site:** the Leaflet map (`/` → `map.html`), `/services`
   (`index.html`), `/data`, `/about` and `/report-bug`. Vanilla JS, ES modules,
   no build step.
2. **Single-origin reverse proxy** for every other UI and API. Proxy table,
   request flow and module list: [README.md](README.md). Where the README
   disagrees with `scripts/entrypoint.sh`, trust the script, and fix the
   README when you touch that area.
3. **Glue injected into other apps** with `sub_filter`: the shared nav
   (`/sdss-nav.js`) in STAC Browser and the chatbot, and `chatbot-bridge.js` in
   the chatbot.

No Python here, so the root Python, typing and i18n rules do not apply. The
shared rules that still bind: no `ports:` mapping, service names on
`eoapi-network`, and the `/cog` route contract.

## Common Commands

Run from the repo root.

```bash
make lint-nginx               # Renders entrypoint.sh's config and runs nginx -t
make test-repo-consistency    # /cog route guard (reads entrypoint.sh + compose)
make test-home                # Links html/js as modules, checks map i18n keys (Node, no npm)

docker compose up -d --build home            # After editing entrypoint.sh or index.html
docker compose up -d --force-recreate home   # After changing only env vars
docker compose exec home cat /etc/nginx/conf.d/default.conf   # Generated config

# home has no host port — probe from inside the network
docker run --rm --network eoapi-network curlimages/curl:latest -sI http://home:8080/
```

What needs a rebuild:

| Changed | Action |
| --- | --- |
| `html/js/*`, `html/css/*` | Nothing. The directories are bind-mounted read-only; hard-refresh the browser. |
| `map.html`, `data.html`, `about.html`, `report-bug.html` | `docker compose restart home`. Each is a single-file bind mount, which keeps the old file once `git pull` or an editor replaces it on disk. |
| `html/index.html` | Rebuild. It is baked in as `index.html.template`. |
| `scripts/entrypoint.sh` (nginx config) | Rebuild, then `make lint-nginx`. |
| `PRIMARY_COLLECTION_PREFIX`, `MAP_*` env | `--force-recreate` (written to `/runtime-config.js` at start). |

## The Nginx Config

- The whole server block is a single-quoted heredoc in `scripts/entrypoint.sh`,
  so `$host`, `$remote_addr` and the like stay nginx variables. Shell values
  cannot be expanded inside it. Ports are patched afterwards with `sed`, which
  rewrites the placeholder `http://<svc>:8080/`. Only stac-api, vector-api and
  raster-api are patched. The stac-browser (8080), chatbot (3001/8000) and
  process-api (5000) targets are literal. Changing one of those means editing
  the script. Compose still passes `STAC_BROWSER_PORT`, `PROCESS_API_PORT`,
  `HOST_PROTOCOL` and `HOST_URL` to `home`, but nothing reads them.
- **Upstream IPs are resolved once, at startup.** `proxy_pass` uses literal
  hostnames, so `resolver 127.0.0.11 valid=5s` never applies. Recreating any
  proxied container therefore needs `docker compose restart home` (see the
  root Ops note). Moving to variable-based `proxy_pass` would fix it, but it
  changes how the URI is forwarded, so every location would need rewriting.
- `/stac-api/` is **read-only**: `limit_except GET OPTIONS`, with a separate
  exact `location = /stac-api/search` that also allows `POST`. Do not loosen
  it; add an exact-match location for any new read-only `POST`. See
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
  120 s.
- `/process-api/jobs` and `/process-api/jobs/` answer `404`, and
  `/process-api/jobs/…` admits only `GET`, `HEAD` and `OPTIONS` (`405`
  otherwise). A job id is the only key to a job's inputs and results, so
  never open the listing or `DELETE` publicly.
- `/cog/<file>.tif` is served statically from `./data/output/raster_cog`,
  mounted at `/usr/share/nginx/cog`. The regex admits only `.tif`/`.tiff`, and
  the location is rate-limited. The route string and the mount are one of the
  `/cog` copies, so run `make test-repo-consistency` after touching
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
- Security headers and CSP come from Caddy. A new CDN script on a home page
  must be allowed in `caddy/Caddyfile`'s site policy, which lists unpkg, cdnjs
  and jsdelivr. The API paths have their own, wider policy (see
  [caddy/CLAUDE.md](../../caddy/CLAUDE.md#security-headers)).

## Front-End Code

- Map entry point: `map.html` loads the vendored and CDN libraries, then
  `/runtime-config.js`, then `js/app.js` as a module. `config.js` merges
  `window.AGRI_CONFIG` over its defaults, and `state.js` holds the shared
  map instance and API bases.
- Call backends only through the same-origin proxy paths (`/vector-api/`,
  `/raster-api/`, `/stac-api/`, `/process-api/`, `/aac-identify/`). Never use a
  service host or port.
- `chart.umd.min.js` and `turf.min.js` are vendored minified builds. Replace
  them wholesale; never edit them. `turf.min.js` is `@turf/turf` 7.4.0 from
  jsDelivr (`sha256-XbXdpQIQ+g8lOUZyODukoub83jyela4OIdYtMn/GbQU=`). A
  replacement must not use `eval` or `new Function`: Caddy's CSP has no
  `'unsafe-eval'`, so such a build loads half-initialised in the browser.
  `test/vendored-csp.test.mjs` checks this.
- `data-catalog.js` drives `/data` from `catalog.json` plus the live
  collection lists.
- `leaflet-offline-sw.js` caches only `/raster-api/` tiles. Keep other APIs out
  of its cache.
- `somRasterBasenames` in `config.js` must match the SIIGSOL COG file names
  gis-pipeline produces.

## Language (FR/EN)

- The UI language is `localStorage['sdss-lang']` (`fr` default, or `en`).
  `nav-inject.js` writes it and dispatches `sdss-lang-change` on `window`.
- Each page and script carries its own small `{en, fr}` dictionary and reads
  that key. There is no shared i18n library. Add both languages for every new
  string, and listen for `sdss-lang-change` if the text is visible while the
  toggle is used.
- On the map page, `applyLang` in `map.html` fills elements from the `T`
  dictionary by attribute: `data-i18n` (inner HTML), `data-i18n-title`,
  `data-i18n-aria-label` and `data-i18n-placeholder`. It then dispatches
  `sdss-lang-change` on `window`, so a module that renders status text keeps
  the last key it showed and redraws it on that event.
- `test/map-i18n.test.mjs` (`make test-home`) fails, naming the key, when a
  key is in one language only, or when a `data-i18n*` attribute, a
  `_tL()['key']`-style lookup or a `_set…Status('key')` call with a literal
  key in `html/js` uses a key the dictionary lacks. A computed key is not
  checked, so pass status keys as literals.
- The chatbot UI follows the same key through upstream `I18nContext`, and
  `chatbot-bridge.js` rewrites the greeting. See
  [chatbot/docs/ARCHITECTURE.md](../../chatbot/docs/ARCHITECTURE.md#language-fren).
  Do not add a second mechanism.

## Chatbot ↔ Map Bridge

- `chatbot-bridge.js` runs **inside the chatbot iframe** (injected into
  `<head>`). It receives `AGRI_SDSS_CONTEXT` from the map and posts
  `AGRI_SDSS_ZOOM` / `AGRI_SDSS_TILES` to `window.parent`.
- It depends on the chatbot's DOM and Axios responses, so re-check it after
  every `CHATBOT_VERSION` bump.
- The `/chatbot/` location hides upstream `X-Frame-Options` and sets
  `SAMEORIGIN` so the map can frame it. Keep both.

## Testing

`make test-home` runs `test/` with Node's test runner in a pinned
`node:24.22.2-alpine` container (no `package.json`). It links every
non-minified `.js` file of `html/js` with the real ES module linker without
running any of them, so an import of a missing export or module fails the test
the way it blanks the map in the browser. It does not check behaviour, apart
from a few small tests: `map-i18n.test.mjs` (see [Language](#language-fren)),
`map-zoom.test.mjs` (`formatZoom`), `gdd.test.mjs` (`gddYear` respects the
ERA5-Land 90-day lag, `pickGddValue` returns only the requested year,
`fetchGdd` falls back from `pavics-indicators` to `climate-indicators` at the
parcel centre when Finch fails or gives no total in 500–4000 °C·d),
`vegetation-season.test.mjs`
(`defaultSeason` gives the latest growing season, April 1 to October 31 or
today), `vegetation-panel.test.mjs` (the vegetation tab, on a fake DOM with
an injected job runner: one job per date range, nothing while a parcel's
exact outline is loading, the stored parcel under the click once that lookup
has ended without it, late answers for a previous parcel or date dropped, a single overlay,
the cloud threshold it sends matches its source line, and the BDPPAD-only
gate: nothing is sent for a parcel of another collection),
`hydrology-panel.test.mjs` (the hydrology tab and its flow section, on a fake
DOM with a stubbed `L` and map and an injected process caller: nothing is
sent before the tab is shown, then `water-distance`, `msc-observations` and
`pedo-coverage` once per parcel across tab switches, nothing for an
approximate parcel and loading once the exact outline arrives on the open tab,
the default requests post to `/process-api/processes/<id>/execution` and read
`public.grhq_water_union` items with the padded `bbox`,
a distance draws one dashed line and two markers while `null` draws none and
says so, late answers for a previous parcel change no text or layer, the GRHQ
water request uses `waterBox` (parcel and nearest point padded by 300 m) and
`clipWater` cuts a crossing line at the box edge with the vendored turf and
skips a feature turf cannot clip, no GRHQ request on a `null` distance, a late
GRHQ answer is not added to the next parcel's line, a truncated answer draws
no partial network and a failed or empty one keeps the line and distance,
`nearestStationWithData` skips the nearest station without values and the tab shows its total and day count out of 30, no station
says so without a chart, `drainageShares` groups by the final drainage word
(Très mauvais before Mauvais, any case, non-soil classes under Autre), no soil
class says so, a failed request shows the error on its own section only and
is resent when the tab is shown again while a failure for a previous parcel
changes nothing, stations are ranked by distance in metres, and the language
toggle redraws all three sections without a request; an AAC cell or click box
sends nothing, disables the flow button and shows its message, an outline
still loading leaves the button usable, the run waits for the exact outline
and the open tab updates when its `sdss-parcel-outline` listener is called,
`vector.js` fires that event in the outline lookup's `.finally` (source text),
showing the tab again during a run keeps the button disabled, a flow run that
ends after a parcel change adds no overlay and leaves the next parcel's button
alone, a reset during a run leaves the button usable and removes the previous
parcel's flow overlay; a run shows flow concentration first with the mean
slope and LS, keeps the loading status until its tiles arrive, switching layer
or removing leaves one overlay or none and fetches only that layer's
tilejson, the relief contours scale the elevation by 20, a late layer answer
is dropped, a failing layer tilejson leaves no overlay, keeps the selector and
can be chosen again, the threshold slider updates its
label and legend and rewrites the tile colormap once, with no tilejson or
process request, a threshold moved while the first layer loads applies to it,
the language toggle redraws the legend without a request, `scaThresholdColormap` makes cells below
the threshold transparent and `thresholdLabel` reads 3.0 as "1 000 m" or
"1,000 m"), `parcel-match.test.mjs`
(`findParcelAtPoint` returns the parcel containing the click or `null`, never
a neighbour, with the vendored turf), `bdppad-outline.test.mjs` (`bdppadOutlineFor`,
the vegetation tab's parcel outline: a BDPPAD feature is kept as is, any other
field is replaced by the BDPPAD parcel covering at least half of it, or there
is no outline; a click box, from an AAC cell or a feature whose exact outline never
came, is replaced by the BDPPAD parcel under the click, and only a pending
outline lookup asks for a retry), `chatbot-analyse.test.mjs` (`chatbot-bridge.js` in a sandbox: the
"Analyse" button injects a prompt for a BDPPAD parcel and fetches and injects
nothing for a collection outside its public list), `chatbot-layout.test.mjs`
(`nav-inject.js` publishes `--sdss-nav-height`, and `chatbot-bridge.js` reads
it and overrides the upstream full-height containers), `info-pages.test.mjs`
(`welcome-modal.js` in a sandbox: the popup opens until it is dismissed by
button, backdrop or Escape, ignores the old per-version key and shows no
version number; `report-bug.html` shows no version number outside `src` and
`href` attributes and no "Version actuelle" or "Current version" text, and
every `data-i18n` key it uses exists in `T.en` and `T.fr`; `about.html`
passes the same two checks and mentions "suivi des cultures" in French and
"crop monitoring" in English) and
`vendored-csp.test.mjs` (no `eval` or `Function` in `html/js/*.min.js`, and
turf exposes the functions the map calls).
`make test-all` (CI) runs it. The classic scripts in `html/js` (loaded with a
plain `<script src>`, injected by `sub_filter`, or the service worker) are
parsed as modules too, so they must also be valid module code (strict mode).

Verification:

- `make test-home` for every change under `html/js/`;
- `make lint-nginx` for every `entrypoint.sh` change (CI runs it);
- `make test-repo-consistency` when `/cog` or its mount changes;
- a probe of each touched route from inside `eoapi-network` (status codes
  through `http://home:8080/...`);
- a manual check of the map in a browser, in both languages.

# CLAUDE.md — frontend/home

Service guide for `home`. It specializes the [root CLAUDE.md](../../CLAUDE.md)
and wins wherever the two differ; everything the root file says still applies
unless overridden here.

## Service Overview

`nginx:alpine` on port 8080: the static site, the single-origin reverse proxy
and the glue injected into other apps. Proxy table, request flow and module
list: [README.md](README.md).

This service is nginx and browser JavaScript: the Python, typing and i18n rules
are path-scoped to Python
files in `.claude/rules/`. The shared rules that still bind: no `ports:`
mapping, service names on `eoapi-network`, and the `/cog` route contract.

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

- Before editing `scripts/entrypoint.sh` (the nginx config), read
  [the nginx rules](README.md#nginx-config-rules).
- **Upstream IPs are resolved once, at startup.** `proxy_pass` uses literal
  hostnames, so `resolver 127.0.0.11 valid=5s` has no effect. Recreating any
  proxied container therefore needs `docker compose restart home` (see the
  root Ops note). Moving to variable-based `proxy_pass` would fix it, but it
  changes how the URI is forwarded, so every location would need rewriting.

## Front-End Code

- Before editing `map.html`, `config.js`, `state.js`, `data-catalog.js`,
  `leaflet-offline-sw.js` or the vendored `chart.umd.min.js` and
  `turf.min.js`, or adding a CDN `<script>` to any `html/` page, read
  [the front-end rules](README.md#front-end-code-rules).
- Call backends only through the same-origin proxy paths (`/vector-api/`,
  `/raster-api/`, `/stac-api/`, `/process-api/`, `/aac-identify/`), always
  instead of a service host or port.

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
  Keep it the only mechanism.

## Chatbot ↔ Map Bridge

- Before editing `html/js/chatbot-bridge.js` or the `/chatbot/` location,
  read [the bridge rules](README.md#chatbot-bridge-rules).

## Testing

`make test-home` runs `test/` with Node's test runner in a pinned
`node:24.22.2-alpine` container (no `package.json`), and `make test-all` (CI)
runs it. It links every non-minified `.js` file of `html/js` with the real ES
module linker without running any of them, so an import of a missing export or
module fails the test the way it blanks the map in the browser. Behaviour is
checked only by a few small tests, listed in
[README.md](README.md#testing).

The classic scripts in `html/js` (loaded with a plain `<script src>`, injected
by `sub_filter`, or the service worker) are parsed as modules too, so they must
also be valid module code (strict mode).

Verification:

- `make test-home` for every change under `html/js/`;
- `make lint-nginx` for every `entrypoint.sh` change (CI runs it);
- `make test-repo-consistency` when `/cog` or its mount changes;
- a probe of each touched route from inside `eoapi-network` (status codes
  through `http://home:8080/...`);
- a manual check of the map in a browser, in both languages.

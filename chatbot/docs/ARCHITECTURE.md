# chatbot — Architecture

## Overview

`chatbot` layers Agri-SDSS–specific overrides on top of [OpenGeo-AI-Assistant](https://github.com/jeremie-durand/OpenGeo-AI-Assistant). The upstream chatbot is not forked — it is cloned at Docker build time and the override files replace or extend it.

## Containers

| Service | Internal port | Role |
| --- | --- | --- |
| `chatbot-backend` | 8000 | FastAPI + LLM agent |
| `chatbot-frontend` | 3001 | Vite/React SPA served by nginx |

Both ports are container-internal (`expose:`) and not published to the host. The UI
is reached through Caddy and `home` at `https://<host>/chatbot/`.

## Build-time override pattern

```text
upstream source (cloned at CHATBOT_VERSION)
         │
         ▼
   [upstream code copied into image]
         │
         ▼
chatbot/overrides/   ← layered on top (COPY runs after)
```

Files in `overrides/` with the same relative path as an upstream file **replace** it. New files are additive.

## Dockerfile sed patch

One upstream patch lives in `Dockerfile.chatbot-backend`, not in `overrides/`:
two `sed` commands rewrite the deprecated `datetime.utcnow()` calls in upstream
`fastapi_app.py` to `datetime.now(timezone.utc)` and add the `timezone`
import. Shadowing the whole module would freeze it at one upstream tag; the
`sed` keeps upstream's file. `sed` exits 0 when its pattern no longer matches,
so after an upgrade check that the rewritten lines are still present.

## Backend rules

- `/sdss/query` bypasses upstream's router agent entirely. It pre-fetches the
  process-api catalog and schemas into the system prompt, then runs up to 6
  tool-calling rounds against `LLM_BASE_URL` with the `openai` client — whatever
  `LLM_PROVIDER` says, the endpoint must be OpenAI-compatible.
- Tool calls that Llama/Ollama returns as JSON text are recovered by
  `_extract_text_tool_call()`; keep that fallback when changing the loop.
- Small models also send `array`/`object` process inputs as strings
  (`"products": "['dtm']"`). `_coerce_process_inputs()` decodes them with the
  schema types the catalog pass collects, and leaves every other value as
  sent; keep it on `execute_pygeoapi_process` calls when changing the loop.
- `_TOOL_DEFS` and `_TOOL_FNS` in `sdss_api.py` are what the LLM sees. Adding a
  tool means a function in `tools_registry.py` **and** entries in both. A
  tool's docstring is its description to the LLM (`inspect.getdoc`), so keep
  it written for the model.
- The `tools/` helpers and the four `NotImplementedError` stubs in
  `tools_registry.py` are not wired into any tool yet; treat them as dormant.

## Feature-lookup gate

Upstream's `/api/query` can route a message to `gis_feature_query`, which
fetches a vector-api feature and puts its attributes in the LLM prompt.
`sdss_main.py` wraps `routers.query.classify_router_action` with
`public_collections.gate_feature_lookup`. A collection outside
`PUBLIC_COLLECTION_PREFIXES`, or a collection or feature id that is not a plain
identifier, is refused before any fetch. Upstream puts both ids into the URL
unescaped, so an id with `..` would reach a private table. On a refusal, the
question the LLM answers is replaced by a "not public" one.

## Override layout

```text
overrides/
├── backend/                       # all additive — no upstream counterpart
│   ├── entrypoint.sh              # starts local Ollama only when LLM_BASE_URL targets :11434
│   ├── sdss_main.py               # uvicorn entry point; mounts the SDSS router + locale middleware
│   ├── sdss_api.py                # /sdss/* router for OGC API - Processes queries
│   ├── sitecustomize.py           # auto-imported at startup; fixes the MODIS NDVI rescale range
│   ├── tools_registry.py          # process-api tool functions used by sdss_api.py
│   └── tools/
│       ├── __init__.py            # re-exports the tool helpers
│       ├── land_use_analyzer.py   # STAC items + parcel GeoJSON → LandUseHistory
│       ├── quebec_zones.py        # region name → bounding box
│       └── som_predictor.py       # raster-api SOM response → SomPrediction
└── frontend/
    └── nginx.conf                 # replaces upstream; proxies /api/* → backend:8000
```

Every backend override is **additive** — none shadows an upstream path, so upstream
refactors cannot silently change their behaviour. `nginx.conf` is the only file that
replaces an upstream counterpart, and so the only one to diff on an upgrade.

`vite.config.ts` used to sit here too, carrying the Vite 8 / Rolldown build fixes. Those
were upstreamed in `v0.2.1-alpha`, which also strips `console` output from production
bundles, so the override was deleted rather than kept in sync.

## Internal service wiring

The backend reaches other Agri-SDSS services over the Docker Compose network. The
URLs are set in `docker-compose.yml` from each target's port variable:

| Env var | Docker URL |
| --- | --- |
| `STAC_API_URL` | `http://stac-api:${STAC_API_PORT}` (8081) |
| `RASTER_API_INTERNAL_URL` | `http://raster-api:${RASTER_API_PORT}` (8082) |
| `VECTOR_API_INTERNAL_URL`, `VECTOR_API_URL` | `http://vector-api:${VECTOR_API_PORT}` (8083) |
| `PYGEOAPI_INTERNAL_URL` | `http://process-api:5000` |
| `CHATBOT_PROCESS_WAIT_SECONDS` | not a URL: how long the process tool waits for a job (default 480) |

`VECTOR_API_URL` is the name upstream reads; `VECTOR_API_INTERNAL_URL` is ours.

## SDSS tools

The `/sdss/query` agent loop in `sdss_api.py` exposes these `tools_registry.py`
functions to the LLM through its own `_TOOL_DEFS` / `_TOOL_FNS` tables. Each
tool's description is its docstring, cleaned by `inspect.getdoc`.

| Tool | Description |
| --- | --- |
| `list_pygeoapi_processes` | Discover available OGC processes on process-api |
| `get_process_schema` | Fetch input/output schema for one process |
| `execute_pygeoapi_process` | Execute a process with given inputs |

`execute_pygeoapi_process` sends `Prefer: respond-async`. A process without
async support (`water-distance`, the climate processes…) answers `200`, and the
tool returns that body. Every async-capable process (listed in
[process-api/CLAUDE.md](../../process-api/CLAUDE.md#execution-model)) answers
`201`: the tool takes the job id from the `Location` header and polls
`{PYGEOAPI_INTERNAL_URL}/jobs/<id>` every 3 s, never the public origin that
header names, then returns the `/results` body. A `failed` job raises
`ProcessJobFailedError` with the job's message, which the loop hands to the model as
`{"error": …}`. Every request carries `Accept-Language`.

The wait is capped by `CHATBOT_PROCESS_WAIT_SECONDS` (default 480, below the
600 s `/sdss` proxy timeout). `/sdss/query` starts that budget once per request
(`start_process_wait_budget()`), and every process call of the request draws
on what is left of it. At the cap the tool returns
`{"job_id", "job_url", "status", "message"}`: `job_url` is the public
`Location` the user can follow, and the English message tells the model not to
run the process again. The job keeps running on `process-worker`. Each HTTP
request keeps its 30 s timeout, so a sync-only process slower than that still
fails.

Domain-specific stubs (`predict_soil_organic_matter`, `query_agricultural_parcels`, `search_soil_datasets`, `run_som_process`) exist in the same file but are not wired into any tool yet.

## Key data sources

- **Agricultural parcels** — Vector API parquet collection `bdppad_v03_an_2023_s_20250120`
- **Soil datasets** — STAC collection `siigsol`
- **Earth observation** — STAC collections `sentinel2_eo_products` (Sentinel-2 imagery) and `lidar_quebec` (Quebec LiDAR)
- **Demo** — STAC collection `demo_collection`

## Map integration

The map bridge is owned by `home`, not by the chatbot: `frontend/home/html/js/chatbot-bridge.js`
is injected into the chatbot page, where it fits the layout, rewrites the greeting and turns
an `AGRI_SDSS_CONTEXT` message into an analysis prompt. It posts nothing back to a parent
window. The map's own chat panel (`chat.js`) calls the backend directly, then zooms the map
and adds tile layers itself. See [frontend/home/README.md](../../frontend/home/README.md).

## LLM configuration

The backend is provider-agnostic via the upstream framework:

| Variable | Default | Description |
| --- | --- | --- |
| `LLM_PROVIDER` | `openai` | Provider name |
| `LLM_API_KEY` | — | API key |
| `LLM_MODEL` | — | Model identifier |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | Override for local models |
| `LLM_MAX_TOKENS` | `1000` | Max tokens per response |

## Language (FR/EN)

Language is shared between `home` and the chatbot through `localStorage` — which works
only because every sub-application is proxied through the single `home` origin.

| Step | Who | What |
| --- | --- | --- |
| 1 | `nav-inject.js` (home) | writes `localStorage['sdss-lang']` (`fr` \| `en`) and dispatches an `sdss-lang-change` CustomEvent on `window` |
| 2 | upstream `i18n/I18nContext.tsx` | reads the same key on mount, then listens for `sdss-lang-change` (same tab) and `storage` (other tabs) |
| 3 | `chatbot-bridge.js` | maps the key to an `Accept-Language` header on its own API calls |
| 4 | `LocaleASGIMiddleware` (`sdss_main.py`) | binds the request locale so backend messages come back translated |

Upstream's `I18nContext` is written against this contract on purpose (it names
`sdss-lang` and `sdss-lang-change` directly), so the chatbot UI follows the home nav
toggle with no extra wiring on our side. Do not add a second language mechanism.

**Greeting override:** the chat greeting is the one string we deliberately override.
Upstream owns and translates it (`chat.welcome`), but its wording is generic
("OpenGeo AI Assistant"); `chatbot-bridge.js` rewrites it after render so the user sees
Agri-SDSS branding and the Québec framing in both languages.

This is a permanent override, not a workaround — keep it across upgrades. It matches
upstream's greeting *and* its own output, so it stays correct whether upstream fixes the
greeting at mount (older builds) or re-translates it on every language switch, and its
`MutationObserver` is loop-safe because it writes nothing once the text already matches.
If upstream ever changes its greeting wording, add the new opening words to `SNIPPETS`.

## Upstream upgrade process

A daily GitHub Actions workflow ([`chatbot-release-watcher.yml`](../../.github/workflows/chatbot-release-watcher.yml)) monitors `OpenGeo-AI-Assistant` releases and auto-opens a PR bumping `CHATBOT_VERSION` in the four pinned files:

- `.env.example`
- `docker-compose.yml`
- `chatbot/Dockerfile.chatbot-backend`
- `chatbot/Dockerfile.chatbot-frontend`

`.env.ci` does not pin the version — CI inherits the `docker-compose.yml` default. Your
local `.env` is untracked, so bump it by hand as well.

Before merging:

1. Run the Security workflow by hand (`workflow_dispatch`) on the bump branch. The
   release watcher opens its PR with the default `GITHUB_TOKEN`, so GitHub starts no
   pull-request workflow on it, and the CVE scan runs only on schedule or by hand.
   The CVE and secret scans pass.
2. `verify-overrides` passes in that run: no backend override, and no frontend file
   other than `nginx.conf`, shadows a path at the new tag (see
   [The Override Rule](../CLAUDE.md#the-override-rule))
3. `docker compose build chatbot-backend` succeeds
4. `make test-chatbot` passes
5. All chatbot tools resolve correctly against internal APIs
6. Open `/chatbot/` and confirm the page has no scrollbar: `chatbot-bridge.js`
   overrides the heights of `#root`, `.app-container`, `.app`, `.right`,
   `.center` and `.landing-container` and assumes the 64 px `.top-header`, so an
   upstream layout change can break it
7. `routers.query` still imports `classify_router_action` by name from
   `services.query_pipeline.routing`, and its `gis_feature_query` branch still
   fetches the feature from vector-api. `sdss_main.py` wraps that binding so a
   non-public collection is never fetched; `test_public_collections.py` fails
   if the wrapper is no longer what `/api/query` calls

To upgrade manually: bump `CHATBOT_VERSION` in the four files above plus `.env`, then
rebuild. Diff the upstream counterpart of `nginx.conf`, the only file an override
replaces, to catch interface drift.

Development guidelines and test commands are in [CLAUDE.md](../CLAUDE.md).

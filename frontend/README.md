# frontend

Browser-facing services for Agri-SDSS. Three UIs, all served under a single origin via the `home` nginx reverse proxy.

**Port**: 8080 (`home`, container-internal `expose:` — not published to the host) |
**HTTPS**: via Caddy at :443, the single public entry point

## Services

| Service | Path | Description |
| --- | --- | --- |
| `home` | `/` | Leaflet map page, nginx reverse proxy for all frontends and APIs |
| `stac-browser` | `/stac/` | STAC catalog explorer (Vue.js, official radiantearth/stac-browser image) |
| `chatbot-frontend` | `/chatbot/` | AI assistant UI (Vite/React, served by nginx) |

## Start

```bash
docker compose up -d home stac-browser chatbot-frontend
```

## What it does

- `home` proxies `/stac/` → stac-browser, `/chatbot/` → chatbot-frontend, `/api/` and `/chat/` → chatbot-backend
- The Leaflet map has its own chat panel (`chat.js`); the AI Assistant page (`/chatbot/`) gets `chatbot-bridge.js` injected for its layout, greeting and analyse prompt
- STAC Browser auto-connects to the STAC API and renders collection/item pages with map footprints

## Docs

→ [Tile caching](docs/tiles_generation_cache.md)  
→ [GeoParquet in Leaflet](docs/read_geoparquet_with_leaflet.md)  

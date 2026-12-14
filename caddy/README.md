# caddy

Public entry point for the Agri-SDSS platform. It terminates TLS, redirects
HTTP to HTTPS, applies per-IP rate limits on the process-api, chatbot and COG
routes, and sets the security headers.

**Who uses it**: every browser and external client — the home pages, the map,
the chatbot UI, STAC Browser, OGC clients and GDAL `/vsicurl` readers. Internal
services talk to each other over `eoapi-network` and always bypass Caddy.

**Port**: 443 (HTTPS) / 80 (redirect) | **Requires**: `home` frontend service running as upstream

## Start

```bash
docker compose up -d caddy
```

## What it does

- Terminates TLS — self-signed (`tls internal`) by default for `localhost`; for a
  real domain, set `SITE_ADDRESS` and `ACME_EMAIL` in `.env` and Caddy issues a
  Let's Encrypt certificate (see
  [Deployment: TLS](../docs/DEPLOYMENT.md#3-tls--caddy))
- Proxies all traffic to the `home` service, which routes to individual APIs
- Rate-limits OGC process execution: 10 req/min per IP on `POST /process-api/processes/*/execution`
- Rate-limits the chatbot per IP: 10 req/min on the LLM agent loop (`POST /api/query`,
  `/api/process-comparison-query`, `/api/geoint/*`, `/sdss/*`), 30 req/min on catalogue
  searches, 60 req/min on `GET /api/*`. These zones are the chatbot's only working
  per-IP limit — the backend's own limiter keys on `request.client.host`, which behind
  this proxy is always the `home` container IP, so it degrades to one shared bucket
- Rate-limits public COG downloads: 30 req/min per IP on `GET /cog/*`, which serves
  raster files (up to 2.49 GB) with no auth. Ranged reads from GDAL's `/vsicurl`
  stay well under that; the zone exists to bound a client that pulls whole
  multi-gigabyte files in a loop
- Sets security headers: HSTS, `X-Frame-Options`, `X-Content-Type-Options`, CSP

## Example

Check the security headers on the local stack:

```bash
curl -skI https://localhost/ | grep -iE '^(strict-transport-security|content-security-policy|x-frame-options):'
```

Expected output (the CSP value is truncated here with `…`):

```text
content-security-policy: default-src 'self'; script-src 'self' 'unsafe-inline' …
strict-transport-security: max-age=31536000; includeSubDomains
x-frame-options: SAMEORIGIN
```

## Configuration

`Caddyfile` — production config  
`Caddyfile.test` — shorter rate-limit windows for integration tests

## API page CSP origins

The API policy (`/stac-api/*`, `/vector-api/*`, `/raster-api/*`,
`/process-api/*`) adds to the site policy what the upstream TiPg and TiTiler
HTML templates load:

- `script-src`: `files.dnr.state.mn.us` (Bootstrap JS), `d3js.org` and
  `api.mapbox.com` (TiTiler viewers)
- `style-src`: cdnjs and `api.mapbox.com`
- `font-src`: `api.mapbox.com` (Assembly's Open Sans)
- `connect-src`: `tile.openstreetmap.org`
- `worker-src 'self' blob:` for MapLibre

## Rate-limit tests

`make test-caddy` works against the running stack:

1. It copies `Caddyfile.test` into the container and hot-reloads Caddy with it.
2. It runs `caddy/test/` from a `python:3.13-slim` container on
   `eoapi-network` against `https://caddy`, after installing the pinned
   `requirements-caddy-test.txt`.
3. It reloads the production `Caddyfile`.

Step 3 runs even when tests fail, and the target still exits non-zero.

## Docs

→ [Deployment guide](../docs/DEPLOYMENT.md)

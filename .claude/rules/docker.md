---
paths:
  - "docker-compose*.yml"
  - "**/Dockerfile*"
  - ".env*"
  - "**/scripts/entrypoint.sh"
  - "chatbot/overrides/**/entrypoint.sh"
  - "**/nginx.conf"
  - "process-api/scripts/start.sh"
---

# Container rules

Applies to compose files, Dockerfiles, `.env` templates and service
entrypoints. A service `CLAUDE.md` wins where it differs. The root
`CLAUDE.md` holds the public-origin, `.env` secrets, `DB_USER` and rebuild
rules; this file adds what applies when editing these files.

## Security

- Backend services always use `expose:` only; `ports:` belongs to Caddy alone.
- Secrets (`LLM_API_KEY`, `OPENEO_REFRESH_TOKEN`, DB passwords) always go in
  `.env`, and compose files, Dockerfiles and `.env.example` reference them by name.
- Containers run with `no-new-privileges:true` and explicit CPU/memory limits;
  keep both on any service you add or change.
- CORS, rate limiting, auth and the pre-deploy checklist are in
  [docs/DEPLOYMENT.md](../../docs/DEPLOYMENT.md#6-security-checklist).

## Configuration

Configuration lives in `.env` (template: `.env.example`; CI values: `.env.ci`).

## Linting

```bash
make lint-dockerfiles        # hadolint on the chatbot Dockerfiles
make lint-nginx              # nginx -t on the generated home and chatbot-frontend configs
```

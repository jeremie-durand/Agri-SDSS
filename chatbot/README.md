# chatbot

Full-stack AI-powered geospatial assistant for Agri-SDSS. Provides a conversational interface for querying data.

Used by the `/chatbot/` page served through `home`, and by the chat panel of the
home map, whose `chat.js` posts to `/sdss/query` or `/api/query`.

Built on [OpenGeo-AI-Assistant](https://github.com/jeremie-durand/OpenGeo-AI-Assistant) with MOS-specific overrides layered at Docker build time.

**Backend port**: 8000 | **Frontend port**: 3001 — both container-internal (`expose:`),
not published to the host. The UI is reached through Caddy at `https://<host>/chatbot/`.

## Start

```bash
docker compose up -d chatbot-backend chatbot-frontend
```

## Example

Ask the backend one question from inside `eoapi-network` (the `X-API-Key` header
is checked only when `ENABLE_AUTH=true`; the answer is in the `response` field):

```bash
API_KEY=$(grep '^API_KEY=' .env | cut -d= -f2-)
docker run --rm --network eoapi-network curlimages/curl:latest -s --max-time 300 \
  -H "Content-Type: application/json" -H "X-API-Key: $API_KEY" \
  -d '{"query": "Bonjour"}' http://chatbot-backend:8000/sdss/query
```

## Configuration

| Variable | Description |
| --- | --- |
| `LLM_PROVIDER` | LLM provider (e.g. `openai`) |
| `LLM_API_KEY` | API key |
| `LLM_MODEL` | Model identifier |
| `CHATBOT_VERSION` | Upstream release tag to clone at build time |

## Test

```bash
make test-chatbot
```

## Docs

→ [Architecture & override system](docs/ARCHITECTURE.md)

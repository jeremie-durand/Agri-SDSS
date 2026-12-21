# CLAUDE.md

Guidance for Claude Code (claude.ai/code): rules shared by the whole platform.
Each microservice keeps its own `CLAUDE.md` for service-specific detail.

Work from inside the service directory you are changing, and read that service's
`CLAUDE.md` first — it wins over this file and over `.claude/rules/` wherever
they differ. Claude Code loads a nested `CLAUDE.md` automatically when it touches
files in that subtree, but read it up front when planning a change, before
opening any file.

| Service | Service guide |
| --- | --- |
| `gis-pipeline` | [gis-pipeline/CLAUDE.md](gis-pipeline/CLAUDE.md) |
| `chatbot` | [chatbot/CLAUDE.md](chatbot/CLAUDE.md) |
| `stac-api` | [stac-api/CLAUDE.md](stac-api/CLAUDE.md) |
| `vector-api` | [vector-api/CLAUDE.md](vector-api/CLAUDE.md) |
| `raster-api` | [raster-api/CLAUDE.md](raster-api/CLAUDE.md) |
| `process-api` | [process-api/CLAUDE.md](process-api/CLAUDE.md) |
| `frontend/home` | [frontend/home/CLAUDE.md](frontend/home/CLAUDE.md) |
| `agri_i18n` | — [docs/I18N.md](docs/I18N.md) |
| `caddy` | [caddy/CLAUDE.md](caddy/CLAUDE.md) |

A `—` means no service guide yet: fall back to this file plus the linked README.
When a service gains rules of its own, create its `CLAUDE.md` and update this
table — service-specific rules always go in that service's guide.

Shared rules live in `.claude/rules/` and load only when a matching file is
read or edited. Read the matching ones up front when planning a change:

| Rule file | Loads for | Holds |
| --- | --- | --- |
| [python.md](.claude/rules/python.md) | `*.py`, requirements, `mypy.ini` | style, typing, logging, gettext, dependencies, cross-service contracts |
| [testing.md](.claude/rules/testing.md) | Python tests, `conftest.py`, `pytest.ini` | pytest style, running tests, what `make test-repo-consistency` guards |
| [docker.md](.claude/rules/docker.md) | compose, Dockerfiles, `.env*`, entrypoints, `nginx.conf` | `expose:` only, `no-new-privileges` and limits, secrets kept out of compose files, linting |

Where a doc disagrees with the code, trust the code, and fix the doc when you
touch that area.

## Project Overview

Agri-SDSS is a geospatial data platform for sustainable agriculture research in
Quebec, built as a **pipeline → storage → API → frontend** chain. Services, ports,
data flow and technology choices are in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md); deployment, credentials and restore
procedures in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md); integrated data sources in
[docs/data/CATALOG.md](docs/data/CATALOG.md). Read the relevant one before relying
on a detail from memory.

User-facing API messages are **French by default**, translated with gettext
through `agri_i18n` ([docs/I18N.md](docs/I18N.md); coding rules in
[python.md](.claude/rules/python.md#internationalization)).

## Git Workflow

Branches and commit prefixes are in
[docs/CONTRIBUTING.md](docs/CONTRIBUTING.md#submitting-changes); PRs target
`develop`.

- **The developer commits, pushes and opens PRs.** Leave changes uncommitted in the
  working tree and let the developer do it; create a branch only when asked in
  that turn.
- **The issue workflow is the one exception.** `/github-issues` writes an
  OpenSpec proposal on a new issue branch; `/github-issues-apply` implements it
  and commits each task group. Pushing and opening the PR stay with the developer.

CI (`.github/workflows/action.yml`) runs `pre-commit run --all-files` and checks
`ARGS.md` sync, i18n catalogs, nginx configs, image builds, the stac-browser smoke
test and `make test-all`.

## Review Before Handoff

After changing any file that is not Markdown documentation, Claude **MUST** run
the `agri-reviewer` subagent
([.claude/agents/agri-reviewer.md](.claude/agents/agri-reviewer.md))
on the uncommitted changes before reporting the work as done. Run the tests
first. The reviewer only judges them; running them is your job.
Run `pre-commit run --all-files` too, and the hook tools pinned in
`.pre-commit-config.yaml` on every untracked file: pre-commit checks tracked
files only, and CI fails on a new file it would reformat. Tell the reviewer
which untracked files they ran on.

- Fix every `blocking` finding, then run `agri-reviewer` once more.
- Stop after that second pass. List any finding still open in the
  handoff message, and the developer decides before committing.
- A diff that touches only Markdown documentation is exempt.
- `/github-issues-apply` follows its own per-group review rules (its `SKILL.md`).

## Common Commands

### Ops

```bash
docker compose up -d              # Start all services
docker compose up -d <service>    # Start one service
docker compose build              # Rebuild images (make build also creates data dirs)
docker compose logs -f <service>  # Follow logs
make release-notes FROM=v2.1.2 TO=v2.2.0  # Release body (docs/CONTRIBUTING.md#release-notes)
make smoke-entrypoints            # Verify every service entrypoint still imports
make smoke-stac-browser           # Start stac-browser and probe /stac/, its config and bundle
make smoke-browser-pages          # API pages via home: one CORS header, prefixed links, CSP, 403 on stac-api writes
make smoke-catalogs               # Open every collection and process via home (ALL=1 walks all Parquet),
                                  # and check STAC asset hrefs are on HOST_PROTOCOL://HOST_URL

# home has no published port — reach it from inside the Docker network
docker run --rm --network eoapi-network curlimages/curl:latest -sI http://home:8080/
```

A `git pull` alone does not update a running service: images carry the code, so
rebuild the changed service (`docker compose up -d --build <service>`).

Recreating any API container (`stac-api`, `vector-api`, `raster-api`,
`process-api`) changes its IP and `home` nginx keeps the old one (502), so run
`docker compose restart home` afterwards — also after a dependency recreate by
`make test-chatbot` or `docker compose run --build`.

### Tests

```bash
make test-all               # Everything CI runs
make test-<service>         # gis-pipeline|stac-api|vector-api|raster-api|process-api|chatbot|i18n|home
make test-repo-consistency  # Code duplicated across services (list in .claude/rules/testing.md)
make test-caddy             # Rate-limit integration tests (hot-reloads Caddyfile.test)
make test-scripts           # Unit tests of scripts/: release notes and the smoke scripts' pure helpers
```

### Code Quality

```bash
pre-commit run --all-files   # ruff (--fix), isort (black profile), black, markdownlint
make lint-md                 # markdownlint only
make generate-args           # Regenerate gis-pipeline/docs/ARGS.md from the CLI parser
make i18n-check              # Catalogs cover the source, no dynamic msgids
make scan-secrets            # Trivy secret scan over the repo
```

## Architecture

- Services talk to each other over the `eoapi-network` Compose network using
  **service names** (`database`, `stac-api`, …) and the internal ports listed in
  [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#services), always instead of host ports.
- The `home` nginx is the single entry point for all frontends — proxy routes,
  nav injection and the chatbot bridge (`AGRI_SDSS_CONTEXT`) are documented in
  [frontend/home/README.md](frontend/home/README.md).

Configuration lives in `.env` ([docker.md](.claude/rules/docker.md#configuration)).
Three contracts matter more than the rest:

- **Public origin** — STAC hrefs always come from `HOST_PROTOCOL://HOST_URL`,
  instead of container paths, and `FORWARDED_ALLOW_IPS` stays set or uvicorn
  advertises `http://` ([python.md](.claude/rules/python.md#cross-service-contracts)).
- **Database credentials** — backends always use the least-privileged `DB_USER`
  role instead of the superuser; compose maps it onto each service's `POSTGRES_USER`
  ([docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#database-credential-model)).
- **The `/cog` route** is duplicated across files
  ([python.md](.claude/rules/python.md#cross-service-contracts)).

### Structure

```text
agri_i18n/        Shared gettext package (catalogs, middleware, CI check)
caddy/            Caddyfile, rate-limit test config
chatbot/          Overrides on a cloned upstream + tests
data/             input/, output/raster_cog/, duckdb/ — gitignored payloads
docs/             ARCHITECTURE, DEPLOYMENT, I18N, data catalog and guides
frontend/home/    Nginx entry point + Leaflet map page
gis-pipeline/     Ingestion CLI (src/ layout)
process-api/      PyGeoAPI processes/ and config/
raster-api/       TiTiler wiring (src/)
scripts/          DB role creation, spatial index builds, restore helpers
stac-api/         stac-fastapi wiring (src/)
vector-api/       TiPg + DuckDB routers (src/)
```

Each Python service has `Dockerfile.<service>`, `requirements-<service>*.txt`,
`pytest.ini`, `test/`, `README.md`, `CLAUDE.md`, and `docs/` when needed.

Service boundaries are hard:

- **No service imports another service's Python code.** `agri_i18n` is the only
  shared package (used by `process-api`, `vector-api`, `raster-api` and
  `chatbot`); `scripts/` is operator tooling run standalone, not a library to
  import from.
- Reuse across services happens over HTTP, through the internal service URLs
  already wired in `docker-compose.yml` — not by reaching into a sibling
  directory. "Reuse existing utilities" in [Key Patterns](#key-patterns-to-follow)
  means within the service, or in `agri_i18n`.
- Duplication that must stay in sync across services gets a consistency test
  instead of a shared import — see `make test-repo-consistency` for the `/cog`
  route.

## Key Patterns to Follow

- Keep changes minimal and scoped.
- Reuse existing utilities and patterns instead of adding parallel ones.
- Always update or add tests when modifying logic — unit tests for pure logic,
  integration tests for API endpoints, mocked tests when external services are
  involved.
- Write an inline comment only when a reader would otherwise delete or break the
  code, and name what would go wrong; otherwise let naming carry the meaning.

## Security Considerations

- **Only `80`/`443` (Caddy) are public**, and secrets live only in the
  gitignored `.env`: keep them out of commits, logs and tests.
- Container rules (`expose:` only, `no-new-privileges`, CPU/memory limits) are
  in [docker.md](.claude/rules/docker.md#security); the pre-deploy checklist is
  in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#6-security-checklist).

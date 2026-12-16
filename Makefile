build:
	mkdir -p data/input data/duckdb/duckdb_extensions data/output/raster_cog data/output/hyperspectral
	docker compose build || docker compose build

test-all: test-i18n test-home test-gis-pipeline test-hyperspectral test-stac-api test-vector-api test-raster-api test-process-api test-repo-consistency test-scripts test-chatbot
	docker compose up -d --force-recreate --wait vector-api raster-api process-api
	docker compose restart home

test-gis-pipeline:
	docker compose run --build --rm gis-pipeline pytest gis_pipeline/test/ -v

test-hyperspectral:
	docker compose run --build --rm --no-deps hyperspectral pytest test/ -v

test-repo-consistency:
	docker compose run --rm --no-deps -T -v $(CURDIR):/repo -w /repo \
		process-api pytest process-api/test/test_cog_route_consistency.py \
		process-api/test/test_babel_pin_consistency.py -v -rs -p no:cacheprovider
	docker compose run --rm --no-deps -T -v $(CURDIR):/repo -w /repo \
		-e PYTHONPATH=/app vector-api \
		pytest vector-api/test/test_memory_defaults_consistency.py \
		vector-api/test/test_private_tables_consistency.py \
		vector-api/test/test_materialize_copy_consistency.py -v -rs -p no:cacheprovider
	docker compose run --rm --no-deps -T -v $(CURDIR):/repo -w /repo \
		process-api pytest caddy/test/test_dockerfile_version_consistency.py -v -p no:cacheprovider
	docker compose run --rm --no-deps -T -v $(CURDIR):/repo -w /repo \
		process-api pytest scripts/test/test_database_pgdata_consistency.py -v -p no:cacheprovider
	docker compose run --rm --no-deps -T -v $(CURDIR):/repo -w /repo \
		process-api pytest chatbot/test/test_public_prefixes_consistency.py \
		chatbot/test/test_compose_urls_consistency.py -v -rs -p no:cacheprovider

test-scripts:
	docker compose run --rm --no-deps -T -v $(CURDIR):/repo -w /repo \
		process-api pytest scripts/test/test_release_notes.py \
		scripts/test/test_smoke_browser_pages.py scripts/test/test_smoke_catalogs.py -v \
		-o pythonpath=scripts -p no:cacheprovider

# GitHub release body for the PRs merged between two refs, grouped by service.
# Git runs on the host (no image ships it); the script reads its output on stdin.
RELEASE_REMOTE = $(shell git remote | grep -qx upstream && echo upstream || echo origin)
RELEASE_REPO ?= $(shell git remote get-url $(RELEASE_REMOTE) | sed -E \
	's#^(https://([^@/]*@)?github\.com/|git@github\.com:|ssh://git@github\.com/)##; s#\.git$$##')

release-notes:
	@if [ -z "$(FROM)" ] || [ -z "$(TO)" ]; then \
		echo "usage: make release-notes FROM=<tag> TO=<ref> [RELEASE_REPO=<owner>/<repo>]" >&2; \
		exit 2; \
	fi
	@for ref in "$(FROM)" "$(TO)"; do \
		git rev-parse --verify --quiet "$$ref^{commit}" >/dev/null \
			|| { echo "unknown ref: $$ref (fetch the tags first)" >&2; exit 2; }; \
	done
	@echo "$(RELEASE_REPO)" | grep -Eqx '[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+' \
		|| { echo "RELEASE_REPO is not <owner>/<repo>; set RELEASE_REPO=<owner>/<repo>" >&2; exit 2; }
	@git log --merges --diff-merges=first-parent --name-only \
		--format='%x1e%H%n%B%x1f' $(FROM)..$(TO) \
		| docker compose run --rm --no-deps -T -v $(CURDIR):/repo -w /repo \
		process-api python scripts/release_notes.py \
		--from $(FROM) --to $(TO) --repo $(RELEASE_REPO)

generate-args:
	docker compose run --build --rm --no-deps \
		-v $(CURDIR)/gis-pipeline/docs:/app/docs \
		gis-pipeline python3 -m gis_pipeline.generate_args_md

# REQUIRE_INTEGRATION=1 turns a skip for a missing database or missing admin
# credentials into a failure, so CI cannot pass on skipped integration tests.
test-stac-api:
	docker compose run --build --rm -e REQUIRE_INTEGRATION=1 \
		stac-api pytest stac_api/test/ -v --cov --cov-report=term-missing

test-vector-api:
	docker compose run --build --rm vector-api sh -c \
		"mypy && pytest vector_api/test/ -v --cov"

test-raster-api:
	docker compose run --build --rm \
		raster-api pytest raster_api/test/ -v --cov --cov-report=term-missing

test-process-api:
	docker compose run --build --rm process-api pytest process_api/test/ -v

test-chatbot:
	docker compose run --build --rm \
		chatbot-backend pytest chatbot/test/ -v --cov --cov-report=term-missing

test-home:
	docker run --rm -v $(CURDIR)/frontend/home:/home:ro -w /home node:24.22.2-alpine \
		node --experimental-vm-modules --disable-warning=ExperimentalWarning --test 'test/*.test.mjs'

# check.py is an authoring tool kept out of every image, so its tests mount it.
# REQUIRE_INTEGRATION=1 fails, rather than skips, a test whose artifact is missing.
test-i18n:
	docker compose run --build --rm --no-deps -e REQUIRE_INTEGRATION=1 \
		-v $(CURDIR)/agri_i18n/check.py:/app/agri_i18n/check.py:ro \
		process-api pytest agri_i18n/test/ -v

# --- i18n catalog authoring -------------------------------------------------
# Runs inside process-api, whose image already carries Babel as a pygeoapi
# dependency, so no host toolchain is needed. Always invoke from the repo root.
I18N_RUN = docker compose run --rm --no-deps -T -v $(CURDIR):/repo -w /repo process-api

# Rescan the source for _() calls. The .pot is a local intermediate consumed by
# i18n-update and is gitignored; the .po catalogs are the versioned artifact.
i18n-extract:
	$(I18N_RUN) pybabel extract -F agri_i18n/babel.cfg --omit-header \
		-o agri_i18n/messages.pot .

# Merge new msgids into the per-language catalogs, keeping old msgids as
# comments. New or changed entries land as fuzzy for a translator to confirm.
i18n-update: i18n-extract
	$(I18N_RUN) pybabel update -i agri_i18n/messages.pot -d agri_i18n/locales \
		-D messages --previous

i18n-compile:
	$(I18N_RUN) pybabel compile -d agri_i18n/locales -D messages --statistics

# CI gate: no dynamic msgids, catalogs cover the source, every msgstr filled.
i18n-check:
	$(I18N_RUN) python -m agri_i18n.check

test-caddy:
	@echo "Hot-reloading Caddy with test config (pygeoapi 3+5/5s, chatbot 2+3+4/5s, cog 4/5s)..."
	docker cp caddy/Caddyfile.test $$(docker compose ps -q caddy):/tmp/Caddyfile.test
	docker compose exec caddy caddy reload --config /tmp/Caddyfile.test --adapter caddyfile
	@echo "Running rate limiting integration tests..."
	@status=0; \
	docker run --rm \
		--network eoapi-network \
		-v $(CURDIR)/caddy/test:/test:ro \
		-v $(CURDIR)/caddy/requirements-caddy-test.txt:/requirements-caddy-test.txt:ro \
		-e CADDY_BASE_URL=https://caddy \
		-e RATE_LIMIT_PYGEOAPI_EXEC_EVENTS=3 \
		-e RATE_LIMIT_PYGEOAPI_BROWSE_EVENTS=5 \
		-e RATE_LIMIT_CHATBOT_LLM_EVENTS=2 \
		-e RATE_LIMIT_CHATBOT_SEARCH_EVENTS=3 \
		-e RATE_LIMIT_CHATBOT_BROWSE_EVENTS=4 \
		-e RATE_LIMIT_COG_DOWNLOAD_EVENTS=4 \
		python:3.13-slim \
		sh -c "pip install -q -r /requirements-caddy-test.txt && pytest /test/ -v -m integration -p no:cacheprovider" \
		|| status=$$?; \
	echo "Restoring production Caddyfile..."; \
	docker compose exec caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile \
		|| status=1; \
	exit $$status

.PHONY: build lint-dockerfiles lint-md lint-nginx scan-secrets test-caddy generate-args \
	smoke-entrypoints smoke-stac-browser smoke-browser-pages smoke-catalogs check-materialized \
	check-parquet-memory test-i18n test-home test-scripts release-notes i18n-extract i18n-update i18n-compile \
	i18n-check

# Ignored rules, and why (hadolint exits non-zero on any warning, so each must be
# listed explicitly rather than blanket-suppressed
HADOLINT_IGNORES := --ignore DL3008 --ignore DL3013 --ignore DL3018 \
	--ignore DL3006 --ignore DL3007 --ignore DL3025 --ignore DL3066

lint-dockerfiles:
	docker run --rm -i hadolint/hadolint hadolint $(HADOLINT_IGNORES) - < chatbot/Dockerfile.chatbot-backend
	docker run --rm -i hadolint/hadolint hadolint $(HADOLINT_IGNORES) - < chatbot/Dockerfile.chatbot-frontend

NGINX_LINT_HOSTS := --add-host stac-api:127.0.0.1 \
	--add-host raster-api:127.0.0.1 \
	--add-host vector-api:127.0.0.1 \
	--add-host process-api:127.0.0.1 \
	--add-host stac-browser:127.0.0.1 \
	--add-host chatbot-frontend:127.0.0.1 \
	--add-host chatbot-backend:127.0.0.1 \
	--add-host agriculture.canada.ca:127.0.0.1

lint-nginx:
	@echo "Validating home nginx config (generated by entrypoint.sh)..."
	docker build -q -t agri-sdss-home-nginx-lint -f frontend/home/Dockerfile.home frontend/home
	docker run --rm $(NGINX_LINT_HOSTS) agri-sdss-home-nginx-lint validate
	@echo "Validating chatbot-frontend nginx config..."
	docker run --rm $(NGINX_LINT_HOSTS) \
		-v $(CURDIR)/chatbot/overrides/frontend/nginx.conf:/etc/nginx/conf.d/default.conf:ro \
		nginx:alpine nginx -t

lint-md:
	pre-commit run markdownlint-cli2 --all-files

scan-secrets:
	trivy fs --scanners secret .

SMOKE_RUN = docker compose run --rm --no-deps -T

smoke-entrypoints:
	@echo "→ gis-pipeline   python -m gis_pipeline.main"
	$(SMOKE_RUN) gis-pipeline python -m gis_pipeline.main --help > /dev/null
	@echo "→ stac-api       uvicorn stac_api.app:create_app --factory"
	$(SMOKE_RUN) stac-api python -c "import stac_api.app; stac_api.app.create_app()"
	@echo "→ vector-api     uvicorn vector_api.app:app"
	$(SMOKE_RUN) vector-api python -c "import vector_api.app; vector_api.app.app"
	@echo "→ raster-api     uvicorn raster_api.main:app"
	$(SMOKE_RUN) raster-api python -c "import raster_api.main; raster_api.main.app"
	@echo "→ chatbot-backend uvicorn sdss_main:app"
	$(SMOKE_RUN) chatbot-backend python -c "import sdss_main; sdss_main.app"
	@echo "→ process-api    gunicorn processes.wsgi:APP"
	$(SMOKE_RUN) process-api sh -c "python /app/generate_openapi.py > /dev/null && python -c 'import processes.wsgi; processes.wsgi.APP'"
	@echo "→ process-worker python -m processes.worker"
	$(SMOKE_RUN) process-worker python -c "import processes.worker; processes.worker.main"
	@echo "→ hyperspectral  python -m hyperspectral"
	$(SMOKE_RUN) hyperspectral python -m hyperspectral residue --help > /dev/null
	@echo "All entrypoints resolve."

STAC_BROWSER_EXEC = docker compose exec -T stac-browser

smoke-stac-browser:
	docker compose up -d --build --no-deps stac-browser
	@status=0; \
	ready=0; \
	for i in $$(seq 30); do \
		if $(STAC_BROWSER_EXEC) curl -fs -o /dev/null http://localhost:8080/stac/ 2>/dev/null; then \
			ready=1; break; \
		fi; \
		sleep 1; \
	done; \
	if [ $$ready -ne 1 ]; then \
		echo "✗ /stac/ not served after 30 s"; \
		docker compose logs --tail 30 stac-browser; \
		status=1; \
	else \
		index=$$($(STAC_BROWSER_EXEC) curl -fs http://localhost:8080/stac/); \
		echo "$$index" | grep -q '<base href="/stac/"' \
			&& echo "✓ <base> matches the /stac/ prefix" \
			|| { echo "✗ <base href> is not /stac/"; status=1; }; \
		$(STAC_BROWSER_EXEC) curl -fs http://localhost:8080/stac/runtime-config.js | grep -q 'catalogUrl' \
			&& echo "✓ runtime-config.js holds the Agri-SDSS config" \
			|| { echo "✗ runtime-config.js is not the Agri-SDSS config"; status=1; }; \
		asset=$$(echo "$$index" | grep -o 'assets/index-[^"]*\.js' | head -1); \
		[ -n "$$asset" ] && $(STAC_BROWSER_EXEC) curl -fs -o /dev/null "http://localhost:8080/stac/$$asset" \
			&& echo "✓ app bundle $$asset served" \
			|| { echo "✗ app bundle not found or not served"; status=1; }; \
	fi; \
	exit $$status

# CORS, public-prefix links and CSP coverage of the API HTML pages, through home.
smoke-browser-pages:
	docker run --rm \
		--network eoapi-network \
		-v $(CURDIR)/scripts/smoke_browser_pages.py:/smoke/smoke_browser_pages.py:ro \
		-v $(CURDIR)/caddy/Caddyfile:/caddy/Caddyfile:ro \
		-e SMOKE_PUBLIC_HOST=$$(docker compose exec -T home printenv HOST_URL) \
		python:3.13-slim \
		python -I /smoke/smoke_browser_pages.py

# Opens every entry of the PostGIS, Parquet, STAC and process catalogs through home,
# on the running stack's real data. Not run in CI. ALL=1 walks every Parquet
# collection instead of a spread sample (about 4 minutes on the local data).
smoke-catalogs:
	@before=$$(docker inspect -f '{{.RestartCount}}' $$(docker compose ps -q vector-api) 2>/dev/null); \
	[ -n "$$before" ] || { echo "✗ vector-api is not running"; exit 1; }; \
	docker run --rm \
		--network eoapi-network \
		-v $(CURDIR)/scripts/smoke_catalogs.py:/smoke/smoke_catalogs.py:ro \
		-e SMOKE_CATALOGS_ALL=$(if $(filter 1,$(ALL)),1,0) \
		-e SMOKE_PUBLIC_ORIGIN=$$(docker compose exec -T home sh -c 'echo "$$HOST_PROTOCOL://$$HOST_URL"') \
		python:3.13-slim \
		python -I /smoke/smoke_catalogs.py; \
	status=$$?; \
	after=$$(docker inspect -f '{{.RestartCount}}' $$(docker compose ps -q vector-api) 2>/dev/null); \
	if [ "$$before" != "$$after" ]; then \
		echo "✗ vector-api restarted during the walk ($$before → $$after restarts)"; \
		status=1; \
	fi; \
	exit $$status

# Lists GeoParquet geometry collections above VECTOR_API_RAW_PARQUET_WARN_MB whose
# .duckdb index is missing or unreadable, on the real data (#282). Exits 1 if any.
# A one-off container: the running vector-api is not recreated. The entrypoint is
# bypassed because the check never uses PostgreSQL and need not wait for it.
check-materialized:
	$(SMOKE_RUN) --entrypoint python vector-api -m vector_api.check_materialized

# Peak RSS of each known heavy request, measured inside the running vector-api
# (#292). Exits 1 if a peak passes 950 MB (VECTOR_API_PEAK_RSS_MAX_MB), a request
# fails, or the process swapped. It must run in that container: it reads PID 1.
check-parquet-memory:
	@[ -n "$$(docker compose ps -q vector-api)" ] || { echo "✗ vector-api is not running"; exit 1; }
	docker compose exec -T $${VECTOR_API_PEAK_RSS_MAX_MB:+-e VECTOR_API_PEAK_RSS_MAX_MB=$$VECTOR_API_PEAK_RSS_MAX_MB} \
		vector-api python -m vector_api.check_peak_memory

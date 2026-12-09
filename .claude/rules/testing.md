---
paths:
  - "**/test/**/*.py"
  - "**/conftest.py"
  - "**/pytest.ini"
  - "**/requirements-*-test.txt"
---

# Testing rules

Applies to the Python test suites. The Node tests of `frontend/home` follow
[frontend/home/CLAUDE.md](../../frontend/home/CLAUDE.md#testing). A service
`CLAUDE.md` wins where it differs.

## Style

- Tests are plain pytest: write module-level `def test_*` functions, and group
  related tests in a `class Test*` (no `__init__`) only when they share fixtures
  or setup. Never subclass `unittest.TestCase`.
- Marker conventions (`unit`, `mocked`, `integration`) are in
  [docs/CONTRIBUTING.md](../../docs/CONTRIBUTING.md#testing-guidelines).

## Running

Run each suite in its service's container; host-side `pytest` is scoped to
`agri_i18n` by `pytest.ini`.
`pytest.ini` sets `pythonpath` in gis-pipeline (`src`), vector-api
(`vector_api`) and process-api (`processes`); the others import from the
package directory directly.

```bash
# Single test file or test (inside the service container)
docker compose run --rm stac-api pytest stac_api/test/test_foo.py::test_bar -v
```

## Repository consistency guards

`make test-repo-consistency` guards code and settings duplicated across
services, where a shared import is not allowed:

- the duplicated `/cog` route;
- the vector-api memory defaults (compose vs code);
- the private SOM tables in the `TIPG_DB_EXCLUDE_TABLES` compose default;
- the Caddy builder/runtime versions (`Dockerfile.caddy`);
- the database `PGDATA` pin;
- the Babel pin (process-api vs `agri_i18n/requirements-i18n.txt`);
- the chatbot public collection prefixes (backend vs `chatbot-bridge.js`);
- the chatbot-backend internal URLs (compose services and exposed ports);
- the `materialize.py` copies (vector-api vs gis-pipeline).

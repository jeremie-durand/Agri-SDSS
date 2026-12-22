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
  or setup. Tests are always plain pytest, instead of `unittest.TestCase`
  subclasses.
- Marker conventions (`unit`, `mocked`, `integration`) are in
  [docs/CONTRIBUTING.md](../../docs/CONTRIBUTING.md#testing-guidelines).
- Mark new tests `@pytest.mark.unit` (pure logic) or `@pytest.mark.mocked`
  (I/O replaced with `unittest.mock`/`monkeypatch`). Many existing tests are
  unmarked; add markers only to tests you write or change.
- Always patch live external services (and real LLMs) in tests.
- Live-database tests (`integration`) are the exception and are kept to what
  cannot be mocked. Each runs on a throwaway table (`zz_it_*` or similar)
  dropped afterwards, and skips when PostgreSQL is unreachable, or fails
  under `REQUIRE_INTEGRATION=1` where the make target sets it. Keep every
  other database access patched. The service guide names its tables.
- New rules need the normal path, an edge case and the error path.
- Prove a refactor of numeric or ML code equivalent once, locally, against the
  old code's output, and keep CI on property and helper tests instead of exact
  outputs: thresholded results flip with CPU rounding across CI runners.
- Open `patch(...)` context managers in the `with` header (several in one
  parenthesised `with`), so the body holds only the call under test and its
  asserts.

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
- the `materialize.py` copies (vector-api vs gis-pipeline);
- the agent-instruction size limit, links and rule frontmatter.

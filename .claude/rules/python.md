---
paths:
  - "**/*.py"
  - "**/requirements-*.txt"
  - "**/mypy.ini"
---

# Python rules

Applies to every Python service and to `scripts/`. A service `CLAUDE.md` wins
where it differs.

## Style

- Use f-strings for formatting (except log calls and gettext msgids), instead
  of `+` concatenation.
- Always write `is not` (instead of `not ... is`).
- Test for `None` explicitly (`if value is not None:`) whenever `0`, `""` or
  `[]` is a valid value; keep truthiness checks for real booleans and for an
  intended "empty or `None`".
- All imports MUST be at the top level of the file.
- Name constants `UPPER_CASE`, classes `CapWords`, functions and variables
  `snake_case`, and always pick names distinct from builtins (`items`, instead
  of `list`).
- Keep each function under about 50 lines: split a longer one into named
  helpers. Group modules by feature, one concern per module.
- Validate inputs first, in a `validate_*()` function or a pydantic model, so
  bad input stops the run before any expensive work.
- Use `pathlib.Path` for filesystem paths (`base / "file.txt"`, `.exists()`,
  `.iterdir()`), converting with `str()` only where an API needs a string.
- Open files, connections and locks in a `with` block.
- Catch the specific exception. Keep a broad `except Exception` only where it
  is deliberate (keep going after one item fails, or wrap into a domain error).
  ruff accepts one that re-raises or logs with `logger.exception`; mark any
  other `# noqa: BLE001`, with the reason on that line or on a comment line
  just above. `ruff.toml` keeps the rule on globally.
- Log a caught exception at error level with `logger.exception("...")`,
  instead of `logger.error(..., exc_info=True)`, and leave the exception out
  of the message arguments: the traceback already carries it, and ruff flags
  both forms. Lower levels keep `exc_info=True`.
- Prefer comprehensions, built-ins (`sum`, `any`, `zip`) and `enumerate()` to
  manual loops and index counters (`range(len(...))`).
- Service code reports through logging; `print()` is for the output of CLI
  tools, each listed under `T20` in `ruff.toml`'s `per-file-ignores`: add a new
  tool there.
- Delete dead and commented-out code in the change that makes it dead, and turn
  each new TODO, FIXME or BUG into a GitHub issue.
- Docstrings follow PEP 257 in Google style: a one-line summary, then `Args:`,
  `Returns:`, `Raises:` and `Notes:` as needed.
- General Python style (PEP 8, 88-char lines, docstrings) is in
  [docs/CONTRIBUTING.md](../../docs/CONTRIBUTING.md#code-style) and enforced
  by pre-commit. `ruff.toml` checks the naming, pathlib, `print()`,
  comprehension, TODO and FIXME, and docstring rules above; function length in lines
  stays a review check, since ruff counts statements.
- Python versions differ per service; check the service's
  `Dockerfile.<service>` and run code in its own container.

## Typing and Type Hints

- Type hints are required on all code — parameters, return values and
  module-level constants where the type is not obvious.
- Use builtin generics (`list[str]`, `dict[str, int]`) and `X | None` rather than
  `typing.List` / `typing.Optional` in new code; add
  `from __future__ import annotations` when a module must stay importable on the
  oldest interpreter it ships on (3.12).
- Annotate collections you build up (`handlers: list[logging.Handler] = []`) so
  the intent survives refactors.
- mypy gates only vector-api `src/` in CI (`make test-vector-api`, see
  [vector-api/CLAUDE.md](../../vector-api/CLAUDE.md#testing)). Everywhere else
  ruff and the tests are the only automated check, so hints must be accurate
  by review, not by tool.

## Logging

- `gis-pipeline` configures structlog in `core/logging_setup.py`; every other
  service uses stdlib logging with a module-level
  `logger = logging.getLogger(__name__)`.
- **Log in English**, always, even when the raised message is translated.
- Always use lazy `%s` interpolation instead of f-strings:
  `logger.warning("STAC publish failed: %s", exc)`. gis-pipeline overrides this
  with structlog key-values — see
  [gis-pipeline/CLAUDE.md](../../gis-pipeline/CLAUDE.md#logging).
- Existing f-string log calls are debt. Convert them only on the lines a
  change already touches.
- Keep secrets, credentials and API keys out of every log line.

## Internationalization

Backend messages are translated with gettext through `agri_i18n`. The full
contract — msgid rules, locale resolution, scope and the authoring loop — is in
[docs/I18N.md](../../docs/I18N.md); read it before adding or changing a
user-facing message.

- Always pass `_()` a literal msgid and fill values with `.format()` (f-strings
  inside `_()` break extraction).

## Dependencies

Each service pins its own `requirements-<service>.txt` and
`requirements-<service>-test.txt`; there is no shared root requirements file.
Choose maintained libraries (recent releases, active repository), and remove a
requirement in the same change that drops its last import.
Update automation lives in `.github/dependabot.yml` and `.github/workflows/`.
The chatbot always runs on a cloned upstream with overrides — see
[chatbot/docs/ARCHITECTURE.md](../../chatbot/docs/ARCHITECTURE.md).

## Documentation

- Every service README states what the service does, who uses it, how to run
  it, and one working example.
- Keep README and doc examples runnable: update them in the change that alters
  the behaviour they show.

## Cross-service contracts

These are written once here; the services that implement them link back.

- **Public origin.** STAC asset hrefs are always built from
  `HOST_PROTOCOL://HOST_URL`, instead of container-local paths: process-api
  `processes/asset_url_utils.py`,
  gis-pipeline `core/config.py`. See
  [docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md#stac-asset-hrefs).
- **The `/cog` route** is duplicated across files with no shared package;
  `make test-repo-consistency` guards them against drift.
- **`RASTER_API_DATA_DIR = "/data"`** is raster-api's mount path, hard-coded in
  [gis-pipeline `core/config.py`](../../gis-pipeline/src/gis_pipeline/core/config.py),
  [process-api
  `processes/asset_url_utils.py`](../../process-api/processes/asset_url_utils.py)
  and `DEFAULT_COG_DIR`, the `RASTER_COG_DIR` default, in
  [raster-api `url_guard.py`](../../raster-api/src/url_guard.py).
  Renaming it breaks every published preview and TileJSON href. Unlike `/cog`,
  no consistency test guards this; change all three places together. See
  [raster-api/CLAUDE.md](../../raster-api/CLAUDE.md#the-url-contract).
- **STAC publishing** goes only through the internal `STAC_API_URL`
  (`http://stac-api:8081`), always instead of the public origin: the public
  `/stac-api/` path is read-only and rejects writes with 403. Publishers:
  gis-pipeline `StacApiClient`, process-api `ApiConfig.STAC_API_URL`. See
  [stac-api/CLAUDE.md](../../stac-api/CLAUDE.md#security).
- **`materialize.py`** in
  [vector-api `src/materialize.py`](../../vector-api/src/materialize.py) is
  copied in
  [gis-pipeline
  `modules/db/materialize.py`](../../gis-pipeline/src/gis_pipeline/modules/db/materialize.py)
  (the two images share no package). `materialize_collection` and
  `MATERIALIZED_TABLE_NAME` must stay identical, except for docstrings and
  logging (stdlib in vector-api, structlog in gis-pipeline);
  `test_materialize_copy_consistency.py` compares them in
  `make test-repo-consistency`, so edit both copies together.
- **`/invalidate`.** After rebuilding `<table>.duckdb`, gis-pipeline
  `materialize_trigger.py` POSTs
  `{VECTOR_API_URL}/parquet/collections/{table}/invalidate` on the internal
  URL. Rename the route in vector-api `parquet_router.py` only together with
  `materialize_trigger.py`.
- **`gid` is not GEE `FIELD_ID`.** gis-pipeline
  `stamp_gee_flags_on_field_boundaries()` stamps `gee_field_id` (and
  `has_gee_data`) on `som_field_boundaries`, translating through
  `resources/som_field_id_to_gid.csv`; process-api `som_predict_soil.py`
  receives `gid` and translates it through `gee_field_id`. The two identifiers
  differ, so always translate one into the other before comparing.
- **Bound SQL parameters.** Always bind request values as `$1` parameters
  instead of interpolating them; a GeoJSON input is always bound as `$1`. Escape
  identifiers
  (vector-api `escape_identifier()`) and path literals
  (`_escape_sql_string()`). Spatial overlap filters use `ST_Intersects` so the
  GiST index is used (vector-api `/pedo-properties`); keep that when editing.

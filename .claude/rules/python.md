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

- Use f-strings for formatting (except log calls and gettext msgids).
- Use `is not`, never `not ... is`.
- All imports MUST be at the top level of the file.
- General Python style (PEP 8, 88-char lines, docstrings) is in
  [docs/CONTRIBUTING.md](../../docs/CONTRIBUTING.md#code-style) and enforced
  by pre-commit.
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
- Use lazy `%s` interpolation, not f-strings:
  `logger.warning("STAC publish failed: %s", exc)`. gis-pipeline overrides this
  with structlog key-values — see
  [gis-pipeline/CLAUDE.md](../../gis-pipeline/CLAUDE.md#logging).
- Existing f-string log calls are debt. Convert them on the lines you touch,
  not in drive-by sweeps.
- Never log secrets, credentials or API keys.

## Internationalization

Backend messages are translated with gettext through `agri_i18n`. The full
contract — msgid rules, locale resolution, scope and the authoring loop — is in
[docs/I18N.md](../../docs/I18N.md); read it before adding or changing a
user-facing message.

- Never use f-strings inside `_()`: use a literal msgid plus `.format()`.

## Dependencies

Each service pins its own `requirements-<service>.txt` and
`requirements-<service>-test.txt`; there is no shared root requirements file.
Update automation lives in `.github/dependabot.yml` and `.github/workflows/`.
The chatbot is never forked — see
[chatbot/docs/ARCHITECTURE.md](../../chatbot/docs/ARCHITECTURE.md).

## Cross-service contracts

These are written once here; the services that implement them link back.

- **Public origin.** STAC asset hrefs are built from `HOST_PROTOCOL://HOST_URL`,
  never from container-local paths: process-api `processes/asset_url_utils.py`,
  gis-pipeline `core/config.py`. See
  [docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md#stac-asset-hrefs).
- **The `/cog` route** is duplicated across files with no shared package;
  `make test-repo-consistency` guards them against drift.

# stac-api — Security and Contract Checks

Background for the rules in [CLAUDE.md](../CLAUDE.md#database-roles). The
rules themselves live there.

## Why CREATE stays revoked on pgstac

pgSTAC calls PostGIS functions unqualified under `search_path pgstac, public`.
A role that can create in `pgstac` can define a function with the same name
in that schema, which is searched first, and so shadow the PostGIS one. The
shadowing function then runs with the rights of pgSTAC's functions or of a
migration. A pgSTAC migration grants `CREATE` back to `pgstac_ingest`, which
is why `scripts/apply_pgstac_grants.sql` revokes it on every start instead of
once.

## Grants restored dumps carry

Older releases and restored dumps carry direct `pgstac` grants and default
privileges for the app role. `scripts/apply_pgstac_grants.sql` revokes
every direct `pgstac` grant and default privilege of the app role, so the
role only reaches pgSTAC through `pgstac_ingest`. The privilege tests seed
those direct grants to check that the file removes them.

## OpenAPI plan

`test_openapi_plan.py` compares `create_app().openapi()` with the committed
`test/openapi/stac-api.openapi.json`. The bumps most likely to change it are
`stac-fastapi*`, `fastapi`, `pydantic` and `stac-pydantic`. The plan is built
from the compose env, so it includes the Transactions routes.

## Conformance validator

`test_stac_conformance.py` runs the pinned `stac-api-validator` against
`create_app()` served in-process with no root path. The container's
`--root-path` self-links do not resolve on the internal URL, so the validator
cannot run against the container. The docstring of `VALIDATOR_CLASSES` says
why `filter` and `item-search#query` are not run through the validator.

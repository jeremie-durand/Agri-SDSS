"""Canonical OpenAPI document of the stac-api app, and the command that writes it.

Regenerate after any bump in requirements-stac-api.txt, then review the diff:
``docker compose run --rm --no-deps stac-api python -m stac_api.test.openapi_plan``
"""

import json
from pathlib import Path

from stac_api.app import create_app

PLAN_PATH = Path(__file__).resolve().parent / "openapi" / "stac-api.openapi.json"
REGENERATE_COMMAND = (
    "docker compose run --rm --no-deps stac-api python -m stac_api.test.openapi_plan"
)


def render() -> str:
    """The OpenAPI document create_app() builds, as stable, sorted JSON."""
    return f"{json.dumps(create_app().openapi(), indent=2, sort_keys=True)}\n"


def main() -> None:
    """Write the rendered document to the committed plan file."""
    PLAN_PATH.write_text(render(), encoding="utf-8")
    print(f"Wrote {PLAN_PATH}")


if __name__ == "__main__":
    main()

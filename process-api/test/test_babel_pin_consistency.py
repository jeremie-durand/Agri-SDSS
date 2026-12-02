"""Guards the Babel pin of process-api against the agri_i18n toolchain pin.

``make i18n-extract``/``i18n-update`` run pybabel in the process-api runtime
image, while the Docker ``i18n`` build stages and the CI catalog check install
``agri_i18n/requirements-i18n.txt``. Dependabot bumps each file on its own;
two Babel versions re-wrap the ``.po`` catalogs on every update.

It skips under ``make test-process-api``, whose image has no
``process-api/requirements-process-api.txt`` under the repo root, and runs via
``make test-repo-consistency``, which mounts the repository root. A missing
``agri_i18n/requirements-i18n.txt`` fails the test instead of skipping it.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROCESS_API_REQUIREMENTS = REPO_ROOT / "process-api" / "requirements-process-api.txt"
I18N_REQUIREMENTS = REPO_ROOT / "agri_i18n" / "requirements-i18n.txt"

_REPO_AVAILABLE = PROCESS_API_REQUIREMENTS.is_file()

_BABEL_PIN = re.compile(r"^babel==(\S+)", re.MULTILINE | re.IGNORECASE)


def _babel_pin(path: Path) -> str | None:
    match = _BABEL_PIN.search(path.read_text())
    return match.group(1) if match else None


@pytest.mark.unit
@pytest.mark.skipif(
    not _REPO_AVAILABLE,
    reason="requires the full repo checkout; run `make test-repo-consistency`",
)
def test_process_api_and_i18n_toolchain_pin_the_same_babel() -> None:
    """Both requirement files pin one and the same Babel version."""
    assert I18N_REQUIREMENTS.is_file(), f"{I18N_REQUIREMENTS} is missing"
    process_api = _babel_pin(PROCESS_API_REQUIREMENTS)
    toolchain = _babel_pin(I18N_REQUIREMENTS)

    assert process_api and toolchain, (
        f"expected a Babel==<version> pin in {PROCESS_API_REQUIREMENTS.name} "
        f"and {I18N_REQUIREMENTS.name}, found {process_api} and {toolchain}"
    )
    assert process_api == toolchain, (
        f"Babel drift: {PROCESS_API_REQUIREMENTS.name} pins {process_api}, "
        f"{I18N_REQUIREMENTS.name} pins {toolchain}. Bump both together"
    )

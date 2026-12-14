"""Guards the public collection list shared by the chatbot backend and the bridge.

``chatbot-bridge.js`` decides what the "Analyse" button may send to the LLM,
and ``public_collections.py`` decides what upstream's feature lookup may fetch.
They are separate copies because no service imports another's code; a prefix
added to one only would open, or silently close, a path to the LLM.

Run via ``make test-repo-consistency`` from the repo root. Inside the
chatbot-backend test image the bridge file is absent, so the test skips there.
"""

import ast
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "chatbot" / "overrides" / "backend" / "public_collections.py"
BRIDGE = REPO / "frontend" / "home" / "html" / "js" / "chatbot-bridge.js"

_JS_LIST = re.compile(r"PUBLIC_COLLECTION_PREFIXES\s*=\s*\[([^\]]*)\]")


def _backend_prefixes() -> list[str]:
    tree = ast.parse(BACKEND.read_text())
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "PUBLIC_COLLECTION_PREFIXES"
        ):
            return list(ast.literal_eval(node.value))
    raise AssertionError(f"PUBLIC_COLLECTION_PREFIXES not found in {BACKEND}")


def _bridge_prefixes() -> list[str]:
    match = _JS_LIST.search(BRIDGE.read_text())
    assert match, f"PUBLIC_COLLECTION_PREFIXES not found in {BRIDGE}"
    return [
        single or double
        for single, double in re.findall(r"'([^']*)'|\"([^\"]*)\"", match.group(1))
    ]


@pytest.mark.unit
def test_backend_and_bridge_list_the_same_public_prefixes() -> None:
    """The backend and the bridge list the same public prefixes."""
    if not BRIDGE.exists():
        pytest.skip("chatbot-bridge.js is not in this image")
    assert sorted(_backend_prefixes()) == sorted(_bridge_prefixes())

"""Collections whose features may be described to the external LLM.

Kept identical to ``PUBLIC_COLLECTION_PREFIXES`` in
``frontend/home/html/js/chatbot-bridge.js``; ``make test-repo-consistency``
checks it. Any collection not listed is treated as private.
"""

from __future__ import annotations

import functools
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from agri_i18n import get_locale

logger = logging.getLogger(__name__)

PUBLIC_COLLECTION_PREFIXES: tuple[str, ...] = (
    "bdppad",
    "grhq",
    "couverture_pedo",
    "irda_",
    "arda_",
    "courbes_",
    "stations_hydrometriques",
)
_SAFE_ID = re.compile(r"[A-Za-z0-9_.:-]+")
NOT_PUBLIC_QUERY: str = (
    "The user asked about a feature of a layer that is not public. Tell them "
    "that its data cannot be shared with the assistant, and do not guess its "
    "contents."
)


def is_public_collection(collection: str | None) -> bool:
    """Return True when *collection* starts with one of the public prefixes."""
    collection_id = (collection or "").lower().removeprefix("public.")
    return collection_id.startswith(PUBLIC_COLLECTION_PREFIXES)


def not_public_query() -> str:
    """The question the LLM answers instead, in the request's language."""
    language = "French" if get_locale() == "fr" else "English"
    return f"{NOT_PUBLIC_QUERY} Answer in {language}."


def _is_safe_id(value: object) -> bool:
    """Return True for a plain identifier that cannot reach another collection's URL."""
    # Upstream formats both ids into the vector-api URL unescaped, and yarl
    # collapses "..": "bdppad/../som_field_boundaries" would fetch a private table.
    return (
        isinstance(value, str)
        and _SAFE_ID.fullmatch(value) is not None
        and ".." not in value
    )


def _may_fetch(action: dict[str, Any]) -> bool:
    """Return True when the action names a public collection and safe ids."""
    collection = action.get("collection")
    return (
        _is_safe_id(collection)
        and _is_safe_id(action.get("feature_id"))
        and is_public_collection(collection)
    )


def gate_feature_lookup(
    classify: Callable[[Any], Awaitable[None]],
) -> Callable[[Any], Awaitable[None]]:
    """Wrap upstream's classify_router_action so private features are never fetched.

    Upstream turns a ``gis_feature_query`` action into a vector-api fetch whose
    attributes go into the LLM prompt. For a non-public collection, or an id
    that is not a plain identifier, the action is rewritten to a contextual
    answer before that fetch can happen. The contextual answer is built from
    ``state.natural_query``, so the question is replaced too.
    """

    @functools.wraps(classify)
    async def gated(state: Any) -> None:
        action = state.router_action
        if (
            action
            and action.get("action_type") == "gis_feature_query"
            and not _may_fetch(action)
        ):
            logger.info(
                "Feature lookup refused: collection=%r feature_id=%r",
                action.get("collection"),
                action.get("feature_id"),
            )
            question = not_public_query()
            state.router_action = {
                "action_type": "contextual",
                "original_query": question,
                "needs_stac_search": False,
                "needs_vision_analysis": False,
            }
            state.natural_query = question
        await classify(state)

    gated.gates_private_features = True  # type: ignore[attr-defined]
    return gated

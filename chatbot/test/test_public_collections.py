"""The startup gate on upstream's gis_feature_query lookup."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import routers.query
import sdss_main  # noqa: F401
from public_collections import (
    NOT_PUBLIC_QUERY,
    gate_feature_lookup,
    is_public_collection,
    not_public_query,
)
from services.query_pipeline import intents, routing

from agri_i18n import use_locale


def _state(collection: str, feature_id: object = "7") -> SimpleNamespace:
    return SimpleNamespace(
        natural_query=f"Parcel ID: {feature_id} / Dataset: {collection}",
        router_action={
            "action_type": "gis_feature_query",
            "collection": collection,
            "feature_id": feature_id,
        },
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("collection", "expected"),
    [
        ("bdppad_demo_an_2025", True),
        ("public.bdppad_v03_an_2024_s_20260105", True),
        ("grhq_03aj_rh_s", True),
        ("som_field_boundaries", False),
        ("public.som_field_boundaries", False),
        ("preds_RandomForest_S3_spec_soil_topo_clim", False),
        ("BareSoil_TOPCLI_2023_Part01", False),
        ("", False),
        (None, False),
    ],
)
def test_is_public_collection(collection: str | None, expected: bool) -> None:
    """Only names under a public prefix count as public."""
    assert is_public_collection(collection) is expected


@pytest.mark.mocked
@pytest.mark.parametrize(
    "collection",
    [
        "som_field_boundaries",
        "public.som_field_boundaries",
        "preds_RandomForest_S3_spec_soil_topo_clim",
    ],
)
async def test_private_feature_lookup_is_rewritten_before_upstream(
    collection: str,
) -> None:
    """A private lookup becomes the not-public question before upstream runs."""
    upstream = AsyncMock()
    state = _state(collection)

    await gate_feature_lookup(upstream)(state)

    upstream.assert_awaited_once_with(state)
    assert state.router_action["action_type"] == "contextual"
    assert state.router_action["original_query"] == not_public_query()
    assert state.natural_query == not_public_query()


@pytest.mark.mocked
async def test_public_feature_lookup_reaches_upstream_unchanged() -> None:
    """A public lookup reaches upstream as it was."""
    upstream = AsyncMock()
    state = _state("bdppad_demo_an_2025")
    before = dict(state.router_action)
    question = state.natural_query

    await gate_feature_lookup(upstream)(state)

    upstream.assert_awaited_once_with(state)
    assert state.router_action == before
    assert state.natural_query == question


@pytest.mark.mocked
async def test_other_actions_pass_through() -> None:
    """Actions other than a feature lookup pass through untouched."""
    upstream = AsyncMock()
    state = SimpleNamespace(
        natural_query="show sentinel-2 over Sherbrooke",
        router_action={"action_type": "stac_search", "collection": "som"},
    )
    before = dict(state.router_action)

    await gate_feature_lookup(upstream)(state)

    upstream.assert_awaited_once_with(state)
    assert state.router_action == before
    assert state.natural_query == "show sentinel-2 over Sherbrooke"


@pytest.mark.unit
def test_served_app_uses_the_gate() -> None:
    """The served app routes feature lookups through the gate."""
    assert routers.query.classify_router_action.gates_private_features


@pytest.mark.mocked
@pytest.mark.parametrize(
    ("collection", "feature_id"),
    [
        ("som_field_boundaries", "7"),
        ("bdppad/../som_field_boundaries", "7"),
        ("bdppad_demo_an_2025", "../../som_field_boundaries/items/7"),
        ("bdppad_demo_an_2025", "7?x=1"),
        ("bdppad_demo_an_2025", "7%2F..%2F"),
        ("bdppad_demo_an_2025", 7),
    ],
)
async def test_upstream_never_fetches_a_private_feature(
    collection: str, feature_id: object
) -> None:
    """No private collection or unsafe id makes upstream open a session."""
    state = _state(collection, feature_id)
    with patch.object(routing.aiohttp, "ClientSession") as session:
        await gate_feature_lookup(routing.classify_router_action)(state)

    session.assert_not_called()
    assert state.classification["intent_type"] == "contextual"


@pytest.mark.mocked
async def test_refused_lookup_asks_the_llm_the_not_public_question() -> None:
    """A refused lookup sends the LLM the not-public question, not the name."""
    state = _state("som_field_boundaries")
    state.session_id = None
    state.req_body = {}
    state.intent_type = "contextual"
    state.confidence = 0.95
    state.translator = SimpleNamespace(
        generate_contextual_earth_science_response=AsyncMock(
            return_value={"message": "not public"}
        )
    )

    with patch.object(routing.aiohttp, "ClientSession"):
        await gate_feature_lookup(routing.classify_router_action)(state)
    await intents.answer_contextual(state)

    sent = state.translator.generate_contextual_earth_science_response
    question = sent.await_args.args[0]
    assert question.startswith(NOT_PUBLIC_QUERY)
    assert "som_field_boundaries" not in question


@pytest.mark.unit
def test_not_public_question_defaults_to_french() -> None:
    """The not-public question asks for French by default."""
    assert not_public_query().endswith("Answer in French.")


@pytest.mark.unit
def test_not_public_question_follows_english() -> None:
    """The not-public question follows an English locale."""
    with use_locale("en"):
        assert not_public_query().endswith("Answer in English.")

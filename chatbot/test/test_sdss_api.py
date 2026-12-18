"""Tests of the /sdss/query route and its tool-calling loop."""

import copy
import inspect
import json
import logging
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
import sdss_api
import tools_registry
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sdss_api import (
    _build_process_catalog,
    _coerce_process_inputs,
    _decode_as,
    _extract_text_tool_call,
    _QueryRequest,
    router,
)

import agri_i18n


@pytest.mark.unit
def test_extract_text_tool_call_valid() -> None:
    """A JSON tool call with parameters is recovered."""
    content = '{"name": "list_pygeoapi_processes", "parameters": {}}'
    result = _extract_text_tool_call(content)
    assert result is not None
    assert result[0]["name"] == "list_pygeoapi_processes"
    assert result[0]["parameters"] == {}


@pytest.mark.unit
def test_extract_text_tool_call_with_arguments_key() -> None:
    """A JSON tool call with an arguments key is recovered."""
    content = '{"name": "execute_pygeoapi_process", "arguments": {"process_id": "hello-world-pygeoapi", "inputs": {"name": "Alice"}}}'
    result = _extract_text_tool_call(content)
    assert result is not None
    assert result[0]["name"] == "execute_pygeoapi_process"


@pytest.mark.unit
def test_extract_text_tool_call_unknown_tool() -> None:
    """A JSON call to an unknown tool is not a tool call."""
    content = '{"name": "unknown_tool", "parameters": {}}'
    assert _extract_text_tool_call(content) is None


@pytest.mark.unit
def test_extract_text_tool_call_plain_text() -> None:
    """Plain text is not a tool call."""
    assert _extract_text_tool_call("Hello, here are the processes:") is None


@pytest.mark.unit
def test_extract_text_tool_call_invalid_json() -> None:
    """Invalid JSON is not a tool call."""
    assert _extract_text_tool_call("{not valid json}") is None


@pytest.mark.unit
def test_extract_text_tool_call_empty_string() -> None:
    """An empty string is not a tool call."""
    assert _extract_text_tool_call("") is None


@pytest.mark.unit
def test_extract_text_tool_call_missing_name_key() -> None:
    """JSON object with no name/function field must return None."""
    assert _extract_text_tool_call('{"parameters": {}}') is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "tool", sdss_api._TOOL_DEFS, ids=lambda tool: tool["function"]["name"]
)
def test_tool_description_is_the_cleaned_docstring(tool: dict[str, Any]) -> None:
    """Each tool reaches the model with its docstring, without indentation."""
    function = tool["function"]
    description = function["description"]
    assert description == inspect.getdoc(sdss_api._TOOL_FNS[function["name"]])
    assert description == description.strip()
    assert "\n    " not in description


@pytest.mark.unit
def test_router_has_query_endpoint() -> None:
    """The router serves /query."""
    routes = {r.path for r in router.routes}
    assert "/query" in routes


@pytest.mark.mocked
async def test_build_process_catalog_formats_inputs() -> None:
    """The catalog lists each input with its type, requirement and description."""
    mock_processes = [
        {
            "id": "hello-world-pygeoapi",
            "title": "Hello World",
            "description": "Echoes a name",
        }
    ]
    mock_schema = {
        "inputs": {
            "name": {
                "schema": {"type": "string"},
                "description": "The name to echo",
                "minOccurs": 1,
            }
        }
    }
    with (
        patch(
            "sdss_api.list_pygeoapi_processes",
            new=AsyncMock(return_value=mock_processes),
        ),
        patch("sdss_api.get_process_schema", new=AsyncMock(return_value=mock_schema)),
    ):
        catalog, input_types = await _build_process_catalog()

    assert "hello-world-pygeoapi" in catalog
    assert "name (string)" in catalog
    assert "[required]" in catalog
    assert "The name to echo" in catalog
    assert input_types == {"hello-world-pygeoapi": {"name": "string"}}


@pytest.mark.mocked
async def test_build_process_catalog_skips_list_valued_types() -> None:
    """Inputs whose schema type is a list get no coercion type."""
    mock_processes = [{"id": "lidar-fetch", "title": "LiDAR", "description": ""}]
    mock_schema = {
        "inputs": {
            "products": {"schema": {"type": ["array", "null"]}},
            "farm_id": {"schema": {"type": "integer"}},
        }
    }
    with (
        patch(
            "sdss_api.list_pygeoapi_processes",
            new=AsyncMock(return_value=mock_processes),
        ),
        patch("sdss_api.get_process_schema", new=AsyncMock(return_value=mock_schema)),
    ):
        _catalog, input_types = await _build_process_catalog()

    assert input_types == {"lidar-fetch": {"farm_id": "integer"}}


@pytest.mark.mocked
async def test_build_process_catalog_handles_schema_failure() -> None:
    """A failing schema fetch keeps the process in the catalog without types."""
    mock_processes = [
        {"id": "broken-process", "title": "Broken", "description": "Fails"}
    ]
    with (
        patch(
            "sdss_api.list_pygeoapi_processes",
            new=AsyncMock(return_value=mock_processes),
        ),
        patch(
            "sdss_api.get_process_schema",
            new=AsyncMock(side_effect=Exception("timeout")),
        ),
    ):
        catalog, input_types = await _build_process_catalog()

    assert "broken-process" in catalog
    assert input_types == {}


@pytest.mark.mocked
async def test_build_process_catalog_leaves_out_private_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Private processes stay out of the catalog and its types."""

    class _Response:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _Client:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def get(self, url: str) -> _Response:
            if url.endswith("/processes?f=json"):
                return _Response(
                    {
                        "processes": [
                            {"id": "som-predict-soil", "title": "SOM"},
                            {"id": "som-field-match", "title": "Match"},
                            {"id": "water-distance", "title": "Water"},
                        ]
                    }
                )
            return _Response({"inputs": {}})

    monkeypatch.setattr(tools_registry.httpx, "AsyncClient", _Client)

    catalog, input_types = await _build_process_catalog()

    assert "water-distance" in catalog
    assert "som-predict-soil" not in catalog
    assert "som-field-match" not in catalog
    assert input_types == {"water-distance": {}}


@pytest.mark.mocked
async def test_build_process_catalog_handles_list_failure() -> None:
    """A failing process list gives an unavailable catalog."""
    with patch(
        "sdss_api.list_pygeoapi_processes",
        new=AsyncMock(side_effect=Exception("network error")),
    ):
        catalog, input_types = await _build_process_catalog()

    assert "unavailable" in catalog
    assert input_types == {}


@pytest.mark.unit
def test_sdss_query_no_auth_required_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ENABLE_AUTH=false, /sdss/query passes without any API key."""
    monkeypatch.setenv("ENABLE_AUTH", "false")
    monkeypatch.setenv("API_KEY", "secret")
    monkeypatch.setenv("LLM_API_KEY", "")
    app = FastAPI()
    app.include_router(router, prefix="/sdss")
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/sdss/query", json={"query": "hello"})
    assert resp.status_code == 503  # LLM_API_KEY missing, not 401


@pytest.mark.unit
def test_sdss_query_rejects_missing_key_when_auth_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ENABLE_AUTH=true, missing X-API-Key returns 401."""
    monkeypatch.setenv("ENABLE_AUTH", "true")
    monkeypatch.setenv("API_KEY", "secret")
    app = FastAPI()
    app.include_router(router, prefix="/sdss")
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/sdss/query", json={"query": "hello"})
    assert resp.status_code == 401


@pytest.mark.unit
def test_sdss_query_rejects_wrong_key_when_auth_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ENABLE_AUTH=true, wrong X-API-Key returns 401."""
    monkeypatch.setenv("ENABLE_AUTH", "true")
    monkeypatch.setenv("API_KEY", "secret")
    app = FastAPI()
    app.include_router(router, prefix="/sdss")
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/sdss/query",
        json={"query": "hello"},
        headers={"X-API-Key": "wrong"},
    )
    assert resp.status_code == 401


@pytest.mark.unit
def test_sdss_query_passes_correct_key_when_auth_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ENABLE_AUTH=true, the correct X-API-Key passes auth.

    The 503 comes from the missing LLM key, after the auth check.
    """
    monkeypatch.setenv("ENABLE_AUTH", "true")
    monkeypatch.setenv("API_KEY", "secret")
    monkeypatch.setenv("LLM_API_KEY", "")
    app = FastAPI()
    app.include_router(router, prefix="/sdss")
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/sdss/query",
        json={"query": "hello"},
        headers={"X-API-Key": "secret"},
    )
    assert resp.status_code == 503  # auth passed, LLM key missing


_INVALID_KEY_FR = "Clé d’API invalide ou manquante."


def _auth_client(monkeypatch: pytest.MonkeyPatch, api_key: str) -> TestClient:
    monkeypatch.setenv("ENABLE_AUTH", "true")
    monkeypatch.setenv("API_KEY", api_key)
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setattr(sdss_api, "_misconfigured_key_logged", False)
    app = FastAPI()
    app.include_router(router, prefix="/sdss")
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.unit
def test_sdss_query_rejects_key_of_wrong_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key of another length is refused with the French message."""
    client = _auth_client(monkeypatch, "secret")
    resp = client.post(
        "/sdss/query", json={"query": "hello"}, headers={"X-API-Key": "secret-and-more"}
    )
    assert resp.status_code == 401
    assert resp.json()["detail"] == _INVALID_KEY_FR


@pytest.mark.unit
def test_sdss_query_rejects_non_ascii_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-ASCII key is refused."""
    client = _auth_client(monkeypatch, "secret")
    resp = client.post(
        "/sdss/query",
        json={"query": "hello"},
        headers={"X-API-Key": "sécret".encode("latin-1")},
    )
    assert resp.status_code == 401


@pytest.mark.unit
def test_sdss_query_refuses_the_placeholder_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The .env.example placeholder never authenticates.

    It is public, so it is refused even when the caller sends it back.
    """
    placeholder = "change-me-before-deploying"
    client = _auth_client(monkeypatch, placeholder)

    with caplog.at_level(logging.WARNING, logger="sdss_api"):
        first = client.post(
            "/sdss/query", json={"query": "hello"}, headers={"X-API-Key": placeholder}
        )
        second = client.post(
            "/sdss/query", json={"query": "hello"}, headers={"X-API-Key": placeholder}
        )

    assert first.status_code == 401
    assert first.json()["detail"] == _INVALID_KEY_FR
    assert second.status_code == 401
    [record] = [r for r in caplog.records if r.name == "sdss_api"]
    assert "API_KEY" in record.getMessage()
    assert placeholder not in caplog.text


@pytest.mark.unit
def test_sdss_query_refuses_an_empty_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A blank API_KEY counts as unset: it fails closed and is reported."""
    client = _auth_client(monkeypatch, "  ")
    with caplog.at_level(logging.WARNING, logger="sdss_api"):
        resp = client.post(
            "/sdss/query", json={"query": "hello"}, headers={"X-API-Key": ""}
        )
    assert resp.status_code == 401
    assert resp.json()["detail"] == _INVALID_KEY_FR
    assert len([r for r in caplog.records if r.name == "sdss_api"]) == 1


@pytest.mark.unit
def test_sdss_query_accepts_a_padded_configured_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spaces around the configured key are ignored."""
    client = _auth_client(monkeypatch, " secret ")
    resp = client.post(
        "/sdss/query", json={"query": "hello"}, headers={"X-API-Key": "secret"}
    )
    assert resp.status_code == 503  # auth passed, LLM key missing


_FALLBACK_MSGID = "I was unable to complete the spatial analysis."


@pytest.mark.unit
@pytest.mark.parametrize(
    ("language", "expected_fragment"),
    [
        ("fr", "analyse spatiale"),
        ("en", "spatial analysis"),
        ("FR", "analyse spatiale"),
        ("fr-CA", "analyse spatiale"),
        ("en-US", "spatial analysis"),
        ("  en  ", "spatial analysis"),
    ],
)
def test_fallback_message_follows_requested_language(
    language: str, expected_fragment: str
) -> None:
    """The tool-loop failure message resolves through the gettext catalog.

    Replaces the hand-written _FALLBACK_MESSAGES dict; asserting real French
    here also proves the compiled .mo ships in the image.
    """
    with agri_i18n.use_locale(language):
        assert expected_fragment in agri_i18n._(_FALLBACK_MSGID)


@pytest.mark.unit
@pytest.mark.parametrize("language", [None, "", "de", "xx"])
def test_fallback_message_defaults_to_french(language: str | None) -> None:
    """Absent or unsupported languages fall back to the platform default."""
    with agri_i18n.use_locale(language):
        assert "analyse spatiale" in agri_i18n._(_FALLBACK_MSGID)


@pytest.mark.unit
def test_query_request_accepts_language() -> None:
    """The request body accepts a language."""
    req = _QueryRequest(query="hello", language="en")
    assert req.language == "en"


@pytest.mark.unit
def test_query_request_language_is_optional() -> None:
    """The request language defaults to None."""
    assert _QueryRequest(query="hello").language is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("language", "expected"),
    [("en", "en"), ("fr", "fr"), ("en-US", "en"), (None, "fr"), ("de", "fr")],
)
def test_sdss_query_binds_locale_from_body(
    monkeypatch: pytest.MonkeyPatch, language: str | None, expected: str
) -> None:
    """The body's `language` binds the gettext locale for the request.

    The chatbot receives its language in the request body rather than a
    header, so it binds the locale in the handler instead of via middleware.
    Asserted before the LLM call, which 503s here for lack of a key.
    """
    monkeypatch.setenv("ENABLE_AUTH", "false")
    monkeypatch.setenv("LLM_API_KEY", "")
    observed: dict[str, str] = {}

    def _record(code: str | None) -> None:
        observed["locale"] = agri_i18n.normalize(code) or agri_i18n.DEFAULT

    app = FastAPI()
    app.include_router(router, prefix="/sdss")
    client = TestClient(app, raise_server_exceptions=False)

    with patch("sdss_api.set_locale", side_effect=_record):
        payload: dict[str, str] = {"query": "hello"}
        if language is not None:
            payload["language"] = language
        client.post("/sdss/query", json=payload)

    assert observed["locale"] == expected


@pytest.mark.mocked
def test_sdss_query_starts_the_process_wait_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route starts one process wait budget per request.

    Every process call of the request shares it, so their waits together stay
    below the /sdss proxy timeout.
    """
    monkeypatch.setenv("ENABLE_AUTH", "false")
    monkeypatch.setenv("LLM_API_KEY", "")
    app = FastAPI()
    app.include_router(router, prefix="/sdss")
    client = TestClient(app, raise_server_exceptions=False)

    with patch("sdss_api.start_process_wait_budget") as start_budget:
        client.post("/sdss/query", json={"query": "hello"})

    start_budget.assert_called_once_with()


def _tool_call_completion(
    name: str = "list_pygeoapi_processes", arguments: str = "{}"
) -> MagicMock:
    tool_call = MagicMock()
    tool_call.id = "call-0"
    tool_call.function.name = name
    tool_call.function.arguments = arguments
    completion = MagicMock()
    completion.choices[0].message.tool_calls = [tool_call]
    completion.choices[0].message.content = None
    return completion


def _text_completion(content: str | None) -> MagicMock:
    completion = MagicMock()
    completion.choices[0].message.tool_calls = None
    completion.choices[0].message.content = content
    return completion


def _run_query(
    monkeypatch: pytest.MonkeyPatch,
    completions: list[MagicMock],
    tool_fns: dict[str, AsyncMock],
    env: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    payload: dict[str, str] | None = None,
    input_types: sdss_api.InputTypes | None = None,
) -> tuple[Response, list[object]]:
    """POST /sdss/query against a scripted LLM.

    Returns the response and the message list the loop last sent to the model.
    """
    monkeypatch.setenv("ENABLE_AUTH", "false")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    llm = MagicMock()
    llm.chat.completions.create = AsyncMock(side_effect=completions)
    app = FastAPI()
    app.include_router(router, prefix="/sdss")
    client = TestClient(app, raise_server_exceptions=False)

    with (
        patch(
            "sdss_api._build_process_catalog",
            new=AsyncMock(return_value=("", input_types or {})),
        ),
        patch("sdss_api.AsyncOpenAI", return_value=llm),
        patch.dict("sdss_api._TOOL_FNS", tool_fns),
    ):
        resp = client.post(
            "/sdss/query", json=payload or {"query": "hello"}, headers=headers
        )

    sent = llm.chat.completions.create.await_args.kwargs["messages"]
    return resp, sent


def _tool_messages(messages: list[object]) -> list[dict[str, str]]:
    return [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]


def _tool_results(messages: list[object]) -> list[object]:
    return [json.loads(m["content"]) for m in _tool_messages(messages)]


@pytest.mark.mocked
@pytest.mark.parametrize(
    ("language", "expected_fragment"),
    [("fr", "analyse spatiale"), ("en", "spatial analysis")],
)
def test_sdss_query_returns_fallback_when_tool_rounds_run_out(
    monkeypatch: pytest.MonkeyPatch, language: str, expected_fragment: str
) -> None:
    """An LLM that never stops calling tools gets the translated fallback.

    Guards against the loop variable shadowing gettext's `_`, which turned
    this path into a 500.
    """
    resp, sent = _run_query(
        monkeypatch,
        [_tool_call_completion()] * 6,
        {"list_pygeoapi_processes": AsyncMock(return_value=[])},
        payload={"query": "hello", "language": language},
    )

    assert resp.status_code == 200
    assert expected_fragment in resp.json()["response"]
    assert len(_tool_messages(sent)) == 6


@pytest.mark.mocked
def test_malformed_tool_arguments_go_back_to_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid JSON arguments go back to the model as a tool error, not a 500.

    Small local models emit them, and the model can recover.
    """
    execute = AsyncMock(return_value={})
    resp, sent = _run_query(
        monkeypatch,
        [
            _tool_call_completion("execute_pygeoapi_process", "{not json"),
            _text_completion("Sorry, let me retry."),
        ],
        {"execute_pygeoapi_process": execute},
    )

    assert resp.status_code == 200
    assert resp.json()["response"] == "Sorry, let me retry."
    [tool_message] = _tool_messages(sent)
    assert tool_message["tool_call_id"] == "call-0"
    assert "error" in json.loads(tool_message["content"])
    execute.assert_not_awaited()


@pytest.mark.mocked
def test_unknown_tool_is_reported_to_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call to an unknown tool goes back to the model as an error."""
    execute = AsyncMock(return_value={})
    resp, sent = _run_query(
        monkeypatch,
        [_tool_call_completion("drop_tables"), _text_completion("done")],
        {"execute_pygeoapi_process": execute},
    )

    assert resp.status_code == 200
    assert _tool_results(sent) == [{"error": "Unknown tool: drop_tables"}]
    execute.assert_not_awaited()


@pytest.mark.mocked
def test_failing_tool_is_reported_to_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tool that raises goes back to the model as an error."""
    execute = AsyncMock(side_effect=RuntimeError("boom"))
    resp, sent = _run_query(
        monkeypatch,
        [
            _tool_call_completion(
                "execute_pygeoapi_process",
                '{"process_id": "water-distance", "inputs": {}}',
            ),
            _text_completion("done"),
        ],
        {"execute_pygeoapi_process": execute},
    )

    assert resp.status_code == 200
    [result] = _tool_results(sent)
    assert "boom" in result["error"]


@pytest.mark.mocked
def test_process_id_wrapped_in_a_list_is_unwrapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process_id sent as a one-item list is unwrapped."""
    execute = AsyncMock(return_value={"ok": True})
    resp, sent = _run_query(
        monkeypatch,
        [
            _tool_call_completion(
                "execute_pygeoapi_process",
                '{"process_id": ["water-distance"], "inputs": {}}',
            ),
            _text_completion("done"),
        ],
        {"execute_pygeoapi_process": execute},
    )

    assert resp.status_code == 200
    execute.assert_awaited_once_with(process_id="water-distance", inputs={})
    assert _tool_results(sent) == [{"ok": True}]


@pytest.mark.mocked
def test_text_tool_call_with_string_parameters_is_parsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A text tool call with JSON-encoded parameters is parsed.

    Llama via Ollama can put the call in the content, with its parameters
    JSON-encoded a second time.
    """
    content = json.dumps(
        {
            "name": "execute_pygeoapi_process",
            "parameters": json.dumps({"process_id": "water-distance", "inputs": {}}),
        }
    )
    execute = AsyncMock(return_value={"ok": True})
    resp, _sent = _run_query(
        monkeypatch,
        [_text_completion(content), _text_completion("done")],
        {"execute_pygeoapi_process": execute},
    )

    assert resp.status_code == 200
    assert resp.json()["response"] == "done"
    execute.assert_awaited_once_with(process_id="water-distance", inputs={})


@pytest.mark.mocked
def test_non_object_tool_arguments_are_reported_to_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arguments that are not an object go back to the model as an error."""
    execute = AsyncMock(return_value={})
    resp, sent = _run_query(
        monkeypatch,
        [
            _tool_call_completion("execute_pygeoapi_process", "[1]"),
            _text_completion("done"),
        ],
        {"execute_pygeoapi_process": execute},
    )

    assert resp.status_code == 200
    [result] = _tool_results(sent)
    assert "error" in result
    execute.assert_not_awaited()


@pytest.mark.mocked
def test_empty_model_answer_is_an_empty_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model answer without content gives an empty response."""
    resp, _sent = _run_query(monkeypatch, [_text_completion(None)], {})

    assert resp.status_code == 200
    assert resp.json()["response"] == ""


@pytest.mark.mocked
def test_api_keys_never_reach_the_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither the LLM key nor the API key reaches the logs."""
    llm_key = "llm-key-7f3a9c"
    api_key = "api-key-2b8e41"
    caplog.set_level(logging.DEBUG)

    resp, _sent = _run_query(
        monkeypatch,
        [
            _tool_call_completion(
                "execute_pygeoapi_process",
                '{"process_id": "water-distance", "inputs": {}}',
            ),
            _tool_call_completion("execute_pygeoapi_process", "{not json"),
            _text_completion("done"),
        ],
        {"execute_pygeoapi_process": AsyncMock(side_effect=RuntimeError("boom"))},
        env={"ENABLE_AUTH": "true", "API_KEY": api_key, "LLM_API_KEY": llm_key},
        headers={"X-API-Key": api_key},
    )

    assert resp.status_code == 200
    assert "Tool execute_pygeoapi_process failed" in caplog.text
    assert llm_key not in caplog.text
    assert api_key not in caplog.text


LIDAR_TYPES: dict[str, str] = {
    "farm_geometry": "object",
    "farm_id": "integer",
    "products": "array",
}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "expected", "decoded"),
    [
        ('["dtm", "chm"]', list, ["dtm", "chm"]),
        ("['dtm']", list, ["dtm"]),
        ('{"type": "Point"}', dict, {"type": "Point"}),
        ("{'type': 'Point'}", dict, {"type": "Point"}),
    ],
)
def test_decode_as_reads_json_and_python_literals(
    value: str, expected: type, decoded: object
) -> None:
    """JSON and Python literals of the expected type are decoded."""
    assert _decode_as(value, expected) == decoded


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("dtm", list),
        ('{"a": 1}', list),
        ("['dtm']", dict),
        ("[1, 2", list),
        ("__import__('os')", list),
        ("[" * 5000, list),
        ("", dict),
        ("[{'dtm'}]", list),
        ("[b'dtm']", list),
        ("[1j]", list),
        ("{'farm': {'dtm'}}", dict),
    ],
)
def test_decode_as_keeps_strings_that_do_not_encode_the_type(
    value: str, expected: type
) -> None:
    """A string that does not encode the expected type is kept."""
    assert _decode_as(value, expected) == value


@pytest.mark.unit
def test_coerce_decodes_string_array_and_object_inputs() -> None:
    """String array and object inputs are decoded with their declared types."""
    args = {
        "process_id": "lidar-fetch",
        "inputs": {
            "products": "['dtm']",
            "farm_geometry": '{"type": "Point", "coordinates": [-72.5, 46.1]}',
        },
    }

    assert _coerce_process_inputs(args, LIDAR_TYPES) == {
        "process_id": "lidar-fetch",
        "inputs": {
            "products": ["dtm"],
            "farm_geometry": {"type": "Point", "coordinates": [-72.5, 46.1]},
        },
    }


@pytest.mark.unit
def test_coerce_decodes_inputs_sent_as_a_string() -> None:
    """Inputs sent as a JSON string are decoded, then coerced."""
    args = {"process_id": "lidar-fetch", "inputs": '{"products": "[\\"dtm\\"]"}'}

    assert _coerce_process_inputs(args, LIDAR_TYPES)["inputs"] == {"products": ["dtm"]}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("inputs", "types"),
    [
        ({"products": ["dtm"], "farm_geometry": {"type": "Point"}}, LIDAR_TYPES),
        ({"name": "[draft]"}, {"name": "string"}),
        ({"farm_id": "12"}, LIDAR_TYPES),
        ({"undeclared": "['x']"}, LIDAR_TYPES),
        ({"products": "['dtm']"}, {}),
        ({"products": "dtm"}, LIDAR_TYPES),
        ({"products": '{"a": 1}'}, LIDAR_TYPES),
        ("[1, 2]", LIDAR_TYPES),
        ("not json", LIDAR_TYPES),
    ],
)
def test_coerce_leaves_other_inputs_unchanged(
    inputs: object, types: dict[str, str]
) -> None:
    """Only a string that decodes to its declared array or object type changes.

    Every other input is kept, unmutated.
    """
    args = {"process_id": "lidar-fetch", "inputs": copy.deepcopy(inputs)}
    expected = copy.deepcopy(args)

    assert _coerce_process_inputs(args, types) == expected
    assert args == expected


@pytest.mark.unit
def test_coerce_leaves_a_call_without_inputs_unchanged() -> None:
    """A call without inputs is returned as it is."""
    args = {"process_id": "lidar-fetch"}

    assert _coerce_process_inputs(args, LIDAR_TYPES) is args


def _run_execute(
    monkeypatch: pytest.MonkeyPatch, arguments: str
) -> tuple[AsyncMock, Response]:
    execute = AsyncMock(return_value={"ok": True})
    resp, _sent = _run_query(
        monkeypatch,
        [
            _tool_call_completion("execute_pygeoapi_process", arguments),
            _text_completion("done"),
        ],
        {"execute_pygeoapi_process": execute},
        input_types={"lidar-fetch": LIDAR_TYPES, "water-distance": {}},
    )
    return execute, resp


@pytest.mark.mocked
def test_inputs_sent_as_a_json_string_reach_the_tool_as_an_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inputs sent as a JSON string reach the tool as an object."""
    execute, resp = _run_execute(
        monkeypatch,
        '{"process_id": "water-distance", "inputs": "{\\"farm_id\\": 1}"}',
    )

    assert resp.status_code == 200
    execute.assert_awaited_once_with(process_id="water-distance", inputs={"farm_id": 1})


@pytest.mark.mocked
def test_python_literal_products_reach_the_tool_as_a_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The #362 case: llama3.2 sent ``"products": "['dtm']"``."""
    execute, resp = _run_execute(
        monkeypatch,
        '{"process_id": "lidar-fetch", "inputs": {"products": "[\'dtm\']"}}',
    )

    assert resp.status_code == 200
    execute.assert_awaited_once_with(
        process_id="lidar-fetch", inputs={"products": ["dtm"]}
    )


@pytest.mark.mocked
def test_json_string_geometry_reaches_the_tool_as_an_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A geometry sent as a JSON string reaches the tool as an object."""
    geometry = {"type": "Point", "coordinates": [-72.5, 46.1]}
    arguments = json.dumps(
        {
            "process_id": ["lidar-fetch"],
            "inputs": {"farm_geometry": json.dumps(geometry)},
        }
    )

    execute, resp = _run_execute(monkeypatch, arguments)

    assert resp.status_code == 200
    execute.assert_awaited_once_with(
        process_id="lidar-fetch", inputs={"farm_geometry": geometry}
    )


@pytest.mark.mocked
def test_string_input_of_a_process_outside_the_catalog_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process outside the catalog gets its inputs as sent."""
    execute, resp = _run_execute(
        monkeypatch,
        '{"process_id": "unknown-process", "inputs": {"products": "[\'dtm\']"}}',
    )

    assert resp.status_code == 200
    execute.assert_awaited_once_with(
        process_id="unknown-process", inputs={"products": "['dtm']"}
    )


def _pin_completions() -> list[MagicMock]:
    """Script a native tool call, a text tool call, then a final answer."""
    return [
        _tool_call_completion(
            "execute_pygeoapi_process",
            '{"process_id": ["lidar-fetch"], "inputs": {"products": "[\'dtm\']"}}',
        ),
        _text_completion(
            '{"name": "execute_pygeoapi_process", "arguments": '
            '{"process_id": "water-distance", "inputs": {"farm_id": 1}}}'
        ),
        _text_completion("done"),
    ]


def _recording_llm(
    completions: list[MagicMock], sent: list[dict[str, object]]
) -> MagicMock:
    """Return an LLM that copies each request into *sent* before replying.

    The loop keeps appending to one message list, so each request is copied
    when it is made.
    """

    async def _record(**kwargs: object) -> MagicMock:
        sent.append({**kwargs, "messages": list(kwargs["messages"])})
        return completions[len(sent) - 1]

    llm = MagicMock()
    llm.chat.completions.create = AsyncMock(side_effect=_record)
    return llm


def _pinned_requests(
    history: list[dict[str, str]], completions: list[MagicMock]
) -> list[dict[str, object]]:
    """Return the three model requests the pinned conversation must send."""
    opening = [
        {
            "role": "system",
            "content": sdss_api._SYSTEM_PROMPT_TEMPLATE.format(process_catalog=""),
        },
        *history[-6:],
        {"role": "user", "content": "run it"},
    ]
    after_first = [
        *opening,
        completions[0].choices[0].message,
        {"role": "tool", "tool_call_id": "call-0", "content": '{"ok": 1}'},
    ]
    after_second = [
        *after_first,
        completions[1].choices[0].message,
        {"role": "tool", "tool_call_id": "text-tool-0", "content": '{"ok": 2}'},
    ]
    common = {
        "model": "pin-model",
        "tools": sdss_api._TOOL_DEFS,
        "tool_choice": "auto",
        "max_tokens": 321,
    }
    return [{**common, "messages": m} for m in (opening, after_first, after_second)]


@pytest.mark.mocked
def test_query_loop_sends_the_same_requests_to_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin every model request of a three-round conversation, history included."""
    monkeypatch.setenv("ENABLE_AUTH", "false")
    monkeypatch.setenv("LLM_API_KEY", "pin-key")
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "pin-model")
    monkeypatch.setenv("LLM_MAX_TOKENS", "321")
    history = [{"role": "user", "content": f"turn {i}"} for i in range(8)]
    completions = _pin_completions()
    sent: list[dict[str, object]] = []
    execute = AsyncMock(side_effect=[{"ok": 1}, {"ok": 2}])
    app = FastAPI()
    app.include_router(router, prefix="/sdss")
    client = TestClient(app, raise_server_exceptions=False)

    with (
        patch(
            "sdss_api._build_process_catalog",
            new=AsyncMock(return_value=("", {"lidar-fetch": {"products": "array"}})),
        ),
        patch(
            "sdss_api.AsyncOpenAI", return_value=_recording_llm(completions, sent)
        ) as openai_cls,
        patch.dict("sdss_api._TOOL_FNS", {"execute_pygeoapi_process": execute}),
    ):
        resp = client.post(
            "/sdss/query", json={"query": "run it", "conversation_history": history}
        )

    assert resp.status_code == 200
    assert resp.json() == {"response": "done", "action": None}
    openai_cls.assert_called_once_with(api_key="pin-key", base_url="http://llm.test/v1")
    assert execute.await_args_list == [
        call(process_id="lidar-fetch", inputs={"products": ["dtm"]}),
        call(process_id="water-distance", inputs={"farm_id": 1}),
    ]
    assert sent == _pinned_requests(history, completions)

"""SDSS standalone router: spatial process queries via OGC API - Processes.

Bypasses upstream router_agent.py which misclassifies intent queries like
"What processes are available?" as location names via its bare-location heuristic.
"""

import ast
import hmac
import inspect
import json
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import APIKeyHeader
from openai import AsyncOpenAI
from openai.types.chat import (
    ChatCompletionMessage,
    ChatCompletionMessageFunctionToolCall,
)
from pydantic import BaseModel
from tools_registry import (
    execute_pygeoapi_process,
    get_process_schema,
    list_pygeoapi_processes,
    start_process_wait_budget,
)

from agri_i18n import _, set_locale

logger = logging.getLogger(__name__)
router = APIRouter()

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


_PLACEHOLDER_API_KEY = "change-me-before-deploying"
MAX_TOOL_ROUNDS = 6
MAX_HISTORY_MESSAGES = 6
_misconfigured_key_logged = False


async def _verify_api_key(x_api_key: str | None = Depends(_api_key_header)) -> None:
    """Reject the request with a 401 unless auth is off or the key matches.

    With auth on, an empty ``API_KEY`` or the ``.env.example`` placeholder
    rejects every request, whatever key it sends.
    """
    global _misconfigured_key_logged
    if os.environ.get("ENABLE_AUTH", "false").lower() != "true":
        return
    expected = os.environ.get("API_KEY", "").strip()
    if not expected or expected == _PLACEHOLDER_API_KEY:
        if not _misconfigured_key_logged:
            logger.warning(
                "ENABLE_AUTH is true but API_KEY is empty or the .env.example "
                "placeholder; refusing every /sdss request"
            )
            _misconfigured_key_logged = True
        raise HTTPException(status_code=401, detail=_("Invalid or missing API key."))
    provided = x_api_key or ""
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail=_("Invalid or missing API key."))


_TOOL_DEFS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_pygeoapi_processes",
            "description": inspect.getdoc(list_pygeoapi_processes),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_process_schema",
            "description": inspect.getdoc(get_process_schema),
            "parameters": {
                "type": "object",
                "properties": {
                    "process_id": {
                        "type": "string",
                        "description": "The OGC process ID to retrieve the schema for.",
                    }
                },
                "required": ["process_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_pygeoapi_process",
            "description": inspect.getdoc(execute_pygeoapi_process),
            "parameters": {
                "type": "object",
                "properties": {
                    "process_id": {
                        "type": "string",
                        "description": "The OGC process ID to execute.",
                    },
                    "inputs": {
                        "type": "object",
                        "description": "Input parameters as required by the process schema.",
                    },
                },
                "required": ["process_id", "inputs"],
            },
        },
    },
]

_TOOL_FNS: dict[str, Callable[..., Awaitable[Any]]] = {
    "list_pygeoapi_processes": list_pygeoapi_processes,
    "get_process_schema": get_process_schema,
    "execute_pygeoapi_process": execute_pygeoapi_process,
}

_SYSTEM_PROMPT_TEMPLATE = (
    "You are MOS Assistant, a spatial decision support system for Quebec agricultural research.\n"
    "KNOWLEDGE BASE — spatial analyses you can run:\n"
    "{process_catalog}\n\n"
    "Rules:\n"
    "1. Answer questions about what analyses are available directly from the knowledge base above.\n"
    "2. Only call execute_pygeoapi_process when the user explicitly asks to run or execute something.\n"
    '3. Use the exact process_id string shown above (e.g. "hello-world-pygeoapi").\n'
    "4. Respond in the same language the user used."
)


InputTypes = dict[str, dict[str, str]]
# Native calls are function calls (the loop offers no custom tools); text
# calls recovered by _extract_text_tool_call() are dicts.
_ToolCall = ChatCompletionMessageFunctionToolCall | dict[str, Any]

_DECODED_TYPES: dict[str, type] = {"array": list, "object": dict}


async def _build_process_catalog() -> tuple[str, InputTypes]:
    """Fetch all process IDs + their input schemas.

    Return a compact text block for the system prompt and, for each process
    whose schema was fetched, the declared schema type of every input.
    """
    try:
        processes = await list_pygeoapi_processes()
    except Exception as exc:  # noqa: BLE001 - catalog down must not break the chat
        logger.warning("Could not fetch process list: %s", exc)
        return "(process catalog unavailable)", {}

    lines: list[str] = []
    input_types: InputTypes = {}
    for p in processes:
        pid = p["id"]
        lines.append(f'\nProcess "{pid}" — {p.get("title", "")}')
        lines.append(f'  Description: {p.get("description", "")}')
        try:
            schema = await get_process_schema(pid)
            inputs = schema.get("inputs", {})
            types: dict[str, str] = {}
            if inputs:
                lines.append("  Inputs:")
                for name, spec in inputs.items():
                    typ = spec.get("schema", {}).get("type", "any")
                    if isinstance(typ, str):
                        types[name] = typ
                    desc = spec.get("description", "")
                    required = spec.get("minOccurs", 0) > 0
                    req_flag = " [required]" if required else " [optional]"
                    lines.append(f"    - {name} ({typ}){req_flag}: {desc}")
            input_types[pid] = types
        # One bad schema must not drop the others.
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not fetch schema for %s: %s", pid, exc)
    return "\n".join(lines), input_types


def _decode_as(value: str, expected: type) -> object:
    """Decode a string the model sent in place of a list or an object.

    JSON is tried first, then Python literal syntax (``"['dtm']"``). The
    original string is returned when neither yields ``expected`` that can be
    sent to process-api as JSON (a literal may hold sets, bytes or complex).
    """
    for decode in (json.loads, ast.literal_eval):
        try:
            decoded = decode(value)
            json.dumps(decoded)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            continue
        if isinstance(decoded, expected):
            return decoded
    return value


def _coerce_process_inputs(
    args: dict[str, object], types: dict[str, str]
) -> dict[str, object]:
    """Repair the ``inputs`` of an ``execute_pygeoapi_process`` call.

    ``inputs`` sent as a string is decoded into an object, then every string
    input whose declared type is ``array`` or ``object`` is decoded into a
    list or an object. Anything else is left as the model sent it.
    """
    if "inputs" not in args:
        return args
    inputs = args["inputs"]
    if isinstance(inputs, str):
        inputs = _decode_as(inputs, dict)
    if isinstance(inputs, dict):
        inputs = {
            name: (
                _decode_as(value, _DECODED_TYPES[types[name]])
                if isinstance(value, str) and types.get(name) in _DECODED_TYPES
                else value
            )
            for name, value in inputs.items()
        }
    return {**args, "inputs": inputs}


class _QueryRequest(BaseModel):
    """Body of POST /sdss/query."""

    query: str
    session_id: str | None = None
    conversation_history: list[dict[str, Any]] | None = None
    language: str | None = None


class _QueryResponse(BaseModel):
    """Answer of POST /sdss/query."""

    response: str
    action: str | None = None


def _llm_settings(api_key: str) -> tuple[AsyncOpenAI, str, int]:
    """Return the LLM client, model and token cap from the environment."""
    client = AsyncOpenAI(
        api_key=api_key,
        base_url=os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1"),
    )
    model = os.environ.get("LLM_MODEL", "gpt-4o-mini")
    max_tokens = int(os.environ.get("LLM_MAX_TOKENS", "1000"))
    return client, model, max_tokens


def _opening_messages(req: _QueryRequest, system_prompt: str) -> list[Any]:
    """Return the system prompt, the recent history and the user query."""
    messages: list[Any] = [{"role": "system", "content": system_prompt}]
    if req.conversation_history:
        messages.extend(req.conversation_history[-MAX_HISTORY_MESSAGES:])
    messages.append({"role": "user", "content": req.query})
    return messages


def _tool_calls_of(msg: ChatCompletionMessage) -> list[_ToolCall] | None:
    """Return the tool calls of a model reply, native or sent as JSON text."""
    if msg.tool_calls:
        return msg.tool_calls
    # Llama-family via Ollama sometimes returns the tool call as JSON text
    # content instead of using the tool_calls field.
    return _extract_text_tool_call(msg.content or "")


def _call_parts(tc: _ToolCall) -> tuple[str, Any, str]:
    """Return the tool name, raw arguments and call id of one tool call."""
    if isinstance(tc, dict):
        raw_args = tc.get("parameters") or tc.get("arguments") or {}
        return tc["name"], raw_args, "text-tool-0"
    return tc.function.name, tc.function.arguments, tc.id


async def _run_tool_call(tc: _ToolCall, input_types: InputTypes) -> dict[str, str]:
    """Run one tool call and return the tool message for the model.

    Every failure, from unparsable arguments to a raising tool, becomes an
    ``{"error": ...}`` result the model can recover from.
    """
    fn_name, raw_args, tool_call_id = _call_parts(tc)
    fn = _TOOL_FNS.get(fn_name)
    if fn is None:
        result: object = {"error": f"Unknown tool: {fn_name}"}
    else:
        try:
            args = raw_args if isinstance(raw_args, dict) else json.loads(raw_args)
            # Llama-family models sometimes wrap scalar args in a list
            if isinstance(args.get("process_id"), list):
                args["process_id"] = args["process_id"][0]
            if fn_name == "execute_pygeoapi_process":
                args = _coerce_process_inputs(
                    args, input_types.get(args.get("process_id"), {})
                )
            logger.info("Tool %s called with args: %s", fn_name, args)
            result = await fn(**args)
        # Tool errors go back to the model as text.
        except Exception as exc:  # noqa: BLE001
            logger.warning("Tool %s failed with args %s: %s", fn_name, raw_args, exc)
            result = {"error": str(exc)}
    return {"role": "tool", "tool_call_id": tool_call_id, "content": json.dumps(result)}


@router.post(
    "/query", response_model=_QueryResponse, dependencies=[Depends(_verify_api_key)]
)
async def sdss_query(req: _QueryRequest) -> _QueryResponse:
    """Agentic tool-calling loop for spatial process discovery and execution."""
    # The caller supplies the language in the body rather than a header, so it
    # is bound here instead of by middleware. No reset is needed: the binding
    # is local to this request's task context.
    set_locale(req.language)
    start_process_wait_budget()

    api_key = os.environ.get("LLM_API_KEY", "")
    if not api_key:
        raise HTTPException(status_code=503, detail="LLM_API_KEY is not configured.")

    # Pre-fetch catalog + schemas so the LLM only needs to call execute_pygeoapi_process.
    catalog, input_types = await _build_process_catalog()
    client, model, max_tokens = _llm_settings(api_key)
    messages = _opening_messages(
        req, _SYSTEM_PROMPT_TEMPLATE.format(process_catalog=catalog)
    )

    for _round in range(MAX_TOOL_ROUNDS):
        resp = await client.chat.completions.create(
            model=model,
            messages=messages,
            tools=_TOOL_DEFS,  # type: ignore[arg-type]
            tool_choice="auto",
            max_tokens=max_tokens,
        )
        msg = resp.choices[0].message
        messages.append(msg)
        tool_calls = _tool_calls_of(msg)
        if not tool_calls:
            return _QueryResponse(response=msg.content or "")
        for tc in tool_calls:
            messages.append(await _run_tool_call(tc, input_types))

    # The LLM is told to answer in the user's language, but this message
    # never reaches the model, so it comes from the catalog instead.
    return _QueryResponse(response=_("I was unable to complete the spatial analysis."))


def _extract_text_tool_call(content: str) -> list[dict[str, Any]] | None:
    """Parse a tool call that Llama/Ollama returned as JSON text content."""
    content = content.strip()
    if not content.startswith("{"):
        return None
    try:
        parsed = json.loads(content)
        name = parsed.get("name") or parsed.get("function")
        params = parsed.get("parameters") or parsed.get("arguments") or {}
        if name and name in _TOOL_FNS:
            return [{"name": name, "parameters": params}]
    except (json.JSONDecodeError, AttributeError, TypeError):
        pass
    return None

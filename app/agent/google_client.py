import json
from typing import Any

import httpx

try:  # google-genai may raise either httpx or its httpx2 fork, depending on what is installed
    import httpx2

    _NETWORK_ERRORS: tuple[type[Exception], ...] = (httpx.TransportError, httpx2.TransportError, TimeoutError)
except ImportError:
    _NETWORK_ERRORS = (httpx.TransportError, TimeoutError)

from app.agent.investigator import ChatTurn, ToolCall
from app.core.errors import PermanentError, TransientError
from app.core.logging import get_logger

log = get_logger("agent")

_TRANSIENT_CODES = {408, 429}


class GoogleChatClient:
    """ChatClient for the Gemini API (Gemma 4 etc.) via the official google-genai SDK.

    Speaks the same OpenAI-style message/tool dicts as the Investigator and translates them, so the
    agent loop, tool restrictions and budgets are unchanged. Tool execution stays in AgentTools
    (automatic function calling is never used).
    """

    def __init__(
        self, api_key: str, model: str, client: Any = None, timeout_seconds: float = 120, max_output_tokens: int = 16_384
    ):
        from google import genai
        from google.genai import types

        # One attempt per call: retries/backoff belong to Sentinel's job retry, not the SDK.
        http = types.HttpOptions(timeout=int(timeout_seconds * 1000), retry_options=types.HttpRetryOptions(attempts=1))
        self._client = client or genai.Client(api_key=api_key, http_options=http)
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._parts: dict[str, Any] = {}  # call id -> original model Part (keeps thought signatures)
        self._seq = 0

    async def complete(self, messages, tools, json_output) -> ChatTurn:
        from google.genai import errors, types

        system, contents = self._translate(messages)
        config = types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=self._max_output_tokens,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        if tools:
            decls = [
                types.FunctionDeclaration(
                    name=t["function"]["name"],
                    description=t["function"].get("description", ""),
                    parameters_json_schema=t["function"]["parameters"],
                )
                for t in tools
            ]
            config.tools = [types.Tool(function_declarations=decls)]
        elif json_output:
            config.response_mime_type = "application/json"

        try:
            resp = await self._client.aio.models.generate_content(
                model=self._model, contents=contents, config=config
            )
        except errors.APIError as e:
            # Never format the SDK exception: keep provider payloads and credentials out of job errors/logs.
            msg = f"Gemini API error {e.code} {e.status or ''}".strip()
            if e.code in _TRANSIENT_CODES or e.code >= 500:
                raise TransientError(msg) from None
            raise PermanentError(msg) from None
        except _NETWORK_ERRORS as e:  # includes read/connect timeouts
            raise TransientError(f"Gemini API network error: {type(e).__name__}") from None

        return self._to_turn(resp)

    def _to_turn(self, resp) -> ChatTurn:
        parts = (resp.candidates[0].content.parts or []) if resp.candidates and resp.candidates[0].content else []
        text = "".join(p.text for p in parts if p.text and not p.thought)
        calls: list[ToolCall] = []
        for p in parts:
            fc = p.function_call
            if fc is None:
                continue
            self._seq += 1
            cid = fc.id or f"call_{self._seq}"
            self._parts[cid] = p
            calls.append(ToolCall(cid, fc.name, json.dumps(dict(fc.args or {}))))
        finish = resp.candidates[0].finish_reason if resp.candidates else None
        if finish is not None and getattr(finish, "name", str(finish)) == "MAX_TOKENS":
            log.warning("llm_output_truncated", max_output_tokens=self._max_output_tokens)
        usage = resp.usage_metadata
        return ChatTurn(text or None, calls, (usage.total_token_count or 0) if usage else 0)

    def _translate(self, messages: list[dict[str, Any]]) -> tuple[str | None, list[Any]]:
        from google.genai import types

        system: str | None = None
        contents: list[Any] = []
        names: dict[str, str] = {}
        for m in messages:
            role = m["role"]
            if role == "system":
                system = m["content"]
            elif role == "user":
                contents.append(types.Content(role="user", parts=[types.Part(text=m["content"])]))
            elif role == "assistant":
                parts = [types.Part(text=m["content"])] if m.get("content") else []
                for c in m.get("tool_calls", []):
                    fn = c["function"]
                    names[c["id"]] = fn["name"]
                    parts.append(
                        self._parts.get(c["id"])
                        or types.Part.from_function_call(name=fn["name"], args=json.loads(fn["arguments"] or "{}"))
                    )
                if parts:
                    contents.append(types.Content(role="model", parts=parts))
            elif role == "tool":
                part = types.Part.from_function_response(
                    name=names.get(m["tool_call_id"], "unknown"), response={"result": m["content"]}
                )
                last = contents[-1] if contents else None
                if last is not None and last.role == "user" and last.parts and last.parts[-1].function_response:
                    last.parts.append(part)  # parallel results share one user turn
                else:
                    contents.append(types.Content(role="user", parts=[part]))
        return system, contents

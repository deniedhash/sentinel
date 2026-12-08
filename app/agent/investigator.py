import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import ValidationError

from app.agent.prompts import FORCE_FINAL, REPAIR, SYSTEM_PROMPT
from app.agent.schemas import AgentLimits, AgentReport, AgentRunStats
from app.agent.tools import AgentTools
from app.core.logging import get_logger

log = get_logger("agent")


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class ChatTurn:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens: int = 0


class ChatClient(Protocol):
    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, json_output: bool
    ) -> ChatTurn: ...


class OpenAIChatClient:
    def __init__(self, api_key: str, model: str):
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(api_key=api_key)
        self._model = model

    async def complete(self, messages, tools, json_output) -> ChatTurn:
        kwargs: dict[str, Any] = {"model": self._model, "messages": messages}
        if tools:
            kwargs["tools"] = tools
        if json_output:
            kwargs["response_format"] = {"type": "json_object"}
        resp = await self._client.chat.completions.create(**kwargs)
        msg = resp.choices[0].message
        calls = [ToolCall(c.id, c.function.name, c.function.arguments) for c in (msg.tool_calls or [])]
        return ChatTurn(msg.content, calls, resp.usage.total_tokens if resp.usage else 0)


def _assistant_message(turn: ChatTurn) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": turn.content}
    if turn.tool_calls:
        msg["tool_calls"] = [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
            for c in turn.tool_calls
        ]
    return msg


def parse_report(content: str | None) -> AgentReport:
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    return AgentReport.model_validate_json(text)


class Investigator:
    """One bounded tool-using investigation loop. Stops on any limit and then
    forces a final report from what has been verified so far."""

    def __init__(self, client: ChatClient, tools: AgentTools, limits: AgentLimits):
        self._client, self._tools, self._limits = client, tools, limits

    async def run(self, context: str) -> tuple[AgentReport, AgentRunStats]:
        lim, stats = self._limits, AgentRunStats()
        start = time.monotonic()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": context},
        ]

        def exhausted() -> str | None:
            if stats.steps >= lim.max_steps:
                return "max_steps"
            if stats.tool_calls >= lim.max_tool_calls:
                return "max_tool_calls"
            if stats.tokens >= lim.max_tokens:
                return "max_tokens"
            if time.monotonic() - start >= lim.max_seconds:
                return "timeout"
            return None

        reason = None
        while (reason := exhausted()) is None:
            turn = await self._client.complete(messages, self._tools.specs, json_output=False)
            stats.steps += 1
            stats.tokens += turn.tokens
            messages.append(_assistant_message(turn))
            if not turn.tool_calls:
                return await self._finish(messages, turn, stats, start)
            for call in turn.tool_calls:
                if stats.tool_calls >= lim.max_tool_calls:
                    result = "ERROR: tool call budget exhausted"
                else:
                    stats.tool_calls += 1
                    result = await self._tools.call(call.name, call.arguments)
                messages.append({
                    "role": "tool", "tool_call_id": call.id,
                    "content": f"<untrusted_repository_content>\n{result}\n</untrusted_repository_content>",
                })

        stats.stopped_reason = reason
        messages.append({"role": "user", "content": FORCE_FINAL})
        turn = await self._client.complete(messages, None, json_output=True)
        stats.steps += 1
        stats.tokens += turn.tokens
        return await self._finish(messages, turn, stats, start)

    async def _finish(self, messages, turn: ChatTurn, stats: AgentRunStats, start: float):
        try:
            report = parse_report(turn.content)
        except (ValidationError, ValueError) as e:
            messages.append({"role": "user", "content": REPAIR.format(error=type(e).__name__)})
            retry = await self._client.complete(messages, None, json_output=True)
            stats.tokens += retry.tokens
            try:
                report = parse_report(retry.content)
            except (ValidationError, ValueError):
                log.warning("agent_report_unparseable")
                stats.discarded_unparseable = True
                report = AgentReport()
        stats.seconds = time.monotonic() - start
        return report, stats

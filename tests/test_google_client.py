"""GoogleChatClient tests. The genai client is faked; no network, no real credentials."""
import json
from types import SimpleNamespace as NS

import httpx
import pytest
from google.genai import errors, types

from app.agent.google_client import GoogleChatClient
from app.agent.investigator import Investigator
from app.agent.schemas import AgentLimits
from app.core.config import Settings
from app.core.errors import PermanentError, TransientError
from app.workers import runner
from tests.test_agent import make_tools

FINDING = {"findings": [{"file_path": "app/svc.py", "new_line": 4, "severity": "HIGH", "category": "CORRECTNESS",
                         "title": "Division by zero", "description": "len(xs) may be 0", "suggestion": "guard",
                         "confidence": 0.9, "evidence": "avg divides by len(xs)"}], "notes": ""}
FAKE_KEY = "AIza-not-a-real-key"


def resp(text=None, calls=(), tokens=7):
    parts = [types.Part(text=text)] if text else []
    parts += [types.Part(function_call=types.FunctionCall(name=n, args=a, id=i)) for n, a, i in calls]
    return NS(candidates=[NS(content=NS(parts=parts), finish_reason=None)], usage_metadata=NS(total_token_count=tokens))


class FakeGenai:
    """Mimics client.aio.models.generate_content; scripted responses or exceptions."""

    def __init__(self, script):
        self.script, self.calls = list(script), []
        self.aio = NS(models=NS(generate_content=self._gen))

    async def _gen(self, *, model, contents, config):
        self.calls.append(NS(model=model, contents=contents, config=config))
        nxt = self.script.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def client(script, model="gemma-4-31b-it"):
    fake = FakeGenai(script)
    return GoogleChatClient(FAKE_KEY, model, client=fake), fake


def limits():
    return AgentLimits(max_steps=5, max_tool_calls=5, max_tokens=10_000, max_seconds=30)


# --- configuration / initialisation
def test_defaults_keep_openai_and_google_model_default(monkeypatch):
    for k in ("AI_PROVIDER", "AI_MODEL", "GEMINI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    s = Settings(_env_file=None)
    assert s.ai_provider == "openai" and s.active_model == s.openai_model
    g = Settings(_env_file=None, ai_provider="google")
    assert g.active_model == "gemma-4-31b-it"
    assert Settings(_env_file=None, ai_provider="google", ai_model="gemma-x").active_model == "gemma-x"


def test_gemini_key_read_from_env_and_not_in_repr(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    s = Settings(_env_file=None)
    assert s.gemini_api_key.get_secret_value() == FAKE_KEY and FAKE_KEY not in repr(s)


def test_real_sdk_client_is_built_with_key():
    c = GoogleChatClient(FAKE_KEY, "gemma-4-31b-it")  # constructs genai.Client; makes no request
    assert c._model == "gemma-4-31b-it"


def test_make_deps_selects_provider(monkeypatch):
    for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "AI_PROVIDER", "AI_MODEL"):
        monkeypatch.delenv(k, raising=False)

    def deps(**kw):
        monkeypatch.setattr(runner, "get_settings", lambda: Settings(_env_file=None, **kw))
        return runner.make_deps().chat_factory

    chat = deps(ai_provider="google", gemini_api_key=FAKE_KEY)()
    assert isinstance(chat, GoogleChatClient) and chat._model == "gemma-4-31b-it"
    with pytest.raises(PermanentError, match="GEMINI_API_KEY is not configured"):
        deps(ai_provider="google")()
    with pytest.raises(PermanentError, match="OPENAI_API_KEY is not configured"):
        deps(ai_provider="openai")()
    oa = deps(ai_provider="openai", openai_api_key="sk-fake")()
    assert type(oa).__name__ == "OpenAIChatClient"


# --- responses
async def test_text_response_tokens_and_json_mode():
    c, fake = client([resp(json.dumps(FINDING), tokens=42)])
    turn = await c.complete([{"role": "system", "content": "SYS"}, {"role": "user", "content": "hi"}], None, True)
    assert turn.content == json.dumps(FINDING) and turn.tokens == 42 and turn.tool_calls == []
    call = fake.calls[0]
    assert call.model == "gemma-4-31b-it"
    assert call.config.system_instruction == "SYS"
    assert call.config.response_mime_type == "application/json" and not call.config.tools
    assert call.config.automatic_function_calling.disable is True


async def test_json_mode_never_combined_with_tools():
    _, tools = make_tools()
    c, fake = client([resp("{}")])
    await c.complete([{"role": "user", "content": "x"}], tools.specs, True)
    assert fake.calls[0].config.response_mime_type is None and fake.calls[0].config.tools


# --- tool calling
async def test_tool_specs_translated_with_all_seven_tools():
    _, tools = make_tools()
    c, fake = client([resp("ok")])
    await c.complete([{"role": "user", "content": "x"}], tools.specs, False)
    decls = fake.calls[0].config.tools[0].function_declarations
    assert {d.name for d in decls} == {s["function"]["name"] for s in tools.specs} and len(decls) == 7
    read = next(d for d in decls if d.name == "read_file_at_commit")
    assert read.parameters_json_schema["required"] == ["path"]


async def test_function_call_becomes_toolcall_with_synthetic_id():
    c, _ = client([resp(calls=[("read_file_at_commit", {"path": "a.py"}, None), ("inspect_diff", {"path": "a.py"}, "z9")])])
    turn = await c.complete([{"role": "user", "content": "x"}], [], False)
    assert [(t.id, t.name, json.loads(t.arguments)) for t in turn.tool_calls] == [
        ("call_1", "read_file_at_commit", {"path": "a.py"}), ("z9", "inspect_diff", {"path": "a.py"})]
    assert turn.content is None


async def test_multi_step_history_translation_merges_parallel_results():
    c, fake = client([resp(calls=[("get_changed_files", {}, "a"), ("inspect_diff", {"path": "p"}, "b")]), resp("done")])
    msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "ctx"}]
    t1 = await c.complete(msgs, [], False)
    msgs.append({"role": "assistant", "content": t1.content, "tool_calls": [
        {"id": x.id, "type": "function", "function": {"name": x.name, "arguments": x.arguments}} for x in t1.tool_calls]})
    msgs += [{"role": "tool", "tool_call_id": "a", "content": "R1"}, {"role": "tool", "tool_call_id": "b", "content": "R2"}]
    await c.complete(msgs, [], False)
    contents = fake.calls[1].contents
    assert [x.role for x in contents] == ["user", "model", "user"]
    assert [p.function_call.name for p in contents[1].parts] == ["get_changed_files", "inspect_diff"]
    results = [p.function_response for p in contents[2].parts]
    assert [(r.name, r.response) for r in results] == [("get_changed_files", {"result": "R1"}),
                                                       ("inspect_diff", {"result": "R2"})]


async def test_original_model_part_is_replayed_to_keep_thought_signature():
    sig = types.Part(function_call=types.FunctionCall(name="inspect_diff", args={}, id="a"), thought_signature=b"sig")
    c, fake = client([NS(candidates=[NS(content=NS(parts=[sig]), finish_reason=None)], usage_metadata=None), resp("ok")])
    t1 = await c.complete([{"role": "user", "content": "x"}], [], False)
    msgs = [{"role": "user", "content": "x"}, {"role": "assistant", "content": None, "tool_calls": [
        {"id": "a", "type": "function", "function": {"name": "inspect_diff", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "content": "R"}]
    await c.complete(msgs, [], False)
    assert t1.tokens == 0 and fake.calls[1].contents[1].parts[0].thought_signature == b"sig"


async def test_investigator_runs_tool_loop_and_parses_findings_with_gemma_client():
    _, tools = make_tools()
    c, fake = client([resp(calls=[("read_file_at_commit", {"path": "app/svc.py"}, "c1")]),
                      resp(f"```json\n{json.dumps(FINDING)}\n```")])
    report, stats = await Investigator(c, tools, limits()).run("ctx")
    assert report.findings[0].title == "Division by zero" and stats.tool_calls == 1 and stats.tokens == 14
    fr = fake.calls[1].contents[-1].parts[0].function_response
    assert fr.name == "read_file_at_commit" and "<untrusted_repository_content>" in fr.response["result"]


async def test_tool_restrictions_still_enforced_for_hallucinated_tool():
    _, tools = make_tools()
    c, fake = client([resp(calls=[("run_shell", {"cmd": "ls"}, "x")]), resp(json.dumps(FINDING))])
    report, _ = await Investigator(c, tools, limits()).run("ctx")
    fr = fake.calls[1].contents[-1].parts[0].function_response
    assert fr.response["result"].count("ERROR: unknown tool") == 1 and report.findings


async def test_invalid_json_goes_through_existing_repair_then_succeeds():
    _, tools = make_tools()
    c, fake = client([resp("not json"), resp(json.dumps(FINDING))])
    report, stats = await Investigator(c, tools, limits()).run("ctx")
    assert report.findings and not stats.discarded_unparseable
    assert fake.calls[1].config.response_mime_type == "application/json"


# --- errors
def api_err(code, status):
    cls = errors.ServerError if code >= 500 else errors.ClientError
    return cls(code, {"error": {"code": code, "message": f"bad key {FAKE_KEY}", "status": status}})


@pytest.mark.parametrize("code,status,exc", [
    (429, "RESOURCE_EXHAUSTED", TransientError), (500, "INTERNAL", TransientError), (503, "UNAVAILABLE", TransientError),
    (401, "UNAUTHENTICATED", PermanentError), (403, "PERMISSION_DENIED", PermanentError),
    (400, "INVALID_ARGUMENT", PermanentError), (404, "NOT_FOUND", PermanentError)])
async def test_api_errors_mapped_and_sanitized(code, status, exc):
    c, _ = client([api_err(code, status)])
    with pytest.raises(exc) as ei:
        await c.complete([{"role": "user", "content": "x"}], None, False)
    assert FAKE_KEY not in str(ei.value) and "bad key" not in str(ei.value) and str(code) in str(ei.value)
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


async def test_network_errors_are_transient():
    c, _ = client([httpx.ConnectTimeout("boom")])
    with pytest.raises(TransientError, match="ConnectTimeout"):
        await c.complete([{"role": "user", "content": "x"}], None, False)


# --- timeout / output-token hardening
def test_timeout_and_retry_options_passed_to_sdk(monkeypatch):
    seen = {}
    from google import genai

    class Spy:
        def __init__(self, **kw):
            seen.update(kw)

    monkeypatch.setattr(genai, "Client", Spy)
    GoogleChatClient(FAKE_KEY, "m", timeout_seconds=45)
    opts = seen["http_options"]
    assert opts.timeout == 45_000 and opts.retry_options.attempts == 1  # SDK never retries; job retry owns it


def test_hardening_defaults(monkeypatch):
    for k in ("GEMINI_TIMEOUT_SECONDS", "GEMINI_MAX_OUTPUT_TOKENS"):
        monkeypatch.delenv(k, raising=False)
    s = Settings(_env_file=None)
    assert s.gemini_timeout_seconds == 120 and s.gemini_max_output_tokens == 16_384
    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "30")
    monkeypatch.setenv("GEMINI_MAX_OUTPUT_TOKENS", "4096")
    s = Settings(_env_file=None)
    assert (s.gemini_timeout_seconds, s.gemini_max_output_tokens) == (30, 4096)


def test_make_deps_passes_limits(monkeypatch):
    monkeypatch.setattr(runner, "get_settings", lambda: Settings(
        _env_file=None, ai_provider="google", gemini_api_key=FAKE_KEY, gemini_timeout_seconds=33,
        gemini_max_output_tokens=999 + 1000))
    c = runner.make_deps().chat_factory()
    assert c._max_output_tokens == 1999


async def test_max_output_tokens_sent_on_every_request():
    c = GoogleChatClient(FAKE_KEY, "m", client=FakeGenai([resp("a"), resp("b")]), max_output_tokens=777)
    await c.complete([{"role": "user", "content": "x"}], None, False)
    await c.complete([{"role": "user", "content": "x"}], [], True)
    assert [x.config.max_output_tokens for x in c._client.calls] == [777, 777]


async def test_truncation_is_logged(monkeypatch):
    from app.agent import google_client

    warned = []
    monkeypatch.setattr(google_client.log, "warning", lambda ev, **kw: warned.append((ev, kw)))
    r = resp("{")
    r.candidates[0].finish_reason = types.FinishReason.MAX_TOKENS
    c, _ = client([r])
    await c.complete([{"role": "user", "content": "x"}], None, True)
    assert warned == [("llm_output_truncated", {"max_output_tokens": 16_384})]


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.ConnectError("c"), TimeoutError()])
async def test_timeouts_and_connect_errors_are_transient(exc):
    c, _ = client([exc])
    with pytest.raises(TransientError):
        await c.complete([{"role": "user", "content": "x"}], None, False)


async def test_httpx2_timeout_is_transient():
    httpx2 = pytest.importorskip("httpx2")
    c, _ = client([httpx2.ReadTimeout("t")])
    with pytest.raises(TransientError, match="ReadTimeout"):
        await c.complete([{"role": "user", "content": "x"}], None, False)


# --- log redaction
def test_redact_masks_credentials():
    from app.core.logging import redact

    raw = ("401 key AIzaSyA1234567890abcdefghijkl; sk-proj-abcdefghijklmnop; Authorization: Bearer abc.def.ghij1234; "
           "x-goog-api-key=SECRET123 {'api_key': 'zzz999'}")
    out = redact(raw)
    for leak in ("AIzaSy", "sk-proj", "abc.def", "SECRET123", "zzz999"):
        assert leak not in out
    assert "[REDACTED]" in out and redact("plain message about line 4") == "plain message about line 4"

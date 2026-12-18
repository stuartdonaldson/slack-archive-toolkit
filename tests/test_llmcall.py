"""llmcall tests (DESIGN-newsletter.md section 5: T2, T3, T4). Offline: no test can make a real call."""
import json
import os
import sys
import types

import pytest

from llmcall import LlmError, call_text, parse_spec, resolve_spec


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setenv("LLMCALL_OFFLINE", "1")


SENTINEL_PROMPT, SENTINEL_REPLY = "SENTINEL-PROMPT-xyz", "SENTINEL-REPLY-xyz"


def test_llmcall_contract(tmp_path, monkeypatch):
    # spec parsing / precedence
    monkeypatch.delenv("T_LLM", raising=False)
    assert resolve_spec(None, "T_LLM", None).model == "claude-opus-5-5"
    assert resolve_spec(None, "T_LLM", "openai:gpt-x").provider == "openai"
    monkeypatch.setenv("T_LLM", "anthropic:claude-sonnet-5-5")
    assert resolve_spec(None, "T_LLM", "openai:gpt-x").model == "claude-sonnet-5-5"
    assert resolve_spec("fake:echo", "T_LLM", "openai:gpt-x").provider == "fake"
    assert parse_spec("claude-haiku-5-5").provider == "anthropic"
    assert parse_spec("gpt-5").provider == "openai"
    assert parse_spec("openai:m@https://h.example/v1").base_url == "https://h.example/v1"
    for bad in ("", "nope", "bogus:m", "anthropic:", "anthropic:m@https://x"):
        with pytest.raises(ValueError):
            parse_spec(bad)

    log = tmp_path / "calls.jsonl"
    sleeps = []
    user = SENTINEL_PROMPT + '<slack_data>{"region":{"label":"K"},"nearby":[{"label":"N"}],"channels":[]}</slack_data>'
    kw = dict(system="s", user=user, purpose="t", log_path=log, sleep=sleeps.append)

    r = call_text(parse_spec("fake:echo"), **kw)
    assert "# F3 K Newsletter" in r.text and "### F3 N" in r.text and not r.truncated

    r = call_text(parse_spec("fake:fail=overloadedx2"), **kw)
    assert r.text and sleeps == [15, 45]
    with pytest.raises(LlmError) as ei:
        call_text(parse_spec("fake:fail=authx1"), **kw)
    assert ei.value.kind.value == "auth" and len(sleeps) == 2

    reply = tmp_path / "reply.md"
    reply.write_text(SENTINEL_REPLY)
    assert call_text(parse_spec(f"fake:file={reply}"), **kw).text == SENTINEL_REPLY

    with pytest.raises(LlmError) as ei:
        call_text(parse_spec("anthropic:claude-opus-5-5"), system="s", user="u", purpose="t")
    assert ei.value.kind.value == "invalid_request"

    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert [x["error_kind"] for x in lines if x["outcome"] == "error"] == ["overloaded", "overloaded", "auth"]
    raw = log.read_text()
    assert SENTINEL_PROMPT not in raw and SENTINEL_REPLY not in raw


def _stub_anthropic(calls, stop="end_turn"):
    mod = types.ModuleType("anthropic")
    mod.APIError = type("APIError", (Exception,), {})
    mod.Timeout = lambda *a, **k: ("timeout", a, k)

    class Stream:
        def __init__(self, kw): calls["stream"] = kw
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get_final_message(self):
            return types.SimpleNamespace(
                content=[types.SimpleNamespace(type="text", text="hello")], stop_reason=stop,
                usage=types.SimpleNamespace(input_tokens=7, output_tokens=3, cache_read_input_tokens=0),
                _request_id="req_1")

    class Client:
        def __init__(self, **kw):
            calls["client"] = kw
            ns = lambda tag: types.SimpleNamespace(stream=lambda **k: (calls.__setitem__("api", tag), Stream(k))[1])
            self.beta = types.SimpleNamespace(messages=ns("beta"))
            self.messages = ns("plain")

    mod.Anthropic = Client
    return mod


def test_llmcall_provider_requests(monkeypatch):
    monkeypatch.delenv("LLMCALL_OFFLINE")  # stubs only: sys.modules replaced, no network possible
    calls = {}
    monkeypatch.setitem(sys.modules, "anthropic", _stub_anthropic(calls))
    r = call_text(parse_spec("anthropic:claude-opus-5-5"), system="SYS", user="USR", purpose="t",
                  effort="high", max_output_tokens=123)
    kw = calls["stream"]
    assert calls["api"] == "beta" and kw["system"] == "SYS" and kw["messages"] == [{"role": "user", "content": "USR"}]
    assert kw["output_config"] == {"effort": "high"} and kw["fallbacks"] == "default" and kw["betas"]
    assert kw["max_tokens"] == 123 and calls["client"]["max_retries"] == 0
    assert (r.text, r.input_tokens, r.output_tokens, r.request_id, r.truncated) == ("hello", 7, 3, "req_1", False)

    calls.clear()
    monkeypatch.setitem(sys.modules, "anthropic", _stub_anthropic(calls))
    call_text(parse_spec("anthropic:claude-haiku-5-5"), system="S", user="U", purpose="t")
    assert calls["api"] == "plain" and "betas" not in calls["stream"] and "fallbacks" not in calls["stream"]

    calls.clear()
    monkeypatch.setitem(sys.modules, "anthropic", _stub_anthropic(calls, stop="max_tokens"))
    assert call_text(parse_spec("anthropic:claude-sonnet-5-5"), system="S", user="U", purpose="t").truncated

    oc = {}
    mod = types.ModuleType("openai")
    mod.APIError = type("APIError", (Exception,), {})

    class OAI:
        def __init__(self, **kw):
            oc["client"] = kw
            def create(**k):
                oc["req"] = k
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="hi"), finish_reason="stop")],
                    usage=types.SimpleNamespace(prompt_tokens=4, completion_tokens=2), id="chat_1")
            self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=create))

    mod.OpenAI = OAI
    monkeypatch.setitem(sys.modules, "openai", mod)
    r = call_text(parse_spec("openai:gpt-x@https://h.example/v1"), system="S", user="U", purpose="t",
                  max_output_tokens=50)
    assert oc["req"]["messages"] == [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
    assert oc["req"]["max_completion_tokens"] == 50 and oc["client"]["base_url"] == "https://h.example/v1"
    assert oc["client"]["max_retries"] == 0 and (r.text, r.input_tokens) == ("hi", 4)


@pytest.mark.skipif(os.environ.get("SLACKBACKUP_LIVE_LLM") != "1", reason="live LLM test: set SLACKBACKUP_LIVE_LLM=1")
def test_live_llm_smoke(monkeypatch):
    monkeypatch.delenv("LLMCALL_OFFLINE", raising=False)
    spec = resolve_spec(None, "SLACKBACKUP_LLM", None)
    r = call_text(spec, system="Reply briefly.", user="Say hello.", purpose="live-smoke",
                  max_output_tokens=2000, effort="low")
    assert r.text and r.input_tokens

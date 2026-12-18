"""llmcall tests (DESIGN-newsletter.md section 5: T2, T3, T4). Offline: no test can make a real call."""
import json
import os
import sys
import types

import pytest

from llmcall import LlmError, call_text, load_registry, parse_spec, resolve_spec


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    monkeypatch.setenv("LLMCALL_OFFLINE", "1")
    monkeypatch.setenv("LLMCALL_KEYS_FILE", str(tmp_path / "no-keys.env"))  # never load the real key file
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(k, raising=False)


# Every model AudioScribe uses (audioscribe/models.py) must stay in the registry.
AUDIOSCRIBE_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-sonnet-5", "claude-haiku-4-5",
                      "gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-sol", "gpt-6-luna", "gpt-5.6-sol",
                      "gpt-5.5-pro", "gpt-5.6-terra", "gpt-5.5", "gpt-5.6-luna", "gpt-5.4", "gpt-5.4-mini",
                      "gpt-5.4-nano", "gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"}


def test_registry_contract():
    reg = load_registry()
    assert {m.id for m in reg.models} >= AUDIOSCRIBE_MODELS
    for m in reg.models:
        assert m.provider.key_env.endswith("_API_KEY") and m.as_of, m.id
        assert m.price is None or (m.price["input"] > 0 and m.price["output"] > 0), m.id
        assert not (m.context and m.max_output) or m.context > m.max_output, m.id
        assert not (m.effort or m.fallback) or m.provider.name == "anthropic", m.id
        assert parse_spec(m.id).model == m.id and all(parse_spec(a).model == m.id for a in m.aliases)
    assert reg.get("claude-opus-5-5").cost(1_000_000, 1_000_000, 1_000_000) == pytest.approx(24.2)
    assert not reg.get("haiku").effort and reg.get("gemini-neon").provider.base_url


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
    assert [x["error_kind"] for x in lines if x.get("outcome") == "error"] == ["overloaded", "overloaded", "auth"]
    summaries = [x for x in lines if x.get("record") == "summary"]
    assert len(summaries) == 3 and summaries[1]["retries"] == 2 and summaries[0]["cost_usd"] is None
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
    assert kw["max_tokens"] == 123 and calls["client"]["max_retries"] == 0 and "api_key" not in calls["client"]
    assert (r.text, r.input_tokens, r.output_tokens, r.request_id, r.truncated) == ("hello", 7, 3, "req_1", False)
    assert r.summary["cost_usd"] == pytest.approx((7 * 4 + 3 * 20) / 1e6) and "llm: anthropic:claude-opus-5-5" in r.summary["line"]

    calls.clear()  # registry flags: haiku-4-5 gets no effort, no fallback beta; key from env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    monkeypatch.setitem(sys.modules, "anthropic", _stub_anthropic(calls))
    call_text(parse_spec("haiku"), system="S", user="U", purpose="t", effort="high")
    assert calls["api"] == "plain" and "betas" not in calls["stream"] and "fallbacks" not in calls["stream"]
    assert "output_config" not in calls["stream"] and calls["client"]["api_key"] == "sk-test-not-real"
    with pytest.raises(LlmError) as ei:
        call_text(parse_spec("anthropic:claude-bogus-9"), system="S", user="U", purpose="t")
    assert "available:" in str(ei.value) and "gemini-4-neon" in str(ei.value)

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
                    usage=types.SimpleNamespace(prompt_tokens=4, completion_tokens=2,
                                                prompt_tokens_details=types.SimpleNamespace(cached_tokens=1)),
                    id="chat_1")
            self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=create))

    mod.OpenAI = OAI
    monkeypatch.setitem(sys.modules, "openai", mod)
    r = call_text(parse_spec("openai:gpt-x@https://h.example/v1"), system="S", user="U", purpose="t",
                  max_output_tokens=50)
    assert oc["req"]["messages"] == [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
    assert oc["req"]["max_completion_tokens"] == 50 and oc["client"]["base_url"] == "https://h.example/v1"
    assert oc["client"]["max_retries"] == 0 and (r.text, r.input_tokens, r.cache_read_tokens) == ("hi", 3, 1)

    with pytest.raises(LlmError) as ei:  # registered google model without its key: AUTH, names the variable
        call_text(parse_spec("gemini-neon"), system="S", user="U", purpose="t")
    assert ei.value.kind.value == "auth" and "GEMINI_API_KEY" in str(ei.value)
    monkeypatch.setenv("GEMINI_API_KEY", "g-test-not-real")
    r = call_text(parse_spec("gemini-neon"), system="S", user="U", purpose="t")
    assert oc["client"]["base_url"].startswith("https://generativelanguage") and oc["client"]["api_key"] == "g-test-not-real"
    assert r.provider == "google" and r.summary["cost_usd"] == pytest.approx((3 * 3 + 1 * 0.15 + 2 * 15) / 1e6, abs=1e-6)


@pytest.mark.skipif(os.environ.get("SLACKBACKUP_LIVE_LLM") != "1", reason="live LLM test: set SLACKBACKUP_LIVE_LLM=1")
def test_live_llm_smoke(monkeypatch):
    monkeypatch.delenv("LLMCALL_OFFLINE", raising=False)
    spec = resolve_spec(None, "SLACKBACKUP_LLM", None)
    r = call_text(spec, system="Reply briefly.", user="Say hello.", purpose="live-smoke",
                  max_output_tokens=2000, effort="low")
    assert r.text and r.input_tokens

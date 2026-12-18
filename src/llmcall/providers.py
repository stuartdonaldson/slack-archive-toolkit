"""Provider calls and the classified retry loop.

Adapted from AudioScribe `audioscribe/llm_stage.py` (commit 69b545b): `call_with_retry` -> `_with_retry`,
`client_kwargs`, `_check_reply`, `_call_anthropic_text` / `_call_openai_text`. Dropped: deadline, StageError
translation, notice reporter (a stderr line names kind and delay only). The key comes from the registry
provider's `key_env` (keys.py); model capability flags (effort, fallback) come from the registry (models.py).
SDK imports are lazy. SDK retries are off; `_with_retry` is the single retry authority (errors.POLICY).
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .errors import MAX_RATE_LIMIT_WAIT_S, MAX_RETRY_AFTER_S, POLICY, LlmError, LlmErrorKind, LlmFailure, Retry, classify_exception, classify_response
from .keys import api_key
from .log import logged_call
from .models import Model
from .spec import LlmSpec

CONNECT_TIMEOUT_S = 10.0
READ_TIMEOUT_S = 300.0  # streamed: silence between chunks
NON_STREAM_READ_TIMEOUT_S = 900.0
WRITE_POOL_TIMEOUT_S = 60.0
_MAX_ATTEMPTS = 1 + max(len(p.backoff_s) for p in POLICY.values() if p.retry is Retry.AUTO)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass(frozen=True)
class LlmResult:
    text: str
    truncated: bool
    provider: str
    model: str
    input_tokens: int | None        # uncached input (anthropic convention; openai normalised to it)
    output_tokens: int | None
    request_id: str | None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    stop_reason: str | None = None
    attempts: int = 1
    effort: str | None = None        # effort actually sent (None when the model does not support it)
    summary: dict | None = None      # report.summarize record, set by call_text


class _ResponseProblem(Exception):
    """A response that arrived but is empty: raised inside `send` so the loop retries it once."""

    def __init__(self, message: str, failure: LlmFailure) -> None:
        super().__init__(message)
        self.failure = failure


def _http_libs() -> tuple[Any, ...]:
    import importlib

    libs = []
    for name in ("httpx2", "httpx"):
        try:
            libs.append(importlib.import_module(name))
        except ImportError:
            continue
    return tuple(libs)


def client_kwargs(sdk: Any = None, read: float = READ_TIMEOUT_S) -> dict[str, Any]:
    """No SDK retries; explicit timeout built from the SDK's own `Timeout` (a foreign httpx object is rejected)."""
    timeout_cls = getattr(sdk, "Timeout", None) or _http_libs()[0].Timeout
    return {"max_retries": 0,
            "timeout": timeout_cls(WRITE_POOL_TIMEOUT_S, connect=CONNECT_TIMEOUT_S, read=read)}


def _with_retry(provider: str, send: Callable[[int, int], Any], *, api_error_cls: Any,
                sleep: Callable[[float], None] | None = None) -> Any:
    """Classified retry loop (AudioScribe `call_with_retry`). Raises `LlmError` when giving up."""
    sleep = sleep or time.sleep
    seen: dict[LlmErrorKind, int] = {}
    catch = (*(api_error_cls if isinstance(api_error_cls, tuple) else (api_error_cls,)), _ResponseProblem,
             *(lib.TransportError for lib in _http_libs()))
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            out = send(attempt, _MAX_ATTEMPTS)
            return dataclasses.replace(out, attempts=attempt) if isinstance(out, LlmResult) else out
        except LlmError:
            raise
        except catch as exc:
            failure = getattr(exc, "failure", None) or classify_exception(provider, exc)
            policy = POLICY[failure.kind]
            seen[failure.kind] = seen.get(failure.kind, 0) + 1
            delay: float | None = None
            if policy.retry is not Retry.NO and seen[failure.kind] <= len(policy.backoff_s) \
                    and not failure.no_retry_hint:
                hint = failure.retry_after_s
                if policy.retry is Retry.ONCE and failure.kind is LlmErrorKind.RATE_LIMITED:
                    delay = hint if hint is not None and hint <= MAX_RATE_LIMIT_WAIT_S else None
                else:
                    delay = max(policy.backoff_s[seen[failure.kind] - 1], min(hint or 0, MAX_RETRY_AFTER_S))
            if delay is None or attempt == _MAX_ATTEMPTS:
                raise LlmError(failure.kind, failure) from exc
            print(f"  {provider} call failed ({failure.kind.value}, attempt {attempt}/{_MAX_ATTEMPTS})"
                  f" -- retrying in {delay:g}s", file=sys.stderr, flush=True)
            sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def _check_reply(provider: str, text: str, stop: str | None) -> bool:
    """Classify an arrived reply. Returns truncated; raises LlmError (refusal/exhausted) or _ResponseProblem."""
    kind = classify_response(provider, stop, bool(text))
    failure = LlmFailure(kind=kind, provider=provider) if kind else None
    if kind in (LlmErrorKind.REFUSAL, LlmErrorKind.OUTPUT_EXHAUSTED):
        raise LlmError(kind, failure)
    if kind is LlmErrorKind.EMPTY_RESPONSE:
        raise _ResponseProblem("empty response", failure)
    return kind is LlmErrorKind.OUTPUT_TRUNCATED


def _load(module: str, hint: str) -> Any:
    import importlib

    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise LlmError(LlmErrorKind.INVALID_REQUEST, message=f"the `{module}` package is not installed; {hint}") from exc


def _usage(response: Any) -> dict[str, Any]:
    """Token usage with input normalised to exclude cache reads (openai's prompt_tokens includes them)."""
    u = getattr(response, "usage", None)
    inp = getattr(u, "input_tokens", None)
    cached = getattr(u, "cache_read_input_tokens", None)
    if inp is None and getattr(u, "prompt_tokens", None) is not None:
        cached = getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", None)
        inp = u.prompt_tokens - (cached if isinstance(cached, int) else 0)
    return {
        "input_tokens": inp,
        "output_tokens": getattr(u, "output_tokens", None) or getattr(u, "completion_tokens", None),
        "cache_read_tokens": cached if isinstance(cached, int) else None,
        "cache_write_tokens": getattr(u, "cache_creation_input_tokens", None) or None,
        "request_id": getattr(response, "_request_id", None) or getattr(response, "id", None),
    }


def _result(spec: LlmSpec, text: str, truncated: bool, usage: dict[str, Any], stop: str | None,
            effort: str | None = None) -> LlmResult:
    return LlmResult(text, truncated, spec.provider, spec.model, usage.get("input_tokens"),
                     usage.get("output_tokens"), usage.get("request_id"), usage.get("cache_read_tokens"),
                     usage.get("cache_write_tokens"), stop, effort=effort)


def _key_kwargs(model: Model | None, required: bool) -> dict[str, Any]:
    """`api_key` from the provider's env var; a missing required key is an AUTH error naming the variable."""
    if model is None:
        return {}
    key = api_key(model.provider.key_env)
    if key:
        return {"api_key": key}
    if required:
        raise LlmError(LlmErrorKind.AUTH, message=f"{model.provider.key_env} is not set (see docs/OPERATIONS.md"
                                                   " newsletter keys; llmcall loads ~/.config/llmcall/keys.env)")
    return {}


def call_anthropic(spec: LlmSpec, model: Model | None, *, system: str, user: str, purpose: str,
                   max_output_tokens: int, effort: str | None, log_path: Path | None,
                   sleep: Callable | None) -> LlmResult:
    anthropic = _load("anthropic", "pip install anthropic")
    # Key optional here: without the env var the SDK resolves its own credentials (e.g. `ant auth login`).
    client = anthropic.Anthropic(**client_kwargs(anthropic), **_key_kwargs(model, required=False))
    kwargs: dict[str, Any] = {"model": spec.model, "max_tokens": max_output_tokens, "system": system,
                              "messages": [{"role": "user", "content": user}]}
    effort = effort if model and model.effort else None  # registry flag: e.g. haiku-4-5 rejects effort
    if effort:
        kwargs["output_config"] = {"effort": effort}
    if model and model.fallback:
        kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")
        open_stream = client.beta.messages.stream
    else:
        open_stream = client.messages.stream

    def send(attempt: int, attempts: int) -> LlmResult:
        with logged_call(log_path, purpose=purpose, provider="anthropic", model=spec.model, attempt=attempt,
                         request_chars=len(system) + len(user)) as call:
            with open_stream(**kwargs) as stream:
                response = stream.get_final_message()
            usage, stop = _usage(response), getattr(response, "stop_reason", None)
            call.record(stop_reason=stop, **usage)
            text = "".join(getattr(b, "text", "") for b in response.content
                           if getattr(b, "type", None) == "text").strip()
            truncated = _check_reply("anthropic", text, stop)
        return _result(spec, text, truncated, usage, stop, effort)

    return _with_retry("anthropic", send, api_error_cls=getattr(anthropic, "APIError", ()), sleep=sleep)


def call_openai(spec: LlmSpec, model: Model | None, *, system: str, user: str, purpose: str,
                max_output_tokens: int, log_path: Path | None, sleep: Callable | None) -> LlmResult:
    """OpenAI chat completions; also every OpenAI-compatible provider (google: registry base_url + key)."""
    openai = _load("openai", "pip install openai")
    kw = client_kwargs(openai, read=NON_STREAM_READ_TIMEOUT_S)
    base = spec.base_url or (model.provider.base_url if model else None) or (
        os.environ.get("OPENAI_BASE_URL") if spec.provider == "openai" else None)
    if base:
        kw["base_url"] = base
    # A registered model needs its provider key; a custom @base_url endpoint lets the SDK resolve its own.
    client = openai.OpenAI(**kw, **_key_kwargs(model, required=model is not None))
    provider = spec.provider

    def send(attempt: int, attempts: int) -> LlmResult:
        with logged_call(log_path, purpose=purpose, provider=provider, model=spec.model, attempt=attempt,
                         request_chars=len(system) + len(user)) as call:
            response = client.chat.completions.create(
                model=spec.model, max_completion_tokens=max_output_tokens,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
            choice = response.choices[0] if response.choices else None
            text = ((choice.message.content or "") if choice else "").strip()
            stop = getattr(choice, "finish_reason", None)
            usage = _usage(response)
            call.record(stop_reason=stop, **usage)
            truncated = _check_reply("openai", text, stop)
        return _result(spec, text, truncated, usage, stop)

    return _with_retry(provider, send, api_error_cls=getattr(openai, "APIError", ()), sleep=sleep)


# --- fake provider (no network, no SDK) ---------------------------------------------------------------------

class _FakeFailure(Exception):
    def __init__(self, kind: LlmErrorKind) -> None:
        super().__init__(f"fake {kind.value}")
        self.failure = LlmFailure(kind=kind, provider="fake")


def _echo(user: str) -> str:
    m = re.search(r"<slack_data>\s*(.*?)\s*</slack_data>", user, re.S)
    try:
        pkg = json.loads(m.group(1)) if m else {}
    except ValueError:
        pkg = {}
    region = pkg.get("region") or {}
    label = region.get("label", "Region")
    channels = pkg.get("channels") or []
    out = [f"# F3 {label} Newsletter", "", f"## F3 {label}", ""]
    for ch in channels:
        if ch.get("priority") != "primary":
            continue
        url = next((msg.get("message_url") for msg in ch.get("messages", []) if msg.get("message_url")), None)
        name = ch.get("channel", "channel")
        out.append(f"- [#{name}]({url})" if url else f"- #{name}")
    out += ["", "## Around the area", ""]
    for near in pkg.get("nearby") or []:
        out += [f"### F3 {near.get('label', near.get('key', ''))}", ""]
    return "\n".join(out).rstrip() + "\n"


def call_fake(spec: LlmSpec, *, system: str, user: str, purpose: str, log_path: Path | None,
              sleep: Callable | None) -> LlmResult:
    model = spec.model

    def send(attempt: int, attempts: int) -> LlmResult:
        with logged_call(log_path, purpose=purpose, provider="fake", model=model, attempt=attempt,
                         request_chars=len(system) + len(user)) as call:
            m = re.fullmatch(r"fail=([a-z_]+)x(\d+)", model)
            if m and attempt <= int(m.group(2)):
                raise _FakeFailure(LlmErrorKind(m.group(1)))
            if model.startswith("file="):
                text = Path(model[5:]).read_text(encoding="utf-8")
            else:
                text = _echo(user)
            call.record(stop_reason="end_turn", input_tokens=(len(system) + len(user)) // 4,
                        output_tokens=len(text) // 4)
        return LlmResult(text, False, "fake", model, (len(system) + len(user)) // 4, len(text) // 4, None,
                         stop_reason="end_turn")

    return _with_retry("fake", send, api_error_cls=(_FakeFailure,), sleep=sleep)

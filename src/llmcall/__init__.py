"""llmcall: provider-neutral text LLM call (anthropic, openai-compatible, fake).

Standalone: stdlib only, SDKs imported lazily; no `slackbackup` imports. Adapted from AudioScribe's LLM layer
(see errors.py / providers.py / log.py provenance headers). Design: docs/DESIGN-newsletter.md section 3.
"""

from __future__ import annotations

import dataclasses
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import report
from .errors import LlmError, LlmErrorKind, LlmFailure
from .keys import load_key_file
from .models import DEFAULT_CHARS_PER_TOKEN, Model, Registry, format_models, load_registry
from .providers import LlmResult, call_anthropic, call_fake, call_openai
from .spec import LlmSpec, parse_spec, resolve_spec

__all__ = ["DEFAULT_CHARS_PER_TOKEN", "LlmError", "LlmErrorKind", "LlmFailure", "LlmResult", "LlmSpec", "Model", "Registry", "call_text",
           "chars_per_token", "estimate", "format_models", "load_key_file", "load_registry", "model_for", "parse_spec",
           "resolve_spec"]


def model_for(spec: LlmSpec) -> Optional[Model]:
    """Registry entry for a spec. None for fake and for a custom `@base_url` endpoint; ValueError (listing the
    available models) for any other model the registry does not know."""
    if spec.provider == "fake" or spec.base_url:
        return None
    return load_registry().get(spec.model, spec.provider)


def chars_per_token(spec: LlmSpec) -> float:
    """Characters per input token for the pre-call estimate: the registry provider's `chars_per_token`, else
    DEFAULT_CHARS_PER_TOKEN (fake and custom endpoints)."""
    m = model_for(spec)
    return m.provider.chars_per_token if m else DEFAULT_CHARS_PER_TOKEN


def estimate(spec: LlmSpec, est_input_tokens: int, max_output_tokens: int) -> dict:
    """Pre-call estimate record + `line` (report.estimate) for a spec."""
    return report.estimate(model_for(spec), f"{spec.provider}:{spec.model}", est_input_tokens, max_output_tokens)


def call_text(spec: LlmSpec, *, system: str, user: str, purpose: str, max_output_tokens: int = 32000,
              effort: str | None = None, log_path: Path | None = None, est_input_tokens: int | None = None,
              sleep: Callable[[float], None] | None = None) -> LlmResult:
    """One text completion with classified retries. Raises `LlmError`. `$LLMCALL_OFFLINE` blocks every
    provider except `fake` before any SDK import. Keys: env only, filled from the key file when unset
    (keys.py). On success the result carries `summary` (report.summarize; also appended to `log_path` as a
    `record: summary` line). `sleep` is injectable for tests."""
    if spec.provider != "fake" and os.environ.get("LLMCALL_OFFLINE"):
        raise LlmError(LlmErrorKind.INVALID_REQUEST,
                       message="LLMCALL_OFFLINE is set: only the fake provider may be called")
    try:
        model = model_for(spec)
    except (OSError, ValueError) as e:
        raise LlmError(LlmErrorKind.INVALID_REQUEST, message=str(e)) from e
    if spec.provider != "fake":
        load_key_file()
    start = time.monotonic()
    kw = dict(system=system, user=user, purpose=purpose, log_path=log_path, sleep=sleep)
    if spec.provider == "anthropic":
        result = call_anthropic(spec, model, max_output_tokens=max_output_tokens, effort=effort, **kw)
    elif spec.provider in ("openai", "google"):
        result = call_openai(spec, model, max_output_tokens=max_output_tokens, **kw)
    elif spec.provider == "fake":
        result = call_fake(spec, **kw)
    else:
        raise LlmError(LlmErrorKind.INVALID_REQUEST, message=f"unknown provider {spec.provider!r}")
    summary = report.summarize(
        model, f"{spec.provider}:{spec.model}", purpose=purpose, est_input_tokens=est_input_tokens,
        input_tokens=result.input_tokens, output_tokens=result.output_tokens,
        cache_read_tokens=result.cache_read_tokens, cache_write_tokens=result.cache_write_tokens, wall_s=time.monotonic() - start, attempts=result.attempts,
        stop_reason=result.stop_reason, truncated=result.truncated, request_id=result.request_id,
        effort=result.effort)
    if log_path is not None:
        line = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **{k: v for k, v in summary.items() if k != "line"}}
        with Path(log_path).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, sort_keys=True) + "\n")
    return dataclasses.replace(result, summary=summary)

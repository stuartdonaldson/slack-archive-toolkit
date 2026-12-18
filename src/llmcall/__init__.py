"""llmcall: provider-neutral text LLM call (anthropic, openai-compatible, fake).

Standalone: stdlib only, SDKs imported lazily; no `slackbackup` imports. Adapted from AudioScribe's LLM layer
(see errors.py / providers.py / log.py provenance headers). Design: docs/DESIGN-newsletter.md section 3.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from .errors import LlmError, LlmErrorKind, LlmFailure
from .providers import LlmResult, call_anthropic, call_fake, call_openai
from .spec import LlmSpec, parse_spec, resolve_spec

__all__ = ["LlmError", "LlmErrorKind", "LlmFailure", "LlmResult", "LlmSpec", "call_text", "parse_spec",
           "resolve_spec"]


def call_text(spec: LlmSpec, *, system: str, user: str, purpose: str, max_output_tokens: int = 32000,
              effort: str | None = None, log_path: Path | None = None,
              sleep: Callable[[float], None] | None = None) -> LlmResult:
    """One text completion with classified retries. Raises `LlmError`. `$LLMCALL_OFFLINE` blocks every
    provider except `fake` before any SDK import. `sleep` is injectable for tests."""
    if spec.provider != "fake" and os.environ.get("LLMCALL_OFFLINE"):
        raise LlmError(LlmErrorKind.INVALID_REQUEST,
                       message="LLMCALL_OFFLINE is set: only the fake provider may be called")
    if spec.provider == "anthropic":
        return call_anthropic(spec, system=system, user=user, purpose=purpose, max_output_tokens=max_output_tokens,
                              effort=effort, log_path=log_path, sleep=sleep)
    if spec.provider == "openai":
        return call_openai(spec, system=system, user=user, purpose=purpose, max_output_tokens=max_output_tokens,
                           log_path=log_path, sleep=sleep)
    if spec.provider == "fake":
        return call_fake(spec, system=system, user=user, purpose=purpose, log_path=log_path, sleep=sleep)
    raise LlmError(LlmErrorKind.INVALID_REQUEST, message=f"unknown provider {spec.provider!r}")

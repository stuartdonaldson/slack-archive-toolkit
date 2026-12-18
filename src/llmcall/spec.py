"""Provider:model spec parsing and precedence.

Adapted from AudioScribe `audioscribe/models.py::detect_provider` (commit 69b545b): provider is explicit
(`provider:model[@base_url]`); a bare id or alias is looked up in the model registry (models.py), then a bare
`claude-*` id is accepted as anthropic and `gpt-*` / `o<digit>*` as openai. Registry ids/aliases are canonicalised
(`anthropic:opus5.5` -> `anthropic:claude-opus-5-5`).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

PROVIDERS = ("anthropic", "openai", "google", "fake")
BUILTIN_SPEC = "anthropic:claude-opus-5-5"


@dataclass(frozen=True)
class LlmSpec:
    provider: str  # "anthropic" | "openai" | "google" | "fake"
    model: str
    base_url: str | None = None  # openai only


def parse_spec(text: str) -> LlmSpec:
    """Parse `provider:model[@http(s)://base]`. ValueError on a malformed spec or unknown provider."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("empty LLM spec (expected provider:model)")
    if ":" not in raw or raw.split(":", 1)[0] not in PROVIDERS:
        head = raw.lower()
        known = _find(raw)
        if known:
            raw = known.spec
        elif head.startswith("claude-"):
            raw = "anthropic:" + raw
        elif head.startswith("gpt-") or re.match(r"o\d", head):
            raw = "openai:" + raw
        else:
            raise ValueError(f"unknown LLM spec {text!r} (expected one of {', '.join(PROVIDERS)} as provider:model,"
                             " or a model id/alias from --list-models)")
    provider, rest = raw.split(":", 1)
    base_url = None
    m = re.search(r"@(https?://.*)$", rest)
    if m:
        base_url, rest = m.group(1), rest[: m.start()]
    if not rest.strip():
        raise ValueError(f"LLM spec {text!r} has no model")
    if base_url and provider != "openai":
        raise ValueError(f"@base_url is only valid for openai specs, got {text!r}")
    model = rest.strip()
    known = _find(model, provider) if provider != "fake" else None
    return LlmSpec(provider, known.id if known else model, base_url)


def _find(name: str, provider: str | None = None):
    from .models import load_registry  # local: spec parsing must not fail when the registry file is absent

    try:
        return load_registry().find(name, provider)
    except (OSError, ValueError):
        return None


def resolve_spec(cli: str | None, env_var: str, config_default: str | None, builtin: str = BUILTIN_SPEC) -> LlmSpec:
    """First non-empty of: CLI value, `$env_var`, config default, builtin."""
    for candidate in (cli, os.environ.get(env_var), config_default, builtin):
        if candidate and candidate.strip():
            return parse_spec(candidate)
    raise ValueError("no LLM spec available")

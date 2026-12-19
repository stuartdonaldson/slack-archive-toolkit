"""Model registry: providers, key env vars, model ids, aliases, windows, prices, capability flags.

Data lives in a JSON file (default: the repo's config/llm-models.json; override with `$LLMCALL_MODELS` or a
path argument). Prices are copied from AudioScribe's owner-maintained table and are estimates. This module is
the only place llmcall asks "what does this model cost / support"; callers never keep their own price table.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "config" / "llm-models.json"
ENV_PATH = "LLMCALL_MODELS"
_PRICE_KEYS = ("input", "output", "cache_read", "cache_write")
# Pre-call size estimate: characters per input token when a provider sets none. Calibrated 2026-12-18 from the
# Kirkland newsletter run (claude-opus-5-5: 447,732 chars -> 208,719 input tokens = 2.15) rounded down for margin;
# lower = more conservative (larger estimate). Recalibrate from llm-calls.jsonl input_delta_pct.
DEFAULT_CHARS_PER_TOKEN = 2.0


@dataclass(frozen=True)
class Provider:
    name: str
    client: str            # SDK family: "anthropic" | "openai" (google uses the openai client)
    key_env: str           # the one env var holding this provider's key
    base_url: Optional[str] = None
    key_url: Optional[str] = None
    price_source: Optional[str] = None
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN   # pre-call estimate ratio (registry providers.*.chars_per_token)

    def key_status(self) -> str:
        """'set' or 'missing'. Never returns or prints the value."""
        return "set" if os.environ.get(self.key_env, "").strip() else "missing"


@dataclass(frozen=True)
class Model:
    id: str
    provider: Provider
    aliases: tuple[str, ...] = ()
    context: Optional[int] = None
    max_output: Optional[int] = None
    price: Optional[dict] = None   # USD per 1M tokens: input, output, cache_read?, cache_write?
    as_of: Optional[str] = None
    effort: bool = False           # accepts anthropic output_config.effort
    fallback: bool = False         # accepts the server-side refusal fallback beta
    note: str = ""

    @property
    def spec(self) -> str:
        return f"{self.provider.name}:{self.id}"

    def cost(self, input_tokens: Optional[int], output_tokens: Optional[int],
             cache_read_tokens: Optional[int] = None, cache_write_tokens: Optional[int] = None) -> Optional[float]:
        """USD for one call, or None when unpriced / tokens unknown. `input_tokens` excludes cache reads
        (anthropic convention; openai usage is normalised to it by the provider layer)."""
        if not self.price or input_tokens is None or output_tokens is None:
            return None
        p = self.price
        usd = input_tokens * p["input"] + output_tokens * p["output"]
        usd += (cache_read_tokens or 0) * p.get("cache_read", p["input"])
        usd += (cache_write_tokens or 0) * p.get("cache_write", p["input"])
        return usd / 1e6


@dataclass(frozen=True)
class Registry:
    providers: dict[str, Provider]
    models: tuple[Model, ...]
    path: Path
    _index: dict[str, Model] = field(default_factory=dict, compare=False, repr=False)

    def find(self, name: str, provider: Optional[str] = None) -> Optional[Model]:
        """Model by id or alias (case-insensitive), optionally constrained to one provider."""
        m = self._index.get((name or "").strip().lower())
        return m if m and (provider is None or m.provider.name == provider) else None

    def get(self, name: str, provider: Optional[str] = None) -> Model:
        """Like find(), but raises ValueError naming every available model."""
        m = self.find(name, provider)
        if m is None:
            where = f"{provider}:{name}" if provider else name
            raise ValueError(f"unknown model {where!r}; available: {', '.join(x.spec for x in self.models)}"
                             f" (registry {self.path}; list with --list-models; add a new model there)")
        return m


def _model(raw: dict, providers: dict[str, Provider], where: str) -> Model:
    prov = providers.get(raw.get("provider"))
    if prov is None or not raw.get("id"):
        raise ValueError(f"{where}: model needs an id and a known provider, got {raw!r}")
    price = raw.get("price")
    if price is not None and (not {"input", "output"} <= set(price) or set(price) - set(_PRICE_KEYS)):
        raise ValueError(f"{where}: {raw['id']} price needs input+output and only {_PRICE_KEYS}")
    return Model(id=raw["id"], provider=prov, aliases=tuple(raw.get("aliases") or ()), context=raw.get("context"),
                 max_output=raw.get("max_output"), price=price, as_of=raw.get("as_of"),
                 effort=bool(raw.get("effort")), fallback=bool(raw.get("fallback")), note=raw.get("note", ""))


def load_registry(path: Optional[str] = None) -> Registry:
    """Load and validate the registry. Path: argument, else `$LLMCALL_MODELS`, else config/llm-models.json."""
    p = Path(path or os.environ.get(ENV_PATH) or DEFAULT_PATH).expanduser()
    return _load(p, p.stat().st_mtime_ns)  # mtime in the key: an edited registry is re-read


@lru_cache(maxsize=4)
def _load(p: Path, _mtime_ns: int) -> Registry:
    doc: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
    if doc.get("schema") != "llm-models-v1":
        raise ValueError(f"{p}: expected schema llm-models-v1")
    for name, v in doc["providers"].items():
        cpt = v.get("chars_per_token", DEFAULT_CHARS_PER_TOKEN)
        if isinstance(cpt, bool) or not isinstance(cpt, (int, float)) or not 0.5 <= cpt <= 10:
            raise ValueError(f"{p}: providers.{name}.chars_per_token must be a number in 0.5..10, got {cpt!r}")
    providers = {name: Provider(name=name, client=v["client"], key_env=v["key_env"], base_url=v.get("base_url"),
                                key_url=v.get("key_url"), price_source=v.get("price_source"),
                                chars_per_token=float(v.get("chars_per_token", DEFAULT_CHARS_PER_TOKEN)))
                 for name, v in doc["providers"].items()}
    models = tuple(_model(m, providers, str(p)) for m in doc["models"])
    index: dict[str, Model] = {}
    for m in models:
        for name in (m.id, *m.aliases):
            if name.lower() in index:
                raise ValueError(f"{p}: duplicate model id/alias {name!r}")
            index[name.lower()] = m
    return Registry(providers, models, p, index)


def format_models(reg: Registry) -> str:
    """Table for --list-models: spec, aliases, window, prices, flags, key status (set/missing only)."""
    rows = [("model", "aliases", "context/max_out", "in/out/cache_read $/1M", "as_of", "flags", "key")]
    for m in reg.models:
        p = m.price
        price = f"{p['input']:g}/{p['output']:g}/{p.get('cache_read', '-')}" if p else "n/a"
        window = f"{m.context or '?'}/{m.max_output or '?'}"
        flags = ",".join(f for f, on in (("effort", m.effort), ("fallback", m.fallback)) if on) or "-"
        rows.append((m.spec, ",".join(m.aliases), window, price, m.as_of or "?", flags,
                     f"{m.provider.key_env}={m.provider.key_status()}"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows)

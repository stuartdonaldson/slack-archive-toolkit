"""Common pre-call estimate and post-call summary for every llmcall caller.

`estimate()` is printed before a paid call (and on dry runs); `summarize()` after it. Both return a dict
(the JSON record, content-free) and a one-line human summary. `call_text` appends the summary record to the
call log as `{"record": "summary", ...}` next to the per-attempt lines from log.py; callers print the line
and may embed the dict in their own reports.
"""

from __future__ import annotations

from typing import Any, Optional

from .models import Model


def _usd(x: Optional[float]) -> str:
    return "n/a" if x is None else f"${x:.4f}" if x < 0.01 else f"${x:.2f}"


def estimate(model: Optional[Model], spec: str, est_input_tokens: int, max_output_tokens: int) -> dict[str, Any]:
    """Pre-call estimate: input cost at the estimated size and the worst case (max_output_tokens all used)."""
    input_usd = model.cost(est_input_tokens, 0) if model else None
    worst = model.cost(est_input_tokens, max_output_tokens) if model else None
    rec = {"llm": spec, "est_input_tokens": est_input_tokens, "max_output_tokens": max_output_tokens,
           "est_input_usd": _round(input_usd), "est_worst_case_usd": _round(worst),
           "price_as_of": model.as_of if model else None}
    rec["line"] = (f"llm estimate: {spec} | in ~{est_input_tokens:,} tok, out <= {max_output_tokens:,} tok | "
                   f"input {_usd(input_usd)}, worst case {_usd(worst)}"
                   + (f" (prices as of {model.as_of})" if model and model.as_of else " (unpriced)"))
    return rec


def summarize(model: Optional[Model], spec: str, *, purpose: str, est_input_tokens: Optional[int],
              input_tokens: Optional[int], output_tokens: Optional[int], cache_read_tokens: Optional[int],
              cache_write_tokens: Optional[int] = None, wall_s: float, attempts: int, stop_reason: Optional[str], truncated: bool,
              request_id: Optional[str], effort: Optional[str]) -> dict[str, Any]:
    """Post-call record: actual usage (from the API), estimate alongside with the delta, cost, timing."""
    total_in = (input_tokens + (cache_read_tokens or 0) + (cache_write_tokens or 0)
                if input_tokens is not None else None)
    delta = total_in - est_input_tokens if total_in is not None and est_input_tokens else None
    pct = round(100 * delta / est_input_tokens, 1) if delta is not None else None
    cost = model.cost(input_tokens, output_tokens, cache_read_tokens, cache_write_tokens) if model else None
    rec = {"record": "summary", "purpose": purpose, "llm": spec, "input_tokens": input_tokens,
           "output_tokens": output_tokens, "cache_read_tokens": cache_read_tokens,
           "cache_write_tokens": cache_write_tokens,
           "est_input_tokens": est_input_tokens, "input_delta_tokens": delta, "input_delta_pct": pct,
           "cost_usd": _round(cost), "price_as_of": model.as_of if model else None, "wall_s": round(wall_s, 2),
           "attempts": attempts, "retries": max(attempts - 1, 0), "stop_reason": stop_reason,
           "truncated": truncated, "request_id": request_id, "effort": effort}
    est = f" (est ~{est_input_tokens:,}, {pct:+.1f}%)" if pct is not None else ""
    cached = f" +{cache_read_tokens:,} cached" if cache_read_tokens else ""
    rec["line"] = (f"llm: {spec} | in {_n(input_tokens)}{cached}{est}, out {_n(output_tokens)} | "
                   f"cost {_usd(cost)} | {wall_s:.1f}s | retries {rec['retries']} | stop {stop_reason or '?'}")
    return rec


def _n(x: Optional[int]) -> str:
    return "?" if x is None else f"{x:,}"


def _round(x: Optional[float]) -> Optional[float]:
    return None if x is None else round(x, 6)

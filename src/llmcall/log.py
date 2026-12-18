"""Content-free JSONL call log.

Adapted from AudioScribe `audioscribe/llm_log.py` (commit 69b545b): one record per attempt, sizes and ids
only. Dropped: catalog persistence, usage sink, cost estimator, context vars. Never logged: prompt or reply
text, provider error message text, API keys, base URLs.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class CallRecord:
    """Mutable record for one attempt; `record(response_fields)` fills usage from a provider response."""

    def __init__(self) -> None:
        self.fields: dict[str, Any] = {}

    def record(self, **fields: Any) -> None:
        self.fields.update({k: v for k, v in fields.items() if v is not None})


@contextmanager
def logged_call(log_path: Path | None, *, purpose: str, provider: str, model: str, attempt: int,
                request_chars: int) -> Iterator[CallRecord]:
    rec = CallRecord()
    start = time.monotonic()
    outcome, extra = "ok", {}
    try:
        yield rec
    except BaseException as exc:
        outcome = "error"
        failure = getattr(exc, "failure", None)
        if failure is None:
            from .errors import classify_exception  # local: avoid cost on the happy path

            failure = classify_exception(provider, exc)
        extra = {"error_kind": failure.kind.value, "http_status": failure.http_status,
                 "request_id": failure.request_id}
        raise
    finally:
        if log_path is not None:
            line = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "purpose": purpose, "provider": provider, "model": model, "attempt": attempt,
                "outcome": outcome, "elapsed_s": round(time.monotonic() - start, 3),
                "request_chars": request_chars, "input_tokens": None, "output_tokens": None,
                "cache_read_tokens": None, "stop_reason": None, "error_kind": None, "http_status": None,
                "request_id": None, **rec.fields, **extra,
            }
            log_path = Path(log_path)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(line, sort_keys=True) + "\n")

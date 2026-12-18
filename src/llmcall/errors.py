"""LLM failure classification: error kinds, retry policy table, duck-typed classifier.

Provenance: near-verbatim copy of AudioScribe `audioscribe/llm_errors.py` (commit 69b545b, 2026-12-17;
ADR-0011 there). Stdlib only, no SDK import. Changes: this header; `LlmError` (below) added for the
public API; the original module docstring is replaced by this header (Deepgram mentions in comments kept). Keep the body in step with the
source so a later shared package is a move, not a merge.

Ambiguous 429s are `rate_limited` (retried once, otherwise shown). Failure records are content-free:
ids and kinds only, never provider message text.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

try:
    from enum import StrEnum
except ImportError:  # Python 3.10 (pyproject requires-python >=3.10); not in the AudioScribe source
    from enum import Enum

    class StrEnum(str, Enum):  # type: ignore[no-redef]
        def __str__(self) -> str:
            return str(self.value)


class LlmErrorKind(StrEnum):
    CONNECTION = "connection"
    TIMEOUT = "timeout"
    OVERLOADED = "overloaded"
    SERVER_ERROR = "server_error"
    RATE_LIMITED = "rate_limited"
    QUOTA_EXHAUSTED = "quota_exhausted"
    AUTH = "auth"
    PERMISSION = "permission"
    MODEL_NOT_FOUND = "model_not_found"
    PROMPT_TOO_LONG = "prompt_too_long"
    REQUEST_TOO_LARGE = "request_too_large"
    INVALID_REQUEST = "invalid_request"
    REFUSAL = "refusal"
    OUTPUT_EXHAUSTED = "output_exhausted"
    OUTPUT_TRUNCATED = "output_truncated"
    EMPTY_RESPONSE = "empty_response"
    UNKNOWN = "unknown"


class Retry(StrEnum):
    AUTO = "auto"
    ONCE = "once"
    NO = "no"


class Action(StrEnum):
    RETRY = "retry"
    ANOTHER_MODEL = "another_model"
    EDIT_INPUTS = "edit_inputs"


MAX_RATE_LIMIT_WAIT_S = 60.0  # a rate limit is retried once only when retry-after is known and at most this
MAX_RETRY_AFTER_S = 60.0  # every other auto-retried kind honours retry-after only up to this (a longer one is capped)


@dataclass(frozen=True)
class Policy:
    retry: Retry
    backoff_s: tuple[float, ...]  # sleeps before the retries (AUTO); () for NO; (0,) for ONCE (wait = retry-after)
    user_retryable: bool  # a failed run offers Retry
    actions: tuple[Action, ...]
    admin_alert: bool  # account- or config-level: tell the admin
    batch_abort: bool  # CLI: every remaining entry would fail the same way
    account_wide: bool  # same as batch_abort today; kept separate for the web health flag


K, R, A = LlmErrorKind, Retry, Action

POLICY: Mapping[LlmErrorKind, Policy] = {
    K.CONNECTION: Policy(R.AUTO, (5, 20), True, (A.RETRY,), False, False, False),
    K.TIMEOUT: Policy(R.AUTO, (10,), True, (A.RETRY, A.ANOTHER_MODEL), False, False, False),
    K.OVERLOADED: Policy(R.AUTO, (15, 45), True, (A.RETRY, A.ANOTHER_MODEL), False, False, False),
    K.SERVER_ERROR: Policy(R.AUTO, (10, 30), True, (A.RETRY, A.ANOTHER_MODEL), False, False, False),
    K.RATE_LIMITED: Policy(R.ONCE, (0,), True, (A.RETRY,), False, False, False),
    K.QUOTA_EXHAUSTED: Policy(R.NO, (), False, (A.ANOTHER_MODEL,), True, True, True),
    K.AUTH: Policy(R.NO, (), False, (A.ANOTHER_MODEL,), True, True, True),
    K.PERMISSION: Policy(R.NO, (), False, (A.ANOTHER_MODEL,), True, True, True),
    K.MODEL_NOT_FOUND: Policy(R.NO, (), False, (A.ANOTHER_MODEL,), True, False, False),
    K.PROMPT_TOO_LONG: Policy(R.NO, (), False, (A.EDIT_INPUTS, A.ANOTHER_MODEL), True, False, False),
    K.REQUEST_TOO_LARGE: Policy(R.NO, (), False, (A.EDIT_INPUTS, A.ANOTHER_MODEL), True, False, False),
    K.INVALID_REQUEST: Policy(R.NO, (), False, (A.ANOTHER_MODEL,), True, False, False),
    K.REFUSAL: Policy(R.NO, (), False, (A.ANOTHER_MODEL, A.EDIT_INPUTS), False, False, False),
    K.OUTPUT_EXHAUSTED: Policy(R.NO, (), True, (A.RETRY, A.ANOTHER_MODEL), False, False, False),
    K.OUTPUT_TRUNCATED: Policy(R.NO, (), False, (), False, False, False),  # not a failure
    K.EMPTY_RESPONSE: Policy(R.ONCE, (5,), True, (A.RETRY, A.ANOTHER_MODEL), False, False, False),
    K.UNKNOWN: Policy(R.NO, (), True, (A.RETRY, A.ANOTHER_MODEL), False, False, False),
}


@dataclass(frozen=True)
class LlmFailure:
    """Content-free: safe to store on the run and to log."""

    kind: LlmErrorKind
    provider: str  # anthropic | openai | google | deepgram
    http_status: int | None = None
    error_type: str | None = None  # provider body type/code (e.g. "overloaded_error"), never the message
    request_id: str | None = None
    retry_after_s: float | None = None
    partial_output: bool = False  # the stream died after output started: the cost is unknown
    no_retry_hint: bool = False  # the provider said x-should-retry: false

    @property
    def policy(self) -> Policy:
        return POLICY[self.kind]


# Wording (see the module docstring for the sources). All compared lower-case.
QUOTA_PHRASES = (
    "credit balance is too low",  # Anthropic
    "reached your specified api usage limits",  # Anthropic
    "usage limit",  # Anthropic workspace / plan limits
    "prepayment credits are depleted",  # Google
)
AUTH_PHRASES = ("api key not valid", "api key expired")  # Google (HTTP 400)
OPENAI_QUOTA_PHRASES = ("exceeded your current quota",)  # OpenAI insufficient_quota text; ambiguous on Google
PROMPT_TOO_LONG_PHRASES = (
    "prompt is too long",  # Anthropic
    "maximum context length",  # OpenAI
    "context_length_exceeded",
    "exceeds the maximum number of tokens",  # Google
    "input is too long",
)

_QUOTA_TYPES = {"billing_error", "insufficient_quota"}
_BY_TYPE = {
    "overloaded_error": K.OVERLOADED,
    "api_error": K.SERVER_ERROR,
    "server_error": K.SERVER_ERROR,
    "timeout_error": K.TIMEOUT,
    "rate_limit_error": K.RATE_LIMITED,
    "rate_limit_exceeded": K.RATE_LIMITED,
    "resource_exhausted": K.RATE_LIMITED,
    "authentication_error": K.AUTH,
    "invalid_api_key": K.AUTH,
    "unauthenticated": K.AUTH,
    "permission_error": K.PERMISSION,
    "permission_denied": K.PERMISSION,
    "not_found_error": K.MODEL_NOT_FOUND,
    "model_not_found": K.MODEL_NOT_FOUND,
    "not_found": K.MODEL_NOT_FOUND,
    "context_length_exceeded": K.PROMPT_TOO_LONG,
    "request_too_large": K.REQUEST_TOO_LARGE,
    "unavailable": K.SERVER_ERROR,
}
_BY_CLASS = (
    ("RateLimitError", K.RATE_LIMITED),
    ("AuthenticationError", K.AUTH),
    ("PermissionDeniedError", K.PERMISSION),
    ("NotFoundError", K.MODEL_NOT_FOUND),
    ("RequestTooLargeError", K.REQUEST_TOO_LARGE),
    ("OverloadedError", K.OVERLOADED),
    ("InternalServerError", K.SERVER_ERROR),
    ("BadRequestError", K.INVALID_REQUEST),
)


def classify_status(status: int | None) -> LlmErrorKind:
    """The kind for a bare HTTP status (Deepgram has no richer body); 429 is rate_limited, 402 quota."""
    if status is None:
        return K.UNKNOWN
    table = {400: K.INVALID_REQUEST, 401: K.AUTH, 402: K.QUOTA_EXHAUSTED, 403: K.PERMISSION, 404: K.MODEL_NOT_FOUND,
             408: K.TIMEOUT, 413: K.REQUEST_TOO_LARGE, 422: K.INVALID_REQUEST, 429: K.RATE_LIMITED, 529: K.OVERLOADED}
    if status in table:
        return table[status]
    return K.SERVER_ERROR if status >= 500 else K.UNKNOWN


def classify_response(provider: str, stop_reason: str | None, has_text: bool) -> LlmErrorKind | None:
    """The kind for a response that arrived but is not a clean completion, else None."""
    if stop_reason in ("refusal", "content_filter"):
        return K.REFUSAL
    if stop_reason in ("max_tokens", "length"):
        return K.OUTPUT_TRUNCATED if has_text else K.OUTPUT_EXHAUSTED
    if not has_text:
        return K.EMPTY_RESPONSE
    return None


def _error_object(body: Any) -> Mapping[str, Any]:
    """The provider's error object: Anthropic nests it under "error"; OpenAI's SDK body is the object itself;
    Gemini may wrap it in a one-element list."""
    if isinstance(body, list) and body:
        body = body[0]
    if not isinstance(body, Mapping):
        return {}
    inner = body.get("error")
    return inner if isinstance(inner, Mapping) else body


def _header(headers: Any, name: str) -> str | None:
    if headers is None:
        return None
    for candidate in (name, name.title()):
        try:
            value = headers.get(candidate)
        except Exception:  # noqa: BLE001 - an odd headers object is just "no header"
            value = None
        if value is not None:
            return str(value)
    return None


def _retry_after(exc: BaseException, headers: Any) -> float | None:
    value = getattr(exc, "retry_after_s", None)
    if value is None:
        value = _header(headers, "retry-after")
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None  # absent, or an HTTP-date we do not parse
    return seconds if math.isfinite(seconds) and seconds >= 0 else None  # inf, nan and negative: no usable hint


def classify_exception(provider: str, exc: BaseException) -> LlmFailure:
    """Order of checks: connection/timeout classes, quota status/type, body type, wording, status, class name."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    status = status if isinstance(status, int) else None
    error = _error_object(getattr(exc, "body", None))
    etype = next((str(error[key]) for key in ("type", "status", "code") if error.get(key)), None)
    message = str(error.get("message") or getattr(exc, "detail", None) or "").lower()
    headers = getattr(getattr(exc, "response", None), "headers", None)
    request_id = getattr(exc, "request_id", None) or _header(headers, "request-id") or _header(headers, "x-request-id")
    common = dict(
        provider=provider, http_status=status, error_type=etype,
        request_id=str(request_id) if request_id else None,
        retry_after_s=_retry_after(exc, headers),
        partial_output=bool(getattr(exc, "partial_output", False)),
        no_retry_hint=(_header(headers, "x-should-retry") or "").lower() == "false",
    )

    def done(kind: LlmErrorKind) -> LlmFailure:
        return LlmFailure(kind=kind, **common)

    if status is None and "APITimeoutError" in names:
        return done(K.TIMEOUT)
    if status is None and "APIConnectionError" in names:
        return done(K.CONNECTION)
    # A raw httpx error (the SDKs wrap most, but one raised mid-stream escapes unwrapped): a timeout class first,
    # since httpx.TimeoutException is itself a TransportError.
    if status is None and "TimeoutException" in names:
        return done(K.TIMEOUT)
    if status is None and "TransportError" in names:
        return done(K.CONNECTION)

    lowered_type = (etype or "").lower()
    if status is None or status < 500:
        # An explicit provider body type outranks wording: Anthropic's 429 rate_limit_error can say "exceeded your
        # daily usage limit", which is a rate limit, not a depleted account. Not resource_exhausted: Google uses it
        # for rate limits and quota alike, so there the wording decides.
        typed = lowered_type in _BY_TYPE and lowered_type != "resource_exhausted"
        if status == 402 or lowered_type in _QUOTA_TYPES:
            return done(K.QUOTA_EXHAUSTED)
        if not typed:
            # Gemini answers a bad or expired key with HTTP 400 INVALID_ARGUMENT, not 401: only the wording says so.
            if any(p in message for p in AUTH_PHRASES):
                return done(K.AUTH)
            phrases = QUOTA_PHRASES + (OPENAI_QUOTA_PHRASES if provider != "google" else ())
            if any(p in message for p in phrases):
                return done(K.QUOTA_EXHAUSTED)
            if any(p in message for p in PROMPT_TOO_LONG_PHRASES):
                return done(K.PROMPT_TOO_LONG)
    if lowered_type in _BY_TYPE:
        return done(_BY_TYPE[lowered_type])
    if status is not None:
        return done(classify_status(status))
    for name, kind in _BY_CLASS:
        if name in names:
            return done(kind)
    return done(K.UNKNOWN)


# --- llmcall additions (not in the AudioScribe source) -------------------------------------------------------

ACTION_TEXT: Mapping[LlmErrorKind, str] = {
    K.CONNECTION: "check the network and retry",
    K.TIMEOUT: "retry, or choose another model",
    K.OVERLOADED: "retry later, or choose another model",
    K.SERVER_ERROR: "retry later, or choose another model",
    K.RATE_LIMITED: "wait and retry",
    K.QUOTA_EXHAUSTED: "check plan, billing and usage limits",
    K.AUTH: "check credentials (ANTHROPIC_API_KEY / OPENAI_API_KEY or `ant auth login`)",
    K.PERMISSION: "check the key's permissions for this model",
    K.MODEL_NOT_FOUND: "check the model id in --llm",
    K.PROMPT_TOO_LONG: "reduce the input (--days / --budget-tokens) or choose another model",
    K.REQUEST_TOO_LARGE: "reduce the input or choose another model",
    K.INVALID_REQUEST: "check the --llm spec and request settings",
    K.REFUSAL: "the model declined; choose another model or edit the inputs",
    K.OUTPUT_EXHAUSTED: "raise max output tokens, or retry",
    K.OUTPUT_TRUNCATED: "the reply was cut off",
    K.EMPTY_RESPONSE: "retry, or choose another model",
    K.UNKNOWN: "retry; see the request id",
}


class LlmError(Exception):
    """Raised by `call_text` after policy retries. The message names the kind, a suggested action and the
    request id, never provider message text."""

    def __init__(self, kind: LlmErrorKind, failure: LlmFailure | None = None, message: str | None = None) -> None:
        self.kind = kind
        self.failure = failure or LlmFailure(kind=kind, provider="llmcall")
        rid = f" (request id {self.failure.request_id})" if self.failure.request_id else ""
        super().__init__(message or f"LLM call failed: {kind.value}; {ACTION_TEXT[kind]}{rid}")

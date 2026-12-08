"""Gateway errors with their client-visible mapping (ARCHITECTURE §6.1).

Messages are fixed strings: upstream bodies, exclusion details and internal state never reach
the caller (SECURITY T17); detailed reasons live only in the decision record.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass(eq=False)
class GatewayError(Exception):
    status: int
    type: str
    code: str
    message: str
    param: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    def envelope(self) -> dict[str, dict[str, str | None]]:
        return {
            "error": {
                "type": self.type,
                "code": self.code,
                "message": self.message,
                "param": self.param,
            }
        }


def invalid_request(
    message: str, *, param: str | None = None, code: str = "invalid_request"
) -> GatewayError:
    return GatewayError(400, "invalid_request_error", code, message, param)


def authentication_failed() -> GatewayError:
    return GatewayError(
        401, "authentication_error", "invalid_api_key", "Invalid or missing API key."
    )


def request_too_large() -> GatewayError:
    return GatewayError(
        413,
        "invalid_request_error",
        "request_too_large",
        "Request body exceeds the configured limit.",
    )


def no_eligible_model() -> GatewayError:
    return GatewayError(
        422,
        "invalid_request_error",
        "no_eligible_model",
        "No eligible model satisfies this request's constraints.",
        "model",
    )


def service_unavailable() -> GatewayError:
    return GatewayError(
        503,
        "server_error",
        "service_unavailable",
        "The gateway is temporarily unavailable.",
        headers={"retry-after": "1"},
    )


def upstream_unavailable(retry_after: float | None = None) -> GatewayError:
    seconds = max(1, round(retry_after)) if retry_after is not None else 1
    return GatewayError(
        503,
        "server_error",
        "upstream_unavailable",
        "The upstream model is temporarily unavailable.",
        headers={"retry-after": str(seconds)},
    )


def rate_limited(retry_after: float | None) -> GatewayError:
    seconds = max(1, round(retry_after)) if retry_after is not None else 1
    return GatewayError(
        429,
        "rate_limit_error",
        "rate_limited",
        "The upstream model is rate limited; retry later.",
        headers={"retry-after": str(seconds)},
    )


def upstream_rejected() -> GatewayError:
    return GatewayError(
        400,
        "invalid_request_error",
        "upstream_rejected",
        "The upstream model rejected the request.",
    )


def bad_upstream_response() -> GatewayError:
    return GatewayError(
        502,
        "server_error",
        "bad_upstream_response",
        "The upstream model returned an invalid response.",
    )


def limit_exceeded(retry_after: float) -> GatewayError:
    """The caller's own rate or concurrency limit (AC-2), as opposed to an upstream 429."""
    return GatewayError(
        429,
        "rate_limit_error",
        "rate_limit_exceeded",
        "Rate or concurrency limit exceeded for this key or tenant; retry later.",
        headers={"retry-after": str(max(1, math.ceil(retry_after)))},
    )


def budget_exceeded() -> GatewayError:
    """A hard budget has no headroom for any eligible candidate (AC-3, AC-4; U-17: 429 with the
    OpenAI ``insufficient_quota`` type, no retry-after because waiting does not help)."""
    return GatewayError(
        429,
        "insufficient_quota",
        "budget_exceeded",
        "The budget for this tenant is exhausted.",
    )


def request_exceeds_token_limit() -> GatewayError:
    """A single request needs more tokens than the tokens-per-minute limit: not retryable."""
    return GatewayError(
        400,
        "invalid_request_error",
        "tokens_exceed_rate_limit",
        "This request needs more tokens than the tokens-per-minute limit allows.",
        "max_tokens",
    )

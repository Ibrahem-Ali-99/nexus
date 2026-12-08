"""Provider-neutral types: usage, upstream errors and the adapter interface (PV-1, PV-6)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from nexus.providers.egress import EgressPermit


class UpstreamErrorKind(StrEnum):
    RATE_LIMITED = "rate_limited"  # 429; carries retry_after
    UNAVAILABLE = "unavailable"  # 5xx, connection failure
    TIMEOUT = "timeout"
    REJECTED = "rejected"  # 4xx other than 429: the upstream refused this request
    PROTOCOL = "protocol"  # malformed upstream response, or an error event mid-stream
    MISCONFIGURED = "misconfigured"  # 401/403/404: the operator's credential or model is wrong


class UpstreamError(Exception):
    """A sanitised upstream failure. The upstream body is never kept (SECURITY §3.2)."""

    def __init__(
        self,
        kind: UpstreamErrorKind,
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(kind.value)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after

    @property
    def transient(self) -> bool:
        return self.kind in {
            UpstreamErrorKind.RATE_LIMITED,
            UpstreamErrorKind.UNAVAILABLE,
            UpstreamErrorKind.TIMEOUT,
        }


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int | None = None
    estimated: bool = False


@dataclass(frozen=True)
class Completion:
    """A non-streaming result: the upstream JSON body and its usage."""

    body: dict[str, Any]
    usage: Usage | None


@dataclass(frozen=True)
class StreamChunk:
    """One upstream SSE event. ``raw`` is the exact ``data:`` payload, forwarded unchanged."""

    raw: bytes
    usage: Usage | None  # present only on the usage chunk
    is_usage_only: bool  # a chunk with no choices that carries only usage
    has_content: bool


class UpstreamStream(Protocol):
    """An opened upstream stream (status already checked). Iterate once; always close."""

    def __aiter__(self) -> AsyncIterator[StreamChunk]: ...

    async def aclose(self) -> None: ...


class ProviderAdapter(Protocol):
    """Every adapter call requires an :class:`EgressPermit` (TN-7)."""

    async def complete(self, permit: EgressPermit, body: dict[str, Any]) -> Completion: ...

    async def open_stream(self, permit: EgressPermit, body: dict[str, Any]) -> UpstreamStream: ...

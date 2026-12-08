"""OpenAI-compatible adapter (PV-1): OpenAI, vLLM, Ollama and other compatible endpoints.

Requests are forwarded with the upstream model name substituted; streams always request usage
(GW-9). Upstream SSE events are parsed only far enough to find usage and content, and
forwarded byte-for-byte otherwise (no per-chunk re-serialisation on the hot path).
"""

from __future__ import annotations

import json
import math
from collections.abc import AsyncIterator
from typing import Any

import httpx

from nexus.providers.egress import EgressPermit
from nexus.providers.types import (
    Completion,
    StreamChunk,
    UpstreamError,
    UpstreamErrorKind,
    UpstreamStream,
    Usage,
)

# Upstream responses are untrusted (SECURITY section 2): numbers are bounded before they
# reach cost arithmetic, metrics or int4 ledger columns.
MAX_TOKENS = 2**31 - 1
MAX_RETRY_AFTER_SECONDS = 3600.0


def _count(value: object) -> int | None:
    """A token count, or None if the value is not a non-negative integral number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    if not isinstance(value, int) or value < 0:
        return None
    return min(value, MAX_TOKENS)


def _usage(payload: object) -> Usage | None:
    """Provider-reported usage; None (so the gateway estimates) when it is absent or invalid."""
    if not isinstance(payload, dict):
        return None
    input_tokens = _count(payload.get("prompt_tokens"))
    output_tokens = _count(payload.get("completion_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    details = payload.get("completion_tokens_details")
    reasoning = _count(details.get("reasoning_tokens")) if isinstance(details, dict) else None
    return Usage(input_tokens=input_tokens, output_tokens=output_tokens, reasoning_tokens=reasoning)


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None  # HTTP-date form: fall back to the default
    if not math.isfinite(seconds):
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


def _error_for(response: httpx.Response) -> UpstreamError:
    status = response.status_code
    if status == 429:
        return UpstreamError(
            UpstreamErrorKind.RATE_LIMITED, status=status, retry_after=_retry_after(response)
        )
    if status >= 500:
        return UpstreamError(UpstreamErrorKind.UNAVAILABLE, status=status)
    if status == 408:
        return UpstreamError(UpstreamErrorKind.TIMEOUT, status=status)
    if status in {401, 403, 404}:
        # The gateway's credential or upstream model name is wrong: not the client's fault.
        return UpstreamError(UpstreamErrorKind.MISCONFIGURED, status=status)
    return UpstreamError(UpstreamErrorKind.REJECTED, status=status)


class OpenAICompatibleAdapter:
    def __init__(self, strict_client: httpx.AsyncClient, private_client: httpx.AsyncClient) -> None:
        self._strict = strict_client
        self._private = private_client

    def _client(self, permit: EgressPermit) -> httpx.AsyncClient:
        return self._private if permit.allow_private_network else self._strict

    @staticmethod
    def _request(permit: EgressPermit, body: dict[str, Any], *, stream: bool) -> dict[str, Any]:
        upstream = dict(body)
        upstream["model"] = permit.upstream_model
        upstream["stream"] = stream
        if stream:
            options = dict(upstream.get("stream_options") or {})
            options["include_usage"] = True
            upstream["stream_options"] = options
        else:
            upstream.pop("stream_options", None)
        return upstream

    @staticmethod
    def _headers(permit: EgressPermit) -> dict[str, str]:
        headers = {"content-type": "application/json", "accept-encoding": "identity"}
        if permit.api_key:
            headers["authorization"] = f"Bearer {permit.api_key}"
        return headers

    def _url(self, permit: EgressPermit) -> str:
        return permit.endpoint.rstrip("/") + "/chat/completions"

    async def complete(self, permit: EgressPermit, body: dict[str, Any]) -> Completion:
        try:
            response = await self._client(permit).post(
                self._url(permit),
                json=self._request(permit, body, stream=False),
                headers=self._headers(permit),
            )
        except httpx.TimeoutException as error:
            raise UpstreamError(UpstreamErrorKind.TIMEOUT) from error
        except httpx.HTTPError as error:
            raise UpstreamError(UpstreamErrorKind.UNAVAILABLE) from error
        if response.status_code != 200:
            raise _error_for(response)
        try:
            payload = response.json()
        except ValueError as error:
            raise UpstreamError(UpstreamErrorKind.PROTOCOL, status=200) from error
        if not isinstance(payload, dict):
            raise UpstreamError(UpstreamErrorKind.PROTOCOL, status=200)
        return Completion(body=payload, usage=_usage(payload.get("usage")))

    async def open_stream(self, permit: EgressPermit, body: dict[str, Any]) -> UpstreamStream:
        """Send the request and check the status; chunks are read from the returned stream."""
        client = self._client(permit)
        request = client.build_request(
            "POST",
            self._url(permit),
            json=self._request(permit, body, stream=True),
            headers=self._headers(permit) | {"accept": "text/event-stream"},
        )
        try:
            response = await client.send(request, stream=True)
        except httpx.TimeoutException as error:
            raise UpstreamError(UpstreamErrorKind.TIMEOUT) from error
        except httpx.HTTPError as error:
            raise UpstreamError(UpstreamErrorKind.UNAVAILABLE) from error
        if response.status_code != 200:
            failure = _error_for(response)
            await response.aclose()
            raise failure
        return _HttpxStream(response)


class _HttpxStream:
    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    def __aiter__(self) -> AsyncIterator[StreamChunk]:
        return _events(self._response)

    async def aclose(self) -> None:
        """Closing the response cancels the upstream request (GW-8)."""
        await self._response.aclose()


async def _events(response: httpx.Response) -> AsyncIterator[StreamChunk]:
    done = False
    try:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue  # comments, event names, blank separators
            data = line[5:].strip()
            if data == "[DONE]":
                done = True
                break
            try:
                payload = json.loads(data)
            except ValueError as error:
                raise UpstreamError(UpstreamErrorKind.PROTOCOL, status=200) from error
            if not isinstance(payload, dict):
                raise UpstreamError(UpstreamErrorKind.PROTOCOL, status=200)
            if payload.get("error") is not None:
                # An error event mid-stream (vLLM, OpenAI): never relay the upstream's text.
                raise UpstreamError(UpstreamErrorKind.PROTOCOL, status=200)
            choices = payload.get("choices") or []
            usage = _usage(payload.get("usage"))
            has_content = any(
                isinstance(c, dict)
                and isinstance(c.get("delta"), dict)
                and (c["delta"].get("content") or c["delta"].get("tool_calls"))
                for c in choices
            )
            yield StreamChunk(
                raw=data.encode("utf-8"),
                usage=usage,
                is_usage_only=not choices and usage is not None,
                has_content=has_content,
            )
    except httpx.TimeoutException as error:
        raise UpstreamError(UpstreamErrorKind.TIMEOUT) from error
    except httpx.HTTPError as error:
        raise UpstreamError(UpstreamErrorKind.UNAVAILABLE) from error
    if not done:  # the upstream closed without [DONE]: a mid-stream failure
        raise UpstreamError(UpstreamErrorKind.UNAVAILABLE, status=200)

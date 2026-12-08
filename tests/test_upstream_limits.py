"""Upstream response size limits (SECURITY section 3.2): untrusted providers cannot exhaust memory.

Uses httpx's mock transport, so no sockets are opened.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from nexus.providers.egress import EgressPermit
from nexus.providers.openai_compatible import OpenAICompatibleAdapter, ResponseLimits
from nexus.providers.types import UpstreamError, UpstreamErrorKind
from nexus.tiers import PrivacyTier

pytestmark = pytest.mark.anyio

LIMITS = ResponseLimits(max_body_bytes=2048, max_event_bytes=1024, max_stream_bytes=8192)
PERMIT = EgressPermit(
    endpoint="https://api.example.com/v1",
    upstream_model="m",
    deployment_tier=PrivacyTier.PUBLIC,
    deployment_region="eu",
    classification=PrivacyTier.PUBLIC,
    allowed_regions=(),
)


def _adapter(handler: Callable[[httpx.Request], httpx.Response]) -> OpenAICompatibleAdapter:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatibleAdapter(client, client, client, limits=LIMITS)


def _chunk(text: str) -> bytes:
    payload = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, *parts: bytes) -> None:
        self.parts = parts

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        for part in self.parts:
            yield part


def _completion(size: int) -> bytes:
    return json.dumps(
        {"choices": [{"message": {"role": "assistant", "content": "x" * size}}]}
    ).encode()


async def test_non_streaming_body_within_limit_is_accepted() -> None:
    adapter = _adapter(lambda _: httpx.Response(200, content=_completion(100)))
    completion = await adapter.complete(PERMIT, {"messages": []})
    assert completion.body["choices"][0]["message"]["content"] == "x" * 100


async def test_non_streaming_body_over_limit_is_refused() -> None:
    adapter = _adapter(lambda _: httpx.Response(200, stream=_Chunks(_completion(4000))))
    with pytest.raises(UpstreamError) as caught:
        await adapter.complete(PERMIT, {"messages": []})
    assert caught.value.kind is UpstreamErrorKind.PROTOCOL


async def test_declared_oversize_body_is_refused_before_reading() -> None:
    read: list[bool] = []

    class _Tracked(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            read.append(True)
            yield b"{}"

    adapter = _adapter(
        lambda _: httpx.Response(200, headers={"content-length": "999999"}, stream=_Tracked())
    )
    with pytest.raises(UpstreamError):
        await adapter.complete(PERMIT, {"messages": []})
    assert read == []


async def _collect(adapter: OpenAICompatibleAdapter) -> list[bytes]:
    stream = await adapter.open_stream(PERMIT, {"messages": []})
    try:
        return [chunk.raw async for chunk in stream]
    finally:
        await stream.aclose()


async def test_stream_with_crlf_and_split_chunks_is_parsed() -> None:
    body = _chunk("a").replace(b"\n", b"\r\n") + _chunk("b") + b"data: [DONE]\n\n"
    parts = [body[i : i + 7] for i in range(0, len(body), 7)]  # lines split across reads
    adapter = _adapter(lambda _: httpx.Response(200, stream=_Chunks(*parts)))
    raws = await _collect(adapter)
    assert [json.loads(r)["choices"][0]["delta"]["content"] for r in raws] == ["a", "b"]


@pytest.mark.parametrize(
    "parts",
    [
        (b"data: " + b"x" * 2000,),  # one line over max_event_bytes, never terminated
        (b"data: " + b"x" * 2000 + b"\n\n",),  # one terminated line over the limit
        tuple(_chunk("y" * 500) for _ in range(20)),  # many small events over max_stream_bytes
    ],
)
async def test_stream_over_limits_fails_as_protocol_error(parts: tuple[bytes, ...]) -> None:
    adapter = _adapter(lambda _: httpx.Response(200, stream=_Chunks(*parts)))
    with pytest.raises(UpstreamError) as caught:
        await _collect(adapter)
    assert caught.value.kind is UpstreamErrorKind.PROTOCOL

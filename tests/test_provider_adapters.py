"""Anthropic and Gemini adapters (PV-1): request/response/stream translation, egress hygiene,
error mapping. Recorded-shape fixtures over httpx.MockTransport; no live provider is called."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from nexus.providers.anthropic import AnthropicAdapter
from nexus.providers.anthropic import translate_request as to_anthropic
from nexus.providers.egress import EgressPermit
from nexus.providers.gemini import GeminiAdapter
from nexus.providers.gemini import translate_request as to_gemini
from nexus.providers.types import UpstreamError, UpstreamErrorKind
from nexus.tiers import PrivacyTier

BODY: dict[str, Any] = {
    "model": "claude-route",
    "messages": [
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": '{"a":1}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "42"},
    ],
    "max_tokens": 50,
    "temperature": 0.2,
    "stop": "END",
    "tools": [{"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}],
}


def permit(endpoint: str) -> EgressPermit:
    return EgressPermit(
        endpoint=endpoint,
        upstream_model="up-model",
        deployment_tier=PrivacyTier.RESTRICTED,
        deployment_region="us",
        classification=PrivacyTier.PUBLIC,
        allowed_regions=(),
        api_key="secret-key",
    )


def sse(events: list[dict[str, Any]]) -> bytes:
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)


def test_anthropic_request_translation() -> None:
    out = to_anthropic(BODY, "up-model", stream=False)
    assert out["system"] == "be terse"
    assert out["max_tokens"] == 50
    assert out["stop_sequences"] == ["END"]
    assert "temperature" not in out  # rejected by the pinned API version
    assert out["messages"][1]["content"][0] == {
        "type": "tool_use", "id": "c1", "name": "f", "input": {"a": 1},
    }  # fmt: skip
    assert out["messages"][2]["content"][0]["type"] == "tool_result"
    assert out["tool_choice"] == {"type": "auto"}


def test_anthropic_complete_translates_reply_and_keeps_the_key_in_a_header() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "id": "msg_1", "type": "message", "role": "assistant",
                "content": [{"type": "text", "text": "hello"}],
                "stop_reason": "max_tokens",
                "usage": {"input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 2},
            },
        )  # fmt: skip

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await AnthropicAdapter(client).complete(permit("https://api.example"), BODY)

    done = asyncio.run(go())
    assert seen[0].url == "https://api.example/v1/messages"
    assert seen[0].headers["x-api-key"] == "secret-key"
    assert "secret-key" not in str(seen[0].url)
    assert done.body["choices"][0]["message"]["content"] == "hello"
    assert done.body["choices"][0]["finish_reason"] == "length"
    assert (done.usage.input_tokens, done.usage.output_tokens) == (9, 3)


def test_anthropic_stream_translates_to_openai_chunks_with_final_usage() -> None:
    body = sse(
        [
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 5, "output_tokens": 1}},
            },
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "He"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "y"},
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 4},
            },
            {"type": "message_stop"},
        ]
    )

    async def go() -> list[Any]:
        transport = httpx.MockTransport(lambda r: httpx.Response(200, content=body))
        async with httpx.AsyncClient(transport=transport) as client:
            stream = await AnthropicAdapter(client).open_stream(permit("https://a.example"), BODY)
            try:
                return [c async for c in stream]
            finally:
                await stream.aclose()

    chunks = asyncio.run(go())
    text = "".join(
        json.loads(c.raw)["choices"][0]["delta"].get("content") or ""
        for c in chunks
        if not c.is_usage_only
    )
    assert text == "Hey"
    assert chunks[-1].is_usage_only
    assert (chunks[-1].usage.input_tokens, chunks[-1].usage.output_tokens) == (5, 4)


@pytest.mark.parametrize("adapter", [AnthropicAdapter, GeminiAdapter])
def test_truncated_streams_and_error_events_fail_without_relaying_text(adapter: Any) -> None:
    for body in (
        sse([{"type": "message_start", "message": {}}]),  # closed early
        b'data: {"type": "error", "error": {"message": "secret upstream text"}}\n\n',
    ):

        async def go(payload: bytes = body) -> None:
            transport = httpx.MockTransport(lambda r: httpx.Response(200, content=payload))
            async with httpx.AsyncClient(transport=transport) as client:
                stream = await adapter(client).open_stream(permit("https://x.example"), BODY)
                try:
                    async for _ in stream:
                        pass
                finally:
                    await stream.aclose()

        with pytest.raises(UpstreamError) as error:
            asyncio.run(go())
        assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    ("status", "kind"),
    [(429, UpstreamErrorKind.RATE_LIMITED), (503, UpstreamErrorKind.UNAVAILABLE),
     (401, UpstreamErrorKind.MISCONFIGURED)],
)  # fmt: skip
@pytest.mark.parametrize("adapter", [AnthropicAdapter, GeminiAdapter])
def test_upstream_status_maps_to_sanitised_errors(
    adapter: Any, status: int, kind: UpstreamErrorKind
) -> None:
    async def go() -> None:
        transport = httpx.MockTransport(lambda r: httpx.Response(status, text="upstream detail"))
        async with httpx.AsyncClient(transport=transport) as client:
            await adapter(client).complete(permit("https://x.example"), BODY)

    with pytest.raises(UpstreamError) as error:
        asyncio.run(go())
    assert error.value.kind == kind


def test_gemini_request_translation() -> None:
    out = to_gemini(BODY)
    assert out["systemInstruction"] == {"parts": [{"text": "be terse"}]}
    assert out["generationConfig"] == {
        "maxOutputTokens": 50, "temperature": 0.2, "stopSequences": ["END"],
    }  # fmt: skip
    assert out["contents"][1] == {
        "role": "model",
        "parts": [{"functionCall": {"name": "f", "args": {"a": 1}}}],
    }
    assert out["contents"][2]["parts"][0]["functionResponse"]["name"] == "f"
    assert out["tools"][0]["functionDeclarations"][0]["name"] == "f"


def test_gemini_complete_and_stream() -> None:
    seen: list[httpx.Request] = []
    reply = {
        "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": 4,
            "candidatesTokenCount": 2,
            "thoughtsTokenCount": 3,
        },
    }
    stream_body = sse(
        [
            {"candidates": [{"content": {"parts": [{"text": "o"}]}}]},
            {
                **reply,
                "candidates": [{"content": {"parts": [{"text": "k"}]}, "finishReason": "STOP"}],
            },
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "alt=sse" in str(request.url):
            return httpx.Response(200, content=stream_body)
        return httpx.Response(200, json=reply)

    async def go() -> tuple[Any, list[Any]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = GeminiAdapter(client)
            done = await adapter.complete(permit("https://g.example/v1beta"), BODY)
            stream = await adapter.open_stream(permit("https://g.example/v1beta"), BODY)
            try:
                return done, [c async for c in stream]
            finally:
                await stream.aclose()

    done, chunks = asyncio.run(go())
    assert str(seen[0].url) == "https://g.example/v1beta/models/up-model:generateContent"
    assert seen[0].headers["x-goog-api-key"] == "secret-key"
    assert "key=" not in str(seen[1].url)
    assert done.body["choices"][0]["message"]["content"] == "ok"
    assert (done.usage.input_tokens, done.usage.output_tokens) == (4, 5)  # thoughts billed
    assert chunks[-1].usage is not None
    assert chunks[-1].usage.output_tokens == 5

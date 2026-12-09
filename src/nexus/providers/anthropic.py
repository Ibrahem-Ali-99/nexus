"""Anthropic Messages adapter (PV-1): OpenAI chat completions in, OpenAI chat completions out.

The gateway speaks the OpenAI wire format; this adapter translates a request to
``POST /v1/messages`` and translates the reply (and its SSE stream) back, so clients, the
pipeline, metering and the decision record stay provider-neutral. It uses the gateway's own
hardened httpx clients (egress permits, private-network reach, response caps) rather than an
SDK, like the OpenAI-compatible adapter.

Translation scope (documented in ARCHITECTURE section 6): text and image-URL content, system
messages, ``max_tokens``/``max_completion_tokens``, ``stop``, ``tools``/``tool_choice`` and
tool results. Sampling parameters (``temperature``, ``top_p``) are dropped: the pinned API
version rejects them. Unsupported fields are dropped, never forwarded raw.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from nexus.providers.egress import EgressPermit
from nexus.providers.openai_compatible import (
    ResponseLimits,
    _error_for,
    _lines,
    _read_capped,
)
from nexus.providers.types import (
    Completion,
    StreamChunk,
    UpstreamError,
    UpstreamErrorKind,
    UpstreamStream,
    Usage,
)

API_VERSION = "2026-10-21"
DEFAULT_MAX_TOKENS = 4096  # Messages requires max_tokens; OpenAI clients often omit it
MAX_TOKENS_BOUND = 2**31 - 1
_STOP = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
    "pause_turn": "stop",
}


def _protocol() -> UpstreamError:
    return UpstreamError(UpstreamErrorKind.PROTOCOL, status=200)


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(p.get("text", ""))
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


def _blocks(content: object) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            blocks.append({"type": "text", "text": str(part.get("text", ""))})
        elif part.get("type") == "image_url":
            url = str((part.get("image_url") or {}).get("url", ""))
            if url.startswith("data:") and ";base64," in url:
                media, data = url[5:].split(";base64,", 1)
                source = {"type": "base64", "media_type": media, "data": data}
            else:
                source = {"type": "url", "url": url}
            blocks.append({"type": "image", "source": source})
    return blocks


def translate_request(  # noqa: PLR0912 (one translation table)
    body: dict[str, Any], upstream_model: str, *, stream: bool
) -> dict[str, Any]:
    """An OpenAI chat-completions body as a Messages request."""
    system: list[str] = []
    messages: list[dict[str, Any]] = []
    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role in {"system", "developer"}:
            system.append(_text(message.get("content")))
            continue
        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": str(message.get("tool_call_id", "")),
                "content": _text(message.get("content")),
            }
            if messages and messages[-1]["role"] == "user":
                messages[-1]["content"].append(block)  # parallel results: one user turn
            else:
                messages.append({"role": "user", "content": [block]})
            continue
        content = _blocks(message.get("content"))
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except ValueError:
                    arguments = {}
                content.append(
                    {
                        "type": "tool_use",
                        "id": str(call.get("id", "")),
                        "name": str(function.get("name", "")),
                        "input": arguments if isinstance(arguments, dict) else {},
                    }
                )
            messages.append({"role": "assistant", "content": content})
        else:
            messages.append({"role": "user", "content": content})
    limit = body.get("max_completion_tokens") or body.get("max_tokens") or DEFAULT_MAX_TOKENS
    request: dict[str, Any] = {
        "model": upstream_model,
        "max_tokens": max(1, min(int(limit), MAX_TOKENS_BOUND)),
        "messages": messages,
        "stream": stream,
    }
    if system:
        request["system"] = "\n\n".join(s for s in system if s)
    stop = body.get("stop")
    if stop:
        request["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    tools = [
        {
            "name": str(t["function"].get("name", "")),
            "description": str(t["function"].get("description", "")),
            "input_schema": t["function"].get("parameters") or {"type": "object"},
        }
        for t in body.get("tools") or []
        if isinstance(t, dict)
        and t.get("type") == "function"
        and isinstance(t.get("function"), dict)
    ]
    if tools:
        request["tools"] = tools
        choice = body.get("tool_choice")
        if choice == "none":
            request["tool_choice"] = {"type": "none"}
        elif choice in (None, "auto", "required") or isinstance(choice, dict):
            # Forced tool choice is refused by current models; auto is the portable form.
            request["tool_choice"] = {"type": "auto"}
    return request


def _usage(raw: object) -> Usage | None:
    if not isinstance(raw, dict):
        return None
    try:
        prompt = int(raw.get("input_tokens", 0)) + int(raw.get("cache_read_input_tokens") or 0)
        prompt += int(raw.get("cache_creation_input_tokens") or 0)
        output = int(raw.get("output_tokens", 0))
    except (TypeError, ValueError):
        return None
    if not (0 <= prompt <= MAX_TOKENS_BOUND and 0 <= output <= MAX_TOKENS_BOUND):
        return None
    return Usage(prompt, output)


def translate_response(payload: dict[str, Any], requested_model: str) -> Completion:
    """A Messages reply as an OpenAI chat.completion body."""
    if payload.get("type") != "message" or not isinstance(payload.get("content"), list):
        raise _protocol()
    text = "".join(
        str(b.get("text", ""))
        for b in payload["content"]
        if isinstance(b, dict) and b.get("type") == "text"
    )
    calls = [
        {
            "id": str(b.get("id", "")),
            "type": "function",
            "function": {
                "name": str(b.get("name", "")),
                "arguments": json.dumps(b.get("input") or {}),
            },
        }
        for b in payload["content"]
        if isinstance(b, dict) and b.get("type") == "tool_use"
    ]
    usage = _usage(payload.get("usage"))
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = calls
    body = {
        "id": f"chatcmpl-{payload.get('id', uuid.uuid4().hex)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": _STOP.get(str(payload.get("stop_reason")), "stop"),
            }
        ],
    }
    if usage is not None:
        body["usage"] = {
            "prompt_tokens": usage.input_tokens,
            "completion_tokens": usage.output_tokens,
            "total_tokens": usage.input_tokens + usage.output_tokens,
        }
    return Completion(body=body, usage=usage)


class AnthropicAdapter:
    """``provider = 'anthropic'``; ``endpoint`` is the API base, e.g. https://api.anthropic.com."""

    def __init__(self, client: httpx.AsyncClient, *, limits: ResponseLimits | None = None) -> None:
        self._client = client  # the strict (public-reach) client: never a private network
        self._limits = limits or ResponseLimits()

    def _send(self, permit: EgressPermit, body: dict[str, Any], *, stream: bool) -> httpx.Request:
        headers = {
            "content-type": "application/json",
            "anthropic-version": API_VERSION,
            "accept-encoding": "identity",
        }
        if permit.api_key:
            headers["x-api-key"] = permit.api_key
        if stream:
            headers["accept"] = "text/event-stream"
        return self._client.build_request(
            "POST",
            permit.endpoint.rstrip("/") + "/v1/messages",
            json=translate_request(body, permit.upstream_model, stream=stream),
            headers=headers,
        )

    async def complete(self, permit: EgressPermit, body: dict[str, Any]) -> Completion:
        try:
            response = await self._client.send(self._send(permit, body, stream=False), stream=True)
            try:
                if response.status_code != 200:
                    raise _error_for(response)
                raw = await _read_capped(response, self._limits.max_body_bytes)
            finally:
                await response.aclose()
        except httpx.TimeoutException as error:
            raise UpstreamError(UpstreamErrorKind.TIMEOUT) from error
        except httpx.HTTPError as error:
            raise UpstreamError(UpstreamErrorKind.UNAVAILABLE) from error
        try:
            payload = json.loads(raw)
        except ValueError as error:
            raise _protocol() from error
        if not isinstance(payload, dict):
            raise _protocol()
        return translate_response(payload, str(body.get("model", "")))

    async def open_stream(self, permit: EgressPermit, body: dict[str, Any]) -> UpstreamStream:
        try:
            response = await self._client.send(self._send(permit, body, stream=True), stream=True)
        except httpx.TimeoutException as error:
            raise UpstreamError(UpstreamErrorKind.TIMEOUT) from error
        except httpx.HTTPError as error:
            raise UpstreamError(UpstreamErrorKind.UNAVAILABLE) from error
        if response.status_code != 200:
            failure = _error_for(response)
            await response.aclose()
            raise failure
        return _AnthropicStream(response, self._limits, str(body.get("model", "")))


class _AnthropicStream:
    def __init__(self, response: httpx.Response, limits: ResponseLimits, model: str) -> None:
        self._response = response
        self._limits = limits
        self._model = model

    def __aiter__(self) -> AsyncIterator[StreamChunk]:
        return translate_stream(_lines(self._response, self._limits), self._model)

    async def aclose(self) -> None:
        await self._response.aclose()


def _chunk(cid: str, model: str, delta: dict[str, Any], finish: str | None = None) -> bytes:
    return json.dumps(
        {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        },
        separators=(",", ":"),
    ).encode()


async def translate_stream(  # noqa: PLR0912, PLR0915 (one event switch)
    lines: AsyncIterator[bytes], model: str
) -> AsyncIterator[StreamChunk]:
    """Messages SSE events as OpenAI chunk payloads (the pipeline adds the SSE framing)."""
    cid = f"chatcmpl-{uuid.uuid4().hex}"
    prompt = output = 0
    tools: dict[int, int] = {}  # content-block index -> tool_call index
    stopped = False
    try:
        async for line in lines:
            if not line.startswith(b"data:"):
                continue
            try:
                event = json.loads(line[5:].strip())
            except ValueError as error:
                raise _protocol() from error
            if not isinstance(event, dict):
                raise _protocol()
            kind = event.get("type")
            if kind == "error":
                raise _protocol()  # never relay the upstream's text
            if kind == "message_start":
                usage = _usage((event.get("message") or {}).get("usage"))
                if usage is not None:
                    prompt, output = usage.input_tokens, usage.output_tokens
                yield StreamChunk(
                    _chunk(cid, model, {"role": "assistant", "content": ""}), None, False, False
                )
            elif kind == "content_block_start":
                block = event.get("content_block") or {}
                if block.get("type") == "tool_use":
                    position = len(tools)
                    tools[int(event.get("index", 0))] = position
                    delta = {
                        "tool_calls": [
                            {
                                "index": position,
                                "id": str(block.get("id", "")),
                                "type": "function",
                                "function": {"name": str(block.get("name", "")), "arguments": ""},
                            }
                        ]
                    }
                    yield StreamChunk(_chunk(cid, model, delta), None, False, True)
            elif kind == "content_block_delta":
                delta = event.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    payload = _chunk(cid, model, {"content": str(delta["text"])})
                    yield StreamChunk(payload, None, False, True)
                elif delta.get("type") == "input_json_delta":
                    position = tools.get(int(event.get("index", 0)), 0)
                    partial = str(delta.get("partial_json", ""))
                    call = {"index": position, "function": {"arguments": partial}}
                    yield StreamChunk(_chunk(cid, model, {"tool_calls": [call]}), None, False, True)
            elif kind == "message_delta":
                counts = event.get("usage") or {}
                if isinstance(counts.get("output_tokens"), int):
                    output = min(max(0, counts["output_tokens"]), MAX_TOKENS_BOUND)
                finish = _STOP.get(str((event.get("delta") or {}).get("stop_reason")), "stop")
                yield StreamChunk(_chunk(cid, model, {}, finish), None, False, False)
            elif kind == "message_stop":
                stopped = True
                break
    except httpx.TimeoutException as error:
        raise UpstreamError(UpstreamErrorKind.TIMEOUT) from error
    except httpx.HTTPError as error:
        raise UpstreamError(UpstreamErrorKind.UNAVAILABLE) from error
    if not stopped:  # closed without message_stop: a mid-stream failure
        raise UpstreamError(UpstreamErrorKind.UNAVAILABLE, status=200)
    usage_payload = json.dumps(
        {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [],
            "usage": {
                "prompt_tokens": prompt,
                "completion_tokens": output,
                "total_tokens": prompt + output,
            },
        },
        separators=(",", ":"),
    ).encode()
    yield StreamChunk(usage_payload, Usage(prompt, output), True, False)

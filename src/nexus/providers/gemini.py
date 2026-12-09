"""Gemini adapter (PV-1): OpenAI chat completions translated to ``generateContent``.

Like the Anthropic adapter it translates at the edge so the pipeline stays provider-neutral,
and uses the gateway's hardened httpx client. The API key travels in the ``x-goog-api-key``
header, never in the URL (URLs reach access logs). Streams use
``:streamGenerateContent?alt=sse``; Gemini ends a stream by closing it, so a stream counts as
complete only once a chunk carried a ``finishReason``.

Translation scope: text and inline (data:) images, system messages, ``max_tokens``, ``stop``,
``temperature``/``top_p``, function tools and tool results. Other fields are dropped.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

import httpx

from nexus.providers.egress import EgressPermit
from nexus.providers.openai_compatible import ResponseLimits, _error_for, _lines, _read_capped
from nexus.providers.types import (
    Completion,
    StreamChunk,
    UpstreamError,
    UpstreamErrorKind,
    UpstreamStream,
    Usage,
)

MAX_TOKENS_BOUND = 2**31 - 1
_STOP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
}


def _protocol() -> UpstreamError:
    return UpstreamError(UpstreamErrorKind.PROTOCOL, status=200)


def _parts(content: object) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    parts: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            parts.append({"text": str(part.get("text", ""))})
        elif part.get("type") == "image_url":
            url = str((part.get("image_url") or {}).get("url", ""))
            if url.startswith("data:") and ";base64," in url:  # remote URLs are not fetched
                media, data = url[5:].split(";base64,", 1)
                parts.append({"inlineData": {"mimeType": media, "data": data}})
    return parts


def translate_request(body: dict[str, Any]) -> dict[str, Any]:  # noqa: PLR0912
    system: list[dict[str, Any]] = []
    contents: list[dict[str, Any]] = []
    names: dict[str, str] = {}  # tool_call id -> function name (Gemini keys results by name)
    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role in {"system", "developer"}:
            system.extend(_parts(message.get("content")))
        elif role == "tool":
            raw = message.get("content")
            text = raw if isinstance(raw, str) else json.dumps(raw)
            part = {
                "functionResponse": {
                    "name": names.get(str(message.get("tool_call_id")), "tool"),
                    "response": {"content": text},
                }
            }
            if (
                contents
                and contents[-1]["role"] == "user"
                and "functionResponse" in contents[-1]["parts"][-1]
            ):
                contents[-1]["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part]})
        elif role == "assistant":
            parts = _parts(message.get("content"))
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                names[str(call.get("id"))] = str(function.get("name", ""))
                try:
                    args = json.loads(function.get("arguments") or "{}")
                except ValueError:
                    args = {}
                parts.append(
                    {"functionCall": {"name": str(function.get("name", "")), "args": args}}
                )
            contents.append({"role": "model", "parts": parts})
        else:
            contents.append({"role": "user", "parts": _parts(message.get("content"))})
    config: dict[str, Any] = {}
    limit = body.get("max_completion_tokens") or body.get("max_tokens")
    if limit:
        config["maxOutputTokens"] = max(1, min(int(limit), MAX_TOKENS_BOUND))
    for source, target in (("temperature", "temperature"), ("top_p", "topP")):
        if isinstance(body.get(source), int | float):
            config[target] = body[source]
    stop = body.get("stop")
    if stop:
        config["stopSequences"] = [stop] if isinstance(stop, str) else list(stop)
    request: dict[str, Any] = {"contents": contents}
    if system:
        request["systemInstruction"] = {"parts": system}
    if config:
        request["generationConfig"] = config
    declarations = [
        {
            "name": str(t["function"].get("name", "")),
            "description": str(t["function"].get("description", "")),
            "parameters": t["function"].get("parameters") or {"type": "object"},
        }
        for t in body.get("tools") or []
        if isinstance(t, dict)
        and t.get("type") == "function"
        and isinstance(t.get("function"), dict)
    ]
    if declarations:
        request["tools"] = [{"functionDeclarations": declarations}]
    return request


def _usage(raw: object) -> Usage | None:
    if not isinstance(raw, dict):
        return None
    try:
        prompt = int(raw.get("promptTokenCount", 0))
        output = int(raw.get("candidatesTokenCount", 0))
        thoughts = int(raw.get("thoughtsTokenCount") or 0)  # billed as output
    except (TypeError, ValueError):
        return None
    if min(prompt, output, thoughts) < 0 or max(prompt, output + thoughts) > MAX_TOKENS_BOUND:
        return None
    return Usage(prompt, output + thoughts, reasoning_tokens=thoughts or None)


def _candidate(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str | None]:
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        return "", [], None
    first = candidates[0]
    parts = (first.get("content") or {}).get("parts") or []
    text = "".join(
        str(p.get("text", ""))
        for p in parts
        if isinstance(p, dict) and "text" in p and not p.get("thought")
    )
    calls = [
        {
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "function": {
                "name": str(p["functionCall"].get("name", "")),
                "arguments": json.dumps(p["functionCall"].get("args") or {}),
            },
        }
        for p in parts
        if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)
    ]
    reason = first.get("finishReason")
    return text, calls, None if reason is None else str(reason)


def translate_response(payload: dict[str, Any], requested_model: str) -> Completion:
    if "candidates" not in payload:
        raise _protocol()
    text, calls, reason = _candidate(payload)
    usage = _usage(payload.get("usageMetadata"))
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = calls
    finish = "tool_calls" if calls else _STOP.get(reason or "STOP", "stop")
    body: dict[str, Any] = {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    if usage is not None:
        body["usage"] = {
            "prompt_tokens": usage.input_tokens,
            "completion_tokens": usage.output_tokens,
            "total_tokens": usage.input_tokens + usage.output_tokens,
        }
    return Completion(body=body, usage=usage)


class GeminiAdapter:
    """``provider = 'gemini'``; ``endpoint`` is the API base, e.g.
    https://generativelanguage.googleapis.com/v1beta."""

    def __init__(self, client: httpx.AsyncClient, *, limits: ResponseLimits | None = None) -> None:
        self._client = client
        self._limits = limits or ResponseLimits()

    def _request(
        self, permit: EgressPermit, body: dict[str, Any], *, stream: bool
    ) -> httpx.Request:
        model = quote(permit.upstream_model, safe="")
        method = "streamGenerateContent?alt=sse" if stream else "generateContent"
        headers = {"content-type": "application/json", "accept-encoding": "identity"}
        if permit.api_key:
            headers["x-goog-api-key"] = permit.api_key
        return self._client.build_request(
            "POST",
            f"{permit.endpoint.rstrip('/')}/models/{model}:{method}",
            json=translate_request(body),
            headers=headers,
        )

    async def complete(self, permit: EgressPermit, body: dict[str, Any]) -> Completion:
        try:
            response = await self._client.send(
                self._request(permit, body, stream=False), stream=True
            )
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
            response = await self._client.send(
                self._request(permit, body, stream=True), stream=True
            )
        except httpx.TimeoutException as error:
            raise UpstreamError(UpstreamErrorKind.TIMEOUT) from error
        except httpx.HTTPError as error:
            raise UpstreamError(UpstreamErrorKind.UNAVAILABLE) from error
        if response.status_code != 200:
            failure = _error_for(response)
            await response.aclose()
            raise failure
        return _GeminiStream(response, self._limits, str(body.get("model", "")))


class _GeminiStream:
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


async def translate_stream(lines: AsyncIterator[bytes], model: str) -> AsyncIterator[StreamChunk]:
    cid = f"chatcmpl-{uuid.uuid4().hex}"
    usage: Usage | None = None
    finished = False
    calls = 0
    try:
        async for line in lines:
            if not line.startswith(b"data:"):
                continue
            try:
                payload = json.loads(line[5:].strip())
            except ValueError as error:
                raise _protocol() from error
            if not isinstance(payload, dict) or payload.get("error") is not None:
                raise _protocol()
            usage = _usage(payload.get("usageMetadata")) or usage
            text, tool_calls, reason = _candidate(payload)
            if text:
                yield StreamChunk(_chunk(cid, model, {"content": text}), None, False, True)
            for call in tool_calls:
                delta = {"tool_calls": [{"index": calls, **call}]}
                calls += 1
                yield StreamChunk(_chunk(cid, model, delta), None, False, True)
            if reason is not None:
                finished = True
                finish = "tool_calls" if calls else _STOP.get(reason, "stop")
                yield StreamChunk(_chunk(cid, model, {}, finish), None, False, False)
    except httpx.TimeoutException as error:
        raise UpstreamError(UpstreamErrorKind.TIMEOUT) from error
    except httpx.HTTPError as error:
        raise UpstreamError(UpstreamErrorKind.UNAVAILABLE) from error
    if not finished:
        raise UpstreamError(UpstreamErrorKind.UNAVAILABLE, status=200)
    if usage is not None:
        payload_bytes = json.dumps(
            {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [],
                "usage": {
                    "prompt_tokens": usage.input_tokens,
                    "completion_tokens": usage.output_tokens,
                    "total_tokens": usage.input_tokens + usage.output_tokens,
                },
            },
            separators=(",", ":"),
        ).encode()
        yield StreamChunk(payload_bytes, usage, True, False)

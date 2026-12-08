"""Deterministic mock provider (PV-2), OpenAI-compatible, for tests and benchmarks.

Behaviour is selected by the upstream model name ``mock-echo[:key=value,...]``:

* ``ttft=<ms>`` delay before the first token, ``tpot=<ms>`` delay between tokens;
* ``status=<code>`` fail with that HTTP status (``429`` sends ``retry-after``);
* ``retry_after=<s>`` value of ``retry-after`` for 429 (default 1);
* ``drop=<n>`` close the stream after ``n`` content chunks without ``[DONE]``;
* ``error_after=<n>`` send an upstream error event after ``n`` content chunks, then ``[DONE]``;
* ``think=<ms>`` delay between the role chunk and the first content (a reasoning pause);
* ``bad_retry_after=1`` send ``retry-after: inf`` with the failure status;
* ``empty_usage=1`` report ``usage: {}`` (non-streaming);
* ``tokens=<n>`` completion length (default: ``max_tokens`` or 16).

Output is ``tok0 tok1 ...``; prompt tokens are ``ceil(characters / 4)`` of message content.
Run standalone with ``uv run python -m nexus.providers.mock --port 9100``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
from collections.abc import AsyncIterator
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

DEFAULT_TOKENS = 16


def parse_options(model: str) -> dict[str, int]:
    _, _, spec = model.partition(":")
    options: dict[str, int] = {}
    for item in filter(None, spec.split(",")):
        key, _, value = item.partition("=")
        options[key.strip()] = int(value)
    return options


def prompt_tokens(messages: object) -> int:
    characters = 0
    if isinstance(messages, list):
        for message in messages:
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                characters += len(content)
            elif isinstance(content, list):
                characters += sum(len(p.get("text", "")) for p in content if isinstance(p, dict))
    return max(1, math.ceil(characters / 4))


def _usage(prompt: int, completion: int) -> dict[str, int]:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


async def chat_completions(request: Request) -> Response:
    body = await request.json()
    model = str(body.get("model", "mock-echo"))
    options = parse_options(model)
    if "status" in options:
        status = options["status"]
        headers = {"retry-after": str(options.get("retry_after", 1))} if status == 429 else {}
        if options.get("bad_retry_after"):
            headers = {"retry-after": "inf"}
        return JSONResponse(
            {
                "error": {
                    "message": "mock failure (upstream detail that must not leak)",
                    "type": "mock",
                }
            },
            status_code=status,
            headers=headers,
        )
    tokens = options.get(
        "tokens", int(body.get("max_tokens") or body.get("max_completion_tokens") or DEFAULT_TOKENS)
    )
    prompt = prompt_tokens(body.get("messages"))
    created = int(time.time())
    completion_id = "chatcmpl-mock"
    ttft = options.get("ttft", 0) / 1000
    tpot = options.get("tpot", 0) / 1000
    if not body.get("stream"):
        if ttft:
            await asyncio.sleep(ttft)
        text = " ".join(f"tok{i}" for i in range(tokens))
        return JSONResponse(
            {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "length",
                    }
                ],
                "usage": {} if options.get("empty_usage") else _usage(prompt, tokens),
            }
        )
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    drop = options.get("drop")
    error_after = options.get("error_after")
    think = options.get("think", 0) / 1000

    async def events() -> AsyncIterator[bytes]:
        def frame(payload: dict[str, Any]) -> bytes:
            return b"data: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n"

        base = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
        }
        if ttft:
            await asyncio.sleep(ttft)
        yield frame(
            base
            | {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": ""},
                        "finish_reason": None,
                    }
                ]
            }
        )
        if think:
            await asyncio.sleep(think)
        for i in range(tokens):
            if drop is not None and i >= drop:
                return  # abrupt end: no finish chunk, no usage, no [DONE]
            if error_after is not None and i >= error_after:
                yield frame(
                    {"error": {"message": "mock failure (upstream detail that must not leak)"}}
                )
                yield b"data: [DONE]\n\n"
                return
            if tpot and i:
                await asyncio.sleep(tpot)
            content = f"tok{i}" if i == 0 else f" tok{i}"
            yield frame(
                base
                | {"choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}]}
            )
        yield frame(base | {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]})
        if include_usage:
            yield frame(base | {"choices": [], "usage": _usage(prompt, tokens)})
        yield b"data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


def create_app() -> Starlette:
    return Starlette(routes=[Route("/v1/chat/completions", chat_completions, methods=["POST"])])


def main() -> None:
    import uvicorn  # noqa: PLC0415 (only needed when run standalone)

    parser = argparse.ArgumentParser(description="Run the deterministic mock provider.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9100)
    args = parser.parse_args()
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()

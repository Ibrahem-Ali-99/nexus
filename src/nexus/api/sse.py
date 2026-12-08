"""SSE framing and disconnect-aware ASGI responses (GW-8, GW-10).

Client disconnects are detected by listening for ``http.disconnect`` while the response runs;
the pipeline work is then cancelled and its stream generator closed explicitly, so upstream
connections are released at once rather than at garbage collection.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import anyio
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from nexus.pipeline.chat import Batch, Data, Heartbeat, RelayEvents, StreamEvent

HEARTBEAT = b": keep-alive\n\n"
DONE = b"data: [DONE]\n\n"


def frame(event: StreamEvent) -> bytes:
    if isinstance(event, Data):
        return b"data: " + event.payload + b"\n\n"
    if isinstance(event, Batch):
        return b"".join(b"data: " + payload + b"\n\n" for payload in event.payloads)
    if isinstance(event, Heartbeat):
        return HEARTBEAT
    return DONE


class ClientDisconnectedError(Exception):
    pass


async def until_disconnect[T](receive: Receive, work: Callable[[], Awaitable[T]]) -> T:
    """Run ``work``; cancel it if the client disconnects first (the request body is already
    read, so the next ASGI message can only be a disconnect)."""
    result: list[T] = []
    failure: list[BaseException] = []

    async with anyio.create_task_group() as group:

        async def watch() -> None:
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    group.cancel_scope.cancel()
                    return

        async def run() -> None:
            try:
                result.append(await work())
            except Exception as error:  # re-raised below, outside the task group
                failure.append(error)
            group.cancel_scope.cancel()

        group.start_soon(watch)
        group.start_soon(run)
    if failure:
        raise failure[0]
    if not result:
        raise ClientDisconnectedError
    return result[0]


class SseResponse(Response):
    media_type = "text/event-stream"

    def __init__(self, events: RelayEvents, headers: dict[str, str]) -> None:
        super().__init__(
            content=None,
            headers=headers | {"cache-control": "no-cache", "x-accel-buffering": "no"},
            media_type=self.media_type,
        )
        # The base class declares Content-Length: 0 for an empty body; a stream must not.
        self.raw_headers = [(k, v) for k, v in self.raw_headers if k != b"content-length"]
        self._events = events

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await send(
                {"type": "http.response.start", "status": self.status_code,
                 "headers": self.raw_headers}
            )  # fmt: skip
        except BaseException:
            with anyio.CancelScope(shield=True):
                await self._events.aclose()  # never started: settles and releases
            raise
        async with anyio.create_task_group() as group:

            async def watch() -> None:
                while True:
                    message: dict[str, Any] = dict(await receive())
                    if message["type"] == "http.disconnect":
                        group.cancel_scope.cancel()
                        return

            group.start_soon(watch)
            try:
                async for event in self._events:
                    await send(
                        {"type": "http.response.body", "body": frame(event), "more_body": True}
                    )
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            finally:
                with anyio.CancelScope(shield=True):
                    await self._events.aclose()
                group.cancel_scope.cancel()

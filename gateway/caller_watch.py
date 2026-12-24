"""A request that waits for a graphics card notices that its caller has gone (gateway/card_rules.py ``cancelled_by``).

The layer stands inside every ``@app.middleware("http")`` layer, because each of those runs what is inside it in another task,
and the check counts only in the task that waits. ASGI gives one stream of messages, and after the whole body its only message is
the disconnect. So from then on one long-lived ``receive`` is shared by the check and by whoever else listens; it starts at the
first need. While the card check has no authority the layer passes everything on untouched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gateway.card_rules import cancelled_by


class CallerWatchMiddleware:
    def __init__(self, app: ASGIApp, *, enabled: Callable[[], bool]) -> None:
        self.app, self._enabled = app, enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._enabled():
            await self.app(scope, receive, send)
            return
        whole_body = False
        leaving: asyncio.Task[Message] | None = None

        def last_message() -> asyncio.Task[Message]:
            nonlocal leaving
            if leaving is None:
                leaving = asyncio.ensure_future(receive())
            return leaving

        async def shared_receive() -> Message:
            nonlocal whole_body
            if whole_body:
                return await asyncio.shield(last_message())
            message = await receive()
            whole_body = message["type"] == "http.disconnect" or not message.get("more_body", False)
            return message

        async def gone() -> bool:
            if not whole_body:
                return False
            task = last_message()
            await asyncio.sleep(0)  # a caller that left before the first look is seen at it
            return task.done() and not task.cancelled() and task.exception() is None and task.result()["type"] == "http.disconnect"

        try:
            with cancelled_by(gone):
                await self.app(scope, shared_receive, send)
        finally:
            if leaving is not None:
                if leaving.done() and not leaving.cancelled():
                    leaving.exception()  # read, so that it is not reported as lost
                leaving.cancel()

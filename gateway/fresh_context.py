"""Give each request that the web server starts its own context variables.

On a kept-open connection the web server can start a request inside the context of the one before it
(docs/design/CONFIG_HOMES.md, 5.2). Every variable the earlier request set, such as "this came from the web app", would
then hold for the next one. uvicorn 0.33 has no option against it.

The wrapper belongs between the web server and the app (``proxy.server_app``), not among the app's middleware: a request
the gateway sends to itself runs inside the caller's context on purpose.
"""
from __future__ import annotations

import asyncio
import contextvars

from starlette.types import ASGIApp, Receive, Scope, Send


class FreshContext:
    """Run each HTTP and WebSocket request in a copy of the context this wrapper was made in."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.start = contextvars.copy_context()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        # Awaiting the task passes on a cancellation of this one, and the app's own exception, as a direct call would.
        await asyncio.create_task(self.app(scope, receive, send), context=self.start.copy())

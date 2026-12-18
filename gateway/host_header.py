"""Refuse a request whose Host header is not a host name.

Starlette builds ``request.url`` from the Host header. A Host such as ``h?`` or ``h/x`` moves the real path out of
``request.url.path`` (it becomes ``""``) while the router still serves ``scope["path"]``, so a check that reads
``request.url.path`` would judge a different request from the one that runs. RFC 9112 3.2 asks a server to answer
400 to an invalid Host; the accepted form follows Django's host validation (``django.http.request.validate_host``):
a name or IPv4 address, or a bracketed IPv6 address, then an optional numeric port. Underscores are accepted because
container names use them.
"""
from __future__ import annotations

import json
import re

from starlette.types import ASGIApp, Receive, Scope, Send

_HOST = re.compile(rb"^(?:[a-z0-9._-]+|\[[a-f0-9:.]+\])(?::[0-9]{1,5})?$", re.IGNORECASE)
_BODY = json.dumps({"error": {"code": "bad_host", "message": "The Host header is not a valid host name.",
                              "type": "invalid_request_error"}}).encode()


def host_is_valid(scope: Scope) -> bool:
    """One Host header at most, and when there is one, a plain host with an optional port."""
    hosts = [value for name, value in scope.get("headers") or () if name.lower() == b"host"]
    return not hosts or (len(hosts) == 1 and _HOST.match(hosts[0]) is not None)


class HostHeaderMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or host_is_valid(scope):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send({"type": "http.response.start", "status": 400,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(_BODY)).encode())]})
        await send({"type": "http.response.body", "body": _BODY})

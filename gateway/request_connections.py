"""Reuse one SQLite connection per store for the length of a read request.

A hot read endpoint resolves identity, registry, policy and capabilities, and
each step used to open its own connection. Inside ``request_scope`` the first
``scoped`` call opens a connection and later calls in the same request reuse
it; leaving the scope closes them all. Outside a scope ``scoped`` opens and
closes one connection per call, as before.

A connection is shared by key (store kind and path). Its lock is re-entrant, so
a nested call on the same thread works, and a call on another thread waits for
the first. If the wait runs out, the caller gets a private connection instead
of blocking the request.
"""
from __future__ import annotations

import contextvars
import sqlite3
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

LOCK_WAIT_S = 2.0
_SCOPE: ContextVar["_Scope | None"] = ContextVar("azizam_request_connections", default=None)


class _Entry:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.conn: sqlite3.Connection | None = None


class _Scope:
    def __init__(self) -> None:
        self.guard = threading.Lock()
        self.entries: dict[tuple[str, str], _Entry] = {}
        self.memos: dict[Any, Any] = {}
        self.closed = False

    def close(self) -> None:
        with self.guard:
            self.closed = True
            entries, self.entries = list(self.entries.values()), {}
        for entry in entries:
            with entry.lock:
                conn, entry.conn = entry.conn, None
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass


@contextmanager
def request_scope() -> Iterator[None]:
    scope = _Scope()
    token = _SCOPE.set(scope)
    try:
        yield
    finally:
        _SCOPE.reset(token)
        scope.close()


def memo(key: Any, compute: Callable[[], Any]) -> Any:
    """Compute ``compute()`` once per request for ``key``; outside a request, every time.

    The value must be treated as read-only: every caller in the request shares it.
    """
    scope = _SCOPE.get()
    if scope is None:
        return compute()
    with scope.guard:
        if key in scope.memos:
            return scope.memos[key]
    value = compute()
    with scope.guard:
        return scope.memos.setdefault(key, value)


def active() -> bool:
    return _SCOPE.get() is not None


@contextmanager
def scoped(kind: str, path: object, opener: Callable[[], sqlite3.Connection]) -> Iterator[sqlite3.Connection]:
    scope = _SCOPE.get()
    if scope is None:
        conn = opener()
        try:
            yield conn
        finally:
            conn.close()
        return
    key = (kind, str(path))
    with scope.guard:
        entry = None if scope.closed else scope.entries.setdefault(key, _Entry())
    if entry is None or not entry.lock.acquire(timeout=LOCK_WAIT_S):
        conn = opener()
        try:
            yield conn
        finally:
            conn.close()
        return
    try:
        if entry.conn is None:
            entry.conn = opener()  # outside the scope guard, so different stores open in parallel
            if scope.closed:  # the request ended while this thread was opening
                conn, entry.conn = entry.conn, None
                try:
                    yield conn
                finally:
                    conn.close()
                return
        yield entry.conn
    finally:
        entry.lock.release()


class RequestConnectionsMiddleware:
    """Open a ``request_scope`` around read requests to the hot API prefixes.

    The OpenAI, Anthropic and gateway twins of ``/v1/`` are listed too: without a
    scope a list route opened one SQLite connection per row it checked.

    Any other request runs outside a scope, also when the web server starts it in the context of a read request on the
    same connection (CONFIG_HOMES 5.2): that request's remembered answers are not its own.
    """

    PREFIXES = ("/me/api/", "/admin/api/", "/v1/", "/openai/v1/", "/anthropic/v1/", "/gateway/v1/")
    BULK_SUFFIXES = ("/content", "/download", "/sample", "/stream")
    # `/me/api/.../download` answers with a small JSON document holding a signed link; only the
    # API routes outside /me/api stream file bytes, and those keep no connection open.
    JSON_PREFIXES = ("/me/api/",)

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope["type"] != "http" or scope.get("method") != "GET" or not path.startswith(self.PREFIXES)
                or (path.endswith(self.BULK_SUFFIXES) and not path.startswith(self.JSON_PREFIXES))):
            token = _SCOPE.set(None)
            try:
                return await self.app(scope, receive, send)
            finally:
                _SCOPE.reset(token)
        with request_scope():
            await self.app(scope, receive, send)


_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="request-io")


def submit(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future:
    """Run ``fn`` on a helper thread inside the caller's request scope.

    Use it to overlap two independent store reads in one request: each store
    has its own shared connection, so their opens no longer add up.
    """
    return _EXECUTOR.submit(contextvars.copy_context().run, lambda: fn(*args, **kwargs))

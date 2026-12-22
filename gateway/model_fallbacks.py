"""One chat name, an ordered list of models: ask the first, and the next when it cannot answer.

The owner makes the list (``gateway/stable_aliases.model_steps``). A step is the same request with that step's model,
run by the same handler as a direct request for it, so sign-in, access, spending limits, transforms and receipts are the
ones that model already has. The next step is asked only while nothing of an answer has reached the caller: a tool call
or a text is never sent twice and two models' output is never joined. Every request starts at the first step.
Design: docs/design/MODEL_FALLBACKS.md.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from gateway.model_routes import carries_route_state
from gateway.stable_aliases import ModelStep

# Carries ``Attempt`` over the gateway's own hop from Messages, Ollama or Responses to chat. Read only on that hop.
ATTEMPT_HEADER = "x-azizam-fallback-attempt"
MODEL_HEADER, FALLBACK_HEADER = "x-azizam-model", "x-azizam-fallback"
# How long the start of a stream may be held to see whether an error follows it.
HOLD_SECONDS = 20.0
_HOLD_BYTES = 256 * 1024
# The first step's model is gone or not set up. Any other 4xx is about the request or the caller, so it is the answer.
GONE_CODES = frozenset({
    "alias_misconfigured", "alias_not_configured", "backend_not_found", "model_not_deployed", "model_not_found",
})
_HUNG_UP = 499
_REASON = re.compile(r"[a-z0-9_]{1,64}")
_PRELUDE_TYPES = frozenset({"message_start", "ping", "response.created", "response.in_progress", "response.queued"})
_ERROR_TYPES = frozenset({"error", "response.failed"})
# An error inside a stream has no status line; these types are the ones that say the request or the caller is at fault.
_CALLER_ERRORS = {"invalid_request_error": 400, "authentication_error": 401, "permission_error": 403, "access_error": 403}

_LOG = logging.getLogger(__name__)

Handler = Callable[[Request], Awaitable[Response]]
PlanUse = Callable[[str], Awaitable[float | None]]
Refuse = Callable[[int, str, str], Response]


@dataclass(frozen=True)
class Attempt:
    """Which step of which list the running request is, and why the steps before it did not answer."""

    name: str
    model: str
    number: int
    steps: int
    reasoning_effort: str | None = None
    reasons: tuple[str, ...] = ()

    @property
    def is_backup(self) -> bool:
        return self.number > 1


_attempt: ContextVar[Attempt | None] = ContextVar("model_fallback_attempt", default=None)


def current() -> Attempt | None:
    return _attempt.get()


def is_backup() -> bool:
    """Whether the running request is a step after the first: paid use then needs the plan's paid-fallback right."""
    attempt = _attempt.get()
    return attempt is not None and attempt.is_backup


def attempt_header() -> dict[str, str]:
    attempt = _attempt.get()
    return {} if attempt is None else {ATTEMPT_HEADER: json.dumps(asdict(attempt))}


async def continue_attempt(raw: str, request: Request, handler: Handler) -> Response:
    """The other end of the gateway's own hop: the request is still the same step of the same list."""
    fields = json.loads(raw)
    token = _attempt.set(Attempt(**{**fields, "reasons": tuple(fields["reasons"])}))
    try:
        return await handler(request)
    finally:
        _attempt.reset(token)


def step_body(body: Mapping[str, Any], step: ModelStep, *, responses: bool) -> dict[str, Any]:
    out = {**body, "model": step.model}
    if step.reasoning_effort is not None:
        if responses:
            asked = body.get("reasoning")
            out["reasoning"] = {**(asked if isinstance(asked, Mapping) else {}), "effort": step.reasoning_effort}
        else:
            out["reasoning_effort"] = step.reasoning_effort
    return out


def _step_request(request: Request, body: Mapping[str, Any]) -> Request:
    """A copy of the request that carries ``body`` and its own request state."""
    raw = json.dumps(body).encode("utf-8")
    headers = [(key, value) for key, value in request.scope.get("headers", []) if key.lower() != b"content-length"]
    copy = Request({**request.scope, "headers": [*headers, (b"content-length", str(len(raw)).encode())],
                    "state": dict(request.scope.get("state") or {})}, request.receive)
    copy._body = raw  # what Request.body() keeps after it read the stream
    return copy


def _keep_state(request: Request, attempt: Request) -> None:
    """What the step noted on its request state is what the caller's request did (History and the receipts read it)."""
    request.scope.setdefault("state", {}).update(attempt.scope["state"])


def _error_code(raw: bytes) -> str | None:
    try:
        error = json.loads(raw).get("error")
        code = error.get("code") or error.get("type")
    except (ValueError, AttributeError):
        return None
    return code if isinstance(code, str) and _REASON.fullmatch(code) else None


def moves_on(status: int, code: str | None, *, first: bool) -> bool:
    """Whether the next step is asked after this failure (``status`` is 400 or more)."""
    if status == _HUNG_UP or (first and status in {401, 403}):
        return False
    return not first or status in {408, 429} or status >= 500 or code in GONE_CODES


@dataclass(frozen=True)
class _StreamFailure:
    status: int
    code: str
    told: bool = True  # False when the response does not say it: a stream that only stopped, or a refusal with no body


def _stream_failure(item: Mapping[str, Any]) -> _StreamFailure:
    """An error event read like a refusal, so the same rule decides whether the next step is asked."""
    response = item.get("response")
    error = item.get("error") or (response.get("error") if isinstance(response, Mapping) else None)
    error = error if isinstance(error, Mapping) else {}
    code, kind = error.get("code"), error.get("type")
    status = _CALLER_ERRORS.get(str(kind), 502)
    if str(code).isdigit() and 400 <= int(str(code)) <= 599:
        status = int(str(code))
    word = next((value for value in (code, kind) if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value)), None)
    return _StreamFailure(status, word or "stream_error")


def _says(event: str) -> str | _StreamFailure:
    """What one stream event is: ``prelude`` (nothing of the answer yet), ``answer`` or the failure it reports."""
    lines = [line for line in event.splitlines() if line and not line.startswith((":", "event:", "id:", "retry:"))]
    data = "\n".join(line.removeprefix("data:").strip() for line in lines)
    if not data or data == "[DONE]":
        return "prelude"
    try:
        item = json.loads(data)
    except ValueError:
        return "answer"
    if not isinstance(item, dict):
        return "answer"
    if item.get("type") in _ERROR_TYPES or item.get("error"):
        return _stream_failure(item)
    if item.get("type") in _PRELUDE_TYPES:
        return "prelude"
    choices = [choice for choice in item["choices"] if isinstance(choice, dict)] if isinstance(item.get("choices"), list) else None
    if choices is None:
        return "answer"
    if any(choice.get("finish_reason") == "error" for choice in choices):
        return _stream_failure({})
    said = any(choice.get("finish_reason") or choice.get("text") or any(
        value for key, value in (choice.get("delta") or {}).items() if key != "role") for choice in choices)
    return "answer" if said else "prelude"


class _Pump:
    """Reads a stream in one task, so that waiting for its start with a time limit never cancels a read half-way.

    ``next`` gives a chunk, an ``Exception`` the stream raised, or None at its end."""

    def __init__(self, source: Any) -> None:
        self._source = source
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=1)
        self._loop = asyncio.get_running_loop()
        self._task = self._loop.create_task(self._read())

    async def _read(self) -> None:
        last: Exception | None = None
        try:
            try:
                async for chunk in self._source:
                    await self._queue.put(chunk)
            except Exception as error:  # noqa: BLE001 - handed to the reader, which raises it
                last = error
            await self._queue.put(last)
        finally:
            close = getattr(self._source, "aclose", None)
            if close is not None:
                await close()

    async def next(self) -> Any:
        return await self._queue.get()

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    def close_with(self, reader: Any) -> None:
        """A reader that is dropped before its first step never runs its own clean-up, so its end stops the task."""
        weakref.finalize(reader, _stop, self._loop, self._task)


def _stop(loop: asyncio.AbstractEventLoop, task: asyncio.Task[None]) -> None:
    if not loop.is_closed():
        loop.call_soon_threadsafe(task.cancel)


def _bytes(chunk: Any) -> bytes:
    return chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)


async def _started(response: StreamingResponse) -> tuple[Response, _StreamFailure | None]:
    """Hold a stream until its first piece of an answer. Returns the response to send on and, when it failed before
    that piece, the reason; the held events are then the whole response."""
    pump, held, unread = _Pump(response.body_iterator), [], b""
    failure: _StreamFailure | None = None
    deadline = asyncio.get_running_loop().time() + HOLD_SECONDS
    try:
        while failure is None:
            try:
                async with asyncio.timeout_at(deadline):
                    chunk = await pump.next()
            except TimeoutError:
                break
            if chunk is None or isinstance(chunk, Exception):
                failure = _StreamFailure(502, "empty_answer" if chunk is None else "stream_interrupted", told=False)
                break
            held.append(_bytes(chunk))
            unread = (unread + held[-1]).replace(b"\r\n", b"\n")
            # Server-sent events end with an empty line; the Ollama stream is one JSON object per line.
            mark = b"\n\n" if unread.lstrip().startswith((b"data:", b"event:", b":", b"id:")) else b"\n"
            *events, unread = unread.split(mark)
            said = next((word for word in (_says(event.decode("utf-8", "replace")) for event in events)
                         if word != "prelude"), None)
            if isinstance(said, _StreamFailure):
                failure = said
            elif said == "answer" or sum(map(len, held)) > _HOLD_BYTES:
                break
    except BaseException:
        await pump.close()
        if response.background is not None:
            await response.background()
        raise
    if failure is not None:
        await pump.close()

    async def body() -> AsyncIterator[bytes]:
        try:
            for part in held:
                yield part
            while failure is None and (chunk := await pump.next()) is not None:
                if isinstance(chunk, Exception):
                    raise chunk
                yield _bytes(chunk)
        finally:
            await pump.close()

    response.body_iterator = body()
    pump.close_with(response.body_iterator)
    return response, failure


async def _drop(response: Response) -> None:
    """Free what a response that nobody will read still holds."""
    close = getattr(getattr(response, "body_iterator", None), "aclose", None)
    for free in (close, response.background):
        if free is not None:
            try:
                await free()
            except Exception:  # noqa: BLE001 - one that cannot be freed must not keep the others or the answer
                _LOG.warning("a model's unused answer could not be freed", exc_info=True)


async def _read_error(response: Response) -> Response:
    """A refusal with its whole body in memory, so its code can be read and it can be sent later."""
    if not isinstance(response, StreamingResponse):
        return response
    raw = b""
    try:
        async for chunk in response.body_iterator:
            raw += _bytes(chunk)
    except Exception:  # noqa: BLE001 - its status says that it refused; half a body says nothing
        raw = b""
        _LOG.warning("a model's refusal could not be read to its end", exc_info=True)
    headers = {key: value for key, value in response.headers.items() if key.lower() != "content-length"}
    return Response(raw, status_code=response.status_code, headers=headers, background=response.background)


def _retry_after(responses: Sequence[Response]) -> str | None:
    waits = [int(value) for response in responses if (value := response.headers.get("retry-after", "")).isdigit()]
    return str(min(waits)) if waits else None


async def answer(request: Request, body: Mapping[str, Any], steps: Sequence[ModelStep], handler: Handler, *,
                 responses: bool, plan_use: PlanUse, refuse: Refuse) -> Response:
    """The first answer of ``steps``, or the first step's refusal with the shortest wait any step named."""
    name = str(body.get("model"))
    bound = carries_route_state(body)  # only the model that kept it can continue it
    trail = _Trail(steps)
    failed: list[Response] = []
    silent: _StreamFailure | None = None  # the first failure, when its response does not say that it is one
    served: Response | None = None
    try:
        for number, step in enumerate(steps, 1):
            if step.max_plan_use_percent is not None and not bound:
                used = await plan_use(step.model)
                if used is not None and used >= step.max_plan_use_percent:
                    trail.add(number, "plan_use_limit")
                    continue
            token = _attempt.set(Attempt(name, step.model, number, len(steps), step.reasoning_effort, trail.full()))
            try:
                attempt = _step_request(request, step_body(body, step, responses=responses))
                response = await handler(attempt)
                failure: _StreamFailure | None = None
                if response.status_code >= 400:
                    response = await _read_error(response)
                    failure = _StreamFailure(response.status_code, _error_code(response.body) or f"http_{response.status_code}",
                                             told=bool(response.body))
                elif isinstance(response, StreamingResponse) and not bound:
                    response, failure = await _started(response)
            finally:
                _attempt.reset(token)
            if failure is None or bound or not moves_on(failure.status, failure.code, first=number == 1):
                served = response
                _keep_state(request, attempt)
                response.headers[MODEL_HEADER] = step.model
                break
            trail.add(number, failure.code, hidden=failure.status in {401, 403})
            if not failed:
                _keep_state(request, attempt)
                silent = None if failure.told else failure
            failed.append(response)
        if served is None and failed:
            served = failed[0] if silent is None else refuse(silent.status, silent.code, "The model stopped before it gave an answer.")
            wait = _retry_after(failed)
            if wait is not None and served.status_code >= 400:
                served.headers["retry-after"] = wait
    finally:
        for response in failed:
            if response is not served:
                await _drop(response)
    if served is None:
        return refuse(429, "plan_use_limit", "Every model behind this name has used the share of its plan its owner allows.")
    if trail:
        served.headers[FALLBACK_HEADER] = ", ".join(trail.public())
    return served


class _Trail:
    """Why each step that did not answer was left, as ``model->next (reason)``."""

    def __init__(self, steps: Sequence[ModelStep]) -> None:
        self._steps = steps
        self._left: list[tuple[int, str]] = []
        self._hidden: set[int] = set()

    def __len__(self) -> int:
        return len(self._left)

    def add(self, number: int, reason: str, *, hidden: bool = False) -> None:
        self._left.append((number, reason))
        if hidden:
            self._hidden.add(number)

    def full(self) -> tuple[str, ...]:
        """For the receipt."""
        return self._lines(frozenset())

    def public(self) -> tuple[str, ...]:
        """For the caller: a model its access plan does not reach is not named."""
        return self._lines(self._hidden)

    def _lines(self, hidden: Collection[int]) -> tuple[str, ...]:
        def label(number: int) -> str:
            return "none" if number > len(self._steps) else "another model" if number in hidden else self._steps[number - 1].model
        return tuple(f"{label(number)}->{label(number + 1)} ({reason})" for number, reason in self._left)


def listed(entry: Mapping[str, Any], models: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The model-list row of a name with a list: usable when any of ``models`` is, and as roomy as the smallest."""
    out = dict(entry)
    windows = [model["context_window"] for model in models if isinstance(model.get("context_window"), int)]
    out.pop("context_window", None)
    if windows:
        out["context_window"] = min(windows)
    states = [model["azizam_availability"] for model in models if isinstance(model.get("azizam_availability"), Mapping)]
    if states:
        order = {"available": 0, "unknown": 1}
        out["azizam_availability"] = dict(min(states, key=lambda state: order.get(str(state.get("state")), 2)))
    return out

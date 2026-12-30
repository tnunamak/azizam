"""One chat name, an ordered list of models: ask the first, and the next when it cannot answer.

The owner makes the list (``gateway/stable_aliases.model_steps``). A step is the same request with that step's model,
run by the same handler as a direct request for it, so sign-in, access, spending limits, transforms and receipts are the
ones that model already has. The next step is asked only while nothing of an answer has reached the caller: a tool call
or a text is never sent twice and two models' output is never joined. A new conversation starts at the first step and
stays with the model that answered it while that model still has it in its prompt cache (``Places``).
Design: docs/design/MODEL_FALLBACKS.md.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import weakref
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from gateway import receipt_store
from gateway.backends.llm_execution import RequestDisconnectWatcher
from gateway.model_routes import carries_route_state
from gateway.stable_aliases import ModelStep

# Carries ``Attempt`` over the gateway's own hop from Messages, Ollama or Responses to chat. Read only on that hop.
ATTEMPT_HEADER = "x-azizam-fallback-attempt"
MODEL_HEADER, FALLBACK_HEADER = "x-azizam-model", "x-azizam-fallback"
_REQUEST_ID_HEADER = "x-azizam-request-id"
_FILE_AFTER_SECONDS = (0.0, 1.0, 5.0, 30.0)
_filing: set[asyncio.Task[None]] = set()  # the loop alone would let a running task be collected
# How long the start of a stream may be held to see whether an error follows it.
HOLD_SECONDS = 20.0
_HOLD_BYTES = 256 * 1024
# The first step's model is gone or not set up. Any other 4xx is about the request or the caller, so it is the answer.
GONE_CODES = frozenset({
    "alias_misconfigured", "alias_not_configured", "backend_not_found", "model_not_deployed", "model_not_found",
})
# This model cannot do what was asked, but another one on the list may.
_CANNOT_CODES = frozenset({"unsupported_reasoning_effort", "plan_unsupported_reasoning_effort", "files_not_accepted"})
_HUNG_UP = 499
_REASON = re.compile(r"[a-z0-9_]{1,64}")
_PRELUDE_TYPES = frozenset({"message_start", "ping", "response.created", "response.in_progress", "response.queued"})
_ERROR_TYPES = frozenset({"error", "response.failed"})
# An error inside a stream has no status line; these types are the ones that say the request or the caller is at fault.
_CALLER_ERRORS = {"invalid_request_error": 400, "authentication_error": 401, "permission_error": 403, "access_error": 403}

_LOG = logging.getLogger(__name__)

Handler = Callable[[Request], Awaitable[Response]]
PlanUse = Callable[[str], Awaitable[float | None]]
Free = Callable[[str], bool]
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
        """By its place in the owner's list, not by when it is asked: a later step a conversation stays with is still a
        backup, and the first step never is."""
        return self.number > 1


_attempt: ContextVar[Attempt | None] = ContextVar("model_fallback_attempt", default=None)
# The caller's requests that the running step has opened a receipt for.
_opened: ContextVar[list[str] | None] = ContextVar("model_fallback_opened", default=None)


def current() -> Attempt | None:
    return _attempt.get()


def note_opened(request_id: str) -> None:
    opened = _opened.get()
    if opened is not None:
        opened.append(request_id)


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


def error_code(raw: bytes) -> str | None:
    try:
        error = json.loads(raw).get("error")
        code = error.get("code") or error.get("type")
        param = error.get("param")
    except (ValueError, AttributeError):
        return None
    if not isinstance(code, str) or not _REASON.fullmatch(code):
        return None
    if code in _CANNOT_CODES and param == "reasoning":
        return "invalid_reasoning"  # the field itself has the wrong shape: no other model reads it better
    return code


def moves_on(status: int, code: str | None, *, first: bool) -> bool:
    """Whether the next step is asked after this failure (``status`` is 400 or more)."""
    if status == _HUNG_UP or (first and status in {401, 403}):
        return False
    return not first or status in {408, 429} or status >= 500 or code in GONE_CODES | _CANNOT_CODES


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


async def _asked(handler: Handler, attempt: Request, wait: float | None, *, bound: bool) -> tuple[Response, _StreamFailure | None]:
    """One step's response and, when it failed, why. After ``wait`` seconds without the start of an answer (for a reply
    that is not a stream: without the reply) the step is stopped like a request whose app hung up."""
    limit = asyncio.timeout(wait)
    try:
        async with limit:
            response = await handler(attempt)
            if response.status_code >= 400:
                response = await _read_error(response)
                return response, _StreamFailure(response.status_code, getattr(response, "refusal_code", None) or error_code(response.body) or f"http_{response.status_code}",
                                                told=bool(response.body))
            if isinstance(response, StreamingResponse) and not bound:
                return await _started(response, attempt, hold=max(HOLD_SECONDS, wait or 0.0))
            return response, None
    except TimeoutError:
        if not limit.expired():
            raise
        return Response(status_code=504), _StreamFailure(504, "deadline_exceeded", told=False)


async def _started(response: StreamingResponse, attempt: Request, *, hold: float) -> tuple[Response, _StreamFailure | None]:
    """Hold a stream until its first piece of an answer. Returns the response to send on and, when it failed before
    that piece, the reason; the held events are then the whole response. Nobody else listens for the caller meanwhile:
    the step's own watch ended with its headers, and the server's begins when the response is sent. So a caller that
    leaves is noticed here, and the step is stopped."""
    pump, held, unread = _Pump(response.body_iterator), [], b""
    failure: _StreamFailure | None = None
    loop = asyncio.get_running_loop()
    deadline, limit = loop.time() + hold, None
    caller = RequestDisconnectWatcher(attempt.receive)

    def left(_: asyncio.Task[None]) -> None:
        """End the wait for the next chunk now. The chunk is awaited directly, so that ending the wait never loses one."""
        nonlocal deadline
        deadline = min(deadline, loop.time())
        if limit is not None and not limit.expired():
            limit.reschedule(deadline)

    leaving = asyncio.create_task(caller.wait())
    leaving.add_done_callback(left)
    try:
        while failure is None:
            try:
                async with asyncio.timeout_at(deadline) as limit:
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
        if caller.disconnected:  # whatever else ended the hold: nobody is there for this answer or for another model's
            failure = _StreamFailure(_HUNG_UP, "cancelled")
            response = Response(status_code=_HUNG_UP, background=response.background)
    except BaseException:
        limit = None  # a time limit that has ended cannot be moved; ``left`` may still be on its way
        await pump.close()
        if response.background is not None:
            await response.background()
        raise
    finally:
        limit = None
        leaving.cancel()
        await caller.aclose()  # before the response is sent: from there the server alone reads what the caller does
    if failure is not None:
        await pump.close()
    if not isinstance(response, StreamingResponse):
        return response, failure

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


def _request_ids(response: Response, opened: Sequence[str]) -> list[str]:
    """The request a step was: the receipt it opened here, or the one its answer names after the gateway's own hop."""
    named = response.headers.get(_REQUEST_ID_HEADER)
    return list(opened) or ([named] if named else [])


async def _file_tries(tries: Sequence[str], answer_id: str) -> None:
    """Keep the tries that did not answer with the request that did, so one question counts as one request.

    It runs beside the answer and never holds it up. A try whose stream is still being closed is looked at again.
    """
    try:
        for wait in _FILE_AFTER_SECONDS:
            await asyncio.sleep(wait)
            if not await asyncio.to_thread(receipt_store.file_under, tries, answer_id):
                return
    except Exception:  # noqa: BLE001 - only how the tries are listed depends on it
        _LOG.warning("the tries before an answer could not be filed with it", exc_info=True)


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


@dataclass(frozen=True)
class _Place:
    """Where a conversation is: the step that answered it last, when, and how long the conversation was."""

    number: int
    step: ModelStep
    at: float
    length: int


def _conversation(body: Mapping[str, Any]) -> list[Any]:
    for field in ("messages", "input"):
        if isinstance(body.get(field), list):
            return body[field]
    return []


def _is_new_message(items: Sequence[Any]) -> bool:
    """Whether the person (not a tool) spoke last: a turn begins, so nothing is half-done by the last model."""
    last = items[-1] if items else None
    if not isinstance(last, Mapping) or last.get("role") != "user":
        return False
    content = last.get("content")  # the Messages API returns tool results in a user message
    return not (isinstance(content, list) and any(
        isinstance(part, Mapping) and part.get("type") == "tool_result" for part in content))


class Places:
    """Which step each conversation is with, in memory only.

    A plan reads text it has in its prompt cache for about a tenth of its share of the plan, so moving a long
    conversation to another model, and back, reads all of it at the full share each time. A conversation therefore stays
    with the step that answered it while the cache can be warm. It starts at the first step again after the step's
    ``cache_life_seconds`` (``STAY_SECONDS`` where it has none) without a request, or when the app has shortened it (its cache is gone then too). A step that costs nothing, a local
    model, gets the conversation back sooner: at the person's next message, once nobody has seen it fail for
    ``REST_SECONDS``, so an engine that comes and goes does not pull conversations back and forth."""

    STAY_SECONDS = 3600.0  # default when the step has no declared cache life
    REST_SECONDS = 600.0
    _LIMIT = 4096

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._places: OrderedDict[str, _Place] = OrderedDict()
        self._failed: dict[str, float] = {}

    @staticmethod
    def key(name: str, caller: str, body: Mapping[str, Any]) -> str | None:
        """One conversation of one caller: the app's own cache key, else its start up to the first user message."""
        items = _conversation(body)
        if not items:
            return None
        own = body.get("prompt_cache_key")
        if isinstance(own, str) and own:
            start: list[Any] = [own]
        else:
            first = next((at for at, item in enumerate(items) if isinstance(item, Mapping) and item.get("role") == "user"), 0)
            start = [body.get("system"), body.get("instructions"), items[:first + 1]]
        return hashlib.sha256(json.dumps([name, caller, start], sort_keys=True).encode("utf-8")).hexdigest()

    def order(self, key: str | None, body: Mapping[str, Any], steps: Sequence[ModelStep], free: Free) -> tuple[list[int], bool]:
        """The step numbers to ask, in order, and whether the first of them must finish a turn it began."""
        usual = list(range(1, len(steps) + 1))
        place = self._places.get(key) if key is not None else None
        items, now = _conversation(body), self._clock()
        if (place is None or place.step not in steps[place.number - 1:place.number]
                or len(items) * 2 < place.length):
            return usual, False
        new_message = _is_new_message(items)
        # A step's own cache life ends its stay between turns. Inside a turn, only the model that began it goes on.
        life = place.step.cache_life_seconds
        if life is None or not new_message:
            life = max(life or 0, self.STAY_SECONDS)
        if now - place.at >= life:
            return usual, False
        start = place.number
        if new_message:
            start = next((number for number in usual[:place.number - 1] if free(steps[number - 1].model)
                          and now - self._failed.get(steps[number - 1].model, -self.REST_SECONDS) >= self.REST_SECONDS), start)
        return [start, *(number for number in usual if number != start)], not new_message

    def now(self) -> float:
        return self._clock()

    def answered(self, key: str | None, body: Mapping[str, Any], number: int, step: ModelStep, asked_at: float) -> None:
        length, known = len(_conversation(body)), self._places.get(key) if key is not None else None
        # A slow older request must not take the place of a longer one that was answered while it ran.
        if key is None or (known is not None and known.length > length and known.at >= asked_at):
            return
        self._places[key] = _Place(number, step, self._clock(), length)
        self._places.move_to_end(key)
        while len(self._places) > self._LIMIT:
            self._places.popitem(last=False)

    def failed(self, model: str) -> None:
        self._failed[model] = self._clock()

    def clear(self) -> None:
        self._places.clear()
        self._failed.clear()


PLACES = Places()


async def answer(request: Request, body: Mapping[str, Any], steps: Sequence[ModelStep], handler: Handler, *,
                 responses: bool, plan_use: PlanUse, refuse: Refuse, free: Free, caller: str = "") -> Response:
    """The first answer of ``steps``, or the first step's refusal with the shortest wait any step named."""
    name = str(body.get("model"))
    bound = carries_route_state(body)  # only the model that kept it can continue it
    place = PLACES.key(name, caller, body)
    asked_at = PLACES.now()
    order, mid_turn = PLACES.order(place, body, steps, free)
    trail = _Trail(steps, order)
    failed: list[tuple[int, Response, _StreamFailure]] = []
    asked: dict[Response, list[str]] = {}
    served: Response | None = None
    try:
        for number in order:
            step = steps[number - 1]
            if step.max_plan_use_percent is not None and not bound and not (mid_turn and number == order[0]):
                used = await plan_use(step.model)
                if used is not None and used >= step.max_plan_use_percent:
                    trail.add(number, "plan_use_limit")
                    continue
            token = _attempt.set(Attempt(name, step.model, number, len(steps), step.reasoning_effort, trail.full()))
            opened: list[str] = []
            listening = _opened.set(opened)
            try:
                attempt = _step_request(request, step_body(body, step, responses=responses))
                last = bound or number == order[-1]
                response, failure = await _asked(handler, attempt, None if last else step.move_on_after_seconds, bound=bound)
            finally:
                _opened.reset(listening)
                _attempt.reset(token)
            asked[response] = _request_ids(response, opened)
            # After a model that knew the conversation, a refusal of the first model is about that model, not the request.
            if failure is None or bound or not moves_on(failure.status, failure.code, first=number == 1 == order[0]):
                served = response
                _keep_state(request, attempt)
                response.headers[MODEL_HEADER] = step.model
                if failure is None:
                    PLACES.answered(place, body, number, step, asked_at)
                break
            if moves_on(failure.status, failure.code, first=True):
                PLACES.failed(step.model)  # it is the model that is away, not this request that does not fit it
            trail.add(number, failure.code, hidden=failure.status in {401, 403})
            if not failed or number < failed[0][0]:
                _keep_state(request, attempt)
            failed.append((number, response, failure))
            failed.sort(key=lambda item: item[0])
        if served is None and failed:
            _, first, failure = failed[0]
            served = first if failure.told else refuse(failure.status, failure.code, "The model stopped before it gave an answer.")
            wait = _retry_after([response for _, response, _ in failed])
            if wait is not None and served.status_code >= 400:
                served.headers["retry-after"] = wait
    finally:
        for _, response, _ in failed:
            if response is not served:
                await _drop(response)
        # When no model answered, the question is the first model's request.
        counted = served if served in asked else failed[0][1] if failed else None
        tries = [item for response, ids in asked.items() if response is not counted for item in ids]
        if counted is not None and tries and asked[counted]:
            task = asyncio.create_task(_file_tries(tries, asked[counted][0]))
            _filing.add(task)
            task.add_done_callback(_filing.discard)
    if served is None:
        return refuse(429, "plan_use_limit", "Every model behind this name has used the share of its plan its owner allows.")
    if trail:
        served.headers[FALLBACK_HEADER] = ", ".join(trail.public())
    return served


class _Trail:
    """Why each step that did not answer was left, as ``model->next (reason)``. A step that was not asked because the
    conversation is with a later one says ``conversation_kept``."""

    def __init__(self, steps: Sequence[ModelStep], order: Sequence[int]) -> None:
        self._steps, self._order = steps, list(order)
        self._left: list[tuple[int, int | None, str]] = [(1, order[0], "conversation_kept")] if order[0] != 1 else []
        self._hidden: set[int] = set()

    def __len__(self) -> int:
        return len(self._left)

    def add(self, number: int, reason: str, *, hidden: bool = False) -> None:
        after = self._order[self._order.index(number) + 1:]
        self._left.append((number, after[0] if after else None, reason))
        if hidden:
            self._hidden.add(number)

    def full(self) -> tuple[str, ...]:
        """For the receipt."""
        return self._lines(frozenset())

    def public(self) -> tuple[str, ...]:
        """For the caller: a model its access plan does not reach is not named."""
        return self._lines(self._hidden)

    def _lines(self, hidden: Collection[int]) -> tuple[str, ...]:
        def label(number: int | None) -> str:
            return "none" if number is None else "another model" if number in hidden else self._steps[number - 1].model
        return tuple(f"{label(number)}->{label(after)} ({reason})" for number, after, reason in self._left)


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

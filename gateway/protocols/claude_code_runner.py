"""The ``claude-code-runner`` request protocol: answer a chat turn by running the unmodified Claude Code binary.

Each HTTP request drives one model segment under the connection's config home. The binary alone reads its sign-in.
Built-in tools, project settings and slash commands remain off. With caller tools, a private loopback MCP server parks
the binary until the caller supplies results on a subsequent request. Without caller tools, the original lockdown is
unchanged. The init event must confirm exactly the configured tools and server and no API key (fail closed).

The output is turned into Responses events, so the shared Responses reply decoder serves /v1/responses as is and
translates it for /v1/chat/completions (and, through that, /v1/messages). Plan errors the binary reports become the
kind's named refusals (its ``errors`` table).

Conversations and the plan's prompt cache: the binary keeps each conversation as a session in its config home. After a
turn, the gateway remembers which session holds the whole conversation so far (keyed by connection generation, caller,
model, system prompt, tools and the exact turns). A parked run that ends early is remembered too, up to the last tool
results it read (``--resume-session-at``). A later request that repeats that conversation and goes on resumes a copy
of that session (``--resume <old> --fork-session --session-id <new>``) and sends only the new turns, so the binary
sends the same prefix as before and the plan's prompt cache is read. New turns that are not only the user's
(another model answered since, or a parked run was lost) go in as a transcript. The old session is never changed, so a
retry or two requests at once are safe. Any other request starts a new session; earlier turns, when there are any, go
into its first message as a transcript. The memory is in-process and bounded; after a restart a conversation's next
turn starts a new session.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import secrets
import signal
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TYPE_CHECKING

import jsonschema
from PIL import Image
from referencing import Registry

from gateway.protocols import responses_plan, mcp_park
from gateway.provider_protocols import REQUEST_PROTOCOLS, DiscoveryError, RequestError
from gateway import client_errors, plan_schemas, transport_budgets
from gateway.reasoning_efforts import capped_effort
from gateway.subscription_kinds import Refusal, SubscriptionKind, epoch_of, usage_percent, usage_reset_at

if TYPE_CHECKING:
    from gateway.provider_connections import Credential

# Print mode, stream-json both ways, partial text events; then everything that could reach the host turned off.
# Checked against Claude Code 2.1.329 (`claude --help`).
_PRINT_FLAGS = ("-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose")
_LOCKDOWN_FLAGS = ("--tools", "", "--disallowedTools", "*", "--strict-mcp-config", "--setting-sources", "",
                   "--disable-slash-commands", "--permission-mode", "dontAsk", "--permission-prompts", "none",
                   "--no-chrome")
_CHAT_FIELDS = frozenset({"model", "messages", "stream", "stream_options", "reasoning_effort", "n", "tools",
                          "tool_choice", "response_format", "parallel_tool_calls", "prompt_cache_key"})
_RESPONSES_FIELDS = frozenset({"model", "input", "instructions", "stream", "reasoning", "tools", "tool_choice", "text", "parallel_tool_calls", "store", "include", "prompt_cache_key"})
_LEAST_EFFORTS = ("minimal", "none")
# Line limit, kill grace, exit wait, discovery timeout and park TTL: the kind's runner section, else registry/transport_budgets.yml.
def _usage_snapshot(raw: Any, *, now: int, mappings: list[dict]) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    windows = []
    for spec in mappings:
        window = raw.get(spec["key"])
        if not isinstance(window, Mapping):
            continue
        utilization, reset = window.get(spec["used_field"]), window.get(spec["reset_field"])
        if type(utilization) not in (int, float) or type(reset) is not int:
            continue
        used = usage_percent(utilization * spec["scale"])
        resets_at = usage_reset_at(reset, now=now)
        if used is not None and resets_at is not None:
            windows.append({"used_percent": used, "window_minutes": spec["window_minutes"], "resets_at": resets_at,
                            "id": spec["id"], "scope": spec["scope"], "source": "runner", "captured_at": now,
                            **({"models": spec["models"]} if spec.get("models") else {})})
    return {"captured_at": now, "windows": windows} if windows else None


def _at(raw: Any, path: list[str]) -> Any:
    for key in path:
        raw = raw.get(key) if isinstance(raw, Mapping) else None
    return raw


def _usage_reading(answer: Any, *, now: int, spec: Mapping[str, Any]) -> dict[str, Any] | None:
    """The binary's answer to ``runner.usage_read`` in the shape a run's own usage event is kept in."""
    limits = _at(answer, spec["at"])
    if not isinstance(limits, Mapping):
        return None
    named = [(row["key"], row, row.get("models"), limits.get(row["key"])) for row in spec["windows"]]
    per_model = spec["model_windows"]
    rows = limits.get(per_model["key"])
    for raw in rows if isinstance(rows, list) else []:
        name = raw.get(per_model["name_field"]) if isinstance(raw, Mapping) else None
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") if isinstance(name, str) else ""
        if 0 < len(slug) <= 40:
            named.append((f"{per_model['id']}_{slug}", per_model, name.strip(), raw))
    windows: dict[str, dict[str, Any]] = {}
    for identity, row, models, raw in named:
        used = raw.get(spec["used_field"]) if isinstance(raw, Mapping) else None
        used = usage_percent(used) if type(used) in (int, float) else None
        if used is not None:
            windows.setdefault(identity, {
                "used_percent": used, "window_minutes": row["window_minutes"],
                "resets_at": usage_reset_at(epoch_of(raw.get(spec["reset_field"])), now=now),
                "id": identity, "scope": row["scope"], "source": "runner", "captured_at": now,
                **({"models": models} if models else {})})
    return {"captured_at": now, "complete": True, "windows": list(windows.values())} if windows else None


def _check_usage_read(spec: Any, *, source: Any) -> None:
    def words(*values: Any) -> bool:
        return all(isinstance(value, str) and value for value in values)

    def window(row: Any, names: set[str]) -> bool:
        return (isinstance(row, Mapping) and set(row) - {"models"} == names | {"key", "scope", "window_minutes"}
                and words(*(value for key, value in row.items() if key != "window_minutes"))
                and type(row["window_minutes"]) is int and 1 <= row["window_minutes"] <= 527040)

    fields = {"request", "every_seconds", "at", "used_field", "reset_field", "windows", "model_windows"}
    if (not isinstance(spec, Mapping) or set(spec) - {"env"} != fields
            or not isinstance(spec.get("env", {}), Mapping)
            or not all(isinstance(item, str) for pair in spec.get("env", {}).items() for item in pair)
            or not isinstance(spec["request"], Mapping) or not words(spec["request"].get("subtype"))
            or type(spec["every_seconds"]) is not int or spec["every_seconds"] < 60
            or not isinstance(spec["at"], list) or not spec["at"] or not words(*spec["at"])
            or not words(spec["used_field"], spec["reset_field"])
            or not isinstance(spec["windows"], list) or not all(window(row, set()) for row in spec["windows"])
            or not window(spec["model_windows"], {"id", "name_field"})):
        raise ValueError(f"{source}: invalid runner.usage_read")


# ------------------------------------------------------------------------------------------- request checks

def _utf8(text: str, *, param: str) -> str:
    """The binary reads UTF-8 JSON on stdin: a lone surrogate is the caller's bad input, not a gateway error."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise RequestError("plan_unsupported_content", "The text holds an invalid character (a lone surrogate).",
                           param=param) from None
    return text


# A user message with pictures is a turn of this role: its parts, in order, as JSON. One with only text is a "user" turn.
_USER_PARTS = "user-parts"
_USER_ROLES = ("user", _USER_PARTS)
_PICTURE_PARTS = ("image_url", "input_image")
_FILE_PARTS = ("file", "input_file")
_PDF = re.compile(r"data:application/pdf(?:;[^,;]*)*;base64,([A-Za-z0-9+/=\s]+)", re.IGNORECASE)


def _refused_part(part: Any, *, param: str, why: str = "is not supported here for this plan model") -> RequestError:
    """Chat clients look for "image_url is not supported": they then leave the picture out and ask again."""
    kind = part.get("type") if isinstance(part, Mapping) else None
    if kind in _PICTURE_PARTS:
        return RequestError("plan_unsupported_content", f"image_url is not supported: this picture {why}.", param=param)
    return RequestError("plan_unsupported_content", f"{kind or 'This part'} is not supported for this plan model.", param=param)


def _user_turn(content: Any, *, param: str) -> tuple[str, str]:
    if not isinstance(content, list) or not any(
            isinstance(part, Mapping) and part.get("type") in (*_PICTURE_PARTS, *_FILE_PARTS) for part in content):
        return "user", _text(content, param=param)
    parts: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, Mapping) and part.get("type") in _PICTURE_PARTS:
            address = _image_address(part.get("image_url"))
            if not isinstance(address, str) or not (address.strip().lower().startswith("data:") or
                                                    responses_plan.web_address(address.strip())):
                raise _refused_part(part, param=param, why="needs a data URL or an HTTP or HTTPS address")
            parts.append({"type": "image_url", "image_url": {"url": _utf8(address.strip(), param=param)}})
        elif isinstance(part, Mapping) and part.get("type") in _FILE_PARTS:
            file = part.get("file") if part["type"] == "file" else part
            if isinstance(file, Mapping) and file.get("file_url") is not None:
                responses_plan.check_media_address(file["file_url"], "file_url")
                parts.append({"type": "file", "file": {"file_url": _utf8(file["file_url"], param=param)}})
                continue
            data = file.get("file_data") if isinstance(file, Mapping) else None
            if not isinstance(data, str) or not _PDF.fullmatch(data.strip()):
                raise RequestError("plan_unsupported_content", "A file must be a PDF, sent as a data URL in file_data.",
                                   param=param)
            parts.append({"type": "file", "file": {"file_data": data.strip()}})
        else:
            parts.append({"type": "text", "text": _text([part], param=param)})
    return _USER_PARTS, json.dumps(parts, sort_keys=True)


def _text(content: Any, *, param: str) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return _utf8(content, param=param)
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, Mapping) and part.get("type") in ("text", "input_text", "output_text") \
                    and isinstance(part.get("text"), str):
                parts.append(_utf8(part["text"], param=param))
            else:
                raise _refused_part(part, param=param)
        return "".join(parts)
    raise RequestError("plan_unsupported_content", "Message content must be text.", param=param)


def _named_tool(choice: Any, *, responses: bool) -> str | None:
    if isinstance(choice, Mapping) and choice.get("type") == "function":
        target = choice if responses else choice.get("function")
        if isinstance(target, Mapping) and isinstance(target.get("name"), str):
            return target["name"]
    return None


def _tools(body: Mapping[str, Any], *, responses: bool = False) -> list[dict]:
    choice = body.get("tool_choice")
    if body.get("parallel_tool_calls") is False:
        raise RequestError("plan_parallel_tools_required", "Parallel tool calls must be enabled.", param="parallel_tool_calls")
    tools = body.get("tools") or []
    if not isinstance(tools, list):
        raise RequestError("plan_tool_type_unsupported", "Tools must be function tools.", param="tools")
    out = []
    for tool in tools:
        if not isinstance(tool, Mapping) or tool.get("type") != "function":
            raise RequestError("plan_tool_type_unsupported", "Only function tools are supported.", param="tools")
        function = {k: v for k, v in tool.items() if k != "type"} if responses else tool.get("function")
        if not isinstance(function, Mapping) or not isinstance(function.get("name"), str) or not function["name"]:
            raise RequestError("plan_tool_type_unsupported", "A function needs a name.", param="tools")
        out.append({"type": "function", "function": dict(function)})
    if choice in (None, "auto", "none"):
        return [] if choice == "none" else out
    if choice == "required" and out:
        return out
    name = _named_tool(choice, responses=responses)
    if name and sum(tool["function"]["name"] == name for tool in out) == 1:
        return out
    code = "plan_tool_choice_unsupported"
    raise RequestError(code, client_errors.CODE_REASONS[code], param="tool_choice")


def _strict_validators(tools: list[dict]) -> dict:
    """The client offers inputSchema, but only the gateway sees the arguments before an app can run them."""
    functions = [tool["function"] for tool in tools]
    validators = {}
    for function in functions:
        if function.get("strict") is not True:
            continue
        name, schema = function["name"], function.get("parameters")
        try:
            if not isinstance(schema, Mapping) or sum(f["name"] == name for f in functions) != 1:
                raise ValueError
            validator = jsonschema.validators.validator_for(schema)
            validator.check_schema(schema)
            # An empty registry resolves in-document references and never retrieves another document.
            validators[name] = validator(schema, registry=Registry())
        except Exception:  # caller-controlled schema depth, dialect and types
            code = "plan_strict_tools_unsupported"
            raise RequestError(code, client_errors.CODE_REASONS[code], param="tools") from None
    return validators


# The binary answers through a tool of this name when it gets a schema; its result event then holds the JSON as text.
_SCHEMA_TOOL = "StructuredOutput"
_MAX_SCHEMA_BYTES = 100_000  # it travels as one command-line value, which Linux ends at 128 KiB


def _validate_answer(text: Any, encoded_schema: str, strict: bool) -> None:
    answer = json.loads(text, parse_constant=responses_plan._reject_non_json_constant)
    if strict:
        schema = json.loads(encoded_schema)
        plan_schemas.validate(jsonschema.validators.validator_for(schema)(schema, registry=Registry()), answer)


def _answer_schema(fmt: Any, *, param: str) -> tuple[str | None, bool]:
    """The schema to send to the client and whether the caller requires an exact match."""
    kind = fmt.get("type") if isinstance(fmt, Mapping) else None
    if fmt is None or kind == "text":
        return None, False
    if kind == "json_object":
        return '{"type":"object"}', False
    held = fmt.get("json_schema", fmt) if kind == "json_schema" else None
    schema = held.get("schema") if isinstance(held, Mapping) else None
    if not isinstance(schema, Mapping):
        raise RequestError("plan_unsupported_parameter", "The answer format must be text, json_object or json_schema with a "
                           "schema.", param=param)
    try:
        jsonschema.validators.validator_for(schema).check_schema(schema)
        text = json.dumps(schema, sort_keys=True, separators=(",", ":"))
    except Exception as problem:  # noqa: BLE001 - a caller's schema: its checker also fails on odd types and deep nesting
        why = f": {problem.message[:200]}" if isinstance(problem, jsonschema.SchemaError) else "."
        raise RequestError("plan_unsupported_parameter", f"The schema is not a valid JSON Schema{why}", param=param) from None
    if len(text) > _MAX_SCHEMA_BYTES:
        raise RequestError("plan_unsupported_parameter", f"The schema is longer than {_MAX_SCHEMA_BYTES} characters.",
                           param=param)
    return text, held.get("strict") is True


def _call_turn(call_id, name, arguments):
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            pass
    return ("call", json.dumps([call_id, name, arguments], sort_keys=True, separators=(",", ":")))


def _unknown_fields(body: Mapping[str, Any], allowed: frozenset[str]) -> None:
    for key in body:
        if key not in allowed:
            raise RequestError("plan_unsupported_parameter", f"{key} is not supported for this plan model.", param=key)


def _add_turn(turns: list[tuple[str, str]], system: list[str], role: Any, content: Any, *, param: str) -> None:
    if role in ("system", "developer"):
        text = _text(content, param=param)
        if text:
            system.append(text)
    elif role == "user":
        turns.append(_user_turn(content, param=param))
    elif role == "assistant":
        turns.append((role, _text(content, param=param)))
    else:
        raise RequestError("plan_unsupported_content", f"The role {role!r} is not supported for this plan model.", param=param)


def _chat_payload(body: Mapping[str, Any]) -> dict[str, Any]:
    _unknown_fields(body, _CHAT_FIELDS)
    tools = _tools(body)
    if body.get("n") not in (None, 1):
        raise RequestError("plan_unsupported_parameter", "n must be 1 for this plan model.", param="n")
    schema, strict_answer = _answer_schema(body.get("response_format"), param="response_format")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise RequestError("plan_input_required", "messages must be a non-empty list.", param="messages")
    turns: list[tuple[str, str]] = []
    system: list[str] = []
    for message in messages:
        if not isinstance(message, Mapping):
            raise RequestError("plan_input_required", "Each message must be an object.", param="messages")
        if message.get("role") == "tool":
            turns.append(("result", json.dumps([message.get("tool_call_id"), message.get("content")], sort_keys=True)))
            continue
        if message.get("content") or not message.get("tool_calls"):
            _add_turn(turns, system, message.get("role"), message.get("content"), param="messages")
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            turns.append(_call_turn(call.get("id"), function.get("name"), function.get("arguments")))
    effort = body.get("reasoning_effort")
    return {"system": "\n\n".join(system), "turns": turns, "effort": effort if isinstance(effort, str) and effort else None, "tools": tools, "affinity": body.get("prompt_cache_key"),
            "schema": schema, "strict_answer": strict_answer}


def _responses_payload(body: Mapping[str, Any]) -> dict[str, Any]:
    _unknown_fields(body, _RESPONSES_FIELDS)
    tools = _tools(body, responses=True)
    if body.get("store") not in (None, False):
        raise RequestError("plan_store_unsupported", "Only store:false is supported.", param="store")
    if body.get("include") and body["include"] != ["reasoning.encrypted_content"]:
        raise RequestError("plan_include_unsupported", "Only reasoning.encrypted_content may be included.", param="include")
    text = body.get("text")
    if text is not None and (not isinstance(text, Mapping) or set(text) - {"format"}):
        raise RequestError("plan_unsupported_parameter", "Only text.format is supported for this plan model.", param="text")
    schema, strict_answer = _answer_schema((text or {}).get("format"), param="text")
    system: list[str] = []
    instructions = body.get("instructions")
    if instructions is not None:
        if not isinstance(instructions, str):
            raise RequestError("plan_input_required", "instructions must be text.", param="instructions")
        if instructions:
            system.append(_utf8(instructions, param="instructions"))
    items = body.get("input")
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    if not isinstance(items, list) or not items:
        raise RequestError("plan_input_required", "input must be text or a non-empty list of messages.", param="input")
    turns: list[tuple[str, str]] = []
    for item in items:
        if isinstance(item, Mapping) and item.get("type") == "function_call":
            turns.append(_call_turn(item.get("call_id"), item.get("name"), item.get("arguments")))
            continue
        if isinstance(item, Mapping) and item.get("type") == "function_call_output":
            turns.append(("result", json.dumps([item.get("call_id"), item.get("output")], sort_keys=True)))
            continue
        if not isinstance(item, Mapping) or item.get("type", "message") != "message" or "role" not in item:
            kind = item.get("type") if isinstance(item, Mapping) else None
            raise RequestError("plan_unsupported_content", f"Only messages are supported for this plan model, not {kind or 'this item'}.",
                               param="input")
        _add_turn(turns, system, item.get("role"), item.get("content"), param="input")
    reasoning = body.get("reasoning")
    if reasoning is not None and not isinstance(reasoning, Mapping):
        raise RequestError("plan_unsupported_reasoning_effort", "reasoning must be an object.", param="reasoning")
    effort = (reasoning or {}).get("effort")
    return {"system": "\n\n".join(system), "turns": turns, "effort": effort if isinstance(effort, str) and effort else None, "tools": tools, "affinity": body.get("prompt_cache_key"),
            "schema": schema, "strict_answer": strict_answer}


def _check_turns(turns: list[tuple[str, str]], param: str) -> None:
    if not turns or turns[-1][0] not in (*_USER_ROLES, "result"):
        raise RequestError("plan_input_required", "The conversation must end with a user message.", param=param)
    if turns[-1][0] == _USER_PARTS:
        # The message to answer now: its caller hears about a picture that cannot be sent. In an older one it is a mark,
        # and so is one that proves to be cut off when every pixel is read.
        pictures = [part for part in _user_fragments(turns[-1][1]) if isinstance(part, tuple)]
        part = {"type": "image_url"}
        if any(block is None and name.startswith("file") for name, block in pictures):
            raise RequestError("plan_unsupported_content", "The file is not a PDF.", param=param)
        if any(block is None for _, block in pictures):
            raise _refused_part(part, param=param, why="is not a JPEG, PNG, GIF or WebP file of at most "
                                f"{_MAX_ONE_IMAGE_BYTES // 1024 ** 2} MB and {_MAX_REPLAY_IMAGE_SIDE} pixels a side")
        if len(pictures) > _MAX_SENT_PICTURES or sum(map(_picture_size, pictures)) > _MAX_SENT_IMAGE_BYTES:
            raise _refused_part(part, param=param, why=f"is one too many: a message holds at most {_MAX_SENT_PICTURES} "
                                f"pictures or files and {_MAX_SENT_IMAGE_BYTES // 1024 ** 2} MB of them")


# ------------------------------------------------------------------------------------- conversation memory

def _delete_session_file(home: Path, session_id: str) -> None:
    """Delete the file the binary wrote for a session: ``<config home>/projects/<project>/<session id>.jsonl``.

    The id is the gateway's own UUID, so it cannot hold a path part. A file is deleted only when its folder, with
    links followed, lies inside the config home's own ``projects`` directory; a link there is removed itself, never
    its target. Anything else is left alone."""
    try:
        name = f"{uuid.UUID(session_id)}.jsonl"
        root = (home / "projects").resolve()
        for folder in root.iterdir():
            path = folder / name
            if folder.resolve().parent == root and folder.is_dir() and (path.is_symlink() or path.is_file()):
                path.unlink()
    except (ValueError, OSError):
        pass


def _delete_stale_session_files(home: Path, workdir: Path, ttl: float) -> None:
    """Delete the session files an earlier gateway process left: the book is in memory, so a restart forgets them.

    Only the binary's folder for the gateway's own working directory is read, and only files named by a UUID that were
    last written more than two lifetimes ago. That folder is one gateway's own: its name holds the state directory, and
    one gateway runs on a state directory at a time."""
    folder = home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(workdir))
    try:
        paths = [] if folder.is_symlink() or folder.parent.is_symlink() else list(folder.glob("*.jsonl"))
    except OSError:
        return
    for path in paths:
        with contextlib.suppress(ValueError, OSError):
            uuid.UUID(path.stem)
            if time.time() - path.lstat().st_mtime > 2 * ttl:
                path.unlink()


class _SessionBook:
    """Conversation digest -> the session that holds exactly that conversation. Bounded, expiring, in-process.

    A session that leaves the book (expired, dropped, replaced, pushed out, cleared) loses its file in its config home,
    so a conversation's transcript stays on disk no longer than the session can be resumed."""

    def __init__(self, limit: int = transport_budgets.section("plan_runner")["session_limit"]) -> None:
        self._entries: OrderedDict[str, tuple[str, float, Path | None, str | None]] = OrderedDict()
        self._limit = limit

    def _forget(self, entry: tuple[str, float, Path | None, str | None]) -> None:
        if entry[2] is not None:
            _delete_session_file(entry[2], entry[0])

    def find(self, key: str, now: float) -> str | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry[1] < now:
            self.drop(key)
            return None
        self._entries.move_to_end(key)
        return entry[0]

    def last_message(self, key: str) -> str | None:
        """The message the conversation ends at, when its session holds more than the conversation."""
        entry = self._entries.get(key)
        return entry[3] if entry else None

    def put(self, key: str, session_id: str, now: float, ttl: float, home: Path | None = None,
            last_message: str | None = None) -> None:
        if ttl <= 0:
            if home is not None:
                _delete_session_file(home, session_id)
            return
        self.sweep(now)
        previous = self._entries.pop(key, None)
        if previous is not None and previous[0] != session_id:
            self._forget(previous)
        self._entries[key] = (session_id, now + ttl, home, last_message)
        self._entries.move_to_end(key)
        while len(self._entries) > self._limit:
            self._forget(self._entries.popitem(last=False)[1])

    def holds(self, session_id: str) -> bool:
        return any(entry[0] == session_id for entry in self._entries.values())

    def sweep(self, now: float) -> None:
        for key in [key for key, entry in self._entries.items() if entry[1] < now]:
            self.drop(key)

    def drop(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._forget(entry)

    def clear(self) -> None:
        for entry in self._entries.values():
            self._forget(entry)
        self._entries.clear()


def _conversation_keys(scope: list[Any], turns: list[tuple[str, str]]) -> list[str]:
    """The key of the conversation after each number of turns, 0 to all of them, in one pass."""
    def digest(*parts: Any) -> str:
        return hashlib.sha256(json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogatepass")).hexdigest()
    keys = [digest(scope)]
    for role, text in turns:
        keys.append(digest(keys[-1], role, text.strip()))
    return keys


def _conversation_key(scope: list[Any], turns: list[tuple[str, str]]) -> str:
    return _conversation_keys(scope, turns)[-1]


# A resumed transcript has at most one text block between images. Eight replayed pictures
# leave at most 17 blocks, below the plan cache's 20-block lookback. Bound encoded image
# bytes conservatively by the existing loopback body budget, not the stdout line limit.
_MAX_REPLAY_PICTURES = 8
# How many are read to find those eight: a broken picture costs as much to read as a good one.
_MAX_PICTURES_READ = 16
_MAX_REPLAY_IMAGE_BYTES = mcp_park.MAX_BODY_BYTES
# One picture that the model service refuses fails the whole chat, so only a picture that it reads is sent again as one:
# a whole file in one of its four formats, at most 8,000 pixels a side (its documented limit, 2026-12-25) and 5 MiB of
# base64 (it takes 10 MB). The bound on all pixels is ours: reading a picture needs three to four bytes for each.
_READ_FORMATS = ("JPEG", "PNG", "GIF", "WEBP")
_REPLAY_IMAGE_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp",
                       "MPO": "image/jpeg"}  # a JPEG file with more pictures behind the first one, as phones write it
_PICTURE_BLOCK = "image"  # the content block that the service reads as a picture
_MAX_ONE_REPLAY_IMAGE_BYTES = 5 * 1024 * 1024
# What a person sends now may be larger than what is sent again: the service takes 10 MB for one picture and 32 MB for a
# request, and more than 20 pictures only when each is small.
_MAX_ONE_IMAGE_BYTES = 9 * 1024 * 1024
_MAX_SENT_PICTURES = 20
_MAX_SENT_IMAGE_BYTES = 20 * 1024 * 1024
_MAX_REPLAY_IMAGE_SIDE = 8000
_MAX_REPLAY_IMAGE_PIXELS = 25_000_000
# The service names the picture when a picture is what it refuses. A chat that is too long is refused with the same code.
_REFUSED_PICTURE = re.compile(r"\bimages?\b", re.IGNORECASE)
# The service cannot open the address of a picture. An address can die later, while a session still holds it.
_DEAD_ADDRESS = re.compile(r"\bunable to download\b", re.IGNORECASE)
_TOO_LONG = re.compile(r"\btoo (?:long|large|many)\b", re.IGNORECASE)


def _image_address(value: Any) -> Any:
    """The address of an ``input_image``: its ``image_url`` is the text itself, or an object that holds it."""
    return value.get("url") if isinstance(value, Mapping) else value


def _open_picture(data: str) -> Image.Image | None:
    """The picture in this base64 text with only its header read, or None for what cannot be sent again."""
    try:
        picture = Image.open(io.BytesIO(base64.b64decode(data, validate=True)), formats=_READ_FORMATS)
    except Exception:  # noqa: BLE001 - these are a caller's bytes: whatever the reader makes of them, they are no picture
        return None
    width, height = picture.size
    if max(width, height) > _MAX_REPLAY_IMAGE_SIDE or width * height > _MAX_REPLAY_IMAGE_PIXELS:
        return None
    return picture


def _is_whole_picture(block: dict[str, Any]) -> bool:
    """Read every pixel: a picture that was cut off has a good header. The service itself reads one at an address."""
    if block["source"]["type"] == "url" or block["type"] == "document":
        return True
    picture = _open_picture(block["source"]["data"])
    if picture is None:
        return False
    try:
        picture.load()
    except Exception:  # noqa: BLE001 - as above
        return False
    return True


def _replay_picture(part: dict[str, Any], most: int | None = None) -> dict[str, Any] | None:
    # Use precisely the parked-tool content conversion. Its lexical data-URL match is
    # not a base64 decoder: a broken payload must become a mark, not text on replay.
    image = mcp_park._result([part])["content"][0]
    if image["type"] != "image":
        return None
    data = "".join(image["data"].split())
    if not data or len(data) > (most or _MAX_ONE_REPLAY_IMAGE_BYTES):
        return None
    picture = _open_picture(data)
    if picture is None:
        return None
    # The type comes from the bytes: the service refuses a picture that is not what its label says.
    return {"type": _PICTURE_BLOCK, "source": {"type": "base64", "media_type": _REPLAY_IMAGE_TYPES[str(picture.format)], "data": data}}


def _pdf_block(file: Any) -> dict[str, Any] | None:
    if not isinstance(file, Mapping):
        return None
    if file.get("file_url") is not None:
        if responses_plan.web_address(file["file_url"]):
            return {"type": "document", "source": {"type": "url", "url": file["file_url"]}}
        return None
    url = file.get("file_data")
    if not isinstance(url, str) or len(url) > _MAX_SENT_IMAGE_BYTES + 128:
        return None
    match = _PDF.fullmatch(url.strip())
    if not match:
        return None
    data = "".join(match[1].split())
    try:
        if not base64.b64decode(data, validate=True).startswith(b"%PDF-"):
            return None
    except ValueError:
        return None
    return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}


def _result_block(part: Mapping, *, current: bool) -> dict[str, Any] | None:
    if part["type"] in _FILE_PARTS:
        return _pdf_block(part.get("file") if part["type"] == "file" else part)
    url = _image_address(part.get("image_url"))
    if responses_plan.web_address(url):
        return {"type": _PICTURE_BLOCK, "source": {"type": "url", "url": url}}
    limit = _MAX_ONE_IMAGE_BYTES if current else _MAX_ONE_REPLAY_IMAGE_BYTES
    if not isinstance(url, str) or len(url) > limit + 128:
        return None
    return _replay_picture({"type": "image_url", "image_url": {"url": url}}, limit)


def _prepare_results(payload: dict, results: list) -> None:
    """Keep the original turns for session matching. Replace only damaged attachments in the copy sent now."""
    remaining, count = _MAX_SENT_IMAGE_BYTES, 0
    for result in results:
        content = result[1]
        parts = content if isinstance(content, list) else [content]
        for index, part in enumerate(parts):
            if not isinstance(part, Mapping) or part.get("type") not in (*_FILE_PARTS, *_PICTURE_PARTS):
                continue
            payload["media_results"] = len(results)
            picture = part["type"] in _PICTURE_PARTS
            if picture:
                value = _image_address(part.get("image_url"))
                linked = isinstance(value, str) and not value.lower().startswith("data:")
                if linked:
                    responses_plan.check_media_address(value, "image_url")
            else:
                file = part.get("file") if part["type"] == "file" else part
                linked = isinstance(file, Mapping) and file.get("file_url") is not None
                if linked:
                    responses_plan.check_media_address(file["file_url"], "file_url")
                value = file.get("file_data") if isinstance(file, Mapping) else None
            if linked or not picture:
                # MCP results have no document or URL block.
                payload["rebuild_results"] = True
            size = 0 if linked or not isinstance(value, str) else len(value) - value.find(",") - 1
            too_many = count >= _MAX_SENT_PICTURES
            too_large = too_many or size > remaining or (picture and size > _MAX_ONE_IMAGE_BYTES)
            block = None if too_large else _result_block(part, current=True)
            if block is not None and _is_whole_picture(block):
                count += 1
                remaining -= size
                continue
            name = "picture" if picture else "PDF"
            reason = "too large to show" if too_large else "could not be read"
            if too_many:
                reason = "not shown: too many attachments"
            parts[index] = {"type": "text", "text": f"[{name} {reason}]"}
            result[1] = parts
            payload["shown_results"] = results


def _result_replay_fragments(text: str, *, current: bool = False) -> list[str | tuple[str, dict[str, Any] | None]]:
    """Keep the result JSON around typed pictures and PDF documents, in their original order."""
    try:
        call_id, content = json.loads(text)
    except (ValueError, TypeError):
        return [text]
    is_list = isinstance(content, list)
    parts = content if is_list else [content]
    fragments: list[str | tuple[str, dict[str, Any] | None]] = ["[" + json.dumps(call_id, sort_keys=True) + ", " + ("[" if is_list else "")]
    pictures = files = 0
    for i, part in enumerate(parts):
        if i:
            fragments.append(", ")
        if isinstance(part, dict) and part.get("type") in _PICTURE_PARTS:
            pictures += 1
            fragments.append((f"picture {pictures}", _result_block(part, current=current)))
        elif isinstance(part, dict) and part.get("type") in _FILE_PARTS:
            files += 1
            fragments.append((f"file {files}", _result_block(part, current=current)))
        else:
            fragments.append(json.dumps(part, sort_keys=True))
    fragments.append("]]" if is_list else "]")
    # Plain text and untyped data keep their original formatting.
    return fragments if pictures or files else [text]


def _user_fragments(text: str) -> list[str | tuple[str, dict[str, Any] | None]]:
    """The parts of a user message with pictures or files: its text, and each of them with its number."""
    fragments: list[str | tuple[str, dict[str, Any] | None]] = []
    pictures = files = 0
    for part in json.loads(text):
        if part["type"] == "text":
            if part["text"].strip():  # the service refuses an empty text beside a picture
                fragments.append(part["text"])
            continue
        if part["type"] == "file":
            files += 1
            fragments.append((f"file {files}", _pdf_block(part["file"])))
            continue
        pictures += 1
        address = part["image_url"]["url"]
        head, comma, data = address.partition(",")
        labels = head.lower().split(";")
        if comma and labels[-1] == "base64":  # "DATA:image/PNG;charset=utf-8;BASE64," is a picture too
            address = f"{labels[0]};base64,{data}"
            part = {**part, "image_url": {"url": address}}
        if responses_plan.web_address(address):
            fragments.append((f"picture {pictures}", {"type": _PICTURE_BLOCK, "source": {"type": "url", "url": address}}))
        else:
            fits = len(address) <= _MAX_ONE_IMAGE_BYTES + 128
            fragments.append((f"picture {pictures}", _replay_picture(part, _MAX_ONE_IMAGE_BYTES) if fits else None))
    return fragments


def _addresses(turns: list[tuple[str, str]]) -> dict[str, str]:
    """Only consulted after a download failure. Hash links so the refusal list holds no caller URLs."""
    addresses = {}
    for role, text in turns:
        if role not in (_USER_PARTS, "result"):
            continue
        content = json.loads(text) if role == _USER_PARTS else json.loads(text)[1]
        for part in content if isinstance(content, list) else [content]:
            if not isinstance(part, Mapping):
                continue
            if part.get("type") in _PICTURE_PARTS:
                field, value = "image_url", _image_address(part.get("image_url"))
            elif part.get("type") in _FILE_PARTS:
                file = part.get("file") if part["type"] == "file" else part
                field, value = "file_url", file.get("file_url") if isinstance(file, Mapping) else None
            else:
                continue
            if responses_plan.web_address(value):
                addresses[hashlib.sha256(value.encode()).hexdigest()] = field
    return addresses


def _picture_content(block: Mapping[str, Any]) -> str:
    return block["source"].get("data") or block["source"]["url"]


def _picture_size(fragment: tuple[str, dict[str, Any] | None]) -> int:
    return len(_picture_content(fragment[1])) if fragment[1] is not None else 0


def _picture_digest(block: Mapping[str, Any]) -> str:
    return hashlib.sha256(_picture_content(block).encode()).hexdigest()


class _RefusedPictures:
    """Conversation -> the pictures, by their content, that the model service refused in it. In this process only."""

    def __init__(self, conversations: int = 256, each: int = 64) -> None:
        self._entries: OrderedDict[str, OrderedDict[str, None]] = OrderedDict()
        self._conversations, self._each = conversations, each

    def add(self, conversation: str, digests: list[str]) -> None:
        known = self._entries.setdefault(conversation, OrderedDict())
        self._entries.move_to_end(conversation)
        for digest in digests:
            known[digest] = None
            known.move_to_end(digest)
        while len(known) > self._each:
            known.popitem(last=False)
        while len(self._entries) > self._conversations:
            self._entries.popitem(last=False)

    def of(self, conversation: str) -> frozenset[str]:
        known = self._entries.get(conversation)
        if known is not None:
            self._entries.move_to_end(conversation)
        return frozenset(known or ())

    def clear(self) -> None:
        self._entries.clear()


def _transcript_blocks(turns: list[tuple[str, str]], *, resumed: bool, pictures: bool = True, result_count: int = 0,
                       refused: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """Rebuild only unheld turns; text-only block boundaries stay unchanged for cache reuse. Without ``pictures`` each
    one is only its mark, and so is one whose content is in ``refused``. New user messages alone are sent as they are,
    with no heading and no mark beside a picture that is sent."""
    plain = all(role in _USER_ROLES for role, _ in turns)
    start = "The conversation went on" if resumed else "The conversation so far"
    ask = "Go on from the last result." if turns[-1][0] == "result" else "Answer the last user turn."
    groups: list[list[str | tuple[str, dict[str, Any] | None]]] = [[] if plain else [f"{start}, oldest turn first. {ask}"]]
    for index, (role, text) in enumerate(turns):
        fragments = (_result_replay_fragments(text, current=index >= len(turns) - result_count) if role == "result"
                     else _user_fragments(text) if role == _USER_PARTS
                     else [text])
        groups.append(fragments if plain else [f"[{'user' if role in _USER_ROLES else role}]\n", *fragments])
    # Keep the newest pictures which fit both budgets, without moving a picture away from its mark.
    selected: set[int] = set()
    broken: set[int] = set()
    read = 0
    # The message to answer now was checked against its own, wider limits: all of its pictures go.
    now = [part for part in groups[-1] if isinstance(part, tuple)] if turns[-1][0] == _USER_PARTS else []
    if result_count:
        now = [part for group in groups[-result_count:] for part in group if isinstance(part, tuple)]
    current = {id(block) for _, block in now}
    most = max(_MAX_REPLAY_PICTURES, len(now))
    remaining = max(_MAX_REPLAY_IMAGE_BYTES, sum(map(_picture_size, now))) if pictures else 0
    for group in reversed(groups):
        for fragment in reversed(group):
            if isinstance(fragment, tuple) and fragment[1] is not None:
                block = fragment[1]
                if refused and id(block) not in current and _picture_digest(block) in refused:
                    broken.add(id(block))
                    continue
                size = _picture_size(fragment)
                if len(selected) < most and read < max(_MAX_PICTURES_READ, most) and size <= remaining:
                    read += 1
                    if _is_whole_picture(block):
                        selected.add(id(block))
                        remaining -= size
                    else:
                        broken.add(id(block))
    blocks: list[dict[str, Any]] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            blocks.append({"type": "text", "text": "".join(pending)})
            pending.clear()

    for index, group in enumerate(groups):
        if resumed and index and not plain:
            pending.append("\n\n")
        for fragment in group:
            if isinstance(fragment, str):
                pending.append(fragment)
            else:
                name, block = fragment
                included = block is not None and id(block) in selected
                mark = f"[{name}]" if included else f"[{name} unavailable]" if block is None or id(block) in broken else f"[{name} not replayed]"
                if not (plain and included):
                    pending.append(json.dumps(mark))
                if included and block is not None:
                    flush()
                    blocks.append(block)
        if plain or not resumed:
            flush()
    flush()
    return blocks


# --------------------------------------------------------------------------------------------- one run

def _sse(event: Mapping[str, Any]) -> bytes:
    return (b"event: " + str(event["type"]).encode() + b"\ndata: "
            + json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n\n")


def _count(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _responses_usage(usage: Any) -> dict[str, Any] | None:
    """The binary's usage (fresh input, cache writes, cache reads, output, thinking) in the Responses shape:
    input counts every prompt token, cached counts the ones read from the prompt cache, cache_creation the ones
    written to it (LiteLLM's name for writes in prompt_tokens_details)."""
    if not isinstance(usage, Mapping):
        return None
    fresh, written, read = (_count(usage.get(key)) for key in
                            ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), Mapping) else {}
    output, thinking = _count(usage.get("output_tokens")), _count(details.get("thinking_tokens"))
    return {"input_tokens": fresh + written + read,
            "input_tokens_details": {"cached_tokens": read, "cache_creation_tokens": written},
            "output_tokens": output, "output_tokens_details": {"reasoning_tokens": thinking},
            "total_tokens": fresh + written + read + output}


async def _reap_process(process: asyncio.subprocess.Process) -> None:
    # Waiting for exit alone can leave a paused output pipe (and its transport) behind.
    if process.stdin is not None:
        process.stdin.close()
    if process.stdout is not None:
        while await process.stdout.read(4096):
            pass
    await process.wait()
    if process.stdin is not None:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await process.stdin.wait_closed()


class _Headers(dict):
    pass


class _NoClient:
    async def aclose(self) -> None:
        return None


class _Segment:
    """An HTTP segment can close only the process lease it acquired, never a later continuation's lease."""

    def __init__(self, run):
        self._run = run
        self._epoch = run._epoch

    def __getattr__(self, name):
        return getattr(self._run, name)

    async def aclose(self):
        if self._epoch == self._run._epoch:
            await self._run.aclose()


class _Run:
    """One run of the binary, shaped as the streamed upstream reply the shared executor reads (status, bytes, close)."""

    status_code = 200

    def __init__(self, runner: "ClaudeCodeRunner", kind: SubscriptionKind, payload: Mapping[str, Any],
                 credential: "Credential", *, busy: bool) -> None:
        self.headers = _Headers()
        self.usage_snapshot: dict[str, Any] | None = None
        self._runner, self._kind, self._payload, self._credential = runner, kind, payload, credential
        self._busy = busy
        self._process: asyncio.subprocess.Process | None = None
        self._output_lock = asyncio.Lock()
        self._prompt_file: Path | None = None
        self._released = busy  # a busy run never held a slot
        self._closed = False
        self._model = str(payload["model"])
        self._response_id = "resp_" + secrets.token_hex(12)
        self._item_id = "msg_" + secrets.token_hex(12)
        self._created_at = int(time.time())
        self._opened = False
        self._text: list[str] = []
        self._attempted: list[_Plan] = []
        self._doubted: _Plan | None = None  # its pictures were refused, and no attempt without them was answered yet
        self._park = None
        self._parked = False
        self._handed_off = False
        self._config_file = None
        self._scratch_dir = None
        self._expiry_task = None
        self._calls = {}
        self._blocks = {}
        self._stop_reason = None
        self._step_calls: list[dict[str, Any]] = []  # usage of each API call this step made, from its stream events
        self._current_plan = None
        self._last_result: str | None = None  # the id of the last tool result the binary added to its session
        self._history_key = None
        self._scope = None
        self._park_time = 0.0
        self._continuation = False
        self._epoch = 0
        self._note_start(None)

    def _note_start(self, resume: str | None) -> None:
        went_on = any(role not in _USER_ROLES for role, _ in self._payload["turns"])
        self.started = "resumed" if resume else "rebuilt" if went_on else "new"
        self.headers["x-plan-turn-start"] = self.started

    # -- the executor's interface

    async def aread(self) -> bytes:
        return b""

    def aiter_bytes(self):
        return self._events()

    async def aclose(self) -> None:
        if not self._parked or not self._handed_off:
            self._closed = True
            await self._stop()

    # -- process lifetime

    async def _stop(self) -> None:
        if self._parked and self._last_result:
            self._runner._remember_parked(self._current_plan, self._last_result)
        await self._stop_process()
        if not self._released:
            self._released = True
            self._runner._release(self._kind.id)
        self._discard_unremembered_sessions()

    async def _stop_process(self, *, patience: float = 0.0) -> None:
        """End the process group (the binary and anything it started) and delete the run's prompt file.

        ``patience`` is how long the binary may take to exit by itself first (after its result it is finishing its
        session file); then SIGTERM, then SIGKILL."""
        if self._expiry_task and self._expiry_task is not asyncio.current_task():
            self._expiry_task.cancel()
        self._parked = False
        self._runner._parks.pop(id(self), None)  # before any wait: no request may continue a run that is ending
        process = self._process
        if process is not None:
            try:
                if process.returncode is None and patience > 0:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(process.wait(), patience)
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGTERM)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(process.wait(), self._budget("kill_grace_seconds"))
            finally:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
                async with self._output_lock:
                    await _reap_process(process)
                if self._process is process:
                    self._process = None
        self._process = None
        if self._park is not None:
            self._park.fail_all("Tool run ended")
            self._park.close()
            self._park = None
        if self._config_file is not None:
            self._config_file.unlink(missing_ok=True)
            self._config_file = None
        if self._prompt_file is not None:
            with contextlib.suppress(OSError):
                self._prompt_file.unlink()
            self._prompt_file = None
        if self._scratch_dir is not None:
            with contextlib.suppress(OSError):
                self._scratch_dir.rmdir()
            self._scratch_dir = None

    # -- Responses events

    def _response(self, status: str, **extra: Any) -> dict[str, Any]:
        return {"id": self._response_id, "object": "response", "created_at": self._created_at, "status": status,
                "model": self._model, "metadata": {"plan_turn_start": self.started}, **extra}

    def _open(self) -> list[bytes]:
        if self._opened:
            return []
        self._opened = True
        return [_sse({"type": "response.created", "response": self._response("in_progress", output=[])}),
                _sse({"type": "response.output_item.added", "output_index": 0,
                      "item": {"type": "message", "id": self._item_id, "role": "assistant", "status": "in_progress", "content": []}}),
                _sse({"type": "response.content_part.added", "item_id": self._item_id, "output_index": 0, "content_index": 0,
                      "part": {"type": "output_text", "text": "", "annotations": []}})]

    def _delta(self, text: str) -> list[bytes]:
        self._text.append(text)
        return [*self._open(), _sse({"type": "response.output_text.delta", "item_id": self._item_id, "output_index": 0,
                                     "content_index": 0, "delta": text})]

    def _completed(self, usage: Any) -> list[bytes]:
        text = "".join(self._text)
        part = {"type": "output_text", "text": text, "annotations": []}
        item = {"type": "message", "id": self._item_id, "role": "assistant", "status": "completed", "content": [part]}
        out = self._open()
        out += [_sse({"type": "response.output_text.done", "item_id": self._item_id, "output_index": 0, "content_index": 0, "text": text}),
                _sse({"type": "response.content_part.done", "item_id": self._item_id, "output_index": 0, "content_index": 0, "part": part}),
                _sse({"type": "response.output_item.done", "output_index": 0, "item": item})]
        response = self._response("completed", output=[item, *self._calls.values()])
        converted = _responses_usage(usage)
        if converted:
            response["usage"] = converted
        out.append(_sse({"type": "response.completed", "response": response}))
        return out

    def _step_usage(self) -> dict[str, Any] | None:
        """This step's API calls summed (a step that ends at a tool call has no result event of its own)."""
        keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
        if not any(key in call for call in self._step_calls for key in keys):
            return None
        summed: dict[str, Any] = {key: sum(_count(call.get(key)) for call in self._step_calls) for key in keys}
        summed["output_tokens_details"] = {"thinking_tokens": sum(
            _count(call["output_tokens_details"].get("thinking_tokens")) for call in self._step_calls
            if isinstance(call.get("output_tokens_details"), Mapping))}
        return summed

    def _failed(self, code: str, usage: Any = None) -> bytes:
        refusal: Refusal = self._kind.refusal_for_failed(code)
        response = self._response("failed", output=[], error={"code": code, "message": refusal.message})
        converted = _responses_usage(usage)
        if converted:
            response["usage"] = converted
        return _sse({"type": "response.failed", "response": response})

    # -- the run

    async def _spawn(self, argv: list[str], line: bytes) -> asyncio.subprocess.Process:
        handle = self._credential.value
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=str(handle.workdir), env={**handle.env, **({"MCP_TOOL_TIMEOUT": str(self._park_ttl_ms()), "MAX_MCP_OUTPUT_TOKENS": "200000",
                                    "ENABLE_TOOL_SEARCH": "false"} if self._park else {})}, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True, limit=self._budget("line_limit_bytes"))
        self._process = process
        try:
            process.stdin.write(line)
            await process.stdin.drain()
            process.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass
        return process

    async def _events(self):
        epoch = self._epoch
        if self._busy:
            yield self._failed("runner_busy")
            return
        runner = self._kind.row["runner"]
        deadline = asyncio.get_running_loop().time() + float(runner.get("timeout_seconds") or 600)
        try:
            fresh, pictures, retried_links = False, True, False
            while True:
                if self._continuation:
                    attempt = self._current_plan
                    events = self._read_run(attempt, deadline)
                else:
                    attempt = await self._runner._plan(self._kind, self._payload, self._credential, fresh=fresh, pictures=pictures)
                    self._note_start(attempt.resume)
                    self._attempted.append(attempt)
                    events = self._one_run(attempt, deadline)
                outcome = None
                async for item in events:
                    if isinstance(item, bytes):
                        yield item
                    else:
                        outcome = item
                # Each cause is answered once, and only while the caller has seen nothing of this turn.
                if outcome == "session_lost" and not fresh:
                    # The remembered session is gone (the binary cleaned it up): start a new one with the transcript.
                    self._runner._sessions.drop(attempt.lookup_key)
                    fresh = True
                elif outcome == "pictures_refused" and pictures:
                    pictures = False
                elif outcome == "address_dead":
                    turns = self._payload["turns"]
                    count = self._payload.get("media_results", 1)
                    older, newest = await asyncio.to_thread(lambda: (_addresses(turns[:-count]), _addresses(turns[-count:])))
                    if older and not retried_links:
                        # The service names no URL. Retry once without older links, keeping all new ones intact.
                        self._runner._refused_pictures.add(attempt.conversation, list(older))
                        fresh = retried_links = True
                    else:
                        fields = set(newest.values())
                        field = fields.pop() if len(fields) == 1 else "media_url"
                        yield self._failed(f"plan_{field}_unreadable")
                        return
                elif outcome is not None:
                    yield self._failed("runner_session_lost")
                    return
                else:
                    return
                self._continuation = False
        finally:
            if epoch == self._epoch:
                if not self._parked or not self._handed_off:
                    await self._stop()
                    self._discard_unremembered_sessions()

    def _note_answered(self) -> None:
        """The turn is answered. If that took leaving the pictures out, they are what the service refused."""
        doubted, self._doubted = self._doubted, None
        if doubted is not None:
            self._runner._refused_pictures.add(
                doubted.conversation, [_picture_digest(block) for block in doubted.blocks if block["type"] != "text"])

    def _discard_unremembered_sessions(self) -> None:
        """A run that did not end in a remembered session (it failed, timed out or was cancelled) may still have left
        its session file: no later request can resume it, so it goes now."""
        for attempt in self._attempted:
            if attempt.home is not None and not self._runner._sessions.holds(attempt.session_id):
                _delete_session_file(attempt.home, attempt.session_id)
        self._attempted.clear()

    def _tool_instruction(self) -> dict[str, str] | None:
        """One step only. Name the tool as the model sees it, including any MCP alias."""
        if not self._payload.get("require_tool"):
            return None
        name = self._payload.get("named_tool")
        target = "only " + self._park.to_mcp_name(name) if name else "a tool from the caller MCP server"
        return {"type": "text", "text": f"For this turn, call {target} before answering."}

    async def _one_run(self, plan: "_Plan", deadline: float):
        handle = self._credential.value
        try:
            prompt_dir = handle.workdir.parent / "tmp"
            prompt_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self._payload.get("tools"):
                self._scratch_dir = prompt_dir / f"run-{uuid.uuid4().hex}"
                self._scratch_dir.mkdir(mode=0o700)
                prompt_dir = self._scratch_dir
            self._prompt_file = prompt_dir / f"system-{uuid.uuid4().hex}.txt"
            fd = os.open(self._prompt_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle_file:
                handle_file.write(plan.system)
            lockdown = list(_LOCKDOWN_FLAGS)
            if self._payload.get("tools") or self._payload.get("schema"):
                # "Deny every tool by name" would also deny the caller's tools and the binary's own answer tool. No built-in
                # tool is on (--tools ""), and the first event must name exactly the tools expected here.
                del lockdown[2:4]
            if self._payload.get("tools"):
                self._park = await mcp_park.register(self._payload["tools"])
                self._config_file = prompt_dir / f"mcp-{uuid.uuid4().hex}.json"
                fd = os.open(self._config_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as config:
                    json.dump(self._park.mcp_config(self._park_ttl_ms()), config)
                lockdown += ["--mcp-config", str(self._config_file), "--allowedTools", "mcp__caller__*"]
            if self._payload.get("schema"):
                lockdown += ["--json-schema", self._payload["schema"]]
            argv = handle.command(*_PRINT_FLAGS, "--include-partial-messages", *lockdown,
                                  "--model", str(self._payload["model"]), *(("--effort", plan.effort) if plan.effort else ()),
                                  "--system-prompt-file", str(self._prompt_file), "--session-id", plan.session_id,
                                  *(("--resume", plan.resume, "--fork-session") if plan.resume else ()),
                                  *(("--resume-session-at", plan.resume_at) if plan.resume_at else ()))
            instruction = self._tool_instruction()
            content = [*plan.blocks, instruction] if instruction else plan.blocks
            message = {"type": "user", "message": {"role": "user", "content": content},
                       "parent_tool_use_id": None, "session_id": ""}
            process = await self._spawn(argv, json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        except Exception:  # noqa: BLE001 - an executable that is missing or cannot start: one named refusal
            await self._stop_process()
            yield self._failed("runner_unavailable")
            return
        self._current_plan = plan
        async for item in self._read_run(plan, deadline, initialized=False):
            yield item

    def _park_ttl_ms(self):
        return int(float(self._budget("park_ttl_seconds")) * 1000)

    def _budget(self, key: str) -> Any:
        return transport_budgets.runner_budget(self._kind.row["runner"], key)

    async def _read_run(self, plan, deadline, initialized=True):
        process = self._process
        strict = self._payload["strict_validators"]
        named = self._payload.get("named_tool")
        hold_group = bool(strict or named)
        error_code: str | None = None
        rate_limited = False
        loop = asyncio.get_running_loop()
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0 or self._closed:
                await self._stop_process()
                if not self._closed:
                    yield self._failed("runner_timeout")
                return
            try:
                async with self._output_lock:
                    line = await asyncio.wait_for(process.stdout.readline(), remaining)
            except asyncio.TimeoutError:
                continue
            except (ValueError, asyncio.LimitOverrunError):
                await self._stop_process()
                yield self._failed("runner_exited")
                return
            if not line:
                await self._stop_process()
                yield self._failed("runner_exited")
                return
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, Mapping):
                continue
            kind = event.get("type")
            if not initialized and kind != "system" and (
                    (kind == "stream_event" and event.get("parent_tool_use_id") is None)
                    or (kind == "assistant" and event.get("parent_tool_use_id") is None)
                    or (kind == "result" and not (plan.resume and event.get("subtype") == "error_during_execution"
                                                  and not event.get("num_turns")))):
                # Text, an answer or a result with no init event first: the lockdown was never confirmed. (The one
                # exception is the binary's error for a resumed session it no longer has, which carries no text.)
                await self._stop_process()
                yield self._failed("runner_unsafe")
                return
            if kind == "system" and event.get("subtype") == "init":
                expected = ["mcp__caller__" + t["name"] for t in self._park.tools] if self._park else []
                if self._payload.get("schema"):
                    expected.append(_SCHEMA_TOOL)
                servers = event.get("mcp_servers") or []
                safe_servers = (len(servers) == 1 and isinstance(servers[0], Mapping)
                                and servers[0].get("name") == "caller" and servers[0].get("status") == "connected") if self._park else not servers
                if sorted(event.get("tools") or []) != sorted(expected) or len(event.get("tools") or []) != len(expected) \
                        or not safe_servers or event.get("apiKeySource") not in (None, "none"):
                    await self._stop_process()
                    yield self._failed("runner_unsafe")
                    return
                initialized = True
            elif kind == "stream_event" and event.get("parent_tool_use_id") is None:
                raw = event.get("event") if isinstance(event.get("event"), Mapping) else {}
                delta = raw.get("delta") if isinstance(raw.get("delta"), Mapping) else {}
                event_type = raw.get("type")
                index = raw.get("index")
                if self._park and event_type == "content_block_start" and (raw.get("content_block") or {}).get("type") == "tool_use" \
                        and raw["content_block"].get("name") != _SCHEMA_TOOL:
                    block = raw["content_block"]
                    try:
                        name = self._park.to_caller_name(block["name"])
                    except KeyError:
                        yield self._failed("runner_unsafe")
                        return
                    if named and name != named:
                        yield self._failed("plan_tool_choice_unmet", self._step_usage())
                        return
                    item = {"type": "function_call", "id": block["id"], "call_id": block["id"], "name": name,
                            "arguments": json.dumps(block["input"]) if block.get("input") else "", "status": "in_progress"}
                    self._blocks[index] = item
                    if hold_group:
                        continue
                    for piece in self._open():
                        yield piece
                    yield _sse({"type": "response.output_item.added", "output_index": len(self._blocks), "item": dict(item)})
                elif self._park and event_type == "content_block_delta" and delta.get("type") == "input_json_delta" \
                        and index in self._blocks:
                    item = self._blocks[index]
                    item["arguments"] += delta.get("partial_json", "")
                    if hold_group:
                        continue
                    yield _sse({"type": "response.function_call_arguments.delta", "item_id": item["id"],
                                "output_index": list(self._blocks).index(index) + 1, "delta": delta.get("partial_json", "")})
                elif self._park and event_type == "content_block_stop" and index in self._blocks:
                    item = self._blocks[index]
                    try:
                        args = json.loads(item["arguments"] or "{}", parse_constant=responses_plan._reject_non_json_constant)
                        if item["name"] in strict:
                            await asyncio.to_thread(plan_schemas.validate, strict[item["name"]], args)
                    except TimeoutError:
                        yield self._failed("plan_schema_check_timeout", self._step_usage())
                        return
                    except Exception:  # malformed JSON, mismatch or an unresolved schema reference
                        yield self._failed("plan_strict_tool_mismatch" if item["name"] in strict else "runner_exited", self._step_usage())
                        return
                    item["arguments"] = json.dumps(args, separators=(",", ":"))
                    item["status"] = "completed"
                    self._calls[item["call_id"]] = item
                    self._park.expect(item["call_id"], item["name"], args)
                    if hold_group:
                        continue
                    yield _sse({"type": "response.function_call_arguments.done", "item_id": item["id"],
                                "output_index": list(self._blocks).index(index) + 1, "arguments": item["arguments"]})
                    yield _sse({"type": "response.output_item.done", "output_index": list(self._blocks).index(index) + 1, "item": dict(item)})
                elif event_type == "message_delta":
                    self._stop_reason = delta.get("stop_reason")
                    if self._step_calls and isinstance(raw.get("usage"), Mapping):
                        self._step_calls[-1].update(raw["usage"])
                elif self._park and event_type == "message_stop" and self._stop_reason == "tool_use" and self._calls:
                    if hold_group:
                        # Release a group only after every call passes the name and schema checks.
                        for piece in self._open():
                            yield piece
                        for position, call in enumerate(self._calls.values(), 1):
                            yield _sse({"type": "response.output_item.added", "output_index": position,
                                        "item": {**call, "status": "in_progress", "arguments": ""}})
                            yield _sse({"type": "response.function_call_arguments.delta", "item_id": call["id"],
                                        "output_index": position, "delta": call["arguments"]})
                            yield _sse({"type": "response.function_call_arguments.done", "item_id": call["id"],
                                        "output_index": position, "arguments": call["arguments"]})
                            yield _sse({"type": "response.output_item.done", "output_index": position, "item": call})
                    self._note_answered()
                    await self._runner._park_run(self)
                    for piece in self._completed(self._step_usage()):
                        if piece.startswith(b"event: response.completed\n"):
                            self._handed_off = True
                        yield piece
                    return
                elif raw.get("type") == "content_block_delta" and delta.get("type") == "text_delta" \
                        and isinstance(delta.get("text"), str) and delta["text"] and not self._payload.get("schema") \
                        and not self._payload.get("require_tool"):
                    # With a schema the answer is the JSON of the result event; words before it are no part of it.
                    for piece in self._delta(delta["text"]):
                        yield piece
                elif raw.get("type") == "message_start":
                    message = raw.get("message") if isinstance(raw.get("message"), Mapping) else {}
                    self._step_calls.append(dict(message["usage"]) if isinstance(message.get("usage"), Mapping) else {})
                    observed = (raw.get("message") or {}).get("model") if isinstance(raw.get("message"), Mapping) else None
                    if isinstance(observed, str) and observed and not observed.startswith("<"):
                        self._model = observed
            elif kind == "assistant" and event.get("parent_tool_use_id") is None:
                if isinstance(event.get("error"), str) and event["error"]:
                    error_code = event["error"]
            elif kind == "user" and event.get("parent_tool_use_id") is None:
                self._last_result = event["uuid"] if isinstance(event.get("uuid"), str) else None
            elif kind == "rate_limit_event":
                info = event.get("rate_limit_info")
                # The last event that carries windows wins; one without them (a bare rejection) keeps the earlier reading.
                reading = _usage_snapshot(
                    info.get("unifiedWindows") if isinstance(info, Mapping) else None, now=int(time.time()),
                    mappings=self._kind.row["runner"].get("usage_windows", []))
                if reading is not None:
                    self.usage_snapshot = reading
                if isinstance(info, Mapping) and info.get("status") == "rejected":
                    rate_limited = True
            elif kind == "result":
                await self._stop_process(patience=max(0.0, min(self._budget("exit_wait_seconds"), deadline - loop.time())))
                usage = event.get("usage")
                if event.get("is_error") or event.get("subtype") != "success":
                    if plan.resume and event.get("subtype") == "error_during_execution" and not event.get("num_turns") \
                            and not self._opened:
                        yield "session_lost"
                        return
                    status = event.get("api_error_status")
                    code = error_code or ("rate_limit" if rate_limited else None) or {
                        429: "rate_limit", 401: "authentication_failed", 400: "invalid_request"}.get(status) or "runner_exited"
                    if status == 400 and not self._opened and _DEAD_ADDRESS.search(str(event.get("result") or "")):
                        yield "address_dead"
                        return
                    if code == "invalid_request" and plan.replays_pictures and not self._opened and not self._continuation \
                            and not self._payload.get("media_results") and not any(b["type"] == "document" for b in plan.blocks):
                        said = str(event.get("result") or "")
                        if _REFUSED_PICTURE.search(said) and not _TOO_LONG.search(said):
                            self._doubted = plan
                        yield "pictures_refused"
                        return
                    yield self._failed(code, usage)
                    return
                if self._payload.get("require_tool"):
                    # Only a completed caller tool_use can satisfy tool_choice. It returns at message_stop above.
                    yield self._failed("plan_tool_choice_unmet", usage)
                    return
                if self._payload.get("schema"):
                    try:
                        await asyncio.to_thread(_validate_answer, event.get("result"), self._payload["schema"],
                                                self._payload["strict_answer"])
                    except TimeoutError:
                        yield self._failed("plan_schema_check_timeout", usage)
                        return
                    except Exception:  # malformed output, mismatch or unresolved schema reference
                        yield self._failed("plan_answer_schema_mismatch", usage)
                        return
                pieces = self._delta(event["result"]) if not self._text and isinstance(event.get("result"), str) \
                    and event["result"] else []
                # The result counts the whole turn. A continued run already reported its earlier steps' calls, so
                # it reports this step's calls; a run that never parked reports the result as it is.
                pieces += self._completed((self._step_usage() if self._continuation else None) or usage)
                # Remembered before the last bytes go out: a reader may stop reading at the terminal event.
                self._note_answered()
                self._runner._remember(plan, "".join(self._text))
                for piece in pieces:
                    yield piece
                return


class _Plan:
    """How one request runs: the session to resume (or none), the new session's id and the first message's blocks."""

    def __init__(self, *, scope: list[Any], turns: list[tuple[str, str]], resume: str | None, lookup_key: str,
                 blocks: list[dict[str, Any]], system: str, effort: str | None, ttl: float, home: Path | None,
                 resume_at: str | None, conversation: str = "") -> None:
        self.scope, self.turns, self.resume, self.lookup_key = scope, turns, resume, lookup_key
        self.conversation = conversation  # its scope and first turn: the same for each request of one conversation
        self.resume_at = resume_at  # the last message of the resumed session to keep (none: all of it)
        self.blocks, self.system, self.effort, self.ttl, self.home = blocks, system, effort, ttl, home
        self.session_id = str(uuid.uuid4())
        self.replays_pictures = any(block["type"] != "text" for block in blocks)


# ----------------------------------------------------------------------------------------- the protocol

class ClaudeCodeRunner:
    def __init__(self) -> None:
        self._sessions = _SessionBook()
        self._refused_pictures = _RefusedPictures()
        self._running: dict[str, int] = {}
        self._parks = OrderedDict()
        self._swept: set[Path] = set()  # config homes cleared of an earlier process's session files

    # -- data

    def validate(self, row: Mapping[str, Any], *, source: Any) -> None:
        runner = row.get("runner")
        if not isinstance(runner, Mapping):
            raise ValueError(f"{source}: the runner protocol needs a runner section")
        for key in ("max_concurrent", "timeout_seconds"):
            value = runner.get(key)
            if type(value) is not int or value < 1:
                raise ValueError(f"{source}: runner.{key} must be a positive whole number")
        ttl = runner.get("session_ttl_seconds", 0)
        if type(ttl) is not int or ttl < 0:
            raise ValueError(f"{source}: runner.session_ttl_seconds must be a whole number, 0 or more")
        if not isinstance(runner.get("default_system_prompt"), str) or not runner["default_system_prompt"].strip():
            raise ValueError(f"{source}: runner.default_system_prompt must be text")
        mappings = runner.get("usage_windows", [])
        if not isinstance(mappings, list) or len(mappings) > 32:
            raise ValueError(f"{source}: runner.usage_windows must be a bounded list")
        ids = set()
        for spec in mappings:
            if (not isinstance(spec, Mapping) or set(spec) - {
                    "key", "id", "scope", "window_minutes", "used_field", "reset_field", "scale", "models"}
                    or any(not isinstance(spec.get(key), str) or not 0 < len(spec[key]) <= 80
                           for key in ("key", "id", "scope", "used_field", "reset_field"))
                    or type(spec.get("window_minutes")) is not int or not 1 <= spec["window_minutes"] <= 527040
                    or type(spec.get("scale")) not in (int, float) or spec["scale"] not in (1, 100)
                    or ("models" in spec and (not isinstance(spec["models"], str) or not 0 < len(spec["models"]) <= 40))):
                raise ValueError(f"{source}: invalid runner usage window mapping")
            if spec["id"] in ids:
                raise ValueError(f"{source}: duplicate runner usage window id")
            ids.add(spec["id"])
        if "usage_read" in runner:
            _check_usage_read(runner["usage_read"], source=source)
        transport_budgets.check_runner_budgets(runner, source=source)

    # -- request preparation (local only)

    def check_request(self, surface: str, body: Mapping[str, Any], kind: SubscriptionKind, slug: str) -> dict[str, Any]:
        payload = _responses_payload(body) if surface == "responses" else _chat_payload(body)
        turns = list(payload["turns"])
        results = []
        while turns and turns[-1][0] == "result":
            results.append(json.loads(turns.pop()[1]))
        results.reverse()
        result_ids = [result[0] for result in results]
        _prepare_results(payload, results)
        call_ids = []
        while turns and turns[-1][0] == "call":
            call_ids.append(json.loads(turns.pop()[1])[0])
        missing = sorted(set(call_ids) - set(result_ids))
        if missing and set(result_ids) <= set(call_ids):
            raise RequestError("plan_tool_results_missing", "Missing tool results: " + ", ".join(missing),
                               param="input" if surface == "responses" else "messages")
        _check_turns(payload["turns"], "input" if surface == "responses" else "messages")
        payload["stream"] = bool(body.get("stream"))
        payload["require_tool"] = body.get("tool_choice") not in (None, "auto", "none")
        payload["named_tool"] = _named_tool(body.get("tool_choice"), responses=surface == "responses")
        payload["strict_validators"] = _strict_validators(payload["tools"])
        return payload

    def apply_model_facts(self, surface: str, payload: dict[str, Any], advertised: list[str],
                          body: Mapping[str, Any], *, top_effort: str | None = None) -> Mapping[str, Any]:
        # The existing kind row still lists these fields as dropped (updated in the next slice).
        # Validate and retain their original values rather than silently losing caller intent.
        payload["tools"] = _tools(body, responses=surface == "responses")
        payload["affinity"] = body.get("prompt_cache_key")
        if surface == "responses":
            if body.get("store") not in (None, False):
                raise RequestError("plan_store_unsupported", "Only store:false is supported.", param="store")
            if body.get("include") and body["include"] != ["reasoning.encrypted_content"]:
                raise RequestError("plan_include_unsupported", "Only reasoning.encrypted_content may be included.", param="include")
        effort = payload.get("effort")
        facts: dict[str, Any] = {}
        if effort and not re.fullmatch(r"[a-z]+", effort):
            # The effort becomes a command-line value: only a plain word may reach the binary.
            raise RequestError("plan_unsupported_reasoning_effort", f"The reasoning effort {effort!r} is not a known effort.",
                               param="reasoning.effort" if surface == "responses" else "reasoning_effort")
        lowered = capped_effort(effort, advertised, top_effort)
        if lowered is not None:
            payload["effort"] = lowered
            facts["plan_effort_lowered_from"] = effort
            effort = lowered
        if effort in _LEAST_EFFORTS and advertised and effort not in advertised:
            # The Anthropic route sends "minimal" when thinking is off: the model's least effort is the nearest.
            payload["effort"] = advertised[0]
            facts["plan_effort_raised_from"] = effort
        elif effort and advertised and effort not in advertised:
            raise RequestError("plan_unsupported_reasoning_effort",
                               f"This model does not support the reasoning effort {effort!r}. It supports: {', '.join(advertised)}.",
                               param="reasoning.effort" if surface == "responses" else "reasoning_effort")
        elif effort in _LEAST_EFFORTS:
            payload["effort"] = None
        return facts

    def prepare(self, payload: Mapping[str, Any], kind: SubscriptionKind, namespace: str, slug: str, *,
                caller: str = "") -> dict[str, Any]:
        system = str(payload.get("system") or "") or str(kind.row["runner"]["default_system_prompt"])
        return {**payload, "system": system, "model": slug, "caller": caller}

    def turn_state_header(self, kind: SubscriptionKind) -> str | None:
        """No turn state travels in headers here: the runner keeps the conversation in its own session (see prepare)."""
        return None

    def continues_turn(self, items: list[Any], start: int) -> bool:
        return False

    async def _plan(self, kind: SubscriptionKind, payload: Mapping[str, Any], credential: "Credential", *,
                    fresh: bool = False, pictures: bool = True) -> _Plan:
        turns = [(str(role), str(text)) for role, text in payload["turns"]]
        ttl = float(kind.row["runner"].get("session_ttl_seconds") or 0)
        if credential.value.home not in self._swept:
            self._swept.add(credential.value.home)
            _delete_stale_session_files(credential.value.home, credential.value.workdir, ttl)
        scope = [credential.connection_id, credential.generation, payload.get("caller") or "", payload["model"],
                 payload["system"], payload.get("affinity"), payload.get("tools") or None]
        keys = _conversation_keys(scope, turns)
        # The longest part of the conversation that a session holds: another model may have answered since, or a parked
        # run ended before its results came. At least one turn is new.
        resume, known = None, 0
        for count in () if fresh else reversed(range(1, len(turns))):
            if resume := self._sessions.find(keys[count], time.monotonic()):
                known = count
                break
        # Looked up with find(), before the pause below: meanwhile another request may replace or drop the entry.
        resume_at = self._sessions.last_message(keys[known]) if resume else None
        new = turns[known:]
        if shown := payload.get("shown_results"):
            new[-len(shown):] = [("result", json.dumps(result, sort_keys=True)) for result in shown]
        if any(role != "user" for role, _ in new):  # a transcript, or pictures
            # Reading pictures takes up to seconds, and every other request waits for this event loop.
            blocks = await asyncio.to_thread(_transcript_blocks, new, resumed=resume is not None, pictures=pictures,
                                             result_count=payload.get("media_results", 0),
                                             refused=self._refused_pictures.of(keys[1]))
        else:
            blocks = [{"type": "text", "text": text} for _, text in new]
        return _Plan(scope=scope, turns=turns, resume=resume, lookup_key=keys[known], blocks=blocks,
                     resume_at=resume_at, conversation=keys[1],
                     system=str(payload["system"]), effort=payload.get("effort"),
                     ttl=ttl, home=credential.value.home)

    def _remember(self, plan: _Plan, reply: str) -> None:
        self._sessions.put(_conversation_key(plan.scope, [*plan.turns, ("assistant", reply)]), plan.session_id,
                           time.monotonic(), plan.ttl, plan.home)

    def _remember_parked(self, plan: _Plan, last_result: str) -> None:
        """A parked run ends before its results came. The next request resumes its session after the last results it read,
        so the plan reads only the open step again, and the binary does not call the open calls interrupted."""
        self._sessions.put(_conversation_key(plan.scope, plan.turns), plan.session_id, time.monotonic(), plan.ttl,
                           plan.home, last_result)

    def _take(self, kind: SubscriptionKind) -> bool:
        limit = int(kind.row["runner"]["max_concurrent"])
        if self._running.get(kind.id, 0) >= limit:
            return False
        self._running[kind.id] = self._running.get(kind.id, 0) + 1
        return True

    def _release(self, kind_id: str) -> None:
        self._running[kind_id] = max(0, self._running.get(kind_id, 0) - 1)

    def running(self, kind_id: str) -> int:
        return self._running.get(kind_id, 0)

    def forget_sessions(self) -> None:
        self._sessions.clear()
        self._refused_pictures.clear()

    # -- execution

    def _park_scope(self, payload, credential):
        return _conversation_key([credential.connection_id, credential.generation, payload.get("caller"),
                                  payload.get("affinity")], [])

    def _history(self, payload, turns):
        # A parked run answers to the schema it started with.
        schema = [payload["schema"]] if payload.get("schema") else []
        return _conversation_key([payload["system"], payload["model"], payload.get("effort"), payload.get("tools"), *schema], turns)

    async def _park_run(self, run):
        run._parked = True
        if not run._released:
            run._released = True
            self._release(run._kind.id)
        run._scope = self._park_scope(run._payload, run._credential)
        turns = list(run._payload["turns"])
        if run._text:
            turns.append(("assistant", "".join(run._text)))
        turns += [_call_turn(c["call_id"], c["name"], c["arguments"]) for c in run._calls.values()]
        run._history_key = self._history(run._payload, turns)
        run._park_time = time.monotonic()
        self._parks[id(run)] = run
        row = run._kind.row["runner"]
        for field, key, cap in (("caller", "park_limit_per_principal", 4), ("connection", "park_limit_per_connection", 8)):
            def same(other):
                return (other._payload.get("caller") == run._payload.get("caller") if field == "caller" else
                        other._credential.connection_id == run._credential.connection_id)
            matches = [p for p in self._parks.values() if same(p)]
            while len(matches) > int(row.get(key, cap)):
                await matches.pop(0)._stop()
        async def expire():
            # Process.wait also waits for inherited stdout pipes. A surviving child can keep those open after
            # the binary exits, so inspect the reaped leader's returncode before terminating the whole group.
            deadline = asyncio.get_running_loop().time() + run._park_ttl_ms() / 1000
            while run._process is not None and run._process.returncode is None:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.1, remaining))
            await run._stop()
            run._discard_unremembered_sessions()
        run._expiry_task = asyncio.create_task(expire())

    async def close_parks(self):
        for park in list(self._parks.values()):
            if park._expiry_task:
                park._expiry_task.cancel()
            await park._stop()
            park._discard_unremembered_sessions()

    async def send(self, kind: SubscriptionKind, payload: Mapping[str, Any], credential: "Credential", new_client,
                   extra_headers: Mapping[str, str] | None = None):
        payload = dict(payload)
        affinity = {k.lower(): v for k, v in (extra_headers or {}).items()}.get("session-id")
        if affinity:
            payload["affinity"] = affinity
        turns = list(payload["turns"])
        results = []
        while turns and turns[-1][0] == "result":
            results.insert(0, json.loads(turns.pop()[1]))
        if results:
            ids = [r[0] for r in results]
            scope = self._park_scope(payload, credential)
            candidates = [park for park in self._parks.values() if park._scope == scope]
            history = self._history(payload, turns)
            # Only this conversation's park is a target: its open calls share an id with the results, or the
            # history before the results is what it answered. Another conversation's park stays parked.
            matching = [park for park in candidates
                        if set(ids).intersection(park._calls) or park._history_key == history]
            for park in matching:
                if id(park) not in self._parks:  # it ended, or another request took it, while the one before was ending
                    continue
                valid = (park._process is not None and park._process.returncode is None
                         and time.monotonic() - park._park_time < park._park_ttl_ms() / 1000
                         and history == park._history_key)
                if valid and set(ids) < set(park._calls):
                    missing = sorted(set(park._calls) - set(ids))
                    raise RequestError("plan_tool_results_missing", "Missing tool results: " + ", ".join(missing), param="input")
                # A model does not obey an instruction inside a tool result. A demanded call therefore needs a new
                # turn, where _one_run puts the instruction in the caller's message.
                if (not valid or set(ids) != set(park._calls) or len(ids) != len(set(ids))
                        or payload.get("rebuild_results") or payload.get("require_tool")):
                    await park._stop()
                    park._discard_unremembered_sessions()
                    continue
                if not self._take(kind):
                    return _NoClient(), _Segment(_Run(self, kind, payload, credential, busy=True))
                self._parks.pop(id(park), None)
                park._expiry_task.cancel()
                park._epoch += 1
                park._parked = False
                park._handed_off = False
                park._released = False
                park._closed = False
                park._continuation = True
                park._payload = payload
                park._response_id = "resp_" + secrets.token_hex(12)
                park._item_id = "msg_" + secrets.token_hex(12)
                park._opened = False
                park._text = []
                park._calls = {}
                park._blocks = {}
                park._stop_reason = None
                park._step_calls = []
                park.started = "continued"
                park.headers["x-plan-turn-start"] = park.started
                park._current_plan.turns = list(payload["turns"])
                for call_id, content in payload.get("shown_results", results):
                    # Responses input_text/input_image parts use the same MCP content contract as Chat.
                    if isinstance(content, list):
                        content = [{"type": "text", "text": p.get("text", "")} if p.get("type") == "input_text" else
                                   {"type": "image_url", "image_url": {"url": _image_address(p.get("image_url"))}}
                                   if p.get("type") == "input_image" else p
                                   for p in content]
                    park._park.resolve(call_id, content)
                return _NoClient(), _Segment(park)
        return _NoClient(), _Segment(_Run(self, kind, payload, credential, busy=not self._take(kind)))

    def quota_rejection(self, kind: SubscriptionKind, status: int, raw: bytes) -> bool:
        return responses_plan.quota_rejection(kind, status, raw)

    def classify_error(self, kind: SubscriptionKind, status: int, raw: bytes) -> Refusal:
        return responses_plan.classify_error(kind, status, raw)

    def open_reply(self, surface: str, model: str, body: Mapping[str, Any]):
        return responses_plan.open_reply(surface, model, body)

    def usage_facts(self, usage: Mapping[str, Any]) -> dict[str, int]:
        return responses_plan.usage_facts(usage)

    async def _ask(self, kind: SubscriptionKind, credential: "Credential", request: Mapping[str, Any], *,
                   env: Mapping[str, str] | None = None) -> Mapping[str, Any] | None:
        """One control request to the binary and its answer; None when it gave none. No message is sent, so no inference
        is run and no session is made. ``env`` is added to the run's own. The binary is ended after its answer."""
        handle, runner = credential.value, kind.row["runner"]
        request_id = "ask-" + secrets.token_hex(6)
        line = json.dumps({"type": "control_request", "request_id": request_id, "request": dict(request)}) + "\n"
        try:
            process = await asyncio.create_subprocess_exec(
                *handle.command(*_PRINT_FLAGS, *_LOCKDOWN_FLAGS), cwd=str(handle.workdir), env={**handle.env, **(env or {})},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True, limit=transport_budgets.runner_budget(runner, "line_limit_bytes"))
        except Exception:  # noqa: BLE001 - not installed or not startable
            return None
        try:
            process.stdin.write(line.encode("utf-8"))
            await process.stdin.drain()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + transport_budgets.runner_budget(runner, "discovery_timeout_seconds")
            while loop.time() < deadline:
                raw = await asyncio.wait_for(process.stdout.readline(), max(0.01, deadline - loop.time()))
                if not raw:
                    return None
                try:
                    event = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                answer = event.get("response") if isinstance(event, Mapping) and event.get("type") == "control_response" else None
                if isinstance(answer, Mapping) and answer.get("request_id") == request_id:
                    inner = answer.get("response") if answer.get("subtype") == "success" else None
                    return inner if isinstance(inner, Mapping) else None
            return None
        except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError, ValueError):
            return None
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
            await _reap_process(process)

    def usage_read_seconds(self, kind: SubscriptionKind) -> int | None:
        """How long the plan's numbers may stand before they are asked for again; None when this kind cannot be asked."""
        return (kind.row["runner"].get("usage_read") or {}).get("every_seconds")

    async def read_usage(self, kind: SubscriptionKind, credential: "Credential", *, now: int) -> dict[str, Any] | None:
        """Every limit of the plan as the binary itself reads it now; None when it has no numbers to give."""
        spec = kind.row["runner"]["usage_read"]
        return _usage_reading(await self._ask(kind, credential, spec["request"], env=spec.get("env")), now=now, spec=spec)

    async def discover_models(self, kind: SubscriptionKind, credential: "Credential", client_context) -> dict[str, list[str]]:
        """The binary's own model list (its initialize answer): model id -> the efforts it takes. No inference is run."""
        unavailable = DiscoveryError(502, "models_unavailable", "The model list could not be read. Try again shortly.")
        inner = await self._ask(kind, credential, {"subtype": "initialize"})
        # Only the model rows are read; the account part of the answer is never looked at.
        models = inner.get("models") if inner is not None else None
        if not isinstance(models, list):
            raise unavailable
        out: dict[str, list[str]] = {}
        for row in models:
            if not isinstance(row, Mapping) or row.get("disabled"):
                continue
            slug = row.get("resolvedModel") or row.get("value")
            if not isinstance(slug, str) or not slug or slug.startswith("<") or slug in out:
                continue
            levels = row.get("supportedEffortLevels") if row.get("supportsEffort") else []
            out[slug] = [level for level in levels or [] if isinstance(level, str) and level]
        if not out:
            raise unavailable
        return out


RUNNER = ClaudeCodeRunner()
REQUEST_PROTOCOLS["claude-code-runner"] = RUNNER

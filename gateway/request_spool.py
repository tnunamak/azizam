"""The request spool: where one request's uploads wait until a job adopts them (CODE_TO_DATA_S4_S8 section 7.1).

One ``FileRequestSpool`` belongs to one request. A frontend ``stage``s each top-level file input; ``submit_run`` adopts
the staged files of a NEW job into that job's directory before the job row commits (``JobSpool.adopt``); ``release``
deletes whatever no job adopted, on every path. A refusal, a replay or an error adopts nothing.

The module names no input, media family, workflow or engine. The type of a file is measured by an injected function
(``measure``), so the reviewed type knowledge stays with the caller that supplies it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import mmap
import os
import re
import shutil
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import replace
from pathlib import Path

from gateway.extensions import ExtensionError, multipart_extensions
from gateway.video_inputs import coerce_form_scalars, parse_bracket_form
from gateway.workflow_call import sniff
from gateway.workflow_runtime_types import MEDIA_PATH_UNSUPPORTED, MediaRef, RunRefused, RunRequest

log = logging.getLogger(__name__)

_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_TYPE = re.compile(r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$")

# measure(the whole stored file, caller-declared type) -> the measured media type, or None when the bytes are not a known type.
Measure = Callable[[bytes, "str | None"], "str | None"]


def measured_type(data: bytes, wire_media_type: str | None) -> str | None:
    """The default measurement: the type the bytes show (the sniffer every upload route uses), never the caller's word.
    Bytes of no known type measure as the unidentified type, which only an input that names it accepts. The declared
    type is not read here; the ``MediaRef`` keeps it as ``wire_media_type`` for the wire."""
    return sniff(data, None)[0]


def _safe_key(key: str) -> str:
    if not _KEY.match(key) or key in (".", ".."):
        raise ValueError("unsafe spool key")
    return key


class JobSpool:
    """The directories of adopted files: ``<root>/jobs/<job id>/<key>``. Staged files wait in
    ``<root>/staging/<request>/<key>``; a ``spool_key`` is ``<request>-<key>`` while staged and ``<key>`` once adopted."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root) / "jobs"
        self.staging = Path(root) / "staging"

    def directory(self, job_id: str) -> Path:
        return self.root / _safe_key(job_id)

    def path(self, job_id: str, spool_key: str) -> Path:
        return self.directory(job_id) / _safe_key(spool_key)

    def delete(self, job_id: str) -> None:
        shutil.rmtree(self.directory(job_id), ignore_errors=True)

    def has(self, job_id: str, spool_key: str) -> bool:
        return self.path(job_id, spool_key).is_file()

    def adopt(self, job_id: str, refs: Mapping[str, tuple[MediaRef, ...]]) -> dict[str, tuple[MediaRef, ...]]:
        """Move the staged files of ``refs`` into the job's directory (one filesystem: a rename) and return the refs
        with their adopted keys. Library-asset refs pass through. A file that is not staged raises ``KeyError``; files
        already moved stay in the job directory, which the caller deletes (``delete``) when the job row does not commit."""
        target = self.directory(job_id)
        moved: dict[str, tuple[MediaRef, ...]] = {}
        for name, items in refs.items():
            out: list[MediaRef] = []
            for ref in items:
                if ref.spool_key is None:
                    out.append(ref)
                    continue
                request_part, _, file_part = ref.spool_key.partition("-")
                source = self.staging / _safe_key(request_part) / _safe_key(file_part)
                if not source.is_file():
                    raise KeyError(ref.spool_key)
                target.mkdir(parents=True, exist_ok=True)
                os.replace(source, target / file_part)
                out.append(replace(ref, spool_key=file_part))
            moved[name] = tuple(out)
        return moved


class FileRequestSpool:
    """One request's staging directory. Not shared between requests."""

    def __init__(self, root: Path, *, max_bytes: int, measure: Measure = measured_type,
                 request_id: str | None = None) -> None:
        self._request = request_id or uuid.uuid4().hex
        self._dir = Path(root) / "staging" / self._request
        self._max_bytes = max_bytes
        self._measure = measure
        self._released = False

    @property
    def max_file_bytes(self) -> int:
        return self._max_bytes

    async def stage(self, input_name: str, chunks: AsyncIterator[bytes], *, filename: str | None,
                    wire_media_type: str | None) -> MediaRef | RunRefused:
        """Stream one file in and measure it. Over-size (413) and an unknown type (415) keep no bytes."""
        if self._released:
            raise RuntimeError("the request spool is released")
        key = uuid.uuid4().hex
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._dir / key
        digest, size = hashlib.sha256(), 0
        try:
            with open(path, "xb") as out:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > self._max_bytes:
                        path.unlink(missing_ok=True)
                        return RunRefused(413, "payload_too_large",
                                          f"{input_name}: the file is larger than {self._max_bytes} bytes")
                    digest.update(chunk)
                    out.write(chunk)
            measured = self._measured(path, size, wire_media_type)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        if measured is None:
            path.unlink(missing_ok=True)
            return RunRefused(415, "unsupported_media_type", f"{input_name}: the file type is not recognised")
        return MediaRef(digest="sha256:" + digest.hexdigest(), media_type=measured, size=size, filename=filename,
                        wire_media_type=wire_media_type, spool_key=f"{self._request}-{key}")

    def _measured(self, path: Path, size: int, wire_media_type: str | None) -> str | None:
        """The type of the whole file, mapped and not read into memory: a file may say at its end what it holds."""
        if not size:
            return self._measure(b"", wire_media_type)
        with open(path, "rb") as stored, mmap.mmap(stored.fileno(), 0, access=mmap.ACCESS_READ) as data:
            return self._measure(data, wire_media_type)

    def release(self) -> None:
        """Delete every staged file that no job adopted. Safe to call twice."""
        self._released = True
        shutil.rmtree(self._dir, ignore_errors=True)


@contextlib.contextmanager
def request_scope(request, spool: FileRequestSpool):
    """The request-scope hook: the spool is on ``request.state.spool`` for the request and released on every path."""
    request.state.spool = spool
    try:
        yield spool
    finally:
        spool.release()


# ------------------------------------------------------------------------------------------------- the run request

_NESTED = re.compile(r"[.\[\]/]")
_BODY_KEYS = frozenset({"inputs", "binding", "extensions"})
_BRACKET_CONTROL = "extensions["
_CHUNK = 64 * 1024


def _invalid(code: str, message: str, status: int = 422) -> RunRefused:
    return RunRefused(status, code, message)


def _text(value) -> str | None:
    return value if isinstance(value, str) else None


async def _upload_chunks(upload) -> AsyncIterator[bytes]:
    while chunk := await upload.read(_CHUNK):
        yield chunk


async def read_run_request(request, workflow_id: str, *, spool: FileRequestSpool, library_ref,
                           idempotency_key: str | None, wait_s: float,
                           declared_inputs: Mapping | None = None) -> RunRequest | RunRefused:
    """The wire request of the generic run route as a ``RunRequest``.

    JSON: ``{"inputs": {...}, "binding": "<key>"?, "extensions": {...}?}``. Multipart: a text part ``inputs`` holding
    that JSON object, a text part ``binding``, the controls (a text part ``extensions`` holding a JSON object, and the
    bracket form ``extensions[<namespace>][<key>]``, which the routes take over the JSON object), and one file part per
    media input (a repeated name is a multi-item input). The controls are read as every other job route reads them:
    ``multipart_extensions`` for the JSON part, ``parse_bracket_form`` for the bracket parts. A media input may be a
    library asset ``{"asset_id": "..."}`` in ``inputs``; ``library_ref(asset_id)`` returns its ``MediaRef`` or None when
    the caller may not read it. A file part addressed below a top-level name is ``media_path_unsupported``.

    A multipart form may also send a value input as its own text part named by the input, as a plain HTML form or
    ``curl -F`` sends it. Only a name the workflow declares (``declared_inputs``, the contract's ``inputs``) that is not a
    media input is read this way; the text is read as the declared type, and a value that does not read is left as text
    for the core's validation to name. One input sent both as a part and inside ``inputs`` is refused.
    """
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    media: dict[str, list[MediaRef]] = {}
    if content_type == "multipart/form-data":
        from gateway import request_forms
        try:
            form = await request_forms.read_form(request)
        except Exception:      # a malformed form or one over a form limit: the caller's mistake, as on the other form routes
            return _invalid("invalid_form", "the multipart form is malformed or exceeds a form limit", status=400)
        raw_inputs, binding = _text(form.get("inputs")), _text(form.get("binding"))
        brackets: list[tuple[str, str]] = []
        specs = declared_inputs if isinstance(declared_inputs, Mapping) else {}
        values: dict[str, str] = {}
        for name in form.keys():
            if name in _BODY_KEYS or name.startswith(_BRACKET_CONTROL):
                if any(_text(part) is None for part in form.getlist(name)):
                    return _invalid("invalid_request", f"{name}: a control must be a value part, not a file")
                if name.startswith(_BRACKET_CONTROL):
                    brackets.extend((name, str(part)) for part in form.getlist(name))
                continue
            parts = form.getlist(name)
            spec = specs.get(name)
            if isinstance(spec, Mapping) and spec.get("type") != "asset" and all(_text(part) is not None for part in parts):
                if len(parts) != 1:
                    return _invalid("invalid_request", f"{name}: a value input is sent as one part")
                values[name] = str(parts[0])
                continue
            for part in parts:
                if _text(part) is not None:
                    return _invalid("invalid_request",
                                    f"{name}: a value part must be named inputs, binding or a declared value input")
                if _NESTED.search(name):
                    return _invalid(MEDIA_PATH_UNSUPPORTED, f"{name}: a file part is named by a top-level input")
                staged = await spool.stage(name, _upload_chunks(part), filename=getattr(part, "filename", None),
                                           wire_media_type=getattr(part, "content_type", None))
                if isinstance(staged, RunRefused):
                    return staged
                media.setdefault(name, []).append(staged)
        try:
            inputs = json.loads(raw_inputs) if raw_inputs else {}
        except (ValueError, RecursionError):  # nested past the parser's depth is not valid JSON either
            return _invalid("invalid_request", "inputs is not valid JSON")
        if values:
            if not isinstance(inputs, Mapping):
                return _invalid("invalid_request", "inputs must be an object")
            both = sorted(set(values) & set(inputs))
            if both:
                return _invalid("invalid_request", f"{both[0]}: sent both as a form part and inside inputs")
            inputs = {**inputs, **coerce_form_scalars(values, specs)}
        try:
            controls = multipart_extensions(form.get("extensions"))
            extensions = parse_bracket_form([("extensions", controls), *brackets]).get("extensions", {})
        except (ExtensionError, ValueError) as exc:
            return _invalid("invalid_extensions", str(exc), status=400)
    elif content_type in ("application/json", ""):
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            return _invalid("invalid_request", "the body is not valid JSON")
        if not isinstance(body, Mapping) or set(body) - _BODY_KEYS:
            return _invalid("invalid_request", "the body takes only inputs, binding and extensions")
        inputs, binding = body.get("inputs", {}), body.get("binding")
        if binding is not None and not isinstance(binding, str):
            return _invalid("invalid_request", "binding must be a string")
        try:
            extensions = multipart_extensions(body.get("extensions"))
        except ExtensionError:
            return _invalid("invalid_extensions", "extensions must be a JSON object", status=400)
    else:
        return _invalid("unsupported_media_type", "send JSON or multipart/form-data", status=415)
    if not isinstance(inputs, Mapping):
        return _invalid("invalid_request", "inputs must be an object")
    plain: dict = {}
    for name, value in inputs.items():
        if isinstance(value, Mapping) and set(value) == {"asset_id"}:
            ref = library_ref(str(value["asset_id"]))
            if ref is None:
                return RunRefused(404, "asset_not_found", f"{name}: the library asset was not found")
            media.setdefault(str(name), []).append(ref)
        else:
            plain[str(name)] = value
    return RunRequest(workflow_id=workflow_id, inputs=plain, media={n: tuple(r) for n, r in media.items()},
                      binding_key=binding or None, idempotency_key=idempotency_key or None, wait_s=wait_s,
                      extensions=extensions)

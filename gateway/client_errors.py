"""Errors to an API caller are built from our own words only (decision D44).

An upstream engine echoes what it was sent: a rejected upload comes back as "bad key sk-..." and an HTTP client error
names the URL it dialed. Relaying such text to the caller, in a message or a header, hands the caller a credential the
gateway holds for the engine. Scrubbing the text first is the backup (``gateway.log_scrub``); the rule is that no
error response is built from upstream text at all.

``client_error`` is the one builder. It takes the status the gateway answers with, a *key* into the fixed public reasons
below (a key, not text: nothing derived from a reply or an exception can be passed as a reason), the gateway's own error
code, and the request id. ``upstream_error_response`` is the same for a reply the gateway received from an engine and
must pass on as an error. It is deny-default (decision D45): the error ``type`` and ``code`` pass only from the fixed
lists below, ``param`` only when it names a field of the caller's own request, ``Retry-After`` only as a number the gateway
writes itself. The message is the gateway's sentence for the code (with a limit the gateway knows locally), and every
other header and field is dropped.

``tests/test_no_upstream_text_in_client_errors.py`` fails for a response, an ``HTTPException`` or an error builder that is
given text derived from an upstream reply or from an exception caught around a call to an upstream.
"""

from __future__ import annotations

import codecs
import datetime
import email.utils
import json
import math
import re
from typing import Any, Collection, Mapping

from starlette.responses import Response

from gateway import gateway_messages

# The sentences below are display copy in registry/gateway_messages.yml (``tables``); the keys, statuses and codes are ours.
_TABLES = gateway_messages.GATEWAY_MESSAGE_TABLES

# Fixed public reasons. A key is chosen by the caller; the text is ours.
REASONS: dict[str, str] = dict(_TABLES["client_reasons"])

# Fixed public text for the status an engine answered with, when the gateway must say that the engine refused.
STATUS_REASONS: dict[int, str] = dict(_TABLES["client_status_reasons"])

# Machine codes a client branches on, with the gateway's own sentence for each. An engine's wording is never relayed.
CODE_REASONS: dict[str, str] = dict(_TABLES["client_code_reasons"])
_SERVER_REASON = CODE_REASONS["server_error"]

# Codes the gateway's own routes put in an error. A reply that crosses the gateway again (a protocol frontend reading the
# chat route, the router behind it) keeps them; an engine that echoes one gains nothing, because each is a fixed word.
GATEWAY_CODES = frozenset({
    "browser_people_limit", "browser_person_unknown",
    "plan_tool_choice_unsupported", "plan_parallel_tools_required", "plan_tool_type_unsupported",
    "plan_strict_tools_unsupported", "plan_store_unsupported", "plan_include_unsupported", "plan_tool_results_missing",
    "endpoint_not_served",
    "litellm_content_unverified",
    "access_plan_editor_unavailable", "account_disabled", "adapter_not_registered", "adapter_required", "adapter_version_mismatch",
    "address_invalid", "admin_action_header_required", "admin_csrf_required", "admin_forbidden", "alias_policy_unavailable",
    "ambiguous_faces", "asset_missing", "backend_error", "backend_not_found", "backend_recovery_failed", "binding_unavailable", "both_methods_off",
    "builtin_disabled", "canceled", "cannot_start_model", "client_disconnected", "csrf_required", "current_model_unavailable",
    "cursor_not_found", "custom_voice_engine_unsupported", "decision_backend_error", "definition_unavailable", "engine_address_needs_confirmation",
    "engine_credential_origin_mismatch", "engine_credential_unavailable", "engine_protocol_unavailable", "export_failed",
    "face_too_small", "generated_value_unavailable", "gpu_memory_unavailable", "hosted_tool_not_supported", "idempotency_conflict", "image_client_disconnected",
    "image_generation_timeout", "image_post_processing_failed", "incomplete_rule", "invalid_client", "invalid_connection",
    "invalid_cursor", "invalid_decision", "invalid_defaults", "invalid_encoding", "invalid_engine_connection", "invalid_extension",
    "invalid_gateway_extensions", "invalid_instance", "invalid_mask_dimensions", "invalid_native_path", "invalid_prompt_memory",
    "invalid_privacy_permission", "invalid_prompt_memory_settings", "invalid_prompt_mode", "invalid_report", "invalid_request", "invalid_request_error", "invalid_retention", "invalid_sessions",
    "invalid_shots", "invalid_source", "invalid_stt_chunk_response", "invalid_stt_stream_response", "invalid_video_control",
    "invalid_workflow_extension", "item_not_found",
    "generation_mismatch", "job_canceled", "job_deleted", "keep_needs_confirmation", "keep_not_provable", "litellm_unconfigured", "login_required", "long_video_not_supported", "malformed_response",
    "media_job_assets_missing", "media_job_canceled", "media_job_failed", "media_job_not_found", "media_job_not_ready", "media_job_outputs_missing", "media_job_outputs_unavailable", "media_payload_capacity", "measurement_engine_offline", "method_not_allowed",
    "missing_file", "missing_required_image", "model_policy_schema_unavailable", "model_switch_deferred", "native_ambiguous_path",
    "native_credential_origin_mismatch", "native_credential_unavailable", "native_destination_blocked", "native_not_allowed",
    "native_not_enabled", "native_owner_only", "native_remote_forbidden", "native_request_too_large", "no_access",
    "no_asset_store", "no_face", "not_found", "not_fresh", "not_in_access_plan", "owner_needs_password", "owner_required",
    "paid_option_unsupported", "plan_stream_too_large", "pose_rewritten", "pose_risks_likeness", "previous_response_not_found", "profile_result",
    "prompt_erasure_unavailable", "prompt_not_accessible", "prompt_retention_pending", "privacy_permission_required", "provider_auth_failed", "provider_error",
    "provider_model_list_invalid", "provider_native_paid_remote_forbidden", "provider_no_sign_in_time", "provider_not_found",
    "provider_passthrough_error", "provider_sign_out_unavailable", "provider_timeout", "provider_unavailable", "rate_limited", "reauth_required", "receipt_retention_unavailable", "reconnect_required", "retry_required",
    "result_count_short", "result_refused", "reference_skipped", "reload_failed", "request_expired", "resource_admission_denied", "resource_unavailable", "route_unavailable", "same_face", "secret_needed",
    "selection_unavailable", "settings_conflict", "settings_revision_required", "shots_seconds_mismatch", "signin_unavailable",
    "stt_audio_cannot_be_split", "stt_backend_connection_lost", "stt_backend_unavailable", "stt_cancellation_capacity", "stt_chunk_attempt_failed",
    "stt_cleanup_failed", "stt_configuration_invalid", "stt_media_setup_failed", "stt_not_configured", "stt_proxy_error", "stt_request_deadline",
    "stt_request_timeout", "stt_resource_limit", "stt_response_format_not_returned", "stt_response_limit", "stt_upload_limit", "test_required", "too_many_images",
    "tts_backend_error", "unauthorized", "unsupported_audio_translation", "unsupported_media_job_content",
    "unsupported_media_job_intent", "unsupported_operation", "unsupported_response_format", "unsupported_stream_format",
    "unsupported_stream_response_format", "unsupported_stt_operation", "unsupported_variant", "user_action_header_required", "user_csrf_required",
    "video_cancel_failed", "video_canceled", "video_failed", "video_extend_not_configured", "video_extend_not_supported", "video_fps_unsupported",
    "video_generation_failed", "video_not_found", "video_not_ready", "video_remix_not_configured", "video_too_short", "video_total_length_exceeded",
    "vision_unsupported", "voice_not_available", "workflow_disabled",
    "engine_disabled", "engine_transitioning", "mode_not_found", "mode_running", "transition_unsupported", "unknown_engine", "unknown_operation", "unknown_media_job_field",
    # A declared media job's file inputs, refused at submit (gateway/declared_job_files.py).
    "asset_not_found", "file_asset_not_found", "file_disclosure_refused", "file_type_not_accepted", "files_not_accepted", "files_too_large",
    "invalid_files", "missing_file_input", "unknown_file_input",
    # A run's input files, staged on the engine before its prompt (proxy._WorkflowRunPort).
    "asset_upload_failed", "input_unavailable", "media_input_unsupported",
})

ERROR_CODES = frozenset(CODE_REASONS) | GATEWAY_CODES

# The error ``type`` values OpenAI, Anthropic and the gateway use. Anything else is replaced by the type for the status.
ERROR_TYPES = frozenset({
    "invalid_request_error", "authentication_error", "permission_error", "not_found_error", "rate_limit_error",
    "api_error", "server_error", "insufficient_quota", "overloaded_error", "request_too_large", "timeout_error",
    "upstream_error", "service_unavailable", "requests", "tokens",
})

MODEL_NOT_FOUND = CODE_REASONS["model_not_found"]

# A router that names no code says it in words. The words decide only that the model is unknown (a decision, as for an
# out-of-memory retry); the sentence and the model name that follow are ours, and the name is the caller's own.
_UNKNOWN_MODEL = re.compile(
    r"Invalid model name passed in model=\S+"
    r"|model [\"'`]?[^\s\"'`]+[\"'`]? (?:not found|does not exist)",
    re.IGNORECASE,
)

# An engine may say in words only that a text is too long for the model, and some call that their own failure (500). The
# words decide only that; the answer is ours. A busy engine, a limit on use over time or one of an account is no such thing.
_CONTEXT = r"\bcontext (?:length|window|size)\b"
_OVER = re.compile(r"\btoo (?:large|long|many)\b|\bexceed(?:s|ed|ing)?\b|\b(?:longer|larger) than\b", re.IGNORECASE)
_OF_CONTEXT = re.compile(_CONTEXT, re.IGNORECASE)
_OF_TOKENS = re.compile(r"\btokens?\b|" + _CONTEXT, re.IGNORECASE)
_TOO_LONG = re.compile(r"\b(?:input|prompt|text) (?:is |was )?too (?:large|long)\b|\bmaximum " + _CONTEXT[2:], re.IGNORECASE)
_BUSY = re.compile(r"\b(?:rate|quota|queued?|load|overloaded|busy|memory|per (?:second|minute|hour|day|week|month)"
                   r"|hourly|daily|weekly|monthly|organi[sz]ation|account|billing|credits?|allowance)\b", re.IGNORECASE)


# The app's own limit for the answer. An error that names it is about the answer, however short the chat is.
_ANSWER_LIMIT = re.compile(r"\bmax_(?:completion_|output_|new_)?tokens\b", re.IGNORECASE)
# A router can keep only the sentence and lose the error code. The two
# counts decide the comparison, never the limit we tell the caller.
_INPUT_AND_LIMIT = re.compile(
    r"\b(?:text|input|prompt) (?:has|contains) ([0-9]{1,12}) tokens?,? (?:and |but )?"
    r"(?:the |this )?model (?:takes|accepts|supports) (?:up to |at most )?([0-9]{1,12})\b(?![.,][0-9])",
    re.IGNORECASE,
)


def _says_too_long(words: str, *, embeddings: bool) -> bool:
    if _BUSY.search(words):
        return False
    parts = re.split(r"[.;]\s", words)
    if embeddings:
        return any(_TOO_LONG.search(part) or (_OVER.search(part) and _OF_TOKENS.search(part)) for part in parts) or any(
            int(used) > int(limit) > 0 for used, limit in _INPUT_AND_LIMIT.findall(words))
    # A picture can be too large too, so in a chat the words must name tokens or the context.
    return not _ANSWER_LIMIT.search(words) and any(
        (_TOO_LONG.search(part) and _OF_TOKENS.search(words)) or (_OVER.search(part) and _OF_CONTEXT.search(part)) for part in parts)


_TOO_LONG_STATUSES = frozenset({400, 413, 422})

_RETRY_AFTER_NUMBER = re.compile(r"^[0-9]{1,9}(\.[0-9]{1,3})?$")
_RETRY_AFTER_MAX = 86400
_MEDIA_TYPE = re.compile(r"[a-z0-9][a-z0-9.+\-]*/[a-z0-9][a-z0-9.+\-]*")
_CHARSET_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.:+\-]{0,31}")
# RFC 9110 parameter: ``;`` name ``=`` token or quoted-string (backslash escapes). Whitespace around ``;`` is allowed.
_PARAMETER = re.compile(r'\s*;\s*([!#$%&\'*+.^_`|~0-9a-z-]+)=("(?:[^"\\]|\\.)*"|[!#$%&\'*+.^_`|~0-9a-z-]*)', re.IGNORECASE)


def _charset_of(parameters: str) -> str | None:
    position = 0
    while position < len(parameters):
        match = _PARAMETER.match(parameters, position)
        if match is None:
            return None
        position = match.end()
        if match.group(1).lower() != "charset":
            continue
        value = match.group(2)
        if value.startswith('"'):
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        value = value.lower()
        if _CHARSET_TOKEN.fullmatch(value):
            try:
                codecs.lookup(value)
            except LookupError:
                return None
            return value
        return None
    return None


def safe_content_type(value: str | None, default: str = "application/json") -> str:
    """The media type of an engine's reply with its charset (quoted or not, in any position), nothing else it wrote.

    The reviewer found no relayed multipart success, so no ``boundary`` is kept; a path that relays one must add it.
    """
    if not isinstance(value, str) or not value.strip():
        return default
    media, _, parameters = value.strip().lower().partition(";")
    media = media.strip()
    if _MEDIA_TYPE.fullmatch(media) is None:
        return default
    charset = _charset_of(";" + parameters) if parameters else None
    return media + (f"; charset={charset}" if charset else "")


def status_reason(status: int) -> str:
    """The fixed sentence for an engine's status."""
    return STATUS_REASONS.get(status) or (_SERVER_REASON if status >= 500 else STATUS_REASONS[400])


def _default_type(status: int) -> str:
    return "invalid_request_error" if 400 <= status < 500 else "api_error"


# The type for an engine's error that named none on the list: the one OpenAI and Anthropic give the status.
_TYPE_BY_STATUS = {401: "authentication_error", 403: "permission_error", 404: "not_found_error", 429: "rate_limit_error"}


def retry_after(value: Any) -> str | None:
    """``Retry-After`` as whole seconds the gateway writes itself, from a number or an HTTP date; anything else is dropped.

    The engine's text is never passed on: only the number it stands for, at most one day.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if _RETRY_AFTER_NUMBER.fullmatch(text):
        seconds = math.ceil(float(text))
    else:
        try:
            moment = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if moment.tzinfo is None:
            return None
        seconds = math.ceil((moment - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
    return str(max(0, min(seconds, _RETRY_AFTER_MAX)))


def error_fields(
    error: Any,
    status: int | None = None,
    *,
    request_fields: Collection[str] | None = None,
    limits: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """The ``error`` object a caller gets for an error an engine named: ``message``, ``type``, ``param`` and ``code``.

    Each field is the gateway's. ``code`` and ``type`` pass only when they are in ``ERROR_CODES`` and ``ERROR_TYPES``;
    ``param`` passes only when it is a top-level field of the caller's own request (``request_fields``); the message is
    our sentence for the code, else for ``status`` (an in-stream error has none). ``limits`` carries what the gateway
    knows locally (``context_window``: the model's window from its records) and is written into the sentence.
    """
    fields = error if isinstance(error, Mapping) else {}
    raw_code, raw_type, raw_param = fields.get("code"), fields.get("type"), fields.get("param")
    code = raw_code if isinstance(raw_code, str) and raw_code in ERROR_CODES else None
    words = fields.get("message")
    if code is None and isinstance(words, str) and (status is None or status in (400, 404)) and _UNKNOWN_MODEL.search(words):
        code = "model_not_found"
    kind = raw_type if isinstance(raw_type, str) and raw_type in ERROR_TYPES else None
    param = raw_param if isinstance(raw_param, str) and request_fields is not None and raw_param in request_fields else None
    message = CODE_REASONS.get(code or "") or (status_reason(status) if status is not None else _SERVER_REASON)
    window = (limits or {}).get("context_window")
    if code == "context_length_exceeded" and isinstance(window, int) and not isinstance(window, bool) and window > 0:
        message = f"The request is longer than the model's context window of {window} tokens."
    return {"message": message,
            "type": kind or (_TYPE_BY_STATUS.get(status) or _default_type(status) if status is not None else "api_error"),
            "param": param, "code": code}


def error_code(body: bytes | str | None) -> str | None:
    """The allowlisted machine code in an engine's error body, or None."""
    try:
        parsed = json.loads(body) if body else None
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    error = parsed.get("error") if isinstance(parsed, Mapping) else None
    return error_fields(error)["code"]


def too_long_response(status: int, body: bytes | str | None, *, embeddings: bool) -> Response | None:
    """The refusal of a text that is longer than the model takes, when an engine's error says that in words only.

    It is the caller's to change, so it is a 400 with the code apps know, whatever status the engine used. ``None`` for any
    other error, and for one that names a code of ours already.

    For embeddings the input is the whole request, so words about too many tokens can only mean the input, and engines call
    it their own failure (500). In a chat such words can mean the length of the answer, so there they must name the context."""
    if status not in _TOO_LONG_STATUSES and not (embeddings and status == 500):
        return None
    try:
        parsed = json.loads(body) if body else None
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    error = parsed.get("error") if isinstance(parsed, Mapping) else None
    words = error.get("message") if isinstance(error, Mapping) else error
    if not isinstance(words, str) or not _says_too_long(words, embeddings=embeddings):
        return None
    if isinstance(error, Mapping) and error_fields(error)["code"] is not None:
        return None
    code = "context_length_exceeded"
    return _response(400, {"message": CODE_REASONS[code], "type": "invalid_request_error", "param": None, "code": code}, None, None)


def _response(status: int, error: dict[str, Any], request_id: str | None, headers: Mapping[str, str] | None) -> Response:
    out = {str(name): str(value) for name, value in (headers or {}).items()}
    if request_id:
        out.setdefault("x-request-id", str(request_id))
    return Response(content=json.dumps({"error": error}), status_code=status, media_type="application/json", headers=out)


def client_error(
    status: int,
    reason: str,
    *,
    code: str | None = None,
    error_type: str | None = None,
    param: str | None = None,
    request_id: str | None = None,
    subject: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """An OpenAI-shaped error response made of ``REASONS[reason]`` and the gateway's own ``code``.

    ``subject`` names the configured engine ("ComfyUI") the sentence is about: an operator's label, never a reply's text.
    ``param`` is the request field at fault (a name the gateway chose). ``reason`` must be a key of ``REASONS``.
    """
    text = REASONS[reason]
    message = f"{subject}: {text}" if subject else text
    error = {"message": message, "type": error_type or _default_type(status), "param": param, "code": code}
    return _response(status, error, request_id, headers)


_STT_SPLIT_REASONS = {
    "unknown_duration": 422,
    "split_failed": 502,
    "unsupported_request": 422,
}

# The only option names a split refusal may print, each with what to do about it. A name outside this table is
# dropped, so no client text or tool output reaches the message.
STT_SPLIT_BLOCKERS = {
    "more than one file": "send one file",
    "response_format=text": "use response_format=json or verbose_json",
    "response_format=srt": "use response_format=json or verbose_json",
    "response_format=vtt": "use response_format=json or verbose_json",
    "response_format": "use response_format=json or verbose_json",
    "stream": "remove stream",
    "chunking_strategy": "remove chunking_strategy",
    "include": "remove include",
    "timestamp_granularities": "remove timestamp_granularities",
    "chunking disabled": "ask the owner to turn on chunking for this engine",
}


def _stt_seconds(value: float) -> str:
    return f"{round(value, 1):g}"


def _stt_list(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" and {items[-1]}"


_STT_FORMAT_NAME = re.compile(r"[a-z_]{1,24}")


def _stt_advice(option: str, split_formats: Collection[str] | None) -> str | None:
    """What to do about one blocking option. A response_format option names only the formats the record can cut,
    when the caller knows them; with none, there is no format to suggest."""
    if split_formats is None or not option.startswith("response_format"):
        return STT_SPLIT_BLOCKERS[option]
    names = [name for name in dict.fromkeys(split_formats) if _STT_FORMAT_NAME.fullmatch(name)]
    return f"use response_format={' or '.join(names)}" if names else None


def stt_audio_cannot_be_split(
    reason: str, limit_seconds: float, *, duration_seconds: float | None = None, blocked_by: Collection[str] = (),
    split_formats: Collection[str] | None = None,
) -> Response:
    """A plain refusal built from the validated service limit and a fixed local reason, never media-tool text.

    The limit always comes from the engine record's declared maximum (a record with none is never refused).
    ``duration_seconds`` is the file's length when it is known; ``blocked_by`` names the request options that
    prevented cutting, kept only when they are keys of ``STT_SPLIT_BLOCKERS``. ``split_formats`` lists the
    response formats the engine record can cut (``stt_declared_options.capability_limits``); when given, the
    advice for a response_format option names those formats instead of the fixed table's.
    """
    status = _STT_SPLIT_REASONS[reason]
    if not math.isfinite(limit_seconds) or limit_seconds <= 0:
        raise ValueError("The STT hard maximum must be finite and positive")
    limit = _stt_seconds(limit_seconds)
    declared = f"{limit}-second maximum declared by the engine record"
    if reason == "unknown_duration":
        message = (f"The gateway could not determine this audio's duration, so it could not verify the {declared}. "
                   "The audio was not sent to the transcription engine.")
    else:
        known = duration_seconds is not None and math.isfinite(duration_seconds) and duration_seconds > 0
        subject = f"This audio is about {_stt_seconds(duration_seconds)} seconds long, which exceeds the {declared}" if known \
            else f"This audio exceeds the {declared}"
        options = [name for name in dict.fromkeys(blocked_by) if name in STT_SPLIT_BLOCKERS]
        if reason == "split_failed":
            message = (f"{subject}, and the gateway could not cut it into pieces, so it did not send it whole. "
                       f"Try again, or send audio of {limit} seconds or less.")
        elif options:
            advice = [item for item in dict.fromkeys(_stt_advice(name, split_formats) for name in options) if item]
            todo = f"To transcribe it, {_stt_list(advice)}, or send" if advice else "Send"
            message = (f"{subject}, and the request uses {_stt_list(options)}, which cannot be preserved across pieces, "
                       f"so the gateway did not send it whole. {todo} audio of {limit} seconds or less.")
        else:
            message = (f"{subject}, and the request cannot be preserved across pieces, so the gateway did not send it "
                       f"whole. Send audio of {limit} seconds or less.")
    return _response(status, {
        "message": message,
        "type": "api_error" if status >= 500 else "invalid_request_error",
        "param": None,
        "code": "stt_audio_cannot_be_split",
    }, None, None)


def upstream_error_response(
    status: int,
    body: bytes | str | None,
    headers: Mapping[str, str] | None = None,
    *,
    request_id: str | None = None,
    own_headers: Mapping[str, str] | None = None,
    request_fields: Collection[str] | None = None,
    limits: Mapping[str, int] | None = None,
) -> Response:
    """Pass an engine's error reply on to the caller without its words (decision D45).

    The caller gets the status, the error object of ``error_fields`` and ``Retry-After`` as a number. ``headers`` are the
    engine's, read only for ``Retry-After``. ``own_headers`` are the gateway's, built by the caller from values the
    gateway produced (never from the engine's headers, not even by a name prefix). Every other header is dropped.
    """
    error: Any = None
    try:
        parsed = json.loads(body) if body else None
        error = parsed.get("error") if isinstance(parsed, dict) else None
    except (ValueError, TypeError, UnicodeDecodeError):
        error = None
    out = {str(name): str(value) for name, value in (own_headers or {}).items()}
    seconds = retry_after(next((value for name, value in (headers or {}).items() if str(name).lower() == "retry-after"), None))
    if seconds is not None:
        out["retry-after"] = seconds
    return _response(status, error_fields(error, status, request_fields=request_fields, limits=limits), request_id, out)


def stream_error(error: Any, *, request_fields: Collection[str] | None = None, limits: Mapping[str, int] | None = None) -> dict[str, Any]:
    """The error object of an in-stream error event: the same fields as ``error_fields``, with no status to speak of."""
    return error_fields(error, None, request_fields=request_fields, limits=limits)


def went_wrong(payload: Any) -> bool:
    """Whether one stream event says that the answer went wrong.

    Three shapes carry an error: {"error": {...}}, a flat {"type": "error", ...} and {"object": "error", ...}."""
    if not isinstance(payload, Mapping):
        return False
    if "error" in payload:
        return payload["error"] is not None
    return "error" in (payload.get("type"), payload.get("object"))


def stream_went_wrong(data: bytes) -> bool:
    """Whether ``data``, whole server-sent events, holds an event that reports a failure."""
    if b"error" not in data:
        return False
    for line in data.decode("utf-8", errors="replace").splitlines():
        text = line.strip()
        if text.startswith("data:") and '"error"' in text:
            try:
                if went_wrong(json.loads(text.removeprefix("data:"))):
                    return True
            except ValueError:
                continue
    return False


def stream_interrupted_event(surface: str = "chat", *, sequence_number: int = 0) -> bytes:
    """The event for a stream that stopped before its answer was whole. Ending the body cleanly would make a cut answer
    look complete. ``surface`` is the caller's format: ``chat``, or ``responses``, whose error events are flat."""
    code = "upstream_stream_interrupted"
    error = {"message": CODE_REASONS[code], "type": "api_error", "param": None, "code": code}
    if surface == "responses":
        flat = {**error, "type": "error", "sequence_number": sequence_number}
        return b"event: error\ndata: " + json.dumps(flat).encode() + b"\n\n"
    return b"data: " + json.dumps({"error": error}).encode() + b"\n\n"


def rewrite_stream_errors(data: bytes, *, request_fields: Collection[str] | None = None,
                          limits: Mapping[str, int] | None = None) -> bytes:
    """``data`` is whole server-sent events; an event that carries an ``error`` is rewritten without the engine's words.

    The status of a stream is sent before its body, so an engine reports a failure inside the stream. The event goes out
    with ``error_fields`` (our message, a code and type from the fixed lists, a param only from the caller's request).
    Every other event is left as it is.
    """
    if b"error" not in data:
        return data
    text = data.decode("utf-8", errors="replace")   # the bytes go out unchanged unless an error event is rewritten
    out: list[str] = []
    changed = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if not stripped.startswith("data:") or '"error"' not in stripped:
            out.append(line)
            continue
        payload_text = stripped.removeprefix("data:").strip()
        try:
            payload = json.loads(payload_text)
        except ValueError:
            out.append(line)
            continue
        if went_wrong(payload):
            payload = {**{key: value for key, value in payload.items() if key == "type" and value == "error"},
                       "error": stream_error(payload.get("error", payload), request_fields=request_fields, limits=limits)}
            newline = line[len(line.rstrip("\r\n")):]
            out.append("data: " + json.dumps(payload, separators=(",", ":")) + newline)
            changed = True
        else:
            out.append(line)
    return "".join(out).encode("utf-8") if changed else data

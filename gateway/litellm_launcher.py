"""Pinned no-content launcher for Azizam's LiteLLM execution substrate.

This file is also mounted alone in the shipped Compose image. Never edit the
installed package. Re-verify the version and function fingerprint on upgrades.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import importlib.metadata
import inspect
import logging
import os
import sys
from pathlib import Path

SUPPORTED_VERSION = "1.86.2"
QUEUE_SOURCE_SHA256 = "0f760b1f54019de072223ac6799427e39f4291c6a29dfc20cbaad50063977c43"


class UnsupportedContentProfile(RuntimeError):
    pass


def install_no_content_shim() -> None:
    """Suppress only the unused ToolTable discovery queue; preserve accounting."""
    if importlib.metadata.version("litellm") != SUPPORTED_VERSION:
        raise UnsupportedContentProfile("LiteLLM version changed; re-verify the no-content shim before starting.")
    from litellm.proxy.db.db_spend_update_writer import DBSpendUpdateWriter

    target = getattr(DBSpendUpdateWriter, "_enqueue_tool_registry_upsert", None)
    if not inspect.isfunction(target):
        raise UnsupportedContentProfile("LiteLLM tool queue symbol changed; re-verify the no-content shim before starting.")
    try:
        fingerprint = hashlib.sha256(inspect.getsource(target).encode()).hexdigest()
    except (OSError, TypeError):
        fingerprint = "unavailable"
    if fingerprint != QUEUE_SOURCE_SHA256:
        raise UnsupportedContentProfile("LiteLLM tool queue implementation changed; re-verify the no-content shim before starting.")

    def no_tool_inventory(self, kwargs, completion_response, hashed_token=None, team_id=None) -> None:
        return None

    DBSpendUpdateWriter._enqueue_tool_registry_upsert = no_tool_inventory


def install_broken_stream_shim() -> None:
    """Report an answer that broke off. Upstream ends it with "stop", so half an answer looks whole to the app.

    An answer is whole when the engine gave a finish reason or sent ``[DONE]``. The OpenAI client drops ``[DONE]``, so
    its stream notes it. Other clients' streams keep the upstream behaviour.
    """
    from litellm.exceptions import APIConnectionError
    from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
    from openai import AsyncStream

    read_events = getattr(AsyncStream, "_iter_events", None)
    finish = getattr(CustomStreamWrapper, "finish_reason_handler", None)
    if not inspect.isasyncgenfunction(read_events) or not inspect.isfunction(finish):
        raise UnsupportedContentProfile("LiteLLM stream symbols changed; re-verify the broken-stream shim before starting.")

    async def note_done(self):
        async for event in read_events(self):
            if event.data.startswith("[DONE]"):
                self.azizam_done = True
            yield event

    def finish_or_report(self):
        stream = self.completion_stream
        if (isinstance(stream, AsyncStream) and not getattr(stream, "azizam_done", False)
                and self.received_finish_reason is None and self.intermittent_finish_reason is None):
            raise APIConnectionError(
                message="The engine's stream ended before its answer was complete.",
                llm_provider=self.custom_llm_provider or "", model=self.model or "")
        return finish(self)

    AsyncStream._iter_events = note_done
    CustomStreamWrapper.finish_reason_handler = finish_or_report


def install_refusal_shim() -> None:
    """Keep the words of a refusal, which some models send in a field of their own.

    Upstream drops every streamed piece that holds only a refusal, and moves the refusal of a whole answer into
    ``provider_specific_fields``, where apps do not look.
    """
    from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
    from litellm.types.utils import Message

    non_empty = getattr(CustomStreamWrapper, "is_chunk_non_empty", None)
    build = Message.__init__
    if (not inspect.isfunction(non_empty) or "model_response" not in inspect.signature(non_empty).parameters
            or "provider_specific_fields" not in inspect.signature(build).parameters):
        raise UnsupportedContentProfile("LiteLLM message symbols changed; re-verify the refusal shim before starting.")

    def non_empty_or_refusal(self, completion_obj, model_response, response_obj):
        return (non_empty(self, completion_obj, model_response, response_obj)
                or bool(getattr(model_response.choices[0].delta, "refusal", None)))

    @functools.wraps(build)
    def build_with_refusal(self, *args, provider_specific_fields=None, **kwargs):
        if provider_specific_fields and provider_specific_fields.get("refusal"):
            provider_specific_fields = dict(provider_specific_fields)
            kwargs["refusal"] = provider_specific_fields.pop("refusal")
        build(self, *args, provider_specific_fields=provider_specific_fields, **kwargs)

    CustomStreamWrapper.is_chunk_non_empty = non_empty_or_refusal
    Message.__init__ = build_with_refusal


def install_single_try_shim() -> None:
    """Let a setting of no repeats hold for embeddings too. Upstream reads 0 there as "not set" and repeats twice."""
    import litellm

    if not isinstance(getattr(litellm, "DEFAULT_MAX_RETRIES", None), int):
        raise UnsupportedContentProfile("LiteLLM retry default changed; re-verify the single-try shim before starting.")
    litellm.DEFAULT_MAX_RETRIES = 0


def _never_connected(error: BaseException, before: BaseException | None) -> bool:
    """Whether no connection to the engine was made, so it cannot have seen the request.

    Read from the first cause: upstream gives a connection that broke after the request was sent the same outer names.
    ``before`` is the error that was already being handled when the engine was asked; Python links it to a new one,
    and it says nothing about this engine.
    """
    import aiohttp
    import httpcore

    seen: set[int] = {id(before)}
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError,
                              httpcore.ConnectError, httpcore.ConnectTimeout)):
            return True
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return False


def install_next_engine_shim() -> None:
    """When an engine cannot be reached, ask the next engine that offers the same model.

    Upstream picks one of them for each request, and a request is sent once. This is no repeat: the engine that is off
    never got the request. An engine that was reached is never asked again, because it may charge. An engine that the
    gateway itself starts and stops is reached through the gateway, so it is not left out here when it is off.
    """
    from litellm import Router

    call = getattr(Router, "make_call", None)
    if (not inspect.iscoroutinefunction(call) or list(inspect.signature(call).parameters)[:2] != ["self", "original_function"]
            or not inspect.isfunction(getattr(Router, "get_model_list", None))
            or not inspect.isfunction(getattr(Router, "has_model_id", None))):
        raise UnsupportedContentProfile("LiteLLM router symbols changed; re-verify the next-engine shim before starting.")

    @functools.wraps(call)
    async def call_or_next(self, original_function, *args, **kwargs):
        name, before = kwargs.get("model"), sys.exc_info()[1]
        try:
            return await call(self, original_function, *args, **kwargs)
        except Exception as error:
            if not isinstance(name, str) or self.has_model_id(name) or not _never_connected(error, before):
                raise
            tried = ((kwargs.get("litellm_metadata") or kwargs.get("metadata") or {}).get("model_info") or {}).get("id")
            engines = [(row.get("model_info") or {}).get("id") for row in self.get_model_list(model_name=name) or []]
            if tried not in engines:  # which engine was asked is not known, so none can be left out
                raise
            unreachable = error
        # Outside the handler: an error of the next engine must not be linked to this one.
        for engine in engines:
            if engine == tried:
                continue
            try:
                return await call(self, original_function, *args, **{**kwargs, "model": engine})
            except Exception as error:
                if not _never_connected(error, before):
                    raise
        raise unreachable

    Router.make_call = call_or_next


def require_single_process(argv, env) -> None:
    """Spawned interpreters would import the unpatched upstream application."""
    # LiteLLM also reads DEFAULT_NUM_WORKERS_LITELLM_PROXY as the --num_workers default.
    workers = [env.get("NUM_WORKERS", "1"), env.get("DEFAULT_NUM_WORKERS_LITELLM_PROXY", "1")]
    for index, arg in enumerate(argv):
        if arg == "--reload" or arg.startswith("--reload="):
            raise ValueError("single_process_required: remove --reload and set NUM_WORKERS/--num_workers to 1")
        if arg == "--num_workers":
            workers.append(argv[index + 1] if index + 1 < len(argv) else "")
        elif arg.startswith("--num_workers="):
            workers.append(arg.partition("=")[2])
    try:
        valid = all(int(value) == 1 for value in workers)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("single_process_required: set NUM_WORKERS/--num_workers to 1 and remove --reload")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--content-proof", type=Path)
    args, cli_args = parser.parse_known_args(sys.argv[1:] if argv is None else argv)
    try:
        require_single_process(cli_args, os.environ)
    except ValueError as exc:
        print(f"[litellm-content] {exc}", file=sys.stderr)
        return 78
    try:
        install_no_content_shim()
        install_broken_stream_shim()
        install_refusal_shim()
        install_single_try_shim()
        install_next_engine_shim()
        # Upstream applies LITELLM_LOG to the handler but readiness reports
        # logger levels. Set both sides of the effective diagnostic contract.
        for name in ("LiteLLM", "LiteLLM Router", "LiteLLM Proxy"):
            logging.getLogger(name).setLevel(logging.CRITICAL)
        if args.content_proof is not None:
            # Only the managed gateway needs a PID-bound proof. The Compose
            # launcher is standalone and uses its static shipped mount instead.
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from gateway.litellm_content import write_launch_proof

            config_path = Path(cli_args[cli_args.index("--config") + 1])
            write_launch_proof(args.content_proof, config_path, os.environ)
    except UnsupportedContentProfile:
        print("[litellm-content] LiteLLM version or tool queue changed. Re-verify the pinned no-content shim; refusing to start.", file=sys.stderr)
        return 78
    except Exception:
        print("[litellm-content] No-content startup check failed; refusing to start.", file=sys.stderr)
        return 78
    # This is the installed `litellm` console entry point, in the same process
    # whose queue method was checked and patched above.
    from litellm import run_server

    sys.argv = ["litellm", *cli_args]
    run_server()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""An engine that takes a connection and never answers holds up only the work that needs it (backlog #313)."""
from __future__ import annotations

import ast
import asyncio
import os
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import proxy
from gateway.backends.cancellation import cancellation_registry
from gateway.engine_protocol import node_info

LOOKUP = node_info.lookup  # conftest may put a stand-in there for the whole run
#: These wait for an engine: a coroutine calls them only through a thread.
WAITS_FOR_AN_ENGINE = {"_build_graph_submit_payload", "_derive_ui_workflow", "_read_loaded_state", "_seed_loaded_state",
                       "_loaded_state_for", "currently_loaded_model", "currently_loaded_aux", "loaded_aux_present",
                       "_currently_loaded_aux_for", "_engine_probe_json_sync"}


def _calls_on_the_loop(source: str) -> list[str]:
    """Direct calls of a waiting function in the body of a coroutine; a nested def or lambda runs elsewhere."""
    found: list[str] = []

    def walk(node: ast.AST, on_loop: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.AsyncFunctionDef):
                walk(child, True)
            elif isinstance(child, (ast.FunctionDef, ast.Lambda)):
                walk(child, False)
            else:
                if on_loop and isinstance(child, ast.Call) and getattr(child.func, "id", None) in WAITS_FOR_AN_ENGINE:
                    found.append(f"{child.func.id} at line {child.lineno}")
                walk(child, on_loop)

    walk(ast.parse(source), False)
    return found


def test_no_coroutine_waits_for_an_engine_itself() -> None:
    assert _calls_on_the_loop("async def f():\n    _read_loaded_state('a')") == ["_read_loaded_state at line 2"]
    found = _calls_on_the_loop(Path(proxy.__file__).read_text(encoding="utf-8"))
    # The video submit builds its body itself; both its callers ask about the node types first (_learn_node_types).
    assert [call.split(" at ")[0] for call in found] == ["_build_graph_submit_payload"], found


def test_building_a_body_after_the_questions_asks_nothing_more(monkeypatch) -> None:
    asked: list[str] = []

    def fetch(_host: str, node_type: str, **_kwargs):
        asked.append(node_type)
        raise httpx.ConnectTimeout("no answer")

    for name in ("_CACHE", "_FAILED_AT", "_UNANSWERED_AT"):
        monkeypatch.setattr(node_info, name, {})
    monkeypatch.setattr(node_info, "DISK_CACHE_DIR", None)
    monkeypatch.setattr(node_info, "_fetch", fetch)
    monkeypatch.setattr(node_info, "lookup", LOOKUP)
    graph = {"1": {"class_type": "Loader", "inputs": {}}, "2": {"class_type": "Saver", "inputs": {"video": ["1", 0]}}}
    asyncio.run(proxy._learn_node_types(graph, "videos"))
    assert len(asked) == 1
    proxy._build_graph_submit_payload(graph, "videos")
    assert len(asked) == 1


def test_an_engine_that_does_not_answer_is_asked_once_for_a_whole_graph(monkeypatch, tmp_path) -> None:
    asked: list[str] = []

    def fetch(host: str, node_type: str, **_kwargs):
        asked.append(node_type)
        if host == "http://stuck":
            raise httpx.ReadTimeout("no answer")
        return {"output": [node_type]}

    for name in ("_CACHE", "_FAILED_AT", "_UNANSWERED_AT"):
        monkeypatch.setattr(node_info, name, {})
    monkeypatch.setattr(node_info, "DISK_CACHE_DIR", tmp_path)
    monkeypatch.setattr(node_info, "_fetch", fetch)
    (tmp_path / "Second.json").write_text('{"output": ["from disk"]}', encoding="utf-8")

    assert LOOKUP("http://stuck", "First") is None
    assert LOOKUP("http://stuck", "Second") == {"output": ["from disk"]}
    assert LOOKUP("http://stuck", "Third") is None
    assert asked == ["First"]
    assert LOOKUP("http://other", "Second") == {"output": ["Second"]}, "another engine is still asked"
    node_info._UNANSWERED_AT["http://stuck"] -= node_info.FAILURE_TTL + 1
    LOOKUP("http://stuck", "Third")
    assert asked == ["First", "Second", "Third"], "asked again after a minute"


def _state(model: str) -> dict:
    return {"model": model, "aux": None, "ts": time.time()}


def test_others_are_served_while_an_engine_says_what_it_has_loaded(monkeypatch) -> None:
    answer = threading.Event()
    reads: list[str] = []

    def read(backend: str) -> dict:
        reads.append(backend)
        assert answer.wait(30)
        return _state("/models/a.gguf")

    monkeypatch.setattr(proxy, "_loaded_state", {})
    monkeypatch.setattr(proxy, "_loaded_state_reads", {})
    monkeypatch.setattr(proxy, "_read_loaded_state", read)

    async def run() -> list[str]:
        waiting = [asyncio.create_task(proxy._off_the_loop(proxy.currently_loaded_model, "chat")) for _ in range(3)]
        while not reads:
            await asyncio.sleep(0.01)  # the loop turns, so another request would be served
        assert not any(task.done() for task in waiting)
        answer.set()
        return await asyncio.gather(*waiting)

    assert asyncio.run(run()) == ["/models/a.gguf"] * 3
    assert reads == ["chat"], "three requests ask once"


def test_a_read_that_began_before_a_model_change_is_thrown_away(monkeypatch) -> None:
    models = iter(["/models/old.gguf", "/models/new.gguf"])
    monkeypatch.setattr(proxy, "_loaded_state", {})
    monkeypatch.setattr(proxy, "_loaded_state_reads", {})
    monkeypatch.setattr(proxy, "_loaded_state_swaps", {})

    def read(backend: str) -> dict:
        model = next(models)
        if model == "/models/old.gguf":  # the model changes while the engine answers
            proxy._loaded_state_swaps[backend] = 1
        return _state(model)

    monkeypatch.setattr(proxy, "_read_loaded_state", read)
    assert proxy.currently_loaded_model("chat") == "/models/new.gguf"


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("failure", [httpx.ConnectError("no"), httpx.ReadTimeout("no"), proxy.ClientDisconnectedBeforeHeaders()])
def test_a_failed_chat_leaves_nothing_in_the_list_of_chats_to_cancel(stream: bool, failure: Exception) -> None:
    async def fail(_request, *, cancellation_token=None):
        raise failure

    before = set(cancellation_registry()._entries)
    with patch.dict(os.environ, {"AZIZAM_INTERNAL_LITELLM_KEY": "internal-secret"}), \
            patch.object(proxy, "inner_hop_backend_hosts", return_value={"kobold": "http://127.0.0.1:5051"}), \
            patch.object(proxy, "_service_availability_response", return_value=None), \
            patch.object(proxy, "ensure_target", AsyncMock(return_value=True)), \
            patch.object(proxy, "_internal_request_id_from_headers", return_value="req_failed_chat"), \
            patch.object(proxy, "send_llm_execution_request", fail):
        answer = TestClient(proxy.app).post(
            "/internal/litellm/local/kobold/v1/chat/completions", headers={"Authorization": "Bearer internal-secret"},
            json={"model": "openai/Qwen.gguf", "stream": stream, "messages": [{"role": "user", "content": "hi"}]})
    assert answer.status_code in {499, 503, 504}, answer.text
    assert set(cancellation_registry()._entries) == before

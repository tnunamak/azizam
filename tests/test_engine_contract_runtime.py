"""Contract v2.1 runtime cases. All process state stays in tmp_path."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import sys
import time
import threading
from types import SimpleNamespace
from pathlib import Path

import pytest
import httpx
from unittest.mock import patch

from gateway.engine_observations import ObservationReader
from gateway.engine_control import EngineControlRuntime
from gateway.engine_process import ProcessDriver
from gateway.engine_residency import ResidencyController
from gateway.engine_switch import SwitchController, SwitchUnavailable
from gateway.swap_drain import SwapDrain
from tests.support.fake_upstream.observation_client import observation_client


def run(coro):
    return asyncio.run(coro)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def engine_script(tmp_path: Path) -> Path:
    script = tmp_path / "engine.py"
    script.write_text(
        "import http.server, os, sys, time\n"
        "class Handler(http.server.BaseHTTPRequestHandler):\n"
        " def do_GET(self):\n"
        "  self.send_response(200); self.end_headers(); self.wfile.write(b'{}')\n"
        " def log_message(self, *args): pass\n"
        "if os.environ.get('TEST_SECRET'): print(os.environ['TEST_SECRET'], flush=True)\n"
        "time.sleep(float(sys.argv[2]))\n"
        "http.server.HTTPServer(('127.0.0.1', int(sys.argv[1])), Handler).serve_forever()\n"
    )
    return script


def process_service(tmp_path: Path, *, delay: float = 0) -> dict:
    port = free_port()
    return {
        "id": "fixture",
        "connection": {"address": f"http://127.0.0.1:{port}"},
        "process": {
            "driver": "process",
            "start": [sys.executable, str(engine_script(tmp_path)), str(port), str(delay)],
            "port": {"fixed": port},
            "ready_timeout_s": 1,
            "stop_timeout_s": 0.2,
            "restart": {"max_attempts": 2, "window_s": 30, "backoff_s": 0.01},
        },
        "observations": {"process_ready": {"http": {"path": "/health", "expect": 200}}},
        "residency": {"idle_owner": "gateway", "idle_stop_s": 0.1},
    }


class GatedAsyncio:
    """Control async sleeps in process-driver timer paths without wall time."""

    def __init__(self):
        self.sleeps = []
        self._new_sleep = asyncio.Event()

    async def sleep(self, delay):
        release = asyncio.Event()
        self.sleeps.append((delay, release))
        self._new_sleep.set()
        await release.wait()

    async def wait_for_sleep(self, index, *, while_running=None):
        while len(self.sleeps) <= index:
            self._new_sleep.clear()
            if len(self.sleeps) > index:
                break
            if while_running is None:
                await self._new_sleep.wait()
                continue
            notifier = asyncio.create_task(self._new_sleep.wait())
            done, _ = await asyncio.wait(
                {notifier, while_running}, return_when=asyncio.FIRST_COMPLETED
            )
            if notifier not in done:
                notifier.cancel()
                await asyncio.gather(notifier, return_exceptions=True)
                raise AssertionError("process timer completed without entering its sleep")
            await notifier
        return self.sleeps[index]

    def proxy(self):
        return SimpleNamespace(
            sleep=self.sleep,
            get_running_loop=asyncio.get_running_loop,
            current_task=asyncio.current_task,
            Lock=asyncio.Lock,
            to_thread=asyncio.to_thread,
        )


def test_process_argv_concurrent_start_and_bounded_stop(tmp_path):
    svc = process_service(tmp_path)
    driver = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)

    async def scenario():
        try:
            assert await asyncio.gather(*(driver.ensure_ready(svc, 2) for _ in range(4))) == [True] * 4
            state = json.loads((tmp_path / "state" / "fixture.json").read_text())
            assert state["pid"] > 0 and state["start_time"]
            assert state["port"] == svc["process"]["port"]["fixed"]
            assert await driver.ensure_ready(svc, 2)
        finally:
            driver.stop(svc)
        assert await driver.status(svc) == "stopped"

    run(scenario())


def test_idle_stop_keeps_gateway_event_loop_responsive(tmp_path):
    svc = process_service(tmp_path)
    svc["residency"]["idle_stop_s"] = 0.01
    import gateway.engine_process as engine_process

    driver = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)

    async def scenario():
        worker_started = asyncio.Event()
        release_worker = threading.Event()
        caller_thread = threading.current_thread()
        invoked_thread = []
        idle_task = None
        started_task = None
        gated_asyncio = GatedAsyncio()
        terminate_group = driver._terminate_group

        def blocked_termination(*args):
            invoked_thread.append(threading.current_thread())
            if invoked_thread[-1] is caller_thread:
                raise AssertionError("process termination blocked the event loop")
            loop.call_soon_threadsafe(worker_started.set)
            release_worker.wait()
            terminate_group(*args)

        try:
            assert await driver.ensure_ready(svc, 2)
            loop = asyncio.get_running_loop()
            with patch.object(engine_process, "asyncio", gated_asyncio.proxy()), \
                 patch.object(driver, "_terminate_group", side_effect=blocked_termination):
                driver.request_started(svc)
                driver.request_finished(svc)
                idle_task = driver._idle_tasks["fixture"]
                started_task = asyncio.create_task(worker_started.wait())
                _delay, release_timer = await gated_asyncio.wait_for_sleep(
                    0, while_running=idle_task
                )
                driver._last_use["fixture"] = time.monotonic() - svc["residency"]["idle_stop_s"]
                release_timer.set()
                done, _ = await asyncio.wait(
                    {idle_task, started_task}, return_when=asyncio.FIRST_COMPLETED
                )
                assert started_task in done, "event loop did not run while termination was pending"
                assert not idle_task.done()
                release_worker.set()
                await idle_task
                assert invoked_thread and invoked_thread[0] is not caller_thread
        finally:
            release_worker.set()
            for _delay, release in gated_asyncio.sleeps:
                release.set()
            if started_task is not None and not started_task.done():
                started_task.cancel()
            if idle_task is not None:
                await asyncio.gather(idle_task, return_exceptions=True)
            if started_task is not None:
                await asyncio.gather(started_task, return_exceptions=True)
            driver.stop(svc)

    run(asyncio.wait_for(scenario(), timeout=30))


def test_process_missing_probe_is_unknown_and_does_not_claim_ready(tmp_path):
    svc = process_service(tmp_path)
    svc.pop("observations")
    driver = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)
    try:
        assert run(driver.ensure_ready(svc, 0.2)) is False
        assert run(driver.health(svc)) == "unknown"
    finally:
        driver.stop(svc)


def test_process_readiness_timeout_and_disabled_command_gate(tmp_path):
    svc = process_service(tmp_path, delay=2)
    svc["process"]["ready_timeout_s"] = 0.1
    denied = ProcessDriver(state_dir=tmp_path / "denied", commands_allowed=lambda: False)
    assert run(denied.ensure_ready(svc, 0.1)) is False
    assert not (tmp_path / "denied").exists()
    driver = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)
    assert run(driver.ensure_ready(svc, 0.1)) is False
    assert run(driver.status(svc)) == "stopped"


def test_process_idle_stop_only_with_gateway_owner_and_shutdown(tmp_path):
    svc = process_service(tmp_path)
    driver = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)
    import gateway.engine_process as engine_process

    async def scenario():
        gated_asyncio = GatedAsyncio()
        try:
            assert await driver.ensure_ready(svc, 2)
            assert not driver._idle_tasks["fixture"].done()

            with patch.object(engine_process, "asyncio", gated_asyncio.proxy()):
                # The start runs in its own task, so its timer already waits on the real clock: set it again on this one.
                driver._schedule_idle("fixture", svc)
                initial_idle_task = driver._idle_tasks["fixture"]
                driver.request_started(svc)
                _delay, release_timer = await gated_asyncio.wait_for_sleep(
                    0, while_running=initial_idle_task
                )
                driver._last_use["fixture"] = (
                    time.monotonic() - 2 * svc["residency"]["idle_stop_s"]
                )
                release_timer.set()
                await initial_idle_task
                assert await driver.status(svc) == "running"

                driver.request_finished(svc)
                idle_task = driver._idle_tasks["fixture"]
                _delay, release_timer = await gated_asyncio.wait_for_sleep(
                    1, while_running=idle_task
                )
                driver._last_use["fixture"] = (
                    time.monotonic() - 2 * svc["residency"]["idle_stop_s"]
                )
                release_timer.set()
                await idle_task
                assert await driver.status(svc) == "stopped"

            svc["residency"]["idle_owner"] = "engine"
            assert await driver.ensure_ready(svc, 2)
            assert await driver.status(svc) == "running"
            driver.shutdown()
            assert await driver.status(svc) == "stopped"
        finally:
            for _delay, release in gated_asyncio.sleeps:
                release.set()
            idle_tasks = list(driver._idle_tasks.values())
            for task in idle_tasks:
                task.cancel()
            if idle_tasks:
                await asyncio.gather(*idle_tasks, return_exceptions=True)
            driver.shutdown()

    run(asyncio.wait_for(scenario(), timeout=30))


def test_process_log_redacts_declared_secret_and_stays_capped(tmp_path):
    svc = process_service(tmp_path)
    svc["process"]["env"] = {"TEST_SECRET": "test-secret-value"}
    svc["process"]["log_max_bytes"] = 1024
    driver = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)

    async def scenario():
        assert await driver.ensure_ready(svc, 2)
        driver.shutdown()

    run(scenario())
    log = (tmp_path / "state" / "fixture.log").read_bytes()
    assert b"test-secret-value" not in log
    assert b"[redacted]" in log
    assert len(log) <= 1024


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object boundary")
def test_windows_process_driver_fails_closed_without_job_object(tmp_path):
    svc = process_service(tmp_path)
    driver = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)
    assert run(driver.ensure_ready(svc, 0.1)) is False
    assert not (tmp_path / "state").exists()


def test_process_crash_restart_budget_and_orphan_adoption(tmp_path):
    svc = process_service(tmp_path)
    svc["residency"]["idle_owner"] = "engine"
    first = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)

    async def reap_supervisor(driver, pid):
        child = driver._children["fixture"]
        assert child.pid == pid
        await asyncio.to_thread(child.wait)
        # SIGKILL reaches the supervisor and the engine one after the other: the supervisor can be reaped
        # while the engine still holds its port, and a start then finds the port in use and refuses.
        # Wait for the condition the restart depends on, with a bound that only a hung kernel reaches.
        port = svc["process"]["port"]["fixed"]
        deadline = time.monotonic() + 30
        while ProcessDriver._port_in_use("127.0.0.1", port):
            assert time.monotonic() < deadline, "the killed engine still holds its port"
            await asyncio.sleep(0.005)

    async def scenario():
        assert await first.ensure_ready(svc, 2)
        pid = json.loads((tmp_path / "state" / "fixture.json").read_text())["pid"]
        second = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)
        assert await second.ensure_ready(svc, 2)
        assert json.loads((tmp_path / "state" / "fixture.json").read_text())["pid"] == pid
        os.killpg(pid, signal.SIGKILL)
        await reap_supervisor(first, pid)
        assert await second.ensure_ready(svc, 2)
        restarted = json.loads((tmp_path / "state" / "fixture.json").read_text())["pid"]
        os.killpg(restarted, signal.SIGKILL)
        await reap_supervisor(second, restarted)
        assert await second.ensure_ready(svc, 2)
        restarted = json.loads((tmp_path / "state" / "fixture.json").read_text())["pid"]
        os.killpg(restarted, signal.SIGKILL)
        await reap_supervisor(second, restarted)
        assert await second.ensure_ready(svc, 2) is False

    try:
        run(scenario())
    finally:
        first.stop(svc)


def test_process_boot_recovery_adopts_matching_recipe_and_terminates_disabled_one(tmp_path):
    svc = process_service(tmp_path)
    svc["residency"]["idle_owner"] = "engine"
    original = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)

    async def scenario():
        assert await original.ensure_ready(svc, 2)
        adopted = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)
        adopted.recover({"fixture": svc})
        assert await adopted.status(svc) == "running"
        disabled = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: False)
        disabled.recover({"fixture": svc})
        assert await disabled.status(svc) == "stopped"

    try:
        run(scenario())
    finally:
        original.stop(svc)


def test_adopted_process_that_never_passes_readiness_is_stopped(tmp_path):
    svc = process_service(tmp_path)
    svc["residency"]["idle_owner"] = "engine"
    original = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)

    async def scenario():
        assert await original.ensure_ready(svc, 2)
        svc["observations"]["process_ready"]["http"]["expect"] = 201
        adopted = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True)
        assert await adopted.ensure_ready(svc, 0.05) is False
        assert await adopted.status(svc) == "stopped"

    try:
        run(scenario())
    finally:
        original.stop(svc)


def test_process_readiness_probe_respects_total_deadline(tmp_path):
    svc = process_service(tmp_path)
    import gateway.engine_process as engine_process
    now = [0.0]

    class ImmediateProbe:
        async def read(self, *_args):
            return type("Fact", (), {"known": True, "value": True})()

    driver = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True,
                           observations=ImmediateProbe())
    budgets = []

    async def expire_at_deadline(awaitable, *, timeout):
        budgets.append(timeout)
        now[0] += timeout
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise asyncio.TimeoutError

    with patch.object(engine_process, "time", SimpleNamespace(monotonic=lambda: now[0])), \
         patch.object(engine_process.asyncio, "wait_for", side_effect=expire_at_deadline):
        assert run(driver._ready(svc, 0.01)) is False
    assert budgets == pytest.approx([0.01])


@pytest.mark.skipif(os.name != "posix", reason="Linux process groups")
def test_stop_kills_term_ignoring_descendant_after_leader_exits(tmp_path):
    child_pid_file = tmp_path / "child.pid"
    script = tmp_path / "group.py"
    script.write_text(
        "import os, signal, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])\n"
        "open(sys.argv[1], 'w').write(str(child.pid))\n"
        "time.sleep(30)\n"
    )
    svc = process_service(tmp_path)
    svc["process"]["start"] = [sys.executable, str(script), str(child_pid_file)]

    class Ready:
        async def read(self, *_args):
            return type("Fact", (), {"known": True, "value": True})()

    driver = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True,
                           observations=Ready())
    child_pid = None
    group_pid = None
    try:
        assert run(driver.ensure_ready(svc, 1))
        group_pid = json.loads((tmp_path / "state" / "fixture.json").read_text())["pid"]
        for _ in range(100):
            if child_pid_file.exists():
                child_pid = int(child_pid_file.read_text())
                break
            time.sleep(0.01)
        assert child_pid is not None
        driver.stop(svc)
        for _ in range(100):
            try:
                state = Path(f"/proc/{child_pid}/stat").read_text().split(") ", 1)[1]
            except FileNotFoundError:  # The process was reaped between checks: it is gone.
                break
            if state.startswith("Z"):
                break
            time.sleep(0.01)
        else:
            pytest.fail("TERM-ignoring descendant survived gateway stop")
    finally:
        driver.stop(svc)
        if group_pid:
            try:
                os.killpg(group_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.skipif(os.name != "posix", reason="Linux process groups")
def test_stop_recovers_descendant_after_leader_crashes_first(tmp_path):
    child_pid_file = tmp_path / "child.pid"
    script = tmp_path / "crash.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])\n"
        "open(sys.argv[1], 'w').write(str(child.pid))\n"
        "time.sleep(0.05)\n"
    )
    svc = process_service(tmp_path)
    svc["process"]["start"] = [sys.executable, str(script), str(child_pid_file)]

    class Ready:
        async def read(self, *_args):
            return type("Fact", (), {"known": True, "value": True})()

    driver = ProcessDriver(state_dir=tmp_path / "state", commands_allowed=lambda: True,
                           observations=Ready())
    group_pid = None
    try:
        assert run(driver.ensure_ready(svc, 1))
        group_pid = json.loads((tmp_path / "state" / "fixture.json").read_text())["pid"]
        for _ in range(100):
            if child_pid_file.exists() and not Path(f"/proc/{group_pid}/stat").exists():
                break
            time.sleep(0.01)
        child_pid = int(child_pid_file.read_text())
        driver.stop(svc)
        for _ in range(100):
            try:
                state = Path(f"/proc/{child_pid}/stat").read_text().split(") ", 1)[1]
            except FileNotFoundError:  # The process was reaped between checks: it is gone.
                break
            if state.startswith("Z"):
                break
            time.sleep(0.01)
        else:
            pytest.fail("descendant survived leader crash and gateway cleanup")
    finally:
        driver.stop(svc)
        if group_pid:
            try:
                os.killpg(group_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_residency_deadline_includes_control_and_observation_wait():
    import gateway.engine_residency as engine_residency

    now = [0.0]
    waits = []

    async def initial_observation(_name):
        return False

    async def slow_invoke(_op, _args):
        raise AssertionError("the control operation should be stopped by its deadline")

    async def deadline_wait_for(awaitable, *, timeout):
        waits.append(timeout)
        if len(waits) == 1:
            result = await awaitable
            now[0] += 0.006
            return result
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise asyncio.TimeoutError

    controller = ResidencyController(invoke=slow_invoke, observe=initial_observation)
    service = {"residency": {"load": {"op": "load"},
                             "load_deadline": {"stall_s": 0.01, "max_s": 0.02}}}
    with patch.object(engine_residency, "time", SimpleNamespace(monotonic=lambda: now[0])), \
         patch.object(engine_residency.asyncio, "wait_for", side_effect=deadline_wait_for):
        assert run(controller.load(service)) is False
    assert waits == pytest.approx([0.01, 0.004])


def test_declared_http_switch_reaches_fake_peer_and_keeps_scope_locked():
    selected = ["old"]
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/select":
            selected[0] = json.loads(request.content)["model"]
            return httpx.Response(204)
        if request.url.path == "/state":
            return httpx.Response(200, json={"selected": selected[0], "ready": True})
        return httpx.Response(404)

    factory = observation_client(handler)
    service = {
        "id": "fixture", "connection": {"address": "http://fixture.test:18091"},
        "offerings": [{"id": "old"}, {"id": "new"}],
        "protocol_operations": {"select": {"method": "POST", "path": "/select"}},
        "observations": {
            "selected": {"http": {"path": "/state", "expect": 200, "select": "/selected"}},
            "offering_ready": {"http": {"path": "/state", "expect": 200, "select": "/ready"}},
        },
    }
    selection = {"mode": "switch", "switch": {"call": "select", "args": {"model": "new"},
                 "observe_selected": "selected", "queue_wait_s": 0.01}}
    runtime = EngineControlRuntime(service, drain=SwapDrain(),
        lock_for=lambda _scope: lock, observations=ObservationReader(client_factory=factory),
        client_factory=factory)
    lock = asyncio.Lock()

    async def scenario():
        lease = await runtime.select("new", selection)
        assert selected == ["new"]
        assert not lock.locked()  # the scope is exclusive only while the selection changes
        lease.release()

    run(scenario())
    assert calls == [("GET", "/state"), ("POST", "/select"),
                     ("GET", "/state"), ("GET", "/state")]


def test_control_operation_refuses_unallowlisted_file_path():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(204)

    service = {"connection": {"address": "http://fixture.test:18091"},
               "protocol_operations": {"load": {"method": "POST", "path": "/load"}}}
    runtime = EngineControlRuntime(service, drain=SwapDrain(), lock_for=lambda _scope: asyncio.Lock(),
                                   client_factory=observation_client(handler))
    with pytest.raises(ValueError, match="allowlisted"):
        run(runtime.invoke("load", {"file_path": "/other/model.gguf"}))
    assert calls == []


def test_non_owner_cannot_change_executable_control_recipe(tmp_path):
    from gateway.admin_api import AdminContext
    from gateway.admin_runtime import AdminSQLiteStore

    old = {"services": {"fixture": {"id": "fixture", "config": {}}}}
    changed = {"services": {"fixture": {"id": "fixture", "config": {
        "protocol_operations": {"switch": {"method": "POST", "path": "/control"}}
    }}}}
    store = AdminSQLiteStore(path=tmp_path / "admin.db")
    actor = AdminContext(subject="admin", roles=frozenset({"admin"}))
    with patch("gateway.admin_runtime.service_registry.normalize_service_registry", return_value=changed), \
         patch.object(store, "get_service_registry", return_value=old):
        with pytest.raises(PermissionError, match="owner"):
            store._settle_credential_bindings(changed, actor)


def test_non_owner_cannot_hide_control_recipe_behind_empty_top_level(tmp_path):
    from gateway.admin_api import AdminContext
    from gateway.admin_runtime import AdminSQLiteStore

    old = {"services": {"fixture": {"id": "fixture", "protocol_operations": {}, "config": {}}}}
    changed = {"services": {"fixture": {"id": "fixture", "protocol_operations": {},
        "config": {"protocol_operations": {"switch": {"method": "POST", "path": "/control"}}}}}}
    store = AdminSQLiteStore(path=tmp_path / "admin.db")
    actor = AdminContext(subject="admin", roles=frozenset({"admin"}))
    with patch("gateway.admin_runtime.service_registry.normalize_service_registry", return_value=changed), \
         patch.object(store, "get_service_registry", return_value=old):
        with pytest.raises(PermissionError, match="owner"):
            store._settle_credential_bindings(changed, actor)


@pytest.mark.parametrize("location", ["top_level", "config"])
def test_non_owner_cannot_move_connection_with_existing_secret(tmp_path, location):
    from gateway.admin_api import AdminContext
    from gateway.admin_runtime import AdminSQLiteStore

    def record(address):
        connection = {"address": address, "credentials": {"control": {
            "secret_ref": "os.environ/ENGINE_CONTROL_TOKEN", "origin": address}}}
        return {"id": "fixture", "config": {"connection": connection}} if location == "config" else {
            "id": "fixture", "connection": connection, "config": {}}

    old = {"services": {"fixture": record("https://operator.example")}}
    changed = {"services": {"fixture": record("https://attacker.example")}}
    store = AdminSQLiteStore(path=tmp_path / "admin.db")
    actor = AdminContext(subject="admin", roles=frozenset({"admin"}))
    with patch("gateway.admin_runtime.service_registry.normalize_service_registry", return_value=changed), \
         patch.object(store, "get_service_registry", return_value=old):
        with pytest.raises(PermissionError, match="owner"):
            store._settle_credential_bindings(changed, actor)


def test_control_operation_refuses_nested_absolute_path():
    service = {"connection": {"address": "http://fixture.test:18091"},
               "protocol_operations": {"load": {"method": "POST", "path": "/load"}}}
    runtime = EngineControlRuntime(service, drain=SwapDrain(), lock_for=lambda _scope: asyncio.Lock())
    with pytest.raises(ValueError, match="allowlisted"):
        run(runtime.invoke("load", {"options": {"model_path": "/etc/passwd"}}))


@pytest.mark.parametrize("file_path", ["../../etc/passwd", "~/private/model.gguf"])
def test_control_operation_refuses_relative_or_home_path_outside_roots(tmp_path, file_path):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(204)

    service = {"connection": {"address": "http://fixture.test:18091"},
               "control_file_roots": [str(tmp_path / "allowed")],
               "protocol_operations": {"load": {"method": "POST", "path": "/load"}}}
    runtime = EngineControlRuntime(service, drain=SwapDrain(), lock_for=lambda _scope: asyncio.Lock(),
                                   client_factory=observation_client(handler))
    with pytest.raises(ValueError, match="allowlisted"):
        run(runtime.invoke("load", {"options": {"model_path": file_path}}))
    assert calls == []


def test_switch_preparation_waits_for_previous_response_lease():
    selected = ["old"]
    prepared = []

    async def invoke(_name, args):
        selected[0] = args["model"]

    async def observe(_name):
        return selected[0]

    async def prepare():
        prepared.append("load")
        return True

    controller = SwitchController(drain=SwapDrain(), invoke=invoke, observe=observe)
    service = {"id": "fixture", "offerings": [{"id": "old"}, {"id": "new"}]}
    new = {"mode": "switch", "switch": {"call": "select", "args": {"model": "new"},
           "observe_selected": "selected", "queue_wait_s": 0.02, "drain_timeout_s": 0.02}}
    old = {"mode": "switch", "switch": {"call": "select", "args": {"model": "old"},
           "observe_selected": "selected", "queue_wait_s": 0.02, "drain_timeout_s": 0.02}}

    async def scenario():
        first = await controller.select(service, "new", new, prepare=prepare)
        with pytest.raises(SwitchUnavailable):
            await controller.select(service, "old", old, prepare=prepare)
        assert prepared == ["load"]
        first.release()

    run(scenario())


def test_control_credential_is_bound_to_connection_origin():
    from gateway.engine_credentials import credential_headers

    service = {"connection": {"address": "http://fixture.test:18091",
               "credentials": {"control": {"secret_ref": "fixture-secret",
                   "origin": "http://fixture.test:18091", "header": "Authorization",
                   "scheme": "Bearer"}}}}
    with patch("gateway.engine_credentials.secret_store.get_provider_secret",
               return_value="fixture-value") as get_secret:
        assert credential_headers(service, "control") == {"Authorization": "Bearer fixture-value"}
        assert get_secret.call_args.kwargs["expected_origin"] == "http://fixture.test:18091"
        service["connection"]["address"] = "http://other.test:18091"
        with pytest.raises(ValueError, match="origin"):
            credential_headers(service, "control")
        assert get_secret.call_count == 1


def test_control_runtime_reads_nested_registry_projection():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(204)

    service = {"config": {
        "connection": {"address": "http://fixture.test:18091"},
        "protocol_operations": {"wake": {"method": "POST", "path": "/wake"}},
    }}
    runtime = EngineControlRuntime(service, drain=SwapDrain(), lock_for=lambda _scope: asyncio.Lock(),
                                   client_factory=observation_client(handler))
    run(runtime.invoke("wake", {}))
    assert calls == [("POST", "/wake")]


def test_observations_are_unknown_without_probe_and_inventory_is_not_residency():
    reader = ObservationReader()
    assert run(reader.read({"connection": {"address": "http://127.0.0.1:1"}}, "resident")).known is False
    assert reader.inventory_means({"inventory": {"means": "available"}}) == "available"
    assert reader.inventory_means({"inventory": {"http": {"path": "/models"}}}) == "unknown"


def test_http_observation_uses_expected_status_and_json_pointer():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url)))
        return httpx.Response(200, json={"data": [{"id": "a"}, {"id": "b"}], "resident": False})

    reader = ObservationReader(client_factory=observation_client(handler))
    svc = {"connection": {"address": "http://fixture.test:18091"}, "observations": {
        "inventory": {"http": {"path": "/v1/models", "expect": 200, "select": "/data/*/id"},
                      "means": "available"},
        "resident": {"http": {"path": "/state", "expect": 200, "select": "/resident"}},
        "selected": {"http": {"path": "/state", "expect": 201, "select": "/selected"}},
    }}

    async def scenario():
        assert (await reader.read(svc, "inventory")).value == ["a", "b"]
        assert (await reader.read(svc, "resident")).value is False
        assert (await reader.read(svc, "selected")).known is False

    run(scenario())
    assert seen == [("GET", "http://fixture.test:18091/v1/models"),
                    ("GET", "http://fixture.test:18091/state"),
                    ("GET", "http://fixture.test:18091/state")]


def test_switch_refuses_unknown_name_and_holds_lease_through_stream():
    calls = []
    selected = ["old"]
    drain = SwapDrain()

    async def invoke(op, args):
        calls.append((op, args))
        selected[0] = args["model"]

    async def observe(name):
        return selected[0] if name == "selected" else True

    controller = SwitchController(drain=drain, invoke=invoke, observe=observe)
    svc = {"id": "scope", "offerings": [{"id": "old"}, {"id": "new"}]}
    selection = {"mode": "switch", "switch": {"call": "select", "args": {"model": "new"},
                 "observe_selected": "selected", "exclusive_scope": "scope",
                 "drain_timeout_s": 0.2, "queue_wait_s": 0.2, "on_failure": "restore"}}

    async def stream():
        yield b"first"
        yield b"last"

    async def scenario():
        with pytest.raises(ValueError):
            await controller.select(svc, "missing", selection)
        assert calls == []
        lease = await controller.select(svc, "new", selection)
        chunks = lease.hand_off(stream())
        assert await chunks.__anext__() == b"first"
        with pytest.raises(SwitchUnavailable) as caught:
            await controller.select(svc, "old", {**selection, "switch": {**selection["switch"],
                "args": {"model": "old"}, "queue_wait_s": 0.01}})
        assert caught.value.retry_after_s > 0
        assert caught.value.status_code == 503
        assert caught.value.headers["Retry-After"]
        assert [chunk async for chunk in chunks] == [b"last"]
        second = await controller.select(svc, "old", {**selection, "switch": {**selection["switch"],
            "args": {"model": "old"}}})
        second.release()
        assert calls == [("select", {"model": "new"}), ("select", {"model": "old"})]

    run(scenario())


def test_switch_restores_previous_selection_after_failed_verification():
    selected = ["old"]
    calls = []

    async def invoke(_op, args):
        calls.append(args["model"])
        selected[0] = args["model"]

    async def observe(_name):
        return "wrong" if selected[0] == "new" else selected[0]

    controller = SwitchController(drain=SwapDrain(), invoke=invoke, observe=observe)
    svc = {"id": "scope", "offerings": [{"id": "old"}, {"id": "new"}]}
    selection = {"mode": "switch", "switch": {"call": "select", "args": {"model": "new"},
                 "observe_selected": "selected", "on_failure": "restore"}}
    with pytest.raises(SwitchUnavailable):
        run(controller.select(svc, "new", selection))
    assert calls == ["new", "old"]


def test_switch_restores_after_a_control_call_that_raises():
    calls = []
    selected = ["old"]

    async def invoke(_op, args):
        calls.append(args["model"])
        selected[0] = args["model"]
        if args["model"] == "new":
            raise RuntimeError("reply lost after switch")

    async def observe(_name):
        return selected[0]

    controller = SwitchController(drain=SwapDrain(), invoke=invoke, observe=observe)
    svc = {"id": "scope", "offerings": [{"id": "old"}, {"id": "new"}]}
    selection = {"mode": "switch", "switch": {"call": "select", "args": {"model": "new"},
                 "observe_selected": "selected", "on_failure": "restore"}}
    with pytest.raises(SwitchUnavailable):
        run(controller.select(svc, "new", selection))
    assert calls == ["new", "old"]


@pytest.mark.parametrize("prepare_result", [False, True])
def test_switch_restores_original_selection_when_preparation_changes_it(prepare_result):
    selected = ["old"]
    calls = []

    async def invoke(_op, args):
        calls.append(args["model"])
        selected[0] = args["model"]
        if args["model"] == "new":
            raise RuntimeError("switch failed")

    async def observe(_name):
        return selected[0]

    async def prepare():
        selected[0] = "new"
        return prepare_result

    controller = SwitchController(drain=SwapDrain(), invoke=invoke, observe=observe)
    svc = {"id": "scope", "offerings": [{"id": "old"}, {"id": "new"}]}
    selection = {"mode": "switch", "switch": {"call": "select", "args": {"model": "new"},
                 "observe_selected": "selected", "on_failure": "restore"}}
    with pytest.raises(SwitchUnavailable):
        run(controller.select(svc, "new", selection, prepare=prepare))
    assert calls == (["new", "old"] if prepare_result else ["old"])
    assert selected == ["old"]


def test_residency_unload_requires_resident_false_and_load_has_max_deadline():
    calls = []
    resident = [True]

    async def invoke(op, _args):
        calls.append(op)

    async def observe(name):
        return resident[0] if name == "resident" else None

    controller = ResidencyController(invoke=invoke, observe=observe)
    svc = {"residency": {"unload": {"op": "unload"}, "load": {"op": "load"},
                         "load_deadline": {"stall_s": 0.01, "max_s": 0.03, "progress": "none"}}}
    assert run(controller.unload(svc)) is False
    resident[0] = False
    assert run(controller.unload(svc)) is True
    assert run(controller.load(svc)) is False
    assert calls == ["unload", "unload", "load"]

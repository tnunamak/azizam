#!/usr/bin/env python3
"""Run any local System One server on demand: a queue in front of it, and no memory held while nobody uses it.

    systemone_front.py --port 8027 --upstream-port 8028 --model-id NAME -- COMMAND [ARGUMENT ...]

COMMAND is the model server. It must listen on 127.0.0.1 at the upstream port, answer ``GET /health`` with
``{"status": "ok", "model": NAME}`` and ``POST /v1/systemone``. The front checks each request, lets one at a time
through, keeps the caller's deadline, and answers health itself, so a server that is computing still looks alive.

It ends itself, and with it the model server, after ``--idle-exit-s`` without a request or on ``POST /unload``.
Whoever needs it next starts it again.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engines import decision_engine_server as base
from gateway import decision_engine

MESSAGE_LIMIT = 300


class Activity:
    """Whether a request is running. Stopping is decided under the same lock, so no request starts on a stopping server."""

    def __init__(self) -> None:
        self._lock = threading.Condition()
        self._active = 0
        self._last = time.monotonic()
        self.stopping = False

    def ready(self) -> None:
        """The idle time counts from here, not from the start of a server that may take a while to load."""
        with self._lock:
            self._last = time.monotonic()

    def begin(self) -> bool:
        with self._lock:
            if self.stopping:
                return False
            self._active += 1
            return True

    def end(self) -> None:
        with self._lock:
            self._active -= 1
            self._last = time.monotonic()
            self._lock.notify_all()

    def stop_if_free(self, idle_s: float = 0.0) -> bool:
        """Begin to stop when no request runs and none has for ``idle_s``. True only for the caller that began it."""
        with self._lock:
            if self.stopping or self._active or time.monotonic() - self._last < idle_s:
                return False
            self.stopping = True
            return True

    def wait_until_free(self, timeout_s: float) -> bool:
        with self._lock:
            return self._lock.wait_for(lambda: not self._active, timeout_s)

    def stop_now(self) -> None:
        with self._lock:
            self.stopping = True


def end_child(process: subprocess.Popen[Any]) -> None:
    """End the model server and everything it started. Returns only when the server is gone."""
    def tell(sign: int) -> None:
        try:
            os.killpg(process.pid, sign)
        except ProcessLookupError:
            pass

    tell(signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    tell(signal.SIGKILL)
    process.wait()


class FrontHandler(base.Handler):
    residency = "on_demand"
    activity: Activity
    upstream: str
    shut_down: Any

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/unload":
            self._unload()
            return
        if not self.activity.begin():
            self.close_connection = True
            self._json(529, decision_engine.error_body("The decision engine is stopping.", code="overloaded",
                                                       kind="server_error"), headers={"Retry-After": "1"})
            return
        try:
            super().do_POST()
        finally:
            self.activity.end()

    def _unload(self) -> None:
        self.close_connection = True
        if not self.activity.stop_if_free():
            self._json(409, decision_engine.error_body("A request is running.", code="engine_busy", kind="server_error"))
            return
        try:
            end_child(self.llama_process)
            self._json(200, {"status": "unloaded"})
        finally:
            self.shut_down()

    def _answer(self, req: Any, body: Mapping[str, Any], started: float, deadline: float) -> Mapping[str, Any]:
        try:
            out = base._post_json_cancellable(self.upstream, "/v1/systemone", body, deadline=deadline,
                                              cancel_check=self._client_disconnected)
        except base.UpstreamStatusError as exc:
            if 400 <= exc.status < 500:
                raise decision_engine.DecisionInputError(_message(exc.body), code="invalid_request") from exc
            raise RuntimeError(f"The model server answered HTTP {exc.status}.") from exc
        if not isinstance(out, dict) or out.get("model") != self.model_id:
            raise RuntimeError("The model server did not answer with the configured model.")
        return out


def _message(body: bytes) -> str:
    """The reason in an error answer, under any of the usual names."""
    try:
        value: Any = json.loads(body)
    except ValueError:
        value = None
    if isinstance(value, dict):
        value = value.get("detail") or value.get("error") or value.get("message")
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("message") or value.get("msg")
    return value[:MESSAGE_LIMIT] if isinstance(value, str) and value else "The model server refused the request."


def gpu_index(placement: str) -> str | None:
    """The card of ``cuda:N``, or None for the processor."""
    if placement == "cpu":
        return None
    kind, _, index = placement.partition(":")
    if kind != "cuda" or not (index.isascii() and index.isdecimal()):
        raise ValueError("placement must be cpu or cuda:N")
    return index


def free_gpu_mib(index: str) -> int | None:
    """Free memory of one card in MiB, or None when it cannot be read."""
    try:
        done = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits", "-i", index],
                              capture_output=True, text=True, timeout=5, check=True)
        return int(done.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def tell_service_manager(address: str | None, state: str) -> None:
    """Tell systemd how far this process is, when it asked to know (``Type=notify``)."""
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(state.encode(), address)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a local System One server on demand, with a queue in front.")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--upstream-port", type=int, required=True, help="where the model server listens")
    parser.add_argument("--model-id", required=True, help="the model name the server reports")
    parser.add_argument("--placement", default="cpu", help="cpu or cuda:N; the server sees that card as its first")
    parser.add_argument("--min-free-gpu-mib", type=int, default=0, help="do not start with less free memory on the card")
    parser.add_argument("--idle-exit-s", type=float, default=600.0, help="0 keeps it running")
    parser.add_argument("--startup-timeout-s", type=float, default=120.0)
    parser.add_argument("--request-timeout-s", type=float, default=base.DEFAULT_REQUEST_TIMEOUT_S)
    parser.add_argument("--max-concurrent", type=int, default=base.MAX_CONCURRENT_REQUESTS,
                        help="requests that may run or wait; the next one is told to try again")
    parser.add_argument("command", nargs="+", help="after --: the model server and its arguments")
    args = parser.parse_args(argv)
    try:
        gpu_index(args.placement)
    except ValueError as exc:
        parser.error(str(exc))
    if args.request_timeout_s <= 0 or args.max_concurrent <= 0 or args.idle_exit_s < 0:
        parser.error("the request time and the queue must be more than 0, and the idle time not less than 0")
    return args


def _refuse(reason: str, **facts: Any) -> int:
    print(json.dumps({"event": "systemone-front-refused", "reason": reason, **facts}), file=sys.stderr, flush=True)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    base.apply_limits(args)
    index = gpu_index(args.placement)
    if index is not None and args.min_free_gpu_mib > 0:
        free = free_gpu_mib(index)
        if free is None or free < args.min_free_gpu_mib:
            return _refuse("gpu_memory_unknown" if free is None else "gpu_memory_low", gpu=index, free_mib=free,
                           needed_mib=args.min_free_gpu_mib)
    if not base._port_is_available("127.0.0.1", args.upstream_port):
        return _refuse("upstream_port_in_use", port=args.upstream_port)

    activity = Activity()
    server: base.DecisionThreadingHTTPServer | None = None
    manager = os.environ.pop("NOTIFY_SOCKET", None)  # for this process, not for the model server
    # The order of nvidia-smi, so that the card that was checked is the card that is used.
    env = {**os.environ, "CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": index or ""}
    child: subprocess.Popen[Any] | None = None

    def shut_down() -> None:
        # Not from the thread that serves: shutdown() waits for that thread.
        threading.Thread(target=server.shutdown, daemon=True).start()

    def on_signal(_signum: int, _frame: Any) -> None:
        if activity.stopping:
            return  # already ending: a second signal must not interrupt that
        activity.stop_now()
        if server is None:
            raise SystemExit(0)  # the finally below ends the child
        shut_down()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    try:
        child = subprocess.Popen(args.command, env=env, stdout=sys.stderr, stderr=sys.stderr, start_new_session=True)
        if not base.wait_health(args.upstream_port, args.startup_timeout_s, expected_model=args.model_id, process=child):
            return _refuse("model_server_not_ready", exit_code=child.poll())
        FrontHandler.activity = activity
        FrontHandler.upstream = f"http://127.0.0.1:{args.upstream_port}"
        FrontHandler.shut_down = staticmethod(shut_down)
        FrontHandler.model_id = args.model_id
        FrontHandler.engine = "cpu" if index is None else "gpu"
        FrontHandler.placement = args.placement
        FrontHandler.llama_process = child
        server = base.DecisionThreadingHTTPServer(("127.0.0.1", args.port), FrontHandler)

        activity.ready()

        def watch_child() -> None:
            child.wait()
            if not activity.stopping:  # whoever began to stop also ends the front, after its answer
                shut_down()

        def watch_idle() -> None:
            while not activity.stop_if_free(args.idle_exit_s):
                if activity.stopping:
                    return
                time.sleep(min(1.0, args.idle_exit_s / 4))
            shut_down()

        threading.Thread(target=watch_child, daemon=True).start()
        if args.idle_exit_s:
            threading.Thread(target=watch_idle, daemon=True).start()
        tell_service_manager(manager, "READY=1")
        print(json.dumps({"event": "systemone-front-ready", "port": args.port, "model": args.model_id}), flush=True)
        server.serve_forever(poll_interval=0.1)
        return 0 if activity.stopping else _refuse("model_server_ended", exit_code=child.poll())
    finally:
        activity.stop_now()
        if child is not None:
            end_child(child)
            # A request that ran on the server now fails at once. Its caller gets that answer before this process ends.
            activity.wait_until_free(5)


if __name__ == "__main__":
    raise SystemExit(main())

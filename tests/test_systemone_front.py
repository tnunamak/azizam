"""The front runs a real model server process: queue, deadline, errors, idle end, unload and the check for card memory."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from engines import systemone_front as front

ROOT = Path(__file__).resolve().parent.parent
CHILD = '''
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status); self.send_header("Content-Length", str(len(data))); self.end_headers()
        try: self.wfile.write(data)
        except OSError: pass
    def do_GET(self): self.send(200, {"status": "ok", "model": "model-a"})
    def do_POST(self):
        if len(self.headers.get_all("Host")) != 1: return self.send(400, {"detail": "invalid HTTP request"})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        state = body["state"]
        if state == "die": os._exit(3)
        if state == "refuse": return self.send(400, {"detail": "too many options"})
        if state == "refuse as a list": return self.send(422, {"detail": [{"loc": ["body"], "msg": "field required"}]})
        if state == "broken": return self.send(500, {"detail": "secret trace"})
        if isinstance(state, (int, float)): time.sleep(state)
        self.send(200, {"model": "model-b" if state == "other" else "model-a", "answers": {"q": {"type": "noul", "noul": 0.5}},
                        "usage": {"input_tokens": 1, "output_tokens": 0}, "card": os.environ["CUDA_VISIBLE_DEVICES"]})
open(sys.argv[2], "w").write(str(os.getpid()))
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
'''
# The front ends itself with SIGTERM when its input closes, so it also ends when the test does.
DRIVER = """
import os, runpy, signal, sys, threading
def wait():
    sys.stdin.read()
    os.kill(os.getpid(), signal.SIGTERM)
threading.Thread(target=wait, daemon=True).start()
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Front:
    def __init__(self, tmp_path, *options, path=None, notify=None):
        self.port, upstream = _free_port(), _free_port()
        self.pid_file = tmp_path / "child.pid"
        script = tmp_path / "child.py"
        script.write_text(CHILD)
        env = {**os.environ, "PATH": f"{path}:{os.environ['PATH']}"} if path else dict(os.environ)
        if notify:
            env["NOTIFY_SOCKET"] = notify
        self.process = subprocess.Popen(
            [sys.executable, "-c", DRIVER, str(ROOT / "engines" / "systemone_front.py"), "--port", str(self.port), "--upstream-port", str(upstream),
             "--model-id", "model-a", *options, "--", sys.executable, str(script), str(upstream), str(self.pid_file)],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def ready(self):
        line = self.process.stdout.readline()
        assert "systemone-front-ready" in line, self.process.stderr.read()
        return self

    def post(self, state="x", path="/v1/systemone", deadline_ms=None):
        body = {"model": "model-a", "state": state, "questions": {"q": {"type": "noul", "instructions": "Yes?"}}}
        headers = {"Content-Type": "application/json"}
        if deadline_ms is not None:
            headers["x-decision-deadline-ms"] = str(deadline_ms)
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return response.status, json.loads(response.read()), response.headers
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read()), exc.headers

    def in_background(self, state):
        answers = []
        thread = threading.Thread(target=lambda: answers.append(self.post(state)))
        thread.start()
        return thread, answers

    def child_is_gone(self) -> bool:
        return not Path(f"/proc/{int(self.pid_file.read_text())}").exists()

    def terminate(self) -> int:
        self.process.stdin.close()
        return self.process.wait(timeout=20)


@pytest.fixture
def start(tmp_path):
    started = []

    def make(*options, **kwargs):
        started.append(Front(tmp_path, *options, **kwargs))
        return started[-1]

    yield make
    for item in started:
        item.terminate()
        item.process.stdout.close()
        item.process.stderr.close()


def test_answers_and_errors_of_the_model_server(start):
    item = start().ready()
    status, body, headers = item.post()
    assert (status, body["answers"]["q"]["noul"], headers["x-decision-engine"], body["card"]) == (200, 0.5, "cpu", "")
    status, body, _ = item.post("refuse")
    assert (status, body["error"]["message"]) == (422, "too many options")
    status, body, _ = item.post("refuse as a list")
    assert (status, body["error"]["message"]) == (422, "field required")
    status, body, _ = item.post("broken")
    assert status == 502 and "secret trace" not in json.dumps(body)
    assert item.post("other")[0] == 502  # another model answered
    assert item.terminate() == 0
    assert item.child_is_gone()


def test_a_request_past_its_deadline_ends_and_the_next_one_works(start):
    item = start().ready()
    began = time.monotonic()
    assert item.post(5.0, deadline_ms=200)[0] == 504
    assert time.monotonic() - began < 4.5
    assert item.post()[0] == 200


def test_a_full_queue_says_try_again_and_a_busy_server_is_not_unloaded(start):
    item = start("--max-concurrent", "1", "--idle-exit-s", "1").ready()
    thread, answers = item.in_background(3.0)
    time.sleep(1.3)  # longer than the idle time: a running request counts as use
    status, _, headers = item.post()
    assert (status, headers["Retry-After"]) == (529, "1")
    assert item.post(path="/unload")[0] == 409
    thread.join()
    assert answers[0][0] == 200
    assert item.process.wait(timeout=20) == 0, "it ends itself when nobody uses it"
    assert item.child_is_gone()


def test_unload_answers_after_the_model_server_is_gone(start):
    item = start().ready()
    assert item.post(path="/unload")[:2] == (200, {"status": "unloaded"})
    assert item.child_is_gone()
    assert item.process.wait(timeout=20) == 0


def test_a_waiting_caller_gets_an_answer_when_the_front_is_told_to_end(start):
    item = start().ready()
    thread, answers = item.in_background(8.0)
    time.sleep(0.8)
    assert item.terminate() == 0
    thread.join()
    assert answers and answers[0][0] == 502


def test_the_end_of_the_model_server_is_a_failure(start):
    item = start().ready()
    assert item.post("die")[0] == 502
    assert item.process.wait(timeout=20) == 1


@pytest.mark.parametrize(("free", "starts"), [("9000", True), ("4000", False), ("[N/A]", False)])
def test_starts_only_with_enough_free_memory_on_the_card(start, tmp_path, free, starts):
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "nvidia-smi").write_text(f'#!/bin/sh\n[ "$4" = 1 ] && echo "{free}"\n')
    (tools / "nvidia-smi").chmod(0o755)
    item = start("--placement", "cuda:1", "--min-free-gpu-mib", "5000", path=tools)
    if starts:
        _, body, headers = item.ready().post()
        assert (body["card"], headers["x-decision-engine"]) == ("1", "gpu")
    else:
        assert item.process.wait(timeout=20) == 1
        assert not item.pid_file.exists()


def test_no_request_starts_once_stopping_has_begun():
    activity = front.Activity()
    assert activity.begin() and not activity.stop_if_free()
    activity.end()
    assert not activity.stop_if_free(60)
    assert activity.stop_if_free() and not activity.stop_if_free()
    assert not activity.begin()


@pytest.mark.parametrize("bad", [["--placement", "gpu"], ["--placement", "cuda:"], ["--max-concurrent", "0"], ["--idle-exit-s", "-1"]])
def test_options_are_checked_before_anything_starts(bad):
    with pytest.raises(SystemExit):
        front.parse_args(["--port", "1", "--upstream-port", "2", "--model-id", "m", *bad, "--", "server"])


def test_the_service_manager_hears_that_it_is_ready_and_nothing_after_a_failed_start(start, tmp_path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as manager:
        # A name without a file: a path under tmp_path can be longer than a socket address may be.
        name = f"systemone-front-test-{os.getpid()}-{time.monotonic_ns()}"
        manager.bind("\0" + name)
        manager.settimeout(10)
        start(notify="@" + name).ready()
        assert manager.recv(100) == b"READY=1"
        failed = start("--startup-timeout-s", "0.01", notify="@" + name)
        assert failed.process.wait(timeout=20) == 1
        manager.setblocking(False)
        with pytest.raises(BlockingIOError):
            manager.recv(100)

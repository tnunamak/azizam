"""A child's pipes are closed once, by the loop that holds them, and a request can always let go of them.

off_loop_spawn.py keeps main's fix for the uvloop double close (the loop gets its own duplicate of each
pipe's descriptor, and the gateway closes the child's file once). These tests run the real module on
uvloop and asyncio. They cover that fix under load (no unrelated open file is closed), that each pipe
is closed exactly once, that Child.close() lets go of the pipes whatever a descendant does with its
end, that a slow reader keeps all its data, and that a cancelled start or stream leaves no child running.
"""
import asyncio
import io
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from gateway import off_loop_spawn

REPO_ROOT = Path(__file__).resolve().parents[1]

def _run(scenario, loop_name: str):
    if loop_name == "uvloop":
        import uvloop

        return asyncio.run(scenario(), loop_factory=uvloop.new_event_loop)
    return asyncio.run(scenario())


def _wait_until(predicate, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _record_kills(monkeypatch) -> list[int]:
    """The hermetic sandbox fails every os.kill, so a kill is recorded here instead of sent."""
    killed: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(pid))
    return killed


# --- the race ------------------------------------------------------------------------------------

SPAWNS = 150


@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_spawning_children_closes_no_file_that_another_thread_opened(loop_name, tmp_path):
    """Other threads and loop tasks keep opening files while children start and finish. A file that is
    closed under its owner fails its next read with EBADF, and a spawn that loses a pipe fails too.
    Before the fix this failed on uvloop in a few seconds; asyncio never failed."""
    victim = tmp_path / "victim"
    victim.write_bytes(b"x" * 64)
    stop = threading.Event()
    victim_errors: list[str] = []
    spawn_errors: list[str] = []

    def hold_and_read(pause):
        with victim.open("rb") as handle:
            pause()
            handle.read(16)

    def thread_churn():
        while not stop.is_set():
            try:
                hold_and_read(lambda: time.sleep(0.0003))
            except (OSError, ValueError) as error:
                victim_errors.append("thread:" + repr(error)[:80])

    async def loop_churn():
        while not stop.is_set():
            try:
                handle = victim.open("rb")
            except (OSError, ValueError) as error:
                victim_errors.append("open:" + repr(error)[:80])
                continue
            await asyncio.sleep(0.0003)
            try:
                handle.read(16)
            except (OSError, ValueError) as error:
                victim_errors.append("loop:" + repr(error)[:80])
            finally:
                try:
                    handle.close()
                except OSError:
                    pass

    async def scenario():
        churners = [threading.Thread(target=thread_churn, daemon=True) for _ in range(2)]
        for churner in churners:
            churner.start()
        loop_task = asyncio.create_task(loop_churn())
        try:
            for index in range(SPAWNS):
                try:
                    # A pipe that lost its descriptor can leave a read waiting for ever, so each spawn has a bound.
                    async with asyncio.timeout(5):
                        child = await off_loop_spawn.start(["/bin/true"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                        await child.stdout.read()
                        await child.stderr.read()
                        await child.wait()
                except Exception as error:  # noqa: BLE001 - every failure is a finding
                    spawn_errors.append(f"{index}:{type(error).__name__}:{error!r}"[:100])
                    break  # one lost pipe is the finding; do not wait out more timeouts
        finally:
            stop.set()
            await loop_task
            for churner in churners:
                churner.join(5)

    _run(scenario, loop_name)

    assert victim_errors == [] and spawn_errors == [], (
        f"{loop_name}: {len(victim_errors)} files closed under their owner {victim_errors[:3]}, "
        f"{len(spawn_errors)} spawn errors {spawn_errors[:3]}")


# --- ownership -----------------------------------------------------------------------------------

class _OwnerRecordingReader(io.BufferedReader):
    """A child pipe that records the name of each thread that closes it."""

    closes: list[str]

    def close(self):
        self.closes.append(threading.current_thread().name)
        super().close()


class _OwnerRecordingWriter(io.BufferedWriter):
    closes: list[str]

    def close(self):
        self.closes.append(threading.current_thread().name)
        super().close()


def _record_pipe_owners(monkeypatch) -> list[subprocess.Popen]:
    """Every child's pipes record each close. The list holds the children, in start order."""
    real_popen = subprocess.Popen
    children: list[subprocess.Popen] = []

    class RecordingPopen(real_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for name, kind in (("stdin", _OwnerRecordingWriter), ("stdout", _OwnerRecordingReader), ("stderr", _OwnerRecordingReader)):
                pipe = getattr(self, name)
                if pipe is not None:
                    wrapped = kind(pipe.detach())
                    wrapped.closes = []
                    setattr(self, name, wrapped)
            children.append(self)

    monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
    return children


def _pipes(popen: subprocess.Popen) -> list[Any]:
    return [pipe for pipe in (popen.stdin, popen.stdout, popen.stderr) if pipe is not None]


def _assert_each_pipe_closed_once(popen: subprocess.Popen) -> None:
    for pipe in _pipes(popen):
        assert pipe.closed
        assert len(pipe.closes) == 1, f"closed {len(pipe.closes)} times: {pipe.closes}"


@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_every_pipe_is_closed_exactly_once_and_close_is_safe_to_repeat(loop_name, monkeypatch):
    """The ownership check that does not depend on timing: one close per pipe, however the child's
    streams and the child end, and Child.close() twice changes nothing."""
    children = _record_pipe_owners(monkeypatch)

    async def scenario():
        child = await off_loop_spawn.start(["sh", "-c", "cat; echo err >&2"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        popen = children[-1]
        child.stdin.write(b"abc")
        child.stdin.close()
        assert await child.stdout.read() == b"abc"
        assert await child.stderr.read() == b"err\n"
        await child.wait()
        child.close()
        child.close()  # a second close is harmless
        await asyncio.sleep(0.05)  # the loop gets every chance to close what it should not own
        return popen

    _assert_each_pipe_closed_once(_run(scenario, loop_name))


@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_the_public_surface_the_callers_use_works(loop_name):
    """read(n), readline, read to EOF, write, drain, close and wait_closed, with the exit code after the pipes end."""

    async def scenario():
        child = await off_loop_spawn.start(["sh", "-c", "cat; echo done >&2"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        child.stdin.write(b"one\ntwo\n")
        await child.stdin.drain()
        assert await child.stdout.readline() == b"one\n"
        assert await child.stdout.read(2) == b"tw"

        async def feed():  # cat echoes what it reads, so the output is read while the input is still going in
            child.stdin.write(b"x" * 1_000_000)
            await child.stdin.drain()
            child.stdin.close()
            await child.stdin.wait_closed()

        feeder = asyncio.ensure_future(feed())
        rest = await child.stdout.read()
        await feeder
        assert rest == b"o\n" + b"x" * 1_000_000
        assert await child.stdout.read(10) == b""  # EOF stays EOF
        assert await child.stderr.read() == b"done\n"
        return await child.wait(), child.returncode

    assert _run(scenario, loop_name) == (0, 0)


# --- backpressure and a slow consumer ------------------------------------------------------------

@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_a_consumer_that_reads_nothing_holds_a_bounded_amount_and_the_child_waits(loop_name):
    total = 3_000_000
    limit = 64 * 1024  # the StreamReader's default: it pauses the pipe above twice this, and one read adds up to 256 KiB

    async def scenario():
        child = await off_loop_spawn.start(["head", "-c", str(total), "/dev/zero"], stdout=subprocess.PIPE)
        await asyncio.sleep(0.5)
        held = len(child.stdout._buffer)  # noqa: SLF001 - the point is what stays buffered on the loop
        assert child.returncode is None, "the child finished, so nothing held it back"
        got = 0
        while chunk := await child.stdout.read(65536):
            got += len(chunk)
        await child.wait()
        return held, got

    held, got = _run(scenario, loop_name)
    assert 0 < held <= 2 * limit + 256 * 1024, f"{held} bytes buffered with no reader"
    assert got == total


@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_a_slow_consumer_gets_every_byte_after_the_child_has_exited(loop_name):
    """The child exits with its output unread (a client catching up on audio). Nothing is dropped and no
    error appears, however long the consumer takes. The reader holds twice its 64 KiB limit and the smallest
    pipe Linux gives holds 4 KiB (a user with very many open pipes gets no larger ones), so the child can always exit."""
    total = 2 * 65536 + 4000

    async def scenario():
        child = await off_loop_spawn.start(["head", "-c", str(total), "/dev/zero"], stdout=subprocess.PIPE)
        assert await asyncio.wait_for(child.wait(), 10) == 0
        await asyncio.sleep(0.3)
        data = bytearray()
        while chunk := await child.stdout.read(700):
            data += chunk
            await asyncio.sleep(0)
        return len(data)

    assert _run(scenario, loop_name) == total


@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_a_writer_waits_for_a_child_that_has_not_started_reading(loop_name):
    async def scenario():
        child = await off_loop_spawn.start(["sh", "-c", "sleep 0.4; cat >/dev/null"], stdin=subprocess.PIPE)
        child.stdin.write(b"x" * 2_000_000)
        drained = asyncio.ensure_future(child.stdin.drain())
        await asyncio.sleep(0.15)
        waiting = not drained.done()
        await asyncio.wait_for(drained, 10)
        child.stdin.close()
        await asyncio.wait_for(child.stdin.wait_closed(), 10)
        return waiting, await child.wait()

    assert _run(scenario, loop_name) == (True, 0)


# --- cancellation, descendants, start failure ----------------------------------------------------

@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_a_cancelled_reader_does_not_stop_the_stream_and_the_pipes_close_once_at_the_end(loop_name, monkeypatch):
    children = _record_pipe_owners(monkeypatch)

    async def scenario():
        child = await off_loop_spawn.start(["sh", "-c", "sleep 0.3"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        pending = asyncio.ensure_future(child.stdout.read())
        await asyncio.sleep(0.05)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert child.returncode is None
        assert await asyncio.wait_for(child.stdout.read(), 10) == b""  # EOF when the child ends
        await child.wait()
        child.stdin.close()
        child.close()
        await asyncio.sleep(0.05)

    _run(scenario, loop_name)

    _assert_each_pipe_closed_once(children[-1])


@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_a_descendant_that_holds_the_pipe_open_cannot_hold_it_after_the_caller_closes(loop_name, monkeypatch):
    """The child exits, but a descendant keeps stdout open for 3 s. A read is waiting on the pipe. Closing
    the child ends that read at once, and each pipe was closed once."""
    children = _record_pipe_owners(monkeypatch)

    async def scenario():
        child = await off_loop_spawn.start(["sh", "-c", "sleep 3 2>/dev/null </dev/null & echo hi"], stdout=subprocess.PIPE)
        assert await child.stdout.readline() == b"hi\n"
        assert await child.wait() == 0
        pending = asyncio.ensure_future(child.stdout.read())
        await asyncio.sleep(0.1)
        assert not pending.done(), "the descendant should still hold the pipe"
        child.close()
        assert await asyncio.wait_for(pending, 5) == b""
        await asyncio.sleep(0.05)
        return children[-1]

    _assert_each_pipe_closed_once(_run(scenario, loop_name))


def test_a_descendant_that_holds_the_pipe_does_not_hold_the_gateway_open():
    """The child exits, but a descendant keeps its stdout open for 8 s and nobody closes the child.
    The interpreter still exits at once: no thread waits on that pipe."""
    script = (
        "import asyncio, subprocess, sys\n"
        "from gateway import off_loop_spawn\n"
        "async def main():\n"
        "    child = await off_loop_spawn.start(['sh', '-c', 'sleep 8 2>/dev/null </dev/null & echo hi'], stdout=subprocess.PIPE)\n"
        "    assert await child.stdout.readline() == b'hi\\n'\n"
        "    assert await child.wait() == 0\n"
        "asyncio.run(main())\n"
    )
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT, env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
                          capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr.decode()[-500:]
    assert time.monotonic() - started < 6, "the interpreter waited for the descendant's pipe"


def test_a_start_cancelled_while_it_spawns_cleans_up_even_when_the_loop_has_closed(monkeypatch):
    """The caller is cancelled while the spawn is gated, and the loop closes before the spawn finishes.
    The spawn's own thread then kills the child, reaps it and closes its pipes, with no loop."""
    children = _record_pipe_owners(monkeypatch)
    killed = _record_kills(monkeypatch)
    recording_popen = subprocess.Popen
    started, release = threading.Event(), threading.Event()

    class GatedPopen(recording_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)  # the child exists from here on
            started.set()
            release.wait(10)

    monkeypatch.setattr(subprocess, "Popen", GatedPopen)

    async def scenario():
        task = asyncio.ensure_future(off_loop_spawn.start(["sleep", "0.5"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        await asyncio.to_thread(started.wait, 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())  # the loop is closed when this returns
    release.set()

    popen = children[-1]
    assert _wait_until(lambda: killed), "the child was not killed"
    assert killed == [popen.pid]
    assert _wait_until(lambda: popen.poll() is not None), "the child was not reaped"
    assert _wait_until(lambda: all(pipe.closed for pipe in _pipes(popen))), "a pipe was left open"
    assert all(len(pipe.closes) == 1 for pipe in _pipes(popen))


def test_a_started_child_whose_result_loses_a_tie_with_cancellation_is_handed_to_discard():
    """await_with_cancellation: the operation finishes in the same step that a cancellation waiter does.
    The result is not dropped on the floor: discard gets it."""
    from gateway import stt_chunking

    discarded: list[str] = []

    async def operation():
        await asyncio.sleep(0)
        return "child"

    async def waiter():
        await asyncio.sleep(0)

    async def scenario():
        with pytest.raises(stt_chunking.SttCancelled):
            await stt_chunking.await_with_cancellation(operation(), cancellation_waiters=[waiter], discard=discarded.append)

    asyncio.run(scenario())
    assert discarded == ["child"]


@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_a_failure_while_the_pipes_are_handed_over_kills_and_reaps_the_child_and_closes_every_pipe_once(loop_name, monkeypatch):
    children = _record_pipe_owners(monkeypatch)
    killed = _record_kills(monkeypatch)
    real_reader = off_loop_spawn._reader
    made = []

    async def reader(loop, pipe, held):
        if len(made) == 1:  # the stderr pipe
            raise RuntimeError("cannot take the pipe")
        made.append(1)
        return await real_reader(loop, pipe, held)

    monkeypatch.setattr(off_loop_spawn, "_reader", reader)

    async def scenario():
        with pytest.raises(RuntimeError, match="cannot take the pipe"):
            await off_loop_spawn.start(["sh", "-c", "sleep 0.3"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        await asyncio.sleep(0.05)  # the transports close on the loop

    _run(scenario, loop_name)

    popen = children[-1]
    assert _wait_until(lambda: killed), "the child was not killed"
    assert killed == [popen.pid]
    assert _wait_until(lambda: popen.poll() is not None), "the child was not reaped"
    _assert_each_pipe_closed_once(popen)


@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_a_child_that_dies_during_a_blocked_write_fails_the_drain(loop_name):
    """2 MB does not fit the pipe, so the write is blocked when the child exits. The drain raises a
    connection error instead of waiting for ever."""

    async def scenario():
        child = await off_loop_spawn.start(["sh", "-c", "sleep 0.3"], stdin=subprocess.PIPE)
        child.stdin.write(b"x" * 2_000_000)
        drained = asyncio.ensure_future(child.stdin.drain())
        await asyncio.sleep(0.1)
        assert not drained.done(), "the write was not blocked"
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(drained, 10)
        child.stdin.close()
        await child.wait()

    _run(scenario, loop_name)


# --- cancellation edges found in review --------------------------------------------------------------


@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_a_started_child_is_discarded_when_cancellation_lands_while_the_waiters_wind_down(loop_name):
    """The operation has finished; the caller is cancelled while the cancellation waiters are being
    cancelled. The caller never gets the result, so the discard callback must receive it."""
    from gateway import stt_chunking

    async def scenario():
        result = object()
        discarded: list[object] = []
        release = asyncio.Event()

        async def finished_operation():
            return result

        async def slow_to_stop_waiter():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()  # holds the wind-down open long enough to cancel the caller
                raise

        caller = asyncio.create_task(stt_chunking.await_with_cancellation(
            finished_operation(), cancellation_waiters=(slow_to_stop_waiter,), discard=discarded.append))
        for _ in range(10):
            await asyncio.sleep(0)
        caller.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert discarded == [result]

    _run(scenario, loop_name)


@pytest.mark.parametrize("loop_name", ["uvloop", "asyncio"])
def test_cancelling_a_speech_stream_during_its_exit_grace_kills_the_encoder_and_closes_its_pipes(loop_name, monkeypatch):
    """An encoder that ends its output but keeps running is given a grace period to exit. Cancelling the
    stream then must still kill it and close its pipes, not leave it running."""
    from gateway import speech_stream

    killed = _record_kills(monkeypatch)
    children = _record_pipe_owners(monkeypatch)
    # Closes its output at once, then lingers (the sandbox cannot deliver the kill, so it exits by itself).
    monkeypatch.setattr(speech_stream, "ffmpeg_pcm_command",
                        lambda src_rate, fmt: [sys.executable, "-c", "import os, time; os.close(1); time.sleep(1)"])

    async def scenario():
        async def no_audio():
            return
            yield b""

        async def consume():
            async for _ in speech_stream.transcode_pcm_stream(no_audio(), src_rate=24000, response_format="mp3"):
                pass

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.3)  # output has ended; the stream is in its grace wait
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)

    _run(scenario, loop_name)
    assert len(children) == 1
    assert killed == [children[0].pid]
    assert all(pipe.closed for pipe in _pipes(children[0]))


def test_a_start_cancelled_while_its_spawn_is_queued_never_forks_the_child(monkeypatch):
    """Every spawn worker is busy, so the start waits in the queue; cancelled there, its child is never made."""
    spawned_argv = []
    real_popen = subprocess.Popen

    class RecordingPopen(real_popen):
        def __init__(self, args, *rest, **kwargs):
            spawned_argv.append(list(args))
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
    release = threading.Event()
    workers = off_loop_spawn._SPAWN_POOL._max_workers
    busy = [off_loop_spawn._SPAWN_POOL.submit(release.wait, 10) for _ in range(workers)]

    async def scenario():
        task = asyncio.ensure_future(off_loop_spawn.start(["true", "queued-spawn"]))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(scenario())
    finally:
        release.set()
    for future in busy:
        future.result(10)
    time.sleep(0.1)  # a spawn still queued would run now that the workers are free
    assert ["true", "queued-spawn"] not in spawned_argv

"""Start and run child processes without blocking the event loop.

asyncio.create_subprocess_exec starts a child through the loop. Under uvloop that forks the whole
gateway on the loop thread. The fork copies the page tables of all the memory the gateway holds,
about 0.05 ms per MB resident, and the loop waits for all of it. The stdlib spawn (subprocess.Popen)
uses vfork, which copies none of them, and takes about 5 ms at any size. So the spawn runs on a
worker thread, and the child's pipes stay on the loop, as asyncio's own pipe transports do. One
thread per child waits for its exit, as the stdlib's ThreadedChildWatcher does. Those threads are
daemons, so a child still running at shutdown does not hold the process open.

Under uvloop the loop must own each pipe's fd alone (see _for_loop): uvloop closes the fd and then
closes the file object it was given, which closes the same fd number a second time. By then another
thread may hold that number for its own file, and the second close shuts it. In the gateway that
broke receipt and history writes ("Bad file descriptor") and then aborted the whole process.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import os
import subprocess
import threading
from typing import Any, Callable, Sequence

# A spawn is quick, so a small pool is enough and nothing waits on it for long.
_SPAWN_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="child-spawn")


class Child:
    """The part of asyncio.subprocess.Process the gateway uses, for a child that subprocess.Popen started.

    close() ends the loop's hold on the child's pipes now. Call it when done with the child, whatever
    the child or a grandchild is doing with its end of them. Output already buffered stays readable,
    and after it a read sees EOF. Input still queued is dropped, unless stdin was closed already: then
    the queue is still written, as asyncio does, and the child's exit ends it.
    """

    def __init__(self, popen: subprocess.Popen, *, stdin, stdout, stderr, loop: asyncio.AbstractEventLoop,
                 closers: Sequence[Callable[[], None]] = ()) -> None:
        self._popen = popen
        self._closers = tuple(closers)
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.pid = popen.pid
        self._exited: asyncio.Future[int] = loop.create_future()
        threading.Thread(target=self._wait_for_exit, args=(loop,), name=f"child-wait-{popen.pid}", daemon=True).start()

    @property
    def returncode(self) -> int | None:
        return self._popen.returncode

    async def wait(self) -> int:
        # Shielded: a waiter that is cancelled does not stop the others from getting the exit code.
        return await asyncio.shield(self._exited)

    def send_signal(self, sig: int) -> None:
        self._popen.send_signal(sig)

    def terminate(self) -> None:
        self._popen.terminate()

    def kill(self) -> None:
        self._popen.kill()

    def close(self) -> None:
        """Close every pipe now, on the loop thread. Safe to call again."""
        for closer in self._closers:
            closer()

    def _wait_for_exit(self, loop: asyncio.AbstractEventLoop) -> None:
        code = self._popen.wait()
        try:
            loop.call_soon_threadsafe(_settle, self._exited, code)
        except RuntimeError:  # the loop has closed, so nothing is waiting for the exit
            pass


async def start(argv: Sequence[str], **kwargs: Any) -> Child:
    """Start argv with the keyword arguments subprocess.Popen takes, and return it as a Child.

    The spawn runs on _SPAWN_POOL. A start that is cancelled while its spawn is still running kills
    the child that spawn makes, and closes its pipes, from the spawn's own thread: that does not
    depend on the loop still running.
    """
    loop = asyncio.get_running_loop()
    spawned = _SPAWN_POOL.submit(functools.partial(subprocess.Popen, list(argv), **kwargs))
    try:
        popen = await asyncio.shield(asyncio.wrap_future(spawned, loop=loop))
    except asyncio.CancelledError:
        if not spawned.cancel():  # a spawn still queued is dropped; one already running is discarded when it ends
            spawned.add_done_callback(_discard_child_of_cancelled_start)
        raise
    held: list[tuple[Any, Callable[[], None]]] = []  # each pipe the loop took, with how to let it go
    try:
        stdin = await _writer(loop, popen.stdin, held) if popen.stdin is not None else None
        stdout = await _reader(loop, popen.stdout, held) if popen.stdout is not None else None
        stderr = await _reader(loop, popen.stderr, held) if popen.stderr is not None else None
        return Child(popen, stdin=stdin, stdout=stdout, stderr=stderr, loop=loop, closers=[closer for _, closer in held])
    except BaseException:
        for _, closer in held:
            closer()
        taken = {id(pipe) for pipe, _ in held}
        for pipe in (popen.stdin, popen.stdout, popen.stderr):  # one that the loop did not take
            if pipe is not None and id(pipe) not in taken and not pipe.closed:
                pipe.close()
        try:
            _SPAWN_POOL.submit(_kill_and_reap, popen)
        except RuntimeError:  # the pool is shut down: the interpreter is exiting
            _kill_and_reap(popen)
        raise


async def run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """subprocess.run on a worker thread, awaited.

    The timeout kills the child and raises subprocess.TimeoutExpired, as subprocess.run does. Cancelling
    the caller does not stop the child, as with asyncio's subprocess: the run is left to finish.
    """
    loop = asyncio.get_running_loop()
    answer: asyncio.Future = loop.create_future()

    def work() -> None:
        try:
            outcome = (True, subprocess.run(list(argv), **kwargs))
        except BaseException as error:  # noqa: BLE001 - handed to the awaiting caller
            outcome = (False, error)
        try:
            loop.call_soon_threadsafe(_settle, answer, outcome)
        except RuntimeError:  # the loop has closed, so nothing is waiting for the answer
            pass

    threading.Thread(target=work, name="child-run", daemon=True).start()
    ok, value = await answer
    if ok:
        return value
    raise value


class _LoopOwnedFd:
    """A pipe end that only the event loop closes: close() does nothing."""

    def __init__(self, fd: int) -> None:
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    def close(self) -> None:
        pass


def _for_loop(loop: asyncio.AbstractEventLoop, pipe):
    """What to hand loop.connect_read_pipe or connect_write_pipe for one of a child's pipes.

    asyncio's pipe transports close the object they are given, once, and that closes the fd. uvloop's
    close the fd themselves (libuv) and then also close the object they were given
    (UVSocketHandle._close in uvloop/handles/handle.pyx). For a file object that is a second close(2)
    of the same number, and in between another thread can have opened a file that got that number.
    So under uvloop the loop gets its own duplicate of the fd, in an object whose close() does
    nothing, and the child's file object is closed here, once. If the loop refuses the pipe before it
    takes the fd, the duplicate stays open: a leaked fd is harmless, a second close is not.
    """
    if type(loop).__module__.partition(".")[0] != "uvloop":
        return pipe
    fd = os.dup(pipe.fileno())
    pipe.close()
    return _LoopOwnedFd(fd)


def _abort_unless_closing(transport: asyncio.WriteTransport) -> None:
    """Drop what is still queued and close. A write transport that is already closing (its stdin was
    closed) is left to finish: asyncio's abort() on one that has fully closed raises AttributeError."""
    if not transport.is_closing():
        transport.abort()


async def _reader(loop: asyncio.AbstractEventLoop, pipe, held: list[tuple[Any, Callable[[], None]]]) -> asyncio.StreamReader:
    reader = asyncio.StreamReader(loop=loop)
    transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader, loop=loop), _for_loop(loop, pipe))
    held.append((pipe, transport.close))
    return reader


async def _writer(loop: asyncio.AbstractEventLoop, pipe, held: list[tuple[Any, Callable[[], None]]]) -> asyncio.StreamWriter:
    protocol = asyncio.StreamReaderProtocol(asyncio.StreamReader(loop=loop), loop=loop)
    transport, _ = await loop.connect_write_pipe(lambda: protocol, _for_loop(loop, pipe))
    held.append((pipe, functools.partial(_abort_unless_closing, transport)))
    return asyncio.StreamWriter(transport, protocol, None, loop)


def _settle(future: asyncio.Future, value: Any) -> None:
    if not future.done():
        future.set_result(value)


def _discard_child_of_cancelled_start(spawned: concurrent.futures.Future) -> None:
    """Runs on the thread that finished the spawn (or the caller's, if it had finished). Needs no loop."""
    if spawned.cancelled() or spawned.exception() is not None:
        return
    try:
        _SPAWN_POOL.submit(_kill_and_reap, spawned.result(), close_pipes=True)
    except RuntimeError:  # the pool is shut down: the interpreter is exiting
        _kill_and_reap(spawned.result(), close_pipes=True)


def _kill_and_reap(popen: subprocess.Popen, close_pipes: bool = False) -> None:
    try:
        popen.kill()
        popen.wait()
    finally:
        if close_pipes:  # no transport holds these yet, and this thread is the only one that does
            for pipe in (popen.stdin, popen.stdout, popen.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

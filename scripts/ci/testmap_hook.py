"""Record which repository code this Python process runs and which repository files it reads.

A recorded test run (scripts/ci/testmap_record.py) installs this file as `sitecustomize` in a private copy of the test
venv, so every Python process of the run records itself, with any environment and however it ends: each fact is written
when it is first seen. The runner puts ROOT (the checkout) and OUT (the directory for the records) above this text.

One line per fact: `F path qualname` (a function, class body or `<module>` started), `O path` (a file was read as text)
and `L path` (a directory was listed), separated by tabs.
"""

import fcntl
import os
import sys
import time

ROOT = globals().get("ROOT", "")
OUT = globals().get("OUT", "")
SKIPPED_PARTS = {".git", "site-packages", "dist-packages", "venv", ".venv", "node_modules", "__pycache__"}
# Imports, pytest's collection and assertion rewriting, and tracebacks open and list files too. Those reads are not
# dependencies: the function lines cover code that ran. A read counts when the nearest caller that is either such
# machinery or repository code is repository code, as in a test that reads a source file as text.
MACHINERY = ("<frozen importlib", "/_pytest/", "/pluggy/", "/xdist/", "/execnet/", "/importlib/metadata/")
SOURCE_LOOKUP = ("/linecache.py", "/tokenize.py", "/inspect.py")
# FastAPI looks up each handler's line number on its first request, only to name the place in an error message.
LINE_NUMBER_LOOKUP = "/fastapi/routing.py"


def relative(path, root):
    """PATH below ROOT ("." for ROOT itself), or None outside the repository's own files."""
    if path == root:
        return "."
    if not path.startswith(root + "/"):
        return None
    name = path[len(root) + 1:]
    parts = name.split("/")
    # cache/ is the run's private, writable directory.
    return None if parts[0] == "cache" or SKIPPED_PARTS.intersection(parts) else name


def install(root, out):
    prefix = root + "/"
    seen = set()
    getframe, write, realpath, fsdecode = sys._getframe, os.write, os.path.realpath, os.fsdecode
    handle = os.open(f"{out}/{os.getpid()}-{time.monotonic_ns()}", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    record = fcntl.fcntl(handle, fcntl.F_DUPFD_CLOEXEC, 900)  # out of the way of code that counts or closes descriptors
    os.close(handle)

    def fact(line):
        if line not in seen:
            seen.add(line)
            write(record, line.encode("utf-8", "surrogateescape"))

    def on_start(code, _offset):
        # No filesystem calls here: this runs inside the code under test, which may have replaced os.stat.
        name = code.co_filename
        if name.startswith(prefix):
            path = relative(name, root)
            if path is not None:
                fact(f"F\t{path}\t{code.co_qualname}\n")
        elif code.co_name == "findsource" and name.endswith("/inspect.py"):
            source_wanted(getframe().f_back)
            return None  # every call counts, not only the first
        return sys.monitoring.DISABLE

    def source_wanted(frame):
        """inspect.getsource and its relatives: the caller wants the text. Python keeps a file it has read once, so this
        is recorded at the call; the read itself may have been an earlier traceback's."""
        wanted, caller = frame.f_locals.get("object"), frame.f_back
        while caller is not None and caller.f_code.co_filename == frame.f_code.co_filename:
            caller = caller.f_back
        name = caller.f_code.co_filename if caller is not None else ""
        if name.endswith(LINE_NUMBER_LOOKUP) or any(part in name for part in MACHINERY):
            return
        try:
            path = relative(sys.modules["inspect"].getfile(wanted), root)
        except (TypeError, OSError):  # built in, or not something with a file
            return
        if path is not None:
            fact(f"O\t{path}\n")

    def machinery():
        frame, lookup = getframe(), False
        while frame is not None and frame.f_code.co_filename == __file__:
            frame = frame.f_back  # none is left when the interpreter itself opens the program it runs
        while frame is not None:
            name = frame.f_code.co_filename
            if any(part in name for part in MACHINERY):
                return True
            if name.endswith(SOURCE_LOOKUP):
                lookup = True
            if name.startswith(prefix):
                return lookup
            frame = frame.f_back
        return True

    def audit(event, args):
        if event == "open":
            kind, value = "O", args[0]
        elif event == "os.listdir" or event == "os.scandir":
            kind, value = "L", args[0] or "."
        else:
            return
        if not isinstance(value, (str, bytes)):
            return
        try:
            path = relative(realpath(fsdecode(value)), root)
        except (OSError, ValueError, AssertionError):  # AssertionError: a test forbids disk access by patching os
            return
        if path is not None and not path.endswith(".pyc") and not machinery():
            fact(f"{kind}\t{path}\n")

    monitoring = sys.monitoring
    tool = next(number for number in (3, 4) if monitoring.get_tool(number) is None)
    monitoring.use_tool_id(tool, "testmap")
    monitoring.register_callback(tool, monitoring.events.PY_START, on_start)
    monitoring.set_events(tool, monitoring.events.PY_START)
    sys.addaudithook(audit)


if ROOT and OUT:
    install(ROOT, OUT)

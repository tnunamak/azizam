"""Record what each Python test file depends on, for scripts/ci/testmap_select.py.

`scripts/run-hermetic-pytest.sh --test-map-out DIR [-n N] [FILE...]` runs every test file in a process of its own
(`run` below), so work that happens once per process (imports, caches, start-up, session fixtures) is recorded for
every file that depends on it and not only for the file that came first. Two sources make one record:

- every Python process of the run, the test process and its children, records the repository functions it ran, the
  files it read as text and the directories it listed (scripts/ci/testmap_hook.py);
- strace shows every repository file that anything else opened, listed or looked for: C code, node, bash, git, and a
  Python process that did not load the hook. For those a file counts as a whole.

`merge` joins the records into one map, stamped with the commit they were recorded on. With `--previous MAP` it brings
that map up to the new commit: only the test files that testmap_select.py picks for the changes in between have to be
recorded again, because the record of every other file would come out the same.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testmap_hook import relative  # noqa: E402
import testmap_select  # noqa: E402

VERSION = 2
TRACE = ("--seccomp-bpf", "-f", "-y", "-qq", "-e", "signal=none", "-e",
         "trace=open,openat,openat2,execve,execveat,clone,clone3,fork,vfork,getdents64,stat,lstat,newfstatat,statx,"
         "access,faccessat,faccessat2,readlink,readlinkat")
_CALL = re.compile(r"^(\w+)\((.*)$", re.S)
_CWD = re.compile(r'^(?:AT_FDCWD|\d+)<([^>]*)>, (?=")')
_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _unescape(text: str) -> str:
    if "\\" not in text:
        return text
    return text.encode("latin-1", "replace").decode("unicode_escape").encode("latin-1", "replace").decode("utf-8", "replace")


class Trace:
    """Repository paths in one strace log. A process counts as recorded from the moment it opens its hook record."""

    def __init__(self, root: str, records: str, bytecode_root: str):
        self.root, self.records, self.bytecode_root = root, records + "/", bytecode_root
        self.process: dict[str, str] = {}  # thread id -> process id
        self.own_program: set[str] = set()  # started a program; strace may show that before the fork returns
        self.recorded: set[str] = set()
        self.record_files: set[str] = set()
        self.opened: set[str] = set()
        self.listed: set[str] = set()
        self.looked: set[str] = set()  # paths whose existence was tested, present or not
        self.pending: dict[str, str] = {}

    def path(self, value: str) -> str | None:
        value = _unescape(value)
        if value.endswith(".pyc") and value.startswith(self.bytecode_root):
            # The runner compiles the sources into its own directory: a .pyc read there is a read of its source.
            value = value[len(self.bytecode_root):].rsplit(".cpython-", 1)[0] + ".py"
        return relative(value, self.root)

    def line(self, text: str) -> None:
        tid, _, rest = text.partition(" ")
        rest = rest.strip()
        if rest.endswith("<unfinished ...>"):
            self.pending[tid] = rest[: -len("<unfinished ...>")]
            return
        resumed = re.match(r"<\.\.\. \w+ resumed>(.*)", rest, re.S)
        if resumed:
            rest = self.pending.pop(tid, "") + resumed.group(1)
        call = _CALL.match(rest)
        if call is None:
            return
        name, body = call.groups()
        arguments, _, result = body.rpartition(" = ")
        process = self.process.get(tid, tid)
        if name in ("clone", "clone3", "fork", "vfork"):
            child = re.match(r"\d+", result)
            if child and "CLONE_THREAD" in arguments:
                self.process[child[0]] = process
            elif child and process in self.recorded and child[0] not in self.own_program:
                self.recorded.add(child[0])  # a copy of a recorded process writes to the same record
            return
        failed = result.startswith("-1")
        if name.startswith("execve") and not failed:
            self.own_program.add(process)
            self.recorded.discard(process)
        recorded = process in self.recorded
        if name == "getdents64":
            found = re.match(r"\d+<([^>]*)>", arguments)
            path = self.path(found[1]) if found else None
            if path and not recorded:
                self.listed.add(path)
            return
        string, base = _STRING.search(arguments), _CWD.match(arguments)
        value = string[1] if string else ""
        opened = name.startswith(("open", "execve")) and not failed
        if name.startswith("open") and opened:
            target = re.match(r"\d+<(.*)>", result)
            if target and target[1].startswith(self.records):
                self.recorded.add(process)
                self.record_files.add(target[1])
                return
            path = self.path(target[1]) if target else None
        else:
            path = self.path(os.path.normpath(os.path.join(base[1] if base else self.root, value)))
        if path is None or "O_DIRECTORY" in arguments:
            return
        # A recorded process says itself which source it ran or read; its import system tries many more names.
        if recorded and path.endswith((".py", ".pyc", ".so")):
            return
        (self.opened if opened else self.looked).add(path)

    def read(self, log: Path) -> None:
        with log.open(encoding="utf-8", errors="replace") as lines:
            for text in lines:
                self.line(text.rstrip("\n"))


def record_entry(trace: Trace) -> dict:
    functions: dict[str, set[str]] = {}
    opened, listed = set(trace.opened), set(trace.listed)
    for name in trace.record_files:
        for line in Path(name).read_text(encoding="utf-8", errors="replace").splitlines():
            kind, path, *rest = line.split("\t")
            if kind == "F":
                functions.setdefault(path, set()).add(rest[0])
            else:
                (opened if kind == "O" else listed).add(path)
    return {"functions": {path: sorted(names) for path, names in sorted(functions.items())},
            "opened": sorted(opened), "listed": sorted(listed), "looked": sorted(trace.looked - opened)}


def record_file(test: str, index: int, out: Path) -> dict:
    state = Path(os.environ["HERMETIC_STATE_DIR"])
    scratch = state / "tmp" / f"testmap-{index}"
    scratch.mkdir(parents=True)
    log = scratch / "strace.log"
    worker = f"map{index}"  # tests/conftest.py gives each named worker its own state directory
    started = time.monotonic()
    command = ["strace", *TRACE, "-o", str(log), sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "xdist",
               "--basetemp", str(scratch / "pytest"), "-o", "faulthandler_timeout=420", test]
    with (scratch / "output").open("w+") as output:
        child = subprocess.Popen(command, env={**os.environ, "PYTEST_XDIST_WORKER": worker}, stdin=subprocess.DEVNULL,
                                 stdout=output, stderr=subprocess.STDOUT)
        _, status, usage = os.wait4(child.pid, 0)
        child.returncode = os.waitstatus_to_exitcode(status)
        if child.returncode not in (0, 5):
            output.seek(0)
            print(f"--- {test} exit {child.returncode}\n{output.read()[-3000:]}", flush=True)
    trace = Trace(os.getcwd(), os.environ["TEST_MAP_RECORDS"], os.environ.get("PYTHONPYCACHEPREFIX", "/nonexistent"))
    trace.read(log)
    if not trace.record_files:
        raise SystemExit(f"{test}: the test process left no record, so the map would be incomplete")
    entry = {**record_entry(trace), "exit": child.returncode, "wall_s": round(time.monotonic() - started, 2),
             "cpu_s": round(usage.ru_utime + usage.ru_stime, 2)}
    (out / f"shard-{index:04d}.json").write_text(json.dumps({"version": VERSION, "test": test, "entry": entry}))
    for name in trace.record_files:
        os.unlink(name)
    shutil.rmtree(scratch, ignore_errors=True)
    shutil.rmtree(state / f"xdist-{worker}", ignore_errors=True)
    return entry


def run(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="testmap_record.py run")
    parser.add_argument("-n", type=int, default=4)
    parser.add_argument("files", nargs="*")
    args = parser.parse_args(arguments)
    out = Path(os.environ["TEST_MAP_DIR"])
    out.mkdir(parents=True)
    files = args.files or sorted(str(path) for path in Path("tests").rglob("test_*.py"))
    failed = 0
    with ThreadPoolExecutor(args.n) as pool:
        jobs = [pool.submit(record_file, test, index, out) for index, test in enumerate(files)]
        for count, (test, job) in enumerate(zip(files, jobs), 1):
            entry = job.result()
            failed += entry["exit"] not in (0, 5)
            print(f"{count}/{len(files)} {test} exit={entry['exit']} wall={entry['wall_s']} cpu={entry['cpu_s']}", flush=True)
    print(f"recorded {len(files)} test files, {failed} failed on their own")
    return 0


def merge(directories: list[Path], base: str, output: Path, previous: Path | None = None) -> None:
    shards = [shard for directory in directories for shard in sorted(directory.glob("shard-*.json"))]
    if not shards:
        raise SystemExit("no shard-*.json files")
    tests = {}
    for shard in shards:
        data = json.loads(shard.read_text() or "{}")
        if data.get("version") != VERSION:
            raise SystemExit(f"{shard}: not a version {VERSION} record")
        if data["test"] in tests:
            raise SystemExit(f"{shard}: {data['test']} was recorded twice")
        tests[data["test"]] = data["entry"]
    if previous:
        old = json.loads(previous.read_text())
        try:
            chosen = testmap_select.select(old, Path.cwd(), old["base"], base)
        except testmap_select.SelectAll as exc:
            raise SystemExit(f"record every test file: {exc}") from exc
        missing = sorted(chosen.keys() - tests.keys())
        if missing:
            raise SystemExit(f"{len(missing)} selected test files have no new record: {' '.join(missing)}")
        present = testmap_select.Tree(Path.cwd(), base).files()
        tests = {test: entry for test, entry in {**old["tests"], **tests}.items() if test in present}
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_name(output.name + ".tmp")
    temp.write_text(json.dumps({"version": VERSION, "base": base, "tests": tests}, sort_keys=True) + "\n")
    temp.replace(output)


def main() -> int:
    if sys.argv[1:2] == ["run"]:
        return run(sys.argv[2:])
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    joined = commands.add_parser("merge")
    joined.add_argument("--base", required=True)
    joined.add_argument("--out", required=True, type=Path)
    joined.add_argument("--previous", type=Path)
    joined.add_argument("directories", nargs="+", type=Path)
    args = parser.parse_args()
    merge(args.directories, args.base, args.out, args.previous)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

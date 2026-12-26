"""scripts/ci/testmap_record.py and testmap_hook.py: what each Python test file depends on.

A recorded run gives every test file a pytest process of its own. Every Python process of it loads the hook, which
writes down the repository functions that ran, the files read as text and the directories listed; strace adds what
other programs opened or looked for. `merge` joins the records into the map that scripts/ci/testmap_select.py reads.

`recorded` runs the real recorder on a throwaway project; the trace cases read hand-written strace lines.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "scripts" / "ci"
RECORDER = TOOLS / "testmap_record.py"
sys.path.insert(0, str(TOOLS))
import testmap_record  # noqa: E402
import testmap_select  # noqa: E402

PROJECT = {
    "pkg/__init__.py": "",
    "pkg/alpha.py": """
        LIMIT = 3

        def used():
            return helper() + LIMIT

        def helper():
            return 1

        def unused():
            return 2

        class Box:
            def size(self):
                return 4

            def other(self):
                return 5

        def outer():
            def inner():
                return 6
            return inner()
    """,
    "pkg/beta.py": """
        from pathlib import Path

        def read_rules(root):
            return (Path(root) / "rules" / "a.yml").read_text()

        def list_rules(root):
            return sorted(p.name for p in (Path(root) / "rules").iterdir())
    """,
    "pkg/gamma.py": """
        def start_up():
            return 7
    """,
    "rules/a.yml": "a: 1\n",
    "rules/b.yml": "b: 2\n",
    "tests/conftest.py": """
        import pytest
        from pkg import gamma

        @pytest.fixture(scope="session", autouse=True)
        def boot():
            gamma.start_up()
    """,
    "tests/test_one.py": """
        from pkg import alpha

        def test_used():
            assert alpha.used() == 4

        def test_box():
            assert alpha.Box().size() == 4

        def test_the_framework_looks_up_a_line_number():
            from fastapi import routing
            assert routing.line_number(alpha.used) == 3
    """,
    "tests/test_two.py": """
        from pkg import alpha, beta

        def test_outer(monkeypatch):
            # A test may forbid disk access; recording a call made meanwhile must not need the disk.
            import os
            def forbidden(*args, **kwargs):
                raise AssertionError("no disk access")
            with monkeypatch.context() as patched:
                patched.setattr(os, "stat", forbidden)
                assert alpha.outer() == 6

        def test_files(request):
            root = request.config.rootpath
            assert "start_up" in (root / "pkg" / "gamma.py").read_text()
            assert beta.read_rules(root) == "a: 1\\n"
            assert beta.list_rules(root) == ["a.yml", "b.yml"]

        def test_source():
            import inspect, linecache
            from fastapi import routing
            routing.line_number(alpha.used)  # Python keeps the text from here on
            assert linecache.getline(alpha.__file__, 1)
            assert "helper()" in inspect.getsource(alpha.used)
    """,
    "tests/test_three.py": """
        import subprocess, sys

        def test_child():
            code = "from pkg import alpha; alpha.outer(); open('rules/b.yml').read()"
            subprocess.run([sys.executable, "-c", code], check=True)

        def test_shell():
            subprocess.run(["bash", "-c", "read -r line < rules/a.yml; test ! -e rules/none.yml"], check=True)
    """,
}


# Stands in for the real fastapi/routing.py, which does the same lookup for its error messages.
FRAMEWORK = """
import inspect

def line_number(function):
    return inspect.getsourcelines(function)[1]
"""


def can_trace() -> bool:
    if shutil.which("strace") is None:
        return False
    return subprocess.run(["strace", "-qq", "-o", "/dev/null", "true"], capture_output=True).returncode == 0


@pytest.fixture(scope="module")
def recorded(tmp_path_factory):
    if not can_trace():
        pytest.skip("strace cannot run here (a recorded run traces this test itself)")
    top = tmp_path_factory.mktemp("recorder")
    project, site, records, state = (top / name for name in ("project", "site", "records", "state"))
    for name, body in PROJECT.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body).lstrip("\n"))
    for directory in (site, records, state / "tmp"):
        directory.mkdir(parents=True)
    (site / "sitecustomize.py").write_text(
        f"ROOT, OUT = {str(project)!r}, {str(records)!r}\n" + (TOOLS / "testmap_hook.py").read_text())
    (site / "fastapi").mkdir()
    (site / "fastapi" / "__init__.py").write_text("")
    (site / "fastapi" / "routing.py").write_text(FRAMEWORK)
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PYTEST_", "TEST_MAP_"))}
    env.update(PYTHONPATH=f"{site}{os.pathsep}{project}", PYTHONDONTWRITEBYTECODE="1", HERMETIC_STATE_DIR=str(state),
               TEST_MAP_DIR=str(top / "shards"), TEST_MAP_RECORDS=str(records))
    done = subprocess.run([sys.executable, str(RECORDER), "run", "-n", "4"], cwd=project, env=env, text=True,
                          capture_output=True, timeout=120)
    assert done.returncode == 0 and "0 failed" in done.stdout, done.stdout + done.stderr
    out = top / "map.json"
    subprocess.run([sys.executable, str(RECORDER), "merge", "--base", "a" * 40, "--out", str(out), str(top / "shards")], check=True)
    data = testmap_select.load(out)
    assert (data["version"], data["base"]) == (testmap_select.VERSION, "a" * 40)
    return data["tests"]


def functions(entry: dict, path: str) -> set[str]:
    return set(entry["functions"].get(path, []))


def test_records_the_functions_each_test_file_ran(recorded):
    assert set(recorded) == {"tests/test_one.py", "tests/test_two.py", "tests/test_three.py"}
    one, two = recorded["tests/test_one.py"], recorded["tests/test_two.py"]
    assert functions(one, "pkg/alpha.py") == {"<module>", "used", "helper", "Box", "Box.size"}
    assert functions(two, "pkg/alpha.py") == {"<module>", "Box", "outer", "outer.<locals>.inner"}
    assert functions(two, "pkg/beta.py") == {"<module>", "read_rules", "list_rules", "list_rules.<locals>.<genexpr>"}


def test_work_done_once_per_process_is_recorded_for_every_file(recorded):
    # A session fixture and an import run once per process, whichever test comes first.
    for name, entry in recorded.items():
        assert functions(entry, "pkg/gamma.py") == {"<module>", "start_up"}, name


def test_records_files_read_as_text_and_listed_directories(recorded):
    one, two = recorded["tests/test_one.py"], recorded["tests/test_two.py"]
    assert {"rules/a.yml", "pkg/gamma.py"} <= set(two["opened"])
    assert "rules" in two["listed"]
    # An import is not a read of the file: the function record covers it. Nor is pytest's own look at the tests.
    assert not {"pkg/alpha.py", "pkg/gamma.py", "rules/a.yml"} & set(one["opened"])
    assert "rules" not in one["listed"]


def test_source_a_test_asks_for_is_a_read_even_when_python_already_had_the_text(recorded):
    assert "pkg/alpha.py" in recorded["tests/test_two.py"]["opened"]
    # The framework's own lookup, made for every handler a test calls, is not.
    assert "pkg/alpha.py" not in recorded["tests/test_one.py"]["opened"]


def test_records_child_processes(recorded):
    three = recorded["tests/test_three.py"]
    assert "outer.<locals>.inner" in functions(three, "pkg/alpha.py")
    assert {"rules/b.yml", "rules/a.yml"} <= set(three["opened"])  # read by a Python child, and by bash
    assert "rules/none.yml" in three["looked"]


def trace(*lines: str) -> testmap_record.Trace:
    found = testmap_record.Trace("/repo", "/records", "/bytecode")
    for line in lines:
        found.line(line)
    return found


def test_a_program_without_the_hook_counts_every_file_as_a_whole():
    found = trace('7 openat(AT_FDCWD</repo>, "gateway/a.py", O_RDONLY) = 3</repo/gateway/a.py>',
                  '7 getdents64(4</repo/gateway>, 0x1 /* 3 entries */, 32768) = 80',
                  '7 newfstatat(AT_FDCWD</repo/web>, "../none.yml", 0x1, 0) = -1 ENOENT (No such file or directory)',
                  '7 openat(AT_FDCWD</repo>, "/bytecode/repo/gateway/b.cpython-312.pyc", O_RDONLY) = 3</bytecode/repo/gateway/b.cpython-312.pyc>')
    assert (found.opened, found.listed, found.looked) == ({"gateway/a.py", "gateway/b.py"}, {"gateway"}, {"none.yml"})


def test_a_process_with_the_hook_speaks_for_its_own_python_files():
    hook = '7 openat(AT_FDCWD</repo>, "/records/7-1", O_WRONLY) = 3</records/7-1>'
    read = 'openat(AT_FDCWD</repo>, "gateway/a.py", O_RDONLY) = 3</repo/gateway/a.py>'
    assert trace(hook, "7 " + read).opened == set()
    assert trace(hook, "7 clone(flags=SIGCHLD) = 8", "8 " + read).opened == set()
    # The same process, or its child, after it became another program.
    assert trace(hook, '7 execve("/bin/cat", ["cat"], 0x1 /* 9 vars */) = 0', "7 " + read).opened == {"gateway/a.py"}
    # strace can print what a child does before the fork that made it returns.
    assert trace(hook, '8 execve("/bin/cat", ["cat"], 0x1 /* 9 vars */) = 0', "7 clone(flags=SIGCHLD) = 8",
                 "8 " + read).opened == {"gateway/a.py"}
    # Data files count from both sources.
    assert trace(hook, '7 openat(AT_FDCWD</repo>, "a.yml", O_RDONLY) = 3</repo/a.yml>').opened == {"a.yml"}


def test_a_call_that_strace_prints_in_two_parts_is_joined():
    assert trace('7 openat(AT_FDCWD</repo>, "a.yml", O_RDONLY <unfinished ...>', "8 close(3) = 0",
                 "7 <... openat resumed>) = 3</repo/a.yml>").opened == {"a.yml"}


@pytest.mark.parametrize("shards, message", [
    ({}, "no shard"),
    ({"shard-1.json": ""}, "not a version 2 record"),
    ({"shard-1.json": '{"version": 1, "tests": {}}'}, "not a version 2 record"),
    ({name: '{"version": 2, "test": "tests/test_a.py", "entry": {}}' for name in ("shard-1.json", "shard-2.json")}, "twice"),
])
def test_merge_refuses_an_incomplete_recording(tmp_path, shards, message):
    for name, text in shards.items():
        (tmp_path / name).write_text(text)
    done = subprocess.run([sys.executable, str(RECORDER), "merge", "--base", "a" * 40, "--out", str(tmp_path / "map.json"),
                           str(tmp_path)], text=True, capture_output=True, timeout=60)
    assert done.returncode != 0 and message in done.stderr
    assert not (tmp_path / "map.json").exists()

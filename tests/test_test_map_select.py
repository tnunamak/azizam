"""scripts/ci/testmap_select.py: which test files a change can break, from a recorded test map.

Each case commits a change to a small repository and asks for the test files, with a hand-written map of what each
of them ran and read (the map that scripts/ci/testmap_record.py makes). A case that selects too little is a missed
breakage, so most cases here are ways in which a change reaches a test without a changed line in a function it ran.
"""

from __future__ import annotations

import itertools
import json
import subprocess
import sys
import textwrap
from collections.abc import Mapping
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import testmap_record  # noqa: E402
import testmap_select  # noqa: E402

ALPHA = """
    import time
    from functools import lru_cache
    from pkg.limits import LIMIT, SPARE

    TABLE = {"a": LIMIT}
    SECONDS = 5

    def used():
        return helper() + SECONDS

    def helper(size=1):
        \"\"\"One.\"\"\"
        return size

    def table():
        return TABLE["a"]

    @lru_cache
    def cached():
        return 1

    @register("route")
    def route():
        return 1

    class Box:
        color = "red"

        def size(self):
            return 4

        def paint(self):
            return self.color

    class Child(Base):
        def size(self):
            return 5

    def outer():
        def inner():
            return 6
        class Local:
            def value(self):
                return 7
        return inner() + Local().value()
"""
FILES = {
    "pkg/__init__.py": "",
    "pkg/limits.py": "LIMIT = 3\nSPARE = 4\nUNUSED = 5\n",
    "pkg/alpha.py": ALPHA,
    "pkg/beta.py": """
        from pkg import alpha

        SECONDS = 9

        def ask():
            return alpha.used()

        def own():
            return SECONDS

        def look():
            return getattr(alpha, "SECONDS")

        def size_of():
            return alpha.helper(2)

        def hand_over():
            return call(alpha.helper)
    """,
    "pkg/peek.py": """
        from pkg import limits

        def names():
            return sorted(vars(limits))
    """,
    "rules/a.yml": "a: 1\n",
    "tests/conftest.py": "",
}
A, B = "pkg/alpha.py", "pkg/beta.py"
RAN = {  # test -> functions; the test is named after what it ran
    "used": {A: ["<module>", "used", "helper"]},
    "table": {A: ["<module>", "table"]},
    "cached": {A: ["<module>", "cached"]},
    "route": {A: ["<module>", "route"]},
    "box": {A: ["<module>", "Box.size"]},
    "paint": {A: ["<module>", "Box.paint"]},
    "child": {A: ["<module>", "Child.size"]},
    "outer": {A: ["<module>", "outer", "outer.<locals>.inner", "outer.<locals>.Local.value"]},
    "outer_only": {A: ["<module>", "outer"]},
    "own": {A: ["<module>"], B: ["<module>", "own"]},
    "look": {A: ["<module>"], B: ["<module>", "look"]},
    "size_of": {A: ["<module>"], B: ["<module>", "size_of"]},
    "hand_over": {A: ["<module>"], B: ["<module>", "hand_over"]},
    "peek": {"pkg/peek.py": ["<module>", "names"], "pkg/limits.py": ["<module>"]},
    "rules": {},
    "reader": {},
}
for ran in RAN.values():  # importing alpha imports limits
    if A in ran:
        ran.setdefault("pkg/limits.py", ["<module>"])
IMPORTED = {name for name, ran in RAN.items() if A in ran}
FILES.update({f"tests/test_{name}.py": "def test():\n    pass\n" for name in RAN})


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True, capture_output=True).stdout.strip()


def text(body: str) -> str:
    return textwrap.dedent(body).lstrip("\n")


class Repo:
    def __init__(self, path: Path):
        self.path = path
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        git(path, "config", "user.email", "t@example.invalid")
        git(path, "config", "user.name", "t")
        self.commit(FILES)
        self.map = {"version": 2, "base": git(path, "rev-parse", "HEAD"), "tests": {
            f"tests/test_{name}.py": {"functions": dict(ran), "opened": [], "listed": [], "looked": [], "exit": 0}
            for name, ran in RAN.items()}}
        self.entry("rules").update(opened=["rules/a.yml"], listed=["rules"], looked=["rules/maybe.yml"])
        self.entry("reader").update(opened=[A])

    def entry(self, name: str) -> dict:
        return self.map["tests"][f"tests/test_{name}.py"]

    def commit(self, change: Mapping[str, str | None]) -> None:
        for name, body in change.items():
            path = self.path / name
            if body is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text(body))
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "--allow-empty", "-m", "change")

    def select(self, change: Mapping[str, str | None] = {}) -> set[str]:
        """The names of the selected test files; raises SelectAll."""
        self.commit(change)
        chosen = testmap_select.select(self.map, self.path, self.map["base"], "HEAD")
        return {name.removeprefix("tests/test_").removesuffix(".py") for name in chosen}


@pytest.fixture
def repos(tmp_path):
    """A new repository for each row of a table."""
    return (Repo(tmp_path / f"repo{number}") for number in itertools.count())


@pytest.fixture
def repo(repos):
    return next(repos)


def edit(old: str, new: str, path: str = A) -> dict[str, str]:
    body = text(FILES[path])
    assert old in body
    return {path: body.replace(old, new, 1)}


PYTHON_CHANGES = [
    # A changed body reaches who ran the function, by the name the interpreter gives it.
    ("return size\n", "return size + 1\n", {"used"}),
    ("return 4\n", "return 40\n", {"box"}),
    ("return 6\n", "return 60\n", {"outer"}),
    ("return 7\n", "return 70\n", {"outer", "outer_only"}),
    ("return inner()", "return 1 + inner()", {"outer", "outer_only"}),
    ("def cached():\n    return 1", "def cached():\n    return 2", {"cached"}),
    # Comments, blank lines and moved code change nothing.
    ("def used():", "# why\n\n\ndef used():", set()),
    # A constant reaches who ran a function that uses it, in this file or in another, but not a namesake there.
    ("SECONDS = 5", "SECONDS = 6", {"used", "look"}),
    # A signature reaches who ran the function, and who hands the function itself to someone.
    ("size=1", "size=2", {"used", "hand_over"}),
    ('"""One."""', '"""Two."""', {"used", "hand_over"}),
    # Class level: a field of a plain class reaches who ran a method that uses it.
    ('color = "red"', 'color = "blue"', {"paint"}),
    # Code that runs at import, or can register something, reaches every importer.
    ('@register("route")', '@register("other")', IMPORTED),
    ("def route():", "def route(extra=1):", IMPORTED),
    ("class Child(Base):", "class Child(Other):", IMPORTED),
    ("class Child(Base):", "class Child(Base):\n    def added(self):\n        return 1\n", IMPORTED),
    ("SECONDS = 5", "SECONDS = 5\nstart()", IMPORTED),
    ("SECONDS = 5", "SECONDS = start()", IMPORTED),
    ("SECONDS = 5", "if True:\n    SECONDS = 5", IMPORTED),
    # A new import of the standard library is quiet; one of ours or of a package runs code.
    ("import time", "import time\nimport math", set()),
    ("import time", "import time\nimport yaml", IMPORTED),
    ("import time", "import time\nfrom pkg import peek", IMPORTED),
    ("import LIMIT, SPARE", "import LIMIT", set()),
    ("import LIMIT, SPARE", "import LIMIT, SPARE, UNUSED", set()),
    # A name that the other file does not have breaks the import.
    ("import LIMIT, SPARE", "import LIMIT, SPARE, MISSING", IMPORTED),
    # A new name is not used yet.
    ("SECONDS = 5", "SECONDS = 5\nMINUTES = 1", set()),
    ("def used():", "def added():\n    return 1\n\ndef used():", set()),
    # ... unless it hides a builtin.
    ("def used():", "def sorted(x):\n    return x\n\ndef used():", set()),
    ("    def paint(self):\n        return self.color\n", "", {"paint"}),
]


def test_what_a_change_of_a_python_file_reaches(repos):
    wrong = {}
    for (old, new, expected), repo in zip(PYTHON_CHANGES, repos):
        selected = repo.select(edit(old, new))
        if selected != expected | {"reader"}:
            wrong[old, new] = selected
    assert not wrong


def test_a_changed_constant_is_followed_through_imports_and_other_constants(repo):
    # limits.LIMIT -> alpha.LIMIT -> alpha.TABLE -> table(); vars(limits) sees it without naming it.
    assert repo.select(edit("LIMIT = 3", "LIMIT = 4", "pkg/limits.py")) == {"table", "peek"}


LOOKUPS = [
    ("def look(name):\n    return getattr(alpha, name)", True),
    ("def look(module, name):\n    return getattr(module, name)", True),
    ("def look():\n    return [getattr(alpha, name) for name in NAMES]", True),
    ("def look():\n    return alpha.__dict__", True),
    ("def look():\n    return dir(alpha)", True),
    ("def look():\n    names = ('SECONDS',)\n    return [getattr(alpha, name) for name in names]", True),  # spells it
    ("def look():\n    names = ('MINUTES',)\n    return [getattr(alpha, name) for name in names]", False),
    ("def look(name):\n    for name in ('MINUTES', name):\n        getattr(alpha, name)", True),
    ("def look(name):\n    return getattr(limits, name)", False),  # another module's names
    ("def look(self, name):\n    return getattr(self, name)", False),  # an object's
    ("def look():\n    return globals()", False),  # its own module's
    ("def look(dir):\n    return dir", False),
]


def test_code_that_looks_a_name_up_without_spelling_it(repos):
    wrong = []
    for (body, sees), repo in zip(LOOKUPS, repos):
        repo.commit({"pkg/peek.py": f"from pkg import alpha, limits\n\n{body}\n"})
        repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
        repo.entry("peek")["functions"].update({"pkg/peek.py": ["<module>", "look"], A: ["<module>"]})
        if ("peek" in repo.select(edit("SECONDS = 5", "SECONDS = 6"))) is not sees:
            wrong.append(body)
    assert not wrong


def test_a_test_that_never_loaded_the_changed_file_is_not_selected(repo):
    # look(module, name) could read any module's names, but this test never had this one.
    repo.commit({"pkg/peek.py": "from pkg import limits\n\ndef alpha(module, name):\n    return getattr(module, name)\n"})
    repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
    repo.entry("peek")["functions"]["pkg/peek.py"] = ["<module>", "alpha"]
    assert "peek" not in repo.select(edit("SECONDS = 5", "SECONDS = 6"))
    repo.entry("peek")["functions"][A] = ["<module>"]
    assert "peek" in repo.select()


def test_a_module_that_reads_its_own_names_sees_every_change_of_them(repo):
    body = text(ALPHA) + "\n\ndef mine():\n    return globals()\n"
    repo.commit({A: body})
    repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
    repo.entry("used")["functions"] = {A: ["<module>", "mine"]}
    assert "used" in repo.select({A: body.replace("SECONDS = 5", "SECONDS = 6")})


def test_a_removed_name_that_is_still_imported_breaks_every_importer(repo):
    assert repo.select(edit("LIMIT = 3\n", "", "pkg/limits.py")) == IMPORTED | {"peek"}


def test_a_function_reached_only_through_another_file_is_judged_by_what_ran(repo):
    assert repo.select(edit("return alpha.used()", "return 1", B)) == set()  # no recorded test ran ask()


FILE_CHANGES = [
    ({"rules/a.yml": "a: 2\n"}, {"rules"}),
    ({"rules/a.yml": None}, {"rules"}),
    ({"rules/new.yml": "n: 1\n"}, {"rules"}),
    ({"rules/deeper/new.yml": "n: 1\n"}, set()),
    ({"rules/maybe.yml": "n: 1\n"}, {"rules"}),
    ({"docs/notes.md": "notes\n"}, set()),
    ({A: None}, IMPORTED | {"reader"}),
    ({"pkg/new.py": "X = 1\n"}, set()),
    ({"tests/test_own.py": "def test():\n    assert True\n"}, {"own"}),
    ({"tests/test_new.py": "def test():\n    pass\n", "tests/sub/test_more.py": ""}, {"new", "sub/test_more"}),
    ({"tests/test_own.py": None}, set()),
]


def test_what_a_changed_added_or_deleted_file_reaches(repos):
    wrong = []
    for (change, expected), repo in zip(FILE_CHANGES, repos):
        selected = {name.removeprefix("tests/") for name in repo.select(change)}
        if selected != expected:
            wrong.append((change, selected))
    assert not wrong


def test_a_test_that_names_an_added_or_deleted_file_is_selected(repo):
    repo.commit({"tests/test_own.py": 'def test():\n    assert not Path("pkg/new.py").exists()\n'})
    repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
    assert repo.select({"pkg/new.py": "X = 1\n"}) == {"own"}


def test_the_core_set_and_tests_that_did_not_pass_alone_always_run(repo):
    repo.entry("own")["exit"] = 1
    assert repo.select({"tests/always_run.txt": "# checks of the whole tree\ntests/test_box.py  # imports it all\n"}) == {"box", "own"}


@pytest.mark.parametrize("change", [
    {"tests/conftest.py": "# changed\n"}, {"pytest.ini": "[pytest]\n"}, {"requirements.txt": "x==1\n"},
    {"tests/requirements-hermetic.lock": "x==1\n"}, {"proxy_config.yml": "a: 1\n"},
    {"gateway/retention_migration.py": "x = 1\n"}, {"gateway/migrations/001.sql": "select 1;\n"},
    {"scripts/run-hermetic-pytest.sh": "true\n"}, {"scripts/ci/testmap_select.py": "x = 1\n"},
    {A: "def broken(:\n"}, {"json.py": "x = 1\n"}, {"pkg.py": "x = 1\n"},
])
def test_a_change_it_cannot_place_selects_everything(repo, change):
    with pytest.raises(testmap_select.SelectAll):
        repo.select(change)


def test_a_map_is_brought_forward_by_recording_only_the_selected_files(repo, tmp_path, monkeypatch):
    monkeypatch.chdir(repo.path)
    repo.commit({**edit("return 4\n", "return 40\n"), "tests/test_own.py": None})
    head = git(repo.path, "rev-parse", "HEAD")
    previous, output, shards = tmp_path / "map.json", tmp_path / "next.json", tmp_path / "shards"
    previous.write_text(json.dumps(repo.map))
    shards.mkdir()

    def shard(name: str) -> None:
        entry = {**repo.entry(name), "opened": ["new"]}
        (shards / f"shard-{name}.json").write_text(json.dumps({"version": 2, "test": f"tests/test_{name}.py", "entry": entry}))

    shard("box")
    with pytest.raises(SystemExit, match="tests/test_reader.py"):
        testmap_record.merge([shards], head, output, previous)
    shard("reader")
    testmap_record.merge([shards], head, output, previous)
    merged = json.loads(output.read_text())
    assert merged["base"] == head
    assert merged["tests"].keys() == repo.map["tests"].keys() - {"tests/test_own.py"}
    assert merged["tests"]["tests/test_box.py"]["opened"] == ["new"]
    assert merged["tests"]["tests/test_table.py"] == repo.entry("table")


def test_the_command_prints_the_files_or_all_with_the_reason(repo, tmp_path):
    def run(data: str) -> subprocess.CompletedProcess[str]:
        (tmp_path / "map.json").write_text(data)
        return subprocess.run([sys.executable, testmap_select.__file__, "--map", str(tmp_path / "map.json"), "--repo",
                               str(repo.path)], text=True, capture_output=True, timeout=60, check=True)

    repo.commit(edit("return 4\n", "return 40\n"))
    done = run(json.dumps(repo.map))
    assert done.stdout.split() == ["tests/test_box.py", "tests/test_reader.py"]
    assert "tests/test_box.py: pkg/alpha.py: Box.size" in done.stderr
    for unusable in ("", json.dumps({**repo.map, "version": 1}), json.dumps({**repo.map, "base": "f" * 40})):
        done = run(unusable)
        assert done.stdout.split() == ["ALL"] and done.stderr

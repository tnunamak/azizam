"""scripts/ci/testmap_select.py: which test files a change can break, from a recorded test map.

Each case commits a change to a small repository and asks for the test files, with a hand-written map of what each
of them ran and read (the map that scripts/ci/testmap_record.py makes). A case that selects too little is a missed
breakage, so most cases here are ways in which a change reaches a test without a changed line in a function it ran.
"""

from __future__ import annotations

import itertools
import json
import os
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
        self.map = {"version": testmap_select.VERSION, "base": git(path, "rev-parse", "HEAD"), "tests": {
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
    # A plain value that nothing uses at import can stand anywhere; one that a table is made of cannot.
    ("SECONDS = 5\n\ndef used():", "def used():", {"used", "look"}),
    # A new name is not used yet.
    ("SECONDS = 5", "SECONDS = 5\nMINUTES = 1", set()),
    ("def used():", "def added():\n    return 1\n\ndef used():", set()),
    # ... unless it hides a builtin.
    ("def used():", "def sorted(x):\n    return x\n\ndef used():", set()),
    # ... or an import, or an attribute.
    ("def used():", "def LIMIT():\n    return 1\n\ndef used():", {"table"}),
    ("class Box:\n", "class Box:\n    @property\n    def color(self):\n        return 1\n", {"paint"}),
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
    # A constant that holds the names, as one string or a list; not one that is computed, set twice or hidden by a parameter.
    ("ONE = 'MINUTES'\n\ndef look():\n    return getattr(alpha, ONE)", False),
    ("ONE = 'SECONDS'\n\ndef look():\n    return getattr(alpha, ONE)", True),
    ("ALL = ('MINUTES', 'HOURS')\n\ndef look():\n    return [getattr(alpha, name) for name in ALL]", False),
    ("ALL = ('MINUTES', 'SECONDS')\n\ndef look():\n    return [getattr(alpha, name) for name in ALL]", True),
    ("from pkg.lists import PLAIN\n\ndef look():\n    return [getattr(alpha, name) for name in PLAIN]", False),
    ("from pkg.lists import TAKEN\n\ndef look():\n    return [getattr(alpha, name) for name in TAKEN]", True),
    ("from pkg.lists import MADE\n\ndef look():\n    return [getattr(alpha, name) for name in MADE]", True),
    ("def look():\n    return open(dir=1)", False),
    ("ONE = 'sec'.upper()\n\ndef look():\n    return getattr(alpha, ONE)", True),
    ("ONE = 'MINUTES'\nONE = pick()\n\ndef look():\n    return getattr(alpha, ONE)", True),
    ("ONE = 'MINUTES'\n\ndef turn():\n    global ONE\n    ONE = pick()\n\ndef look():\n    return getattr(alpha, ONE)", True),
    ("ONE = 'MINUTES'\n\ndef look(ONE):\n    return getattr(alpha, ONE)", True),
    ("ONE = 'MINUTES'\n\ndef look():\n    from pkg.names import ONE\n    return getattr(alpha, ONE)", True),
    ("ONE = 'MINUTES'\nfrom pkg.names import ONE\n\ndef look():\n    return getattr(alpha, ONE)", True),
    # A list can get more names later; a tuple cannot.
    ("ALL = ['MINUTES']\nALL.append(pick())\n\ndef look():\n    return [getattr(alpha, name) for name in ALL]", True),
    ("def look(more):\n    names = ['MINUTES']\n    names += more\n    return [getattr(alpha, name) for name in names]", True),
    ("def look(more):\n    names = ['MINUTES']\n    names.extend(more)\n    return [getattr(alpha, name) for name in names]", True),
    # A parameter hides the imported module of that name.
    ("def look(limits, name):\n    return getattr(limits, name) or alpha", True),
]


def test_code_that_looks_a_name_up_without_spelling_it(repos):
    wrong = []
    for (body, sees), repo in zip(LOOKUPS, repos):
        repo.commit({"pkg/peek.py": f"from pkg import alpha, limits\n\n{body}\n",
                     "pkg/lists.py": "PLAIN = ('MINUTES',)\nTAKEN = ('SECONDS',)\nMADE = tuple(PLAIN)\n"})
        repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
        repo.entry("peek")["functions"].update({"pkg/peek.py": ["<module>", "look"], A: ["<module>"]})
        if ("peek" in repo.select(edit("SECONDS = 5", "SECONDS = 6"))) is not sees:
            wrong.append(body)
    assert not wrong


def test_a_test_that_never_loaded_the_changed_file_is_not_selected(repo):
    # alpha(name) could read any of the module's names, but this test never loaded the module.
    repo.commit({"pkg/peek.py": "import sys\n\ndef alpha(name):\n    return getattr(sys.modules['pkg.alpha'], name)\n"})
    repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
    repo.entry("peek")["functions"]["pkg/peek.py"] = ["<module>", "alpha"]
    assert "peek" not in repo.select(edit("SECONDS = 5", "SECONDS = 6"))
    repo.entry("peek")["functions"][A] = ["<module>"]
    assert "peek" in repo.select()


def test_only_a_file_that_has_the_module_itself_can_look_a_name_up_in_it(repos):
    sees = {"from pkg.alpha import used": False, "from pkg import alpha": True, "import pkg.alpha as a": True,
            "from pkg.alpha import used\nTABLE = 'alpha'": False, "import sys  # alpha\nmodule = sys.modules": True}
    for (header, expected), repo in zip(sees.items(), repos):
        repo.commit({"pkg/peek.py": f"{header}\n\ndef look(thing, name):\n    return getattr(thing, name)\n"})
        repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
        repo.entry("peek")["functions"].update({"pkg/peek.py": ["<module>", "look"], A: ["<module>"]})
        assert ("peek" in repo.select(edit("SECONDS = 5", "SECONDS = 6"))) is expected, header


def test_a_changed_value_beside_an_import_of_a_name_made_at_run_time_is_still_only_a_value(repo):
    body = text(ALPHA).replace("SECONDS = 5", "from pkg.made import SOME\nSECONDS = 5")
    repo.commit({"pkg/made.py": "globals().update(SOME=1)\n", A: body})
    repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
    assert repo.select({A: body.replace("SECONDS = 5", "SECONDS = 6")}) == {"used", "look", "reader"}


ORDERS = [  # before, after: the same statements, but the import now does something else
    ("SIZE = 1\n\ndef used(size=SIZE):\n    return size\n", "def used(size=SIZE):\n    return size\n\nSIZE = 1\n"),
    ("def used():\n    return 1\n\nstart(used)\n", "start(used)\n\ndef used():\n    return 1\n"),
    ("class A:\n    pass\n\nclass B(A):\n    pass\n", "class B(A):\n    pass\n\nclass A:\n    pass\n"),
    ("class A:\n    one = 1\n    def used(self, size=one):\n        return size\n",
     "class A:\n    def used(self, size=one):\n        return size\n    one = 1\n"),
    ("SIZE = 1\nSIZE = 2\n\ndef used():\n    return SIZE\n", "SIZE = 2\nSIZE = 1\n\ndef used():\n    return SIZE\n"),
    ("start(1)\nstart(1)\n", "start(1)\n"),
    ("one = []\n\nclass A:\n    one += [1]\n", "class A:\n    one += [1]\n\none = []\n"),
    ('"""\nfrom __future__ import annotations\n"""\n\nclass A:\n    pass\n\ndef new(one: A):\n    return one\n',
     '"""\nfrom __future__ import annotations\n"""\n\ndef new(one: A):\n    return one\n\nclass A:\n    pass\n'),
    # New or changed, and before the name that it reads.
    ("SIZE = 1\n", "MORE = SIZE\nSIZE = 1\n"),
    ("SIZE = 1\nMORE = SIZE + 1\n", "MORE = SIZE + 2\nSIZE = 1\n"),
    ("class A:\n    pass\n", "def new(one: A):\n    return one\n\nclass A:\n    pass\n"),
]


def test_statements_in_another_order_or_number_reach_every_importer(repos):
    for (before, after), repo in zip(ORDERS, repos):
        repo.commit({"pkg/order.py": before})
        repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
        repo.entry("used")["functions"] = {"pkg/order.py": ["<module>"]}
        assert repo.select({"pkg/order.py": after}) == {"used"}, after
        assert repo.select({"pkg/order.py": before + "\n\ndef other():\n    return 1\n"}) == set()


def test_a_value_written_a_second_time_reaches_only_who_uses_it(repo):
    assert repo.select({A: text(ALPHA) + "\nSECONDS = 5\n"}) == {"used", "look", "reader"}


def test_an_annotation_that_is_only_text_can_name_a_later_class(repo):
    before = "from __future__ import annotations\n\nclass A:\n    pass\n"
    repo.commit({"pkg/order.py": before})
    repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
    repo.entry("used")["functions"] = {"pkg/order.py": ["<module>"]}
    assert repo.select({"pkg/order.py": before.replace("class A", "def new(one: A) -> A:\n    return one\n\nclass A")}) == set()


def test_functions_can_change_places(repo):
    first, second = "def one():\n    return two()\n\n", "def two():\n    return 1\n\n"
    repo.commit({"pkg/order.py": first + second})
    repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
    repo.entry("used")["functions"] = {"pkg/order.py": ["<module>", "one", "two"]}
    assert repo.select({"pkg/order.py": second + first}) == set()


def test_a_name_that_goes_away_but_lives_on_inside_a_function_breaks_the_import(repo):
    change = edit("LIMIT = 3\n", "", "pkg/limits.py")
    change["pkg/limits.py"] += "\nALL = [LIMIT for LIMIT in (1, 2)]\n\ndef other():\n    LIMIT = 1\n    return LIMIT\n"
    assert repo.select(change) == IMPORTED | {"peek"}


def test_a_changed_name_is_followed_through_an_import_of_everything(repo):
    repo.commit({"pkg/all.py": "from pkg.alpha import *\n", "pkg/peek.py": "from pkg.all import SECONDS\n\ndef look():\n    return SECONDS\n"})
    repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
    repo.entry("peek")["functions"] = {"pkg/peek.py": ["<module>", "look"], "pkg/all.py": ["<module>"], A: ["<module>"]}
    assert "peek" in repo.select(edit("SECONDS = 5", "SECONDS = 6"))


MEMBER_LOOKUPS = [  # code that reads the fields of whatever object it gets, in a file that never names the object's module
    ("def look(thing, name):\n    return getattr(thing, name)", True),
    ("def look(thing):\n    return thing.__dict__", True),
    ("import logging\n\ndef look(thing: logging.LogRecord):\n    return thing.__dict__", False),  # not one of ours
    ("import logging\n\ndef look():\n    return logging.LogRecord(1).__dict__", False),
    ("import logging\n\ndef look(thing: logging.LogRecord):\n    thing = pick()\n    return thing.__dict__", True),
    ("import alpha\n\nclass Other(alpha.Box):\n    def look(self):\n        return vars(self)", True),
    ("class Other:\n    def look(self, name):\n        return getattr(self, name)", False),
    ("class Shown:\n    def look(self, name):\n        return getattr(self, name)", True),  # the changed file names this class
]


def test_code_that_reads_the_fields_of_any_object(repos):
    for (body, sees), repo in zip(MEMBER_LOOKUPS, repos):
        repo.commit({"pkg/peek.py": f"{body}\n", A: text(ALPHA) + "\n\nBASE = Shown\n"})
        repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
        repo.entry("peek")["functions"] = {"pkg/peek.py": ["<module>", "look", "Other.look", "Shown.look"], A: ["<module>"]}
        selected = repo.select({A: text(ALPHA).replace('"red"', '"blue"') + "\n\nBASE = Shown\n"})
        assert ("peek" in selected) is sees, body
        # A private name is for the class itself.
        selected = repo.select({A: text(ALPHA).replace("class Box:", "class Box:\n    _own = 1") + "\n\nBASE = Shown\n"})
        assert ("peek" in selected) is ("class Shown" in body or "__dict__" in body and sees or "alpha.Box" in body), body


def test_a_moved_constant_matters_only_when_code_uses_it_at_import(repos):
    body = "FIRST = 1\nSECOND = 2\nstart()\n\ndef used():\n    return FIRST\n"
    for user, expected in ((body, set()), (body.replace("start()", "start(FIRST)"), {"used"})):
        repo = next(repos)
        repo.commit({"pkg/order.py": user})
        repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
        repo.entry("used")["functions"] = {"pkg/order.py": ["<module>"]}
        moved = user.replace("FIRST = 1\n", "", 1).replace("\ndef used", "FIRST = 1\n\ndef used")
        assert repo.select({"pkg/order.py": moved}) == expected


def test_a_name_that_leaves_with_the_code_that_used_it_reaches_only_that_code(repo):
    # `helper` goes away together with its only call; own() still runs, but never used it.
    change = edit("return helper() + SECONDS", "return SECONDS")[A].replace(
        'def helper(size=1):\n    """One."""\n    return size\n', "")
    assert "used" in repo.select({A: change}) and "table" not in repo.select()


def test_the_shared_fixtures_look_up_only_names_they_spell():
    """A computed name in a fixture that every test runs would make every removed or changed name of the gateway reach
    every test. asyncio's names are not the gateway's."""
    source = (ROOT / "tests" / "conftest.py").read_text()
    assert {use.source for use in testmap_select.uses_in(source).get("getattr()", ())} <= {"asyncio"}


def test_a_module_that_reads_its_own_names_sees_every_change_of_them(repo):
    repo.entry("table")["functions"] = {A: ["<module>", "writes"]}
    body = text(ALPHA) + "\n\ndef mine():\n    return globals()\n\n\ndef writes():\n    globals().update(more())\n    return globals().get('MINUTES')\n"
    repo.commit({A: body})
    repo.map["base"] = git(repo.path, "rev-parse", "HEAD")
    repo.entry("used")["functions"] = {A: ["<module>", "mine"]}
    selected = repo.select({A: body.replace("SECONDS = 5", "SECONDS = 6")})
    assert "used" in selected and "table" not in selected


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
    testmap_select.save(previous, repo.map["base"], repo.map["tests"])
    shards.mkdir()

    def shard(name: str) -> None:
        entry = {**repo.entry(name), "opened": ["new"]}
        (shards / f"shard-{name}.json").write_text(json.dumps({"version": 2, "test": f"tests/test_{name}.py", "entry": entry}))

    shard("box")
    with pytest.raises(SystemExit, match="tests/test_reader.py"):
        testmap_record.merge([shards], head, output, previous)
    shard("reader")
    testmap_record.merge([shards], head, output, previous)
    merged = testmap_select.load(output)
    assert merged["base"] == head
    assert merged["tests"].keys() == repo.map["tests"].keys() - {"tests/test_own.py"}
    assert merged["tests"]["tests/test_box.py"]["opened"] == ["new"]
    assert merged["tests"]["tests/test_table.py"] == repo.entry("table")


def test_the_command_prints_the_files_or_all_with_the_reason(repo, tmp_path):
    def run(data: str, name: str = "map.json") -> subprocess.CompletedProcess[str]:
        if data:
            (tmp_path / name).write_text(data)
        return subprocess.run([sys.executable, testmap_select.__file__, "--map", str(tmp_path / name), "--repo",
                               str(repo.path)], text=True, capture_output=True, timeout=60, check=True)

    repo.commit(edit("return 4\n", "return 40\n"))
    for name in ("map.json", "map.json.gz"):
        testmap_select.save(tmp_path / name, repo.map["base"], repo.map["tests"])
        done = run("", name)
        assert done.stdout.split() == ["tests/test_box.py", "tests/test_reader.py"]
    whole = (tmp_path / "map.json").read_text()
    assert "tests/test_box.py: pkg/alpha.py: Box.size" in done.stderr
    cut_off = "".join(whole.splitlines(keepends=True)[:-1])
    for unusable in ("\n", cut_off, whole.replace(repo.map["base"], "f" * 40), json.dumps({"version": 1, "tests": {}})):
        done = run(unusable)
        assert done.stdout.split() == ["ALL"] and done.stderr


def chosen(repo: Repo, head: str | None) -> set[str]:
    """What select picks for the commit HEAD, or for the working tree as it stands (None), committing nothing."""
    picked = testmap_select.select(repo.map, repo.path, repo.map["base"], testmap_select.WorkTree(repo.path) if head is None else head)
    return {name.removeprefix("tests/test_").removesuffix(".py") for name in picked}


def write(repo: Repo, change: Mapping[str, str | None]) -> None:
    """Change the working tree only, as an editor does."""
    for name, body in change.items():
        path = repo.path / name
        if body is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text(body))


def test_an_unstaged_edit_is_chosen_by_the_same_rules_as_a_commit(repos):
    committed, local = next(repos), next(repos)
    committed.commit(edit("return 4\n", "return 40\n"))
    write(local, edit("return 4\n", "return 40\n"))
    assert chosen(local, None) == chosen(committed, "HEAD") == {"box", "reader"}
    assert chosen(local, "HEAD") == set()  # by commit, the edit does not exist yet


def test_a_staged_edit_counts_and_the_disk_decides_where_staged_and_unstaged_differ(repo):
    write(repo, edit("return 4\n", "return 40\n"))
    git(repo.path, "add", A)
    assert chosen(repo, None) == {"box", "reader"}
    write(repo, edit("return size\n", "return size + 1\n"))  # on the disk Box.size is back as committed; helper changed
    assert chosen(repo, None) == {"used", "reader"}


def test_a_new_test_file_that_git_does_not_track_runs_and_an_ignored_one_does_not(repo):
    write(repo, {"tests/test_fresh.py": "def test():\n    pass\n", "tests/test_scratch.py": "def test():\n    pass\n"})
    (repo.path / ".git" / "info").mkdir(exist_ok=True)
    (repo.path / ".git" / "info" / "exclude").write_text("tests/test_scratch.py\n")
    assert chosen(repo, None) == {"fresh"}  # it has no entry in the map


def test_a_file_deleted_only_from_the_disk_is_chosen_like_a_committed_deletion(repos):
    committed, local = next(repos), next(repos)
    committed.commit({"pkg/peek.py": None})
    write(local, {"pkg/peek.py": None})
    assert chosen(local, None) == chosen(committed, "HEAD") != set()


def test_a_clean_tree_is_chosen_like_its_commit_even_when_file_times_changed(repo):
    repo.commit(edit("return 4\n", "return 40\n"))
    for path in (A, "rules/a.yml", "tests/conftest.py"):
        os.utime(repo.path / path, ns=(1, 1))  # the index no longer vouches for these files
    assert chosen(repo, None) == chosen(repo, "HEAD") == {"box", "reader"}


def test_an_edit_of_the_same_size_in_the_moment_of_the_commit_is_seen(repo):
    """Size and time are as committed, so only the content tells. Git looks at it when the index is no newer."""
    moment = (1_700_000_000 * 10**9,) * 2
    git(repo.path, "config", "core.trustctime", "false")
    os.utime(repo.path / A, ns=moment)
    git(repo.path, "update-index", "--refresh")
    os.utime(repo.path / ".git" / "index", ns=moment)
    write(repo, edit("return 4\n", "return 5\n"))
    os.utime(repo.path / A, ns=moment)
    assert chosen(repo, None) == {"box", "reader"}


def test_an_unstaged_change_to_a_shared_file_still_selects_everything(repo):
    write(repo, {"tests/conftest.py": "import os\n"})
    with pytest.raises(testmap_select.SelectAll, match="conftest"):
        chosen(repo, None)


def test_choosing_by_the_working_tree_leaves_the_files_and_the_index_alone(repo):
    write(repo, edit("return 4\n", "return 40\n"))
    os.utime(repo.path / "rules/a.yml", ns=(1, 1))  # a plain `git diff` would refresh the index for this one

    def everything() -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in repo.path.rglob("*") if path.is_file()}

    before = everything()
    assert chosen(repo, None) == {"box", "reader"}
    assert everything() == before


def test_a_new_file_staged_then_removed_from_disk_does_not_count(repo):
    write(repo, {"tests/test_gone.py": "def test_gone(): pass\n"})
    git(repo.path, "add", "tests/test_gone.py")
    write(repo, {"tests/test_gone.py": None})
    assert chosen(repo, None) == chosen(repo, "HEAD")

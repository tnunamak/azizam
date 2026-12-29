#!/usr/bin/env python3
"""Select the Python test files that a change can break, from a recorded test map.

usage: testmap_select.py --map MAP [--repo DIR] [--base REV] [--head REV] [--json]

MAP comes from scripts/ci/testmap_record.py: for each test file, the repository functions that ran, the files that were
read and the directories that were listed, in the test process and in every process it started. The change is the
difference between REV --base (default: the commit the map was recorded on) and --head (default HEAD). Prints one test
file per line, or ALL; the reasons go to stderr, or everything as one JSON object with --json.

The rule, for each changed file:

- A test file that read it, or listed the directory that gained or lost it, is selected.
- A Python file is compared as syntax trees, so a comment or a moved line changes nothing. A changed function body can
  only matter to a test file that ran the function. A changed module or class level name matters to whoever ran a
  function that uses the name, followed through imports and through other names made from it. Any other change of code
  that runs at import (a decorator, a base class, a call) matters to every test file that imported the module.
- Changed and new test files, tests/always_run.txt, and test files that did not pass when the map was made always run.
- Shared fixtures, configuration, dependencies, migrations, the runner, this rule, and anything it cannot read select ALL.
"""

from __future__ import annotations

import argparse
import ast
import builtins
from collections import Counter
from collections.abc import Iterable, Iterator
import functools
import gzip
import itertools
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

VERSION = 3
MODULE = "<module>"
ALWAYS_RUN = "tests/always_run.txt"
EVERYTHING = re.compile(
    r"(^|/)conftest\.py$|^tests/_hermetic\.py$|^tests/registry_test_helpers\.py$"
    r"|(^|/)(pytest\.ini|pyproject\.toml|setup\.cfg|tox\.ini)$|(^|/)requirements[^/]*\.(txt|in|lock)$"
    r"|^proxy_config[^/]*\.ya?ml$|^tests/fixtures/config_homes/|(^|/)migrations?/|(^|/)[^/]*migrations?\.(py|sql)$"
    r"|^scripts/(run-hermetic-pytest\.sh|hermetic_[^/]*|low-priority|lib/.*)$|^scripts/ci/testmap_[^/]*$")
# Decorators that only wrap the function: nothing else learns of it when the module is imported.
QUIET_DECORATORS = {"staticmethod", "classmethod", "property", "cache", "lru_cache", "cached_property", "wraps",
                    "contextmanager", "asynccontextmanager", "override", "overload", "abstractmethod", "setter", "getter"}
# Calls in a module-level value that only build the value.
QUIET_CALLS = {"frozenset", "set", "tuple", "list", "dict", "len", "min", "max", "sum", "sorted", "range", "str", "int",
               "float", "bool", "bytes", "compile", "Path", "MappingProxyType", "timedelta", "getLogger", "Lock", "RLock",
               "TypeVar", "join", "split", "format", "strip", "lower", "upper", "items", "keys", "values", "union"}
# A function that uses one of these can see a name without spelling it.
REFLECTION = {"vars", "dir", "getmembers", "__dict__", "globals", "getattr()"}  # getattr(): of a computed name
SPELLED = re.compile(r"(?:^|[.:])([^\W\d]\w*)$")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


class SelectAll(Exception):
    """The rule cannot tell what the change reaches."""


class Tree:
    """The files of one commit."""

    def __init__(self, repo: Path, revision: str):
        self.repo = repo
        self.revision = git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}").strip()

    @functools.cached_property
    def blobs(self) -> dict[str, str]:
        rows = git(self.repo, "ls-tree", "-r", "-z", self.revision).split("\0")
        return {row.split("\t", 1)[1]: row.split()[2] for row in rows if row}

    def files(self) -> Iterable[str]:
        return self.blobs.keys()

    @functools.cached_property
    def python(self) -> dict[str, str]:
        """The text of every Python file."""
        paths = [path for path in self.blobs if path.endswith(".py")]
        done = subprocess.run(["git", "-C", str(self.repo), "cat-file", "--batch"], check=True, capture_output=True,
                              input="".join(f"{self.blobs[path]}\n" for path in paths).encode())
        found, at = {}, 0
        for path in paths:
            line = done.stdout.index(b"\n", at)
            size = int(done.stdout[at:line].split()[2])
            found[path] = done.stdout[line + 1:line + 1 + size].decode(errors="surrogateescape")
            at = line + size + 2
        return found

    def text(self, path: str) -> str:
        return self.python[path] if path in self.python else git(self.repo, "cat-file", "blob", self.blobs[path])

    def parsed(self, path: str) -> ast.Module:
        try:
            return parse(self.python[path])
        except (SyntaxError, ValueError) as exc:
            raise SelectAll(f"cannot parse {path}: {exc}") from exc

    @functools.cached_property
    def words(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for path, words in self.words_of.items():
            for word in words:
                found.setdefault(word, []).append(path)
        return found

    @functools.cached_property
    def words_of(self) -> dict[str, set[str]]:
        return {path: set(re.findall(r"\w+", text)) for path, text in self.python.items()}

    def python_files_with(self, word: str) -> list[str]:
        return self.words.get(word, [])

    @functools.cache
    def uses(self, path: str) -> dict[str, list[Use]]:
        try:
            return uses_in(self.python[path], self.imported_constants(path))
        except (SyntaxError, ValueError) as exc:
            raise SelectAll(f"cannot parse {path}: {exc}") from exc

    def imported_constants(self, path: str) -> frozenset[str]:
        """The names that PATH takes from the literal constants of our other modules."""
        text = self.python[path]
        if "getattr(" not in text:
            return frozenset()
        found = set()
        for node in parse(text).body:
            if isinstance(node, ast.ImportFrom):
                source = self.module_file(path, absolute(path, node))
                if source:
                    found.update(alias.asname or alias.name for alias in node.names
                                 if alias.name in literal_constants(self.python[source]))
        return frozenset(found)

    @functools.cache
    def module_file(self, user: str, dotted: str) -> str | None:
        """The repository file that USER gets for the module DOTTED, if it is one of ours."""
        relative = dotted.replace(".", "/")
        for root in ("", "tests/", PurePosixPath(user).parent.as_posix() + "/"):
            for name in (f"{root}{relative}.py", f"{root}{relative}/__init__.py"):
                if name.removeprefix("./") in self.blobs:
                    return name.removeprefix("./")
        return None

    def may_be(self, user: str, dotted: str, path: str) -> bool:
        """Whether the module DOTTED, as USER says it, can be PATH. A name we cannot place counts by its last part."""
        source = self.module_file(user, dotted)
        return source == path if source else dotted.rsplit(".", 1)[-1] == module_word(path)

    @functools.cache
    def imports(self, user: str) -> dict[str, set[str]]:
        """What each name that USER imports, anywhere in the file, stands for."""
        found: dict[str, set[str]] = {}
        for node in ast.walk(self.parsed(user)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.setdefault(alias.asname or alias.name.split(".")[0], set()).add(
                        alias.name if alias.asname else alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    found.setdefault(alias.asname or alias.name, set()).add(f"{absolute(user, node)}.{alias.name}")
        return found

    def other_module(self, user: str, base: str, path: str) -> bool:
        """Whether BASE, in USER, is an imported module that is not PATH."""
        meant = self.imports(user).get(base)
        if not meant or base in set_in(self.python[user]):
            return False
        for dotted in meant:
            source = self.module_file(user, dotted)
            if source == path:
                return False
            if source is None and self.module_file(user, dotted.rpartition(".")[0] or dotted):
                return False  # an object out of one of our modules: it can be anything
        return True

    @functools.cache
    def holds(self, user: str, path: str) -> bool:
        """Whether USER can have the module PATH as an object: it says its name, or takes modules by name. A file that only
        does `from PATH import something` has that something, not the module."""
        word = module_word(path)
        if word not in self.words_of[user]:
            return False
        return bool({"modules", "import_module", "__import__", "resolve_name"} & self.words_of[user]) \
            or any(use.kind != "text" for use in self.uses(user).get(word, ())) \
            or any(dotted.rsplit(".", 1)[-1] == word for meant in self.imports(user).values() for dotted in meant)

    @functools.cached_property
    def reflective(self) -> list[tuple[str, str, str, str]]:
        """Each use of code that can see a name without spelling it: file, scope, how and what it looks at (if that has a
        name)."""
        found = []
        for word in REFLECTION:
            for user in self.python_files_with(word.removesuffix("()")):
                for use in self.uses(user).get(word, ()):
                    # `dir=` and `.vars` are other things with that name.
                    if use.kind == "attribute" and word in ("getmembers", "__dict__") \
                            or use.kind == "name" and (use.called or word == "getattr()"):
                        if not self.foreign(user, use.scope, use.source):
                            found.append((user, use.scope, word, use.source))
        return found

    def foreign(self, user: str, scope: str, base: str) -> bool:
        """Whether BASE is an object of the standard library: made on the spot (`logging.LogRecord()`), or a parameter with
        such a type."""
        if base.endswith("()"):
            name = base[:-2]
        elif base in set_in(self.python[user]) - parameters(self.python[user]).keys():
            return False
        else:
            types = [kind for where, kind in parameters(self.python[user]).get(base, ()) if where == scope]
            name = types[0] if len(types) == 1 else ""
        meant = self.imports(user).get(name, ())
        return bool(meant) and all(not self.module_file(user, dotted) and dotted.split(".")[0] in sys.stdlib_module_names
                                   for dotted in meant)

    @functools.cached_property
    def stars(self) -> list[tuple[str, str]]:
        """Each `from MODULE import *`: file and module."""
        return [(user, absolute_name(user, found[1])) for user, text in self.python.items()
                for found in re.finditer(r"^\s*from\s+(\S+)\s+import\s+\(?\s*\*", text, re.M)]


@functools.lru_cache(maxsize=8)
def parse(text: str) -> ast.Module:
    """A few at a time: the trees of the whole repository take gigabytes, and what is asked of them is kept instead."""
    return ast.parse(text)


@functools.cache
def uses_in(text: str, constants: frozenset[str] = frozenset()) -> dict[str, list[Use]]:
    """By text, so that the two commits share the files that are the same in both. CONSTANTS: imported_constants."""
    return uses(parse(text), constants)


@functools.cache
def defined_in(text: str) -> frozenset[str]:
    """Every name that a file gives to something, at any depth."""
    found = set()
    for node in ast.walk(parse(text)):
        if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            found.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            found.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            found.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
    return frozenset(found)


@functools.cache
def defined_at_the_top(text: str) -> frozenset[str]:
    """Every name that a file gives to something as a module; not the ones inside its functions and classes."""
    found = set()

    def walk(node):
        if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            found.add(node.name)
            found.update(name for part in ast.walk(node) if isinstance(part, ast.Global) for name in part.names)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            found.add(node.id)
        if not isinstance(node, ast.ExceptHandler):  # `as name` is gone after the handler
            found.update(other_names(node))
        for child in ast.iter_child_nodes(node):
            if not (isinstance(node, ast.comprehension) and child is node.target):
                walk(child)
    walk(parse(text))
    return frozenset(found)


@functools.cache
def set_in(text: str) -> frozenset[str]:
    """Every name that a file gives a value in a way that is not an import: a variable or a parameter."""
    return frozenset(node.arg if isinstance(node, ast.arg) else node.id for node in ast.walk(parse(text))
                     if isinstance(node, ast.arg) or isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store))


@functools.cache
def parameters(text: str) -> dict[str, list[tuple[str, str]]]:
    """Each parameter that has a type: the function, and the first word of the type ("" if it is more than a dotted name, or
    if the function gives the name another value)."""
    found: dict[str, list[tuple[str, str]]] = {}

    def walk(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, FUNCTIONS):
                again = {part.id if isinstance(part, ast.Name) else part.arg for top in child.body for part in ast.walk(top)
                         if isinstance(part, ast.arg) or isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store)}
                for argument in ast.walk(child.args):
                    if isinstance(argument, ast.arg):
                        written = ast.unparse(argument.annotation) if argument.annotation and argument.arg not in again else ""
                        found.setdefault(argument.arg, []).append(
                            (prefix + child.name, written.split(".")[0] if re.fullmatch(r"[\w.]+", written) else ""))
                walk(child, f"{prefix}{child.name}.<locals>.")
            else:
                walk(child, f"{prefix}{child.name}." if isinstance(child, ast.ClassDef) else prefix)
    walk(parse(text), "")
    return found


@functools.cache
def literal_constants(text: str) -> frozenset[str]:
    return frozenset(written_out(parse(text)))


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True, capture_output=True).stdout


# --- syntax ---

def other_names(node: ast.AST) -> list[str]:
    """The names that NODE itself gives a value, when it is not a variable: an import, `except E as name`, a pattern."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return [alias.asname or alias.name.split(".")[0] for alias in node.names]
    name = node.name if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) \
        else node.rest if isinstance(node, ast.MatchMapping) else None
    return [name] if name else []


def module_word(path: str) -> str:
    file = PurePosixPath(path)
    return file.parent.name if file.name == "__init__.py" else file.stem


def absolute(user: str, node: ast.ImportFrom) -> str:
    return absolute_name(user, "." * node.level + (node.module or ""))


def absolute_name(user: str, module: str) -> str:
    """The module that `from MODULE import` means in the file USER."""
    name = module.lstrip(".")
    level = len(module) - len(name)
    package = PurePosixPath(user).parents[level - 1].as_posix().replace("/", ".") if level else ""
    return ".".join(part for part in (package.strip("."), name) if part)


def last_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        return last_name(node.func)
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def same(a: ast.AST | None, b: ast.AST | None) -> bool:
    return (a is None) == (b is None) and (a is None or ast.dump(a) == ast.dump(b))


def quiet(function: ast.AST) -> bool:
    return all(last_name(decorator) in QUIET_DECORATORS for decorator in function.decorator_list)


def nested_functions(node: ast.AST) -> Iterator[ast.AST]:
    """Functions defined in NODE, not those defined in them."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, FUNCTIONS):
            yield child
        elif not isinstance(child, ast.ClassDef):
            yield from nested_functions(child)


class _Hollow(ast.NodeTransformer):
    """Empties the bodies of functions, so the code around them can be compared."""

    def visit_FunctionDef(self, node):
        clone = type(node)(**{field: value for field, value in ast.iter_fields(node)})
        clone.body = []
        return clone

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        return node  # a class made inside a function: its methods count as the function's own code

    def generic_visit(self, node):
        clone = type(node)(**{field: value for field, value in ast.iter_fields(node)})
        return super().generic_visit(clone)

    def hollow(self, statements: Iterable[ast.stmt]) -> str:
        return ast.dump(ast.Module(body=[self.visit(copy_statement(node)) for node in statements], type_ignores=[]))


def copy_statement(node: ast.AST) -> ast.AST:
    # generic_visit edits lists in place, so the transformer must not see the cached tree's own lists.
    values = {}
    for field, value in ast.iter_fields(node):
        if isinstance(value, list):
            value = [copy_statement(item) if isinstance(item, ast.AST) else item for item in value]
        elif isinstance(value, ast.AST):
            value = copy_statement(value)
        values[field] = value
    return type(node)(**values)


def without_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    first = body[0] if body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return body[1:]
    return body


def bound_names(node: ast.stmt) -> list[str] | None:
    """The names a plain module or class level statement binds; None when it can do more than bind names."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        names = [alias.asname or alias.name.split(".")[0] for alias in node.names]
        return None if "*" in names else names
    if isinstance(node, ast.Assign):
        targets = [element for target in node.targets
                   for element in (target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target])]
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    elif isinstance(node, ast.TypeAlias):
        targets = [node.name]
    else:
        return None
    if not all(isinstance(target, ast.Name) for target in targets):
        return None
    if any(isinstance(part, ast.Call) and last_name(part) not in QUIET_CALLS for part in ast.walk(node)):
        return None  # a call can register its value somewhere
    return [target.id for target in targets]


@functools.cache
def postponed(text: str) -> bool:
    """Whether annotations are only text there, so a function can name a class that comes later."""
    return any(isinstance(node, ast.ImportFrom) and node.module == "__future__"
               and any(alias.name == "annotations" for alias in node.names) for node in parse(text).body)


def read_at_import(node: ast.stmt, late: bool) -> set[str]:
    """The names that a module or class level statement can read when the module is imported. LATE: not its annotations."""
    if isinstance(node, FUNCTIONS):
        arguments = [part.annotation for part in ast.walk(node.args) if isinstance(part, ast.arg) and part.annotation]
        parts = [*node.decorator_list, *node.args.defaults, *filter(None, node.args.kw_defaults),
                 *([] if late else [*arguments, *([node.returns] if node.returns else [])])]
    elif isinstance(node, ast.ClassDef):
        parts = [*node.bases, *node.keywords, *node.decorator_list]
        inside = {name for part in node.body for name in read_at_import(part, late)}
        return inside | {part.id for top in parts for part in ast.walk(top) if isinstance(part, ast.Name)}
    else:
        parts = [node.target, *filter(None, [node.value])] if late and isinstance(node, ast.AnnAssign) else [node]
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            return {node.target.id} | read_at_import(ast.Expr(node.value), late)
    return {part.id for top in parts for part in ast.walk(top)
            if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Load)}


def order(body: list[ast.stmt], late: bool) -> tuple[dict[tuple[str, str], list[bool]], set[tuple[str, str]]]:
    """For each statement that reads a name at import and each other one that gives that name its value: whether that one is
    first. And the statements that read a name before anything gives it a value."""
    def label(node):
        return f"def {node.name}" if isinstance(node, (*FUNCTIONS, ast.ClassDef)) else ast.dump(node)

    givers: dict[str, list[int]] = {}
    for at, node in enumerate(body):
        names = [node.name] if isinstance(node, (*FUNCTIONS, ast.ClassDef)) else \
            [name for part in ast.walk(node) for name in
             ([part.id] if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store) else other_names(part))]
        for name in names:
            givers.setdefault(name, []).append(at)
    found: dict[tuple[str, str], list[bool]] = {}
    early = set()
    for at, node in enumerate(body):
        for name in read_at_import(node, late):
            if name in givers and givers[name][0] > at:
                early.add((label(node), name))
            for giver in givers.get(name, ()):
                if giver != at:
                    found.setdefault((label(node), label(body[giver])), []).append(giver < at)
    return found, early


# --- the change, as what it reaches ---

class Reach:
    """Collects what a change of one file reaches: functions that must have run, and modules that must have been imported."""

    def __init__(self, old: Tree, new: Tree):
        self.old, self.new = old, new
        self.ran: dict[tuple[str, str], str] = {}  # (path, qualname) -> why
        self.followed: set[tuple[str, str, bool]] = set()

    def runs(self, path: str, scope: str, why: str) -> None:
        self.ran.setdefault((path, scope), why)

    def python_file(self, path: str) -> None:
        old, new = self.old.parsed(path), self.new.parsed(path)
        if ast.dump(old) != ast.dump(new):
            if ast.get_docstring(old, clean=False) != ast.get_docstring(new, clean=False):
                self.name(path, "__doc__", f"{path}: module docstring")
            self.block(path, "", without_docstring(old.body), without_docstring(new.body))

    def block(self, path: str, prefix: str, old: list[ast.stmt], new: list[ast.stmt], *, inert: bool = True) -> None:
        """Compare the statements of a module (PREFIX "") or a class. INERT: a name it gains or loses is only a name."""
        def split(body):
            functions, classes, rest = {}, {}, []
            for node in body:
                table = functions if isinstance(node, FUNCTIONS) else classes if isinstance(node, ast.ClassDef) else None
                if table is None:
                    rest.append(node)
                elif node.name in functions or node.name in classes:
                    rest.append(node)  # defined twice (a property and its setter): compared as a whole
                else:
                    table[node.name] = node
            return functions, classes, rest

        before, early = order(old, postponed(self.old.python[path]))
        after, now_early = order(new, postponed(self.new.python[path]))
        if now_early - early or any(sorted(before[pair]) != sorted(after[pair]) for pair in before.keys() & after.keys()):
            self.imported(path, f"{path}: {prefix or 'module '}level code in another order")
        old_functions, old_classes, old_rest = split(old)
        new_functions, new_classes, new_rest = split(new)
        for name in {**old_functions, **new_functions}:
            before, after = old_functions.get(name), new_functions.get(name)
            if before and after:
                self.function(path, prefix + name, before, after)
            else:
                self.definition(path, prefix, name, before or after, gone=after is None, inert=inert)
        for name in {**old_classes, **new_classes}:
            before, after = old_classes.get(name), new_classes.get(name)
            if before and after:
                self.class_(path, prefix + name, before, after)
            else:
                self.definition(path, prefix, name, before or after, gone=after is None, inert=inert)
        self.statements(path, prefix, old_rest, new_rest, inert=inert)

    def imported(self, path: str, why: str) -> None:
        self.runs(path, MODULE, why)

    def definition(self, path: str, prefix: str, name: str, node: ast.AST, *, gone: bool, inert: bool) -> None:
        """A function or class that only one side has."""
        why = f"{path}: {prefix}{name} {'removed' if gone else 'added'}"
        special = name.startswith("__") and name.endswith("__")
        plain = quiet(node) and (isinstance(node, FUNCTIONS) or not (node.bases or node.keywords))
        if isinstance(node, ast.ClassDef) and plain:
            plain = all(isinstance(part, FUNCTIONS) or bound_names(part) is not None or part in node.body[:1]
                        for part in node.body)
        if not plain or special or not inert:
            self.imported(path, why)
        elif gone:
            self.gone(path, prefix, name, why)
            for _, scope in self.scopes(path):
                if f"{scope}.".startswith(f"{prefix}{name}."):
                    self.runs(path, scope, why)
        else:
            self.added(path, name, why, member=bool(prefix))

    def function(self, path: str, qualname: str, old: ast.AST, new: ast.AST) -> None:
        if same(old, new):
            return
        why = f"{path}: {qualname}"
        old_body, new_body = without_docstring(old.body), without_docstring(new.body)
        header = [same(old.args, new.args), same(old.returns, new.returns), type(old) is type(new),
                  ast.get_docstring(old, clean=False) == ast.get_docstring(new, clean=False)]
        decorators = [ast.dump(node) for node in old.decorator_list] == [ast.dump(node) for node in new.decorator_list]
        if not decorators or (not all(header) and not quiet(new)):
            self.imported(path, why + " (decorator, or signature of a decorated function)")
        elif not all(header):
            # Calls run the function. Anything that is handed the function itself can read its signature.
            self.name(path, qualname.rsplit(".", 1)[-1], why + " (signature)", member="." in qualname, calls=False)
        inside_old, inside_new = list(nested_functions(old)), list(nested_functions(new))
        shell = _Hollow()
        if all(header) and [node.name for node in inside_old] == [node.name for node in inside_new] \
                and shell.hollow(old_body) == shell.hollow(new_body):
            for before, after in zip(inside_old, inside_new):
                if not same(before, after):
                    self.runs(path, f"{qualname}.<locals>.{before.name}", why)
        else:
            self.runs(path, qualname, why)

    def class_(self, path: str, qualname: str, old: ast.ClassDef, new: ast.ClassDef) -> None:
        if same(old, new):
            return
        def header(node):
            return [ast.dump(part) for part in (*node.bases, *node.keywords, *node.decorator_list)]
        why = f"{path}: class {qualname}"
        if header(old) != header(new):
            self.imported(path, why)
        if ast.get_docstring(old, clean=False) != ast.get_docstring(new, clean=False):
            self.name(path, qualname.rsplit(".", 1)[-1], why + " (docstring)", member="." in qualname, calls=False)
        # A base class or a decorator can look at what the class defines (fields, handlers found by name).
        self.block(path, qualname + ".", without_docstring(old.body), without_docstring(new.body), inert=not header(new))

    def statements(self, path: str, prefix: str, old: list[ast.stmt], new: list[ast.stmt], *, inert: bool) -> None:
        before, after = [ast.dump(node) for node in old], [ast.dump(node) for node in new]
        if before == after:
            return
        many, now = Counter(before), Counter(after)
        removed = [node for node, text in zip(old, before) if many[text] > now[text]]
        added = [node for node, text in zip(new, after) if now[text] > many[text]]
        where = f"{path}: {prefix or 'module '}level code"
        times = Counter(name for node in new for name in bound_names(node) or ())
        idle = {ast.dump(node) for node in new if self.idle(path, node) and all(times[name] == 1 for name in bound_names(node))}
        kept = [[text for text in texts if many[text] == now[text] and text not in idle] for texts in (before, after)]
        if kept[0] != kept[1]:
            self.imported(path, where + " in another order")
        old_names, new_names = self.bindings(removed), self.bindings(added)
        if old_names is None or new_names is None or not self.same_modules(path, old, new):
            self.imported(path, where)
            return
        if prefix and not inert:
            self.name(path, prefix[:-1].rsplit(".", 1)[-1], f"{path}: field of class {prefix[:-1]}",
                      member="." in prefix[:-1])
            for scope in {qualname for source, qualname in self.scopes(path) if qualname.startswith(prefix)}:
                self.runs(path, scope, f"{path}: field of class {prefix[:-1]}")
        everywhere = {name for node in old for name in bound_names(node) or ()}
        for name in {**old_names, **new_names}:
            if old_names.get(name) == new_names.get(name):
                continue  # an import list that only gained or lost other names
            if name in everywhere:
                self.gone(path, prefix, name, f"{path}: {prefix}{name}")
            else:
                self.added(path, name, f"{path}: {prefix}{name} added", member=bool(prefix))

    def idle(self, path: str, node: ast.stmt) -> bool:
        """Whether NODE only gives a written-out value a name that no code uses at import, so it can stand anywhere."""
        names = bound_names(node) if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
        return bool(names) and (isinstance(node.value, ast.Constant) or literal(node.value)) and not any(
            use.scope == MODULE and use.kind == "name" for name in names for use in self.new.uses(path).get(name, ()))

    @staticmethod
    def bindings(nodes: list[ast.stmt]) -> dict[str, str] | None:
        """Each bound name with the text that defines it."""
        found: dict[str, str] = {}
        for node in nodes:
            names = bound_names(node)
            if names is None:
                return None
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                source = f"{node.level}{node.module}" if isinstance(node, ast.ImportFrom) else "import"
                found.update({name: f"{source}:{alias.name}" for name, alias in zip(names, node.names)})
            else:
                found.update(dict.fromkeys(names, ast.dump(node)))
        return found

    def same_modules(self, path: str, old: list[ast.stmt], new: list[ast.stmt]) -> bool:
        """No module is newly imported here, or no longer: that runs its code, or runs it at another time.

        The standard library is left out. A name that the imported file does not have counts as another module."""
        def modules(tree: Tree, body: list[ast.stmt]) -> set[str]:
            found = set()
            for node in body:
                if isinstance(node, ast.Import):
                    found.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    base = absolute(path, node)
                    source = tree.module_file(path, base)
                    for alias in node.names:
                        inner = f"{base}.{alias.name}"
                        missing = source and source.endswith(".py") and not self.binds(source, alias.name, tree)
                        found.add(inner if missing or tree.module_file(path, inner) else base)
            return {name for name in found
                    if tree.module_file(path, name) or name.split(".")[0] not in sys.stdlib_module_names}
        return modules(self.old, old) == modules(self.new, new)

    def scopes(self, path: str) -> list[tuple[str, str]]:
        found = []

        def walk(node, prefix):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, FUNCTIONS):
                    found.append((path, prefix + child.name))
                    walk(child, f"{prefix}{child.name}.<locals>.")
                elif isinstance(child, ast.ClassDef):
                    walk(child, f"{prefix}{child.name}.")
                else:
                    walk(child, prefix)
        walk(self.old.parsed(path), "")
        return found

    # --- who uses a name ---

    def gone(self, path: str, prefix: str, name: str, why: str) -> None:
        """A name that changed or went away. A module that still imports a name that went away cannot be imported."""
        self.name(path, name, why, member=bool(prefix))
        if prefix or self.binds(path, name):
            return
        for user in self.new.python_files_with(name):
            if user in self.old.files():
                for use in self.new.uses(user).get(name, ()):
                    if use.scope == MODULE and (user == path if use.kind == "name" else use.kind == "import"
                                                and self.new.may_be(user, absolute_name(user, use.source), path)):
                        self.imported(user, f"{why} is gone")

    def binds(self, path: str, name: str, tree: Tree | None = None) -> bool:
        """Whether the module PATH, as changed (or as it is in TREE), has NAME."""
        return name in defined_at_the_top((tree or self.new).python[path])

    def added(self, path: str, name: str, why: str, *, member: bool) -> None:
        """A name that did not exist: only code that asks whether it exists can notice, or code that already used the name
        for something else: a builtin, an import that it now hides, an attribute that a class now defines."""
        if member or hasattr(builtins, name) or name in defined_in(self.old.python[path]):
            self.name(path, name, why, member=member)
        for user in self.old.python_files_with(name):
            for use in self.old.uses(user).get(name, ()):
                if use.kind == "text" or use.kind == "import" and not member \
                        and self.old.may_be(user, absolute_name(user, use.source), path):
                    self.runs(user, use.scope, why)
        if not member:
            for user, source in self.old.stars:
                if self.old.may_be(user, source, path):
                    self.imported(user, f"{why}, and {user} imports everything")
        self.reflective(path, name, why, member)

    def reflective(self, path: str, name: str, why: str, member: bool) -> None:
        """MEMBER: the name is one in a class of PATH, not one of the module. An object can get anywhere without its module
        being named there; a module cannot. Code elsewhere does not ask an object for a private name, but can list it."""
        private = name.startswith("_") and not name.endswith("__")
        for user, scope, how, base in self.old.reflective:
            if how == "globals":  # a module's own names; one it imports is followed as its own
                seen = user == path and not member
            elif base in ("self", "cls"):  # an object of that class; PATH can hold a class made from it, or its base
                seen = member and (user == path or scope.split(".")[0] in self.old.words_of[path]
                                   or module_word(path) in self.old.words_of[user])
            else:
                seen = user == path or not self.old.other_module(user, base, path) and (
                    member and not (private and how == "getattr()") or self.old.holds(user, path))
            if seen:
                self.runs(user, scope, f"{why}, seen by {how} in {user} {scope}")

    def name(self, path: str, name: str, why: str, *, member: bool = False, calls: bool = True) -> None:
        """NAME, bound in PATH, changed: reach every function that uses it. MEMBER: it is a name in a class.

        CALLS False leaves out plain calls of it.
        """
        if (path, name, member) in self.followed:
            return
        self.followed.add((path, name, member))
        self.reflective(path, name, why, member)
        for user, source in () if member else self.old.stars:
            if self.old.may_be(user, source, path):
                self.name(user, name, why, calls=calls)
        for user in self.old.python_files_with(name):
            for use in self.old.uses(user).get(name, ()):
                if use.called and not calls or not self.still_used(user, name, use.scope):
                    continue
                if use.kind == "import":
                    if member or not self.old.may_be(user, absolute_name(user, use.source), path):
                        continue
                    if (user, use.alias) != (path, name):
                        self.name(user, use.alias, why, calls=calls)
                    if use.scope != MODULE:
                        self.runs(user, use.scope, why)
                    continue
                if use.kind == "name" and user != path:
                    continue  # another module's own name
                if use.kind == "attribute" and not member and self.old.other_module(user, use.source, path):
                    continue
                if use.scope != MODULE:
                    self.runs(user, use.scope, why)
                elif use.binds is None:
                    self.imported(user, f"{why}, used when {user} is imported")
                else:
                    for bound in use.binds:
                        self.name(user, bound, why)


    def still_used(self, user: str, name: str, scope: str) -> bool:
        """Whether SCOPE of USER uses NAME after the change too. Code that stopped using it changed itself, and that change
        is followed on its own."""
        if self.old.blobs[user] == self.new.blobs.get(user) or user not in self.new.blobs:
            return True
        return any(use.scope == scope for use in self.new.uses(user).get(name, ()))


class Use:
    """One use. SOURCE: the module an import takes it from, or the name an attribute is taken of."""

    __slots__ = ("kind", "scope", "binds", "called", "source", "alias")

    def __init__(self, kind: str, scope: str, binds: list[str] | None, called: bool, source: str = "", alias: str = ""):
        self.kind, self.scope, self.binds, self.called = kind, scope, binds, called
        self.source, self.alias = source, alias


def uses(tree: ast.Module, imported: frozenset[str]) -> dict[str, list[Use]]:
    """The uses of each name: as a name, an attribute, an imported name or a string that spells it (`"module.NAME"`).

    `scope` is the innermost function that must run for the use to happen, or MODULE; `binds` is, at module level, the
    names the statement gives the result to (None: something else happens with it).
    """
    found: dict[str, list[Use]] = {}
    constants = written_out(tree) | imported
    spelled_out: dict[str, set[str]] = {}  # function -> its variables that only ever hold strings written in this file

    def add(name: str, *use) -> None:
        found.setdefault(name, []).append(Use(*use))

    def walk(node: ast.AST, scope: str, prefix: str, binds: list[str] | None, called: bool = False, of: str = "") -> None:
        # OF: for a function that is called, the name of its first argument.
        if isinstance(node, ast.Name):
            if not (isinstance(node.ctx, ast.Store) and scope == MODULE):
                add(node.id, "name", scope, binds, called, of)
        elif isinstance(node, ast.Attribute):
            made = node.value.func if isinstance(node.value, ast.Call) else None  # `logging.LogRecord().__dict__`
            while isinstance(made, ast.Attribute):
                made = made.value
            add(node.attr, "attribute", scope, binds, called, node.value.id if isinstance(node.value, ast.Name)
                else f"{made.id}()" if isinstance(made, ast.Name) else "")
        elif isinstance(node, ast.Constant):
            spelled = SPELLED.search(node.value) if isinstance(node.value, str) else None
            if spelled:
                add(spelled[1], "text", scope, binds, False)
        elif isinstance(node, ast.keyword) and node.arg:
            add(node.arg, "attribute", scope, binds, False)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                add(alias.name, "import", scope, binds, False, "." * node.level + (node.module or ""),
                    alias.asname or alias.name)
        if isinstance(node, FUNCTIONS):
            for part in (*node.decorator_list, node.args, *([node.returns] if node.returns else [])):
                walk(part, scope, prefix, None)
            spelled_out[prefix + node.name] = literal_names(node, constants)
            for part in node.body:
                walk(part, prefix + node.name, f"{prefix}{node.name}.<locals>.", None)
        elif isinstance(node, ast.ClassDef):
            for part in (*node.bases, *node.keywords, *node.decorator_list):
                walk(part, scope, prefix, None)
            for part in node.body:
                walk(part, scope, f"{prefix}{node.name}.", None)
        elif isinstance(node, ast.Call):
            of = node.args[0].id if node.args and isinstance(node.args[0], ast.Name) else ""
            if last_name(node) == "getattr" and len(node.args) > 1 and not isinstance(node.args[1], ast.Constant) \
                    and not (isinstance(node.args[1], ast.Name) and node.args[1].id in spelled_out.get(scope, ())):
                add("getattr()", "name", scope, binds, False, of)
            if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Call) \
                    and last_name(node.func.value) == "globals" and (node.func.attr == "update" or node.func.attr == "get"
                                                                     and isinstance(node.args[0], ast.Constant)):
                # update() writes names and reads none; get("NAME") spells the one it reads.
                node = ast.Call(ast.Name("dict", ast.Load()), node.args, node.keywords)
            walk(node.func, scope, prefix, binds, True, of)
            for part in (*node.args, *node.keywords):
                walk(part, scope, prefix, binds)
        else:
            if isinstance(node, ast.stmt) and scope == MODULE:
                binds = bound_names(node)
                if binds == ["__all__"]:
                    return
            for child in ast.iter_child_nodes(node):
                walk(child, scope, prefix, binds)

    for statement in tree.body:
        walk(statement, MODULE, "", None)
    return found


def literal(node: ast.AST) -> bool:
    return isinstance(node, (ast.Tuple, ast.List, ast.Set)) and all(isinstance(item, ast.Constant) for item in node.elts)


def fixed(node: ast.AST) -> bool:
    """A list that has a name can get more items later; a tuple cannot."""
    return isinstance(node, ast.Tuple) and literal(node)


def written_out(tree: ast.Module) -> set[str]:
    """The module's names that hold one string, or a list of strings, written out there. The strings are uses of what they
    spell, and `name` follows them to whoever uses the constant."""
    values: dict[str, list[ast.AST | None]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            for name in node.names:
                values.setdefault(name, []).append(None)
    for node in tree.body:
        for part in ast.walk(node) if not isinstance(node, (*FUNCTIONS, ast.ClassDef)) else ():
            if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store):
                plain = isinstance(node, (ast.Assign, ast.AnnAssign)) and bound_names(node) == [part.id]
                values.setdefault(part.id, []).append(node.value if plain else None)
            for name in other_names(part):
                values.setdefault(name, []).append(None)
    return {name for name, (value, *more) in values.items()
            if not more and value is not None and (isinstance(value, ast.Constant) or fixed(value))}


def literal_names(function: ast.AST, constants: set[str]) -> set[str]:
    """The names in FUNCTION that only hold strings written out in this file: CONSTANTS, and loop variables that run over
    one of them or over a list in the function (`for name in ("A", "B")`)."""
    loops: dict[str, list[ast.AST]] = {}
    lists: dict[str, list[ast.AST]] = {}
    bound: dict[str, int] = {}
    for node in ast.walk(function):
        if isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.target, ast.Name):
            loops.setdefault(node.target.id, []).append(node.iter)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            lists.setdefault(node.targets[0].id, []).append(node.value)
        elif isinstance(node, ast.arg):
            bound[node.arg] = bound.get(node.arg, 0) + 1
        for name in [node.name] if isinstance(node, (*FUNCTIONS, ast.ClassDef)) and node is not function else other_names(node):
            bound[name] = bound.get(name, 0) + 1
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound[node.id] = bound.get(node.id, 0) + 1

    def written(node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            if node.id in constants and node.id not in bound:
                return True
            values = lists.get(node.id, [])
            return bool(values) and len(values) == bound[node.id] and all(fixed(value) for value in values)
        return literal(node)

    return {name for name, iters in loops.items() if len(iters) == bound[name] and all(map(written, iters))} \
        | (constants - bound.keys())


# --- selection ---

def save(path: Path, base: str, tests: dict[str, dict]) -> None:
    """A map: a line about it, then a line for each test file. As MAP.gz it takes 6 MB, else 270."""
    lines = [{"version": VERSION, "base": base, "count": len(tests)}, *([test, tests[test]] for test in sorted(tests))]
    body = "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines).encode()
    path.write_bytes(gzip.compress(body, 6) if path.suffix == ".gz" else body)


def load(path: Path) -> dict:
    """The map in PATH. Most test files ran the same functions of a module: equal lists are kept once, not 1,000 times."""
    kept: dict[tuple, list[str]] = {}
    with (gzip.open(path, "rt") if path.suffix == ".gz" else path.open()) as lines:
        data = json.loads(next(lines, "").strip() or "{}")
        if data.get("version") != VERSION:
            raise SelectAll(f"the map has version {data.get('version')}, not {VERSION}")
        data["tests"] = {}
        for line in lines:
            test, entry = json.loads(line)
            entry["functions"] = {path: kept.setdefault((path, *names), names) for path, names in entry["functions"].items()}
            for key in ("opened", "listed", "looked"):
                entry[key] = list(map(sys.intern, entry[key]))
            data["tests"][test] = entry
    if len(data["tests"]) != data["count"]:
        raise SelectAll(f"the map is cut off: {len(data['tests'])} of {data['count']} test files")
    return data



def changed_files(repo: Path, old: str, new: str) -> list[tuple[str, str]]:
    fields = git(repo, "diff", "--name-status", "--no-renames", "-z", old, new).split("\0")
    return [(status, path) for status, path in zip(fields[::2], fields[1::2])]


class WorkTree(Tree):
    """The files of the working tree as they stand, in place of a commit: staged and unstaged edits, deleted files, and
    new files that Git does not ignore.

    Every text is read from the disk, which is what the selected tests then run against, so what is staged never
    decides a selection on its own. It writes nothing: only commands that leave the index alone, and no optional lock.
    """

    def __init__(self, repo: Path):
        self.repo = repo

    def git(self, *args: str, **env: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True,
                              env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", **env}).stdout.decode(errors="surrogateescape")

    @functools.cached_property
    def untracked(self) -> set[str]:
        return set(self.git("ls-files", "-z", "--others", "--exclude-standard").split("\0")) - {""}

    @functools.cached_property
    def blobs(self) -> dict[str, str]:
        tracked = set(self.git("ls-files", "-z", "--cached").split("\0")) - {""}
        return {path: path for path in sorted(tracked | self.untracked) if (self.repo / path).is_file()}

    @functools.cached_property
    def python(self) -> dict[str, str]:
        return {path: self.text(path) for path in self.blobs if path.endswith(".py")}

    def text(self, path: str) -> str:
        file = self.repo / path
        if file.is_symlink():
            return os.readlink(file)
        return file.read_bytes().decode(errors="surrogateescape")

    @functools.cache
    def changed_since(self, revision: str) -> list[tuple[str, str]]:
        """Compare with the bytes on disk, including when the index has a different version."""
        # Git refreshes the index to distinguish an edit from a touched timestamp.
        # Give it a private copy, since even a list-only check must leave the real index alone.
        source = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").removesuffix("\n"))
        with TemporaryDirectory(prefix="azizam-test-index-") as scratch:
            index = str(Path(scratch) / "index")
            if source.exists():
                # Keep its time: Git compares the content of a file that changed at or after the index's own time.
                shutil.copy2(source, index)
            fields = self.git("-c", "diff.autoRefreshIndex=true", "diff", "--name-status", "-z", "--no-renames",
                              "--no-ext-diff", revision, "--", GIT_INDEX_FILE=index).split("\0")
        status = {path: kind for kind, path in zip(fields[::2], fields[1::2])}
        for path in self.untracked:
            status[path] = "M" if status.get(path) == "D" else status.get(path, "A")
        return [(kind, path) for path, kind in sorted(status.items())]


def is_test(path: str) -> bool:
    return path.startswith("tests/") and PurePosixPath(path).name.startswith("test_") and path.endswith(".py")


def select(data: dict, repo: Path, base: str, head: str | WorkTree) -> dict[str, str]:
    """Each selected test file with the first reason for it. Raises SelectAll."""
    if data.get("version") != VERSION:
        raise SelectAll(f"the map has version {data.get('version')}, not {VERSION}")
    tests: dict[str, dict] = data["tests"]
    old, new = Tree(repo, base), (head if isinstance(head, WorkTree) else Tree(repo, head))
    selected: dict[str, str] = {}
    same: dict[tuple[str, int], tuple[list[str], list[str]]] = {}  # tests that share one list of functions (load)
    for test, entry in tests.items():
        for path, names in entry["functions"].items():
            same.setdefault((path, id(names)), (names, []))[1].append(test)
    ran: dict[tuple[str, str], list[list[str]]] = {}
    for (path, _), (names, group) in same.items():
        for name in names:
            ran.setdefault((path, name), []).append(group)
    changes = new.changed_since(old.revision) if isinstance(new, WorkTree) else changed_files(repo, old.revision, new.revision)
    for status, path in changes:
        if EVERYTHING.search(path):
            raise SelectAll(f"{path} is shared by every test")
        if status not in ("A", "M", "D"):
            raise SelectAll(f"{path}: change of kind {status}")
        if is_test(path) and status != "D":
            selected.setdefault(path, "the test file changed")
        parent = PurePosixPath(path).parent.as_posix()
        for test, entry in tests.items():
            if path in entry["opened"]:
                selected.setdefault(test, f"reads {path}")
            elif status != "M" and (parent in entry["listed"] or path in entry["looked"]):
                selected.setdefault(test, f"looks for files where {path} was {'added' if status == 'A' else 'deleted'}")
        if status != "M":
            # A test can ask for a Python file in a way the record leaves out (Path.exists): it has to spell the name.
            for test in tests:
                if test in old.files() and PurePosixPath(path).name in old.text(test):
                    selected.setdefault(test, f"names {path}")
        if not path.endswith(".py"):
            continue
        reach = Reach(old, new)
        if status == "M":
            reach.python_file(path)
        elif status == "D":
            reach.imported(path, f"{path} deleted")
        else:
            shadowed = PurePosixPath(path).stem
            if parent in (".", "tests") and (shadowed in sys.stdlib_module_names or f"{path[:-3]}/__init__.py" in old.files()):
                raise SelectAll(f"{path} hides another module")
        for point, why in reach.ran.items():
            for test in itertools.chain.from_iterable(ran.get(point, ())):
                if path in tests[test]["functions"]:  # else it never loaded the file, so the names in it are not its own
                    selected.setdefault(test, why)
    always = new.text(ALWAYS_RUN).splitlines() if ALWAYS_RUN in new.files() else []
    for line in always:
        name = line.split("#", 1)[0].strip()
        if name:
            selected.setdefault(name, "in the core set")
    for path in new.files():
        if is_test(path) and path not in tests:
            selected.setdefault(path, "not in the map")
    for test, entry in tests.items():
        if entry["exit"] not in (0, 5):
            selected.setdefault(test, "did not pass alone when the map was made")
    return {test: why for test, why in sorted(selected.items()) if test in new.files()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--map", required=True, type=Path)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--base", help="default: the commit the map was recorded on")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    selected: dict[str, str] = {}
    everything = None
    try:
        data = load(args.map)
        selected = select(data, args.repo, args.base or data["base"], args.head)
    except SelectAll as exc:
        everything = str(exc)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        everything = f"cannot use the map: {exc!r}"
    if args.json:
        print(json.dumps({"all": everything, "tests": selected}, indent=1))
    elif everything is not None:
        print("ALL")
        print(everything, file=sys.stderr)
    else:
        for test, why in selected.items():
            print(test)
            print(f"{test}: {why}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

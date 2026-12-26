"""scripts/test-affected: which web tests a change needs, how the chosen tests are shared out, and what counts as a pass.
The choice of Python tests is tests/test_test_map_select.py."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def command(monkeypatch, tmp_path):
    monkeypatch.setenv("AZIZAM_PRIORITY_SET", "1")  # else it starts itself again at a low priority
    loader = importlib.machinery.SourceFileLoader("test_affected_command", str(ROOT / "scripts" / "test-affected"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    files = {
        "web/tests/scan.spec.ts": 'readdirSync("src")',
        "web/tests/plain.spec.ts": 'import pages from "../../gateway/ui_pages.json"',
        "web/tests/vitest.setup.ts": 'import { names } from "@/lib/media-kind";\nimport { rows } from "./gateway-kind-names";\n'
                                     'readFileSync("../../registry/retention.yml")',
        "web/tests/gateway-kind-names.ts": "export const rows = []",
        "web/src/lib/media-kind.ts": "export const names = {}",
        "web/src/lib/files.ts": "readFileSync",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "git", lambda *args: "\n".join(files))
    return module


@pytest.mark.parametrize("changed, expected", [
    (["web/src/app/page.tsx"], ["tests/scan.spec.ts"]),  # imports show the rest; this one reads the folder
    (["web/src/data/news.json"], ["tests/scan.spec.ts"]),
    (["gateway/people.py", "docs/notes.md"], []),
    (["web/src/app/globals.css"], None),
    (["web/vitest.config.ts"], None),
    (["web/tests/vitest.setup.ts"], None),
    (["web/tests/gateway-kind-names.ts"], None),  # only the shared set-up imports it
    (["web/src/lib/media-kind.ts"], None),  # the set-up fills its table for every test
    (["web/package-lock.json"], None),
    (["gateway/ui_pages.json"], None),  # outside web/, but a web test imports it
    (["registry/retention.yml"], None),  # outside web/, and the shared set-up reads it
    (["registry/other.yml"], []),
])
def test_web_tests_that_a_change_needs(command, changed, expected):
    assert command.web_tests(changed)[0] == expected


def test_the_chosen_tests_are_shared_out_once_each_and_evenly(command):
    tests = {f"t{number}": float(number) for number in range(1, 21)}  # 210 s
    parts = command.shares(tests, 14, 60)
    assert sorted(name for part in parts for name in part) == sorted(tests)
    loads = [sum(tests[name] for name in part) for part in parts]
    assert len(parts) == 4 and max(loads) - min(loads) <= 5
    assert len(command.shares(tests, 14, 1)) == 14
    assert command.shares({"only": 900.0}, 14, 60) == [["only"]]


@pytest.mark.parametrize("jobs, code", [
    ([("Python 0", "success"), ("Python 1", "success"), ("Web 0", "skipped")], 0),
    ([("Python 0", "success"), ("Python 1", "failure")], 1),
    ([("Python 0", "success"), ("Python 1", "cancelled")], 1),
    ([("Python 0", "success")], 1),  # a machine that never ran is not a pass
    ([], 1),
])
def test_only_a_run_in_which_every_machine_passed_is_a_pass(command, monkeypatch, capsys, jobs, code):
    monkeypatch.setattr(command.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""))
    rows = [{"name": name, "conclusion": conclusion, "databaseId": 1} for name, conclusion in jobs]
    monkeypatch.setattr(command, "gh", lambda *args: "https://example.invalid/runs/7\n" if args[0] == "workflow"
                        else json.dumps({"status": "completed", "jobs": rows}))
    assert command.on_github([["a"], ["b"]], []) == code
    assert ("passed in" in capsys.readouterr().out) is (code == 0)
    assert command.on_github([["a"], ["b"]], [], ["main"]) == 1  # the machine for the browser never ran


def test_a_commit_that_github_does_not_have_is_refused(command, monkeypatch):
    monkeypatch.setattr(command.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, "", ""))
    with pytest.raises(SystemExit, match="push it"):
        command.on_github([["a"]], [])


def test_a_map_of_a_commit_that_head_does_not_contain_is_refused(command, monkeypatch):
    monkeypatch.setenv("AZIZAM_TEST_MAP", "other.json.gz")
    monkeypatch.setattr(command.testmap_select, "load", lambda path: {"base": "a" * 40, "tests": {}})
    monkeypatch.setattr(command.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, "", ""))
    with pytest.raises(SystemExit, match="does not contain"):
        command.fetched_map()

"""Hosted policy must reject absent reports and ordinary incomplete case lists."""
import datetime as dt
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts/ci" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hosted = load("hosted_cases")
policy = load("policy")
shard = load("shard")


def test_missing_report_is_rejected(tmp_path):
    for job, names in hosted.REPORTS.items():
        directory = tmp_path / ("ci-cases-" + job)
        directory.mkdir()
        (directory / "root.txt").write_text(str(ROOT))
        for name in names:
            (directory / name).write_text(
                "<testsuite><testcase /></testsuite>" if name.endswith(".xml") else "{}")
    (tmp_path / "ci-cases-unit" / "pi.jsonl").unlink()
    with pytest.raises(ValueError, match="missing or empty case report"):
        hosted.report_args(tmp_path, ROOT)


def test_unlisted_skip_is_rejected():
    rows = [{"framework": "pytest", "config": "", "project": "",
             "case": "tests/test_example.py::test_example", "outcome": "skipped"}]
    assert policy.check_skips(rows, {})


def test_unrun_file_is_rejected():
    rows = [{"file": "tests/test_one.py"}]
    assert policy.check_discovery(["tests/test_one.py", "tests/test_two.py"],
                                  rows, {}, dt.date(2026, 1, 1))


def test_a_case_from_two_machines_is_rejected(tmp_path):
    row = {"framework": "pytest", "config": "", "project": "", "case": "tests/test_a.py::test_a", "attempt": 0}
    cases = tmp_path / "cases.jsonl"
    cases.write_text("\n".join(json.dumps(each) for each in (row, {**row, "attempt": 1}, {**row, "case": "b"})))
    hosted.refuse_doubles(cases)
    alone = {**row, "framework": "vitest", "config": "vitest.config.ts"}
    cases.write_text("\n".join(json.dumps(alone) for _ in range(2)))
    hosted.refuse_doubles(cases)
    cases.write_text("\n".join(json.dumps(row) for _ in range(2)))
    with pytest.raises(ValueError, match="more than one machine: tests/test_a.py::test_a"):
        hosted.refuse_doubles(cases)


def test_the_parts_hold_every_file_once_and_the_workflow_starts_them_all():
    files = [f"tests/test_{number}.py" for number in range(40)]
    parts = shard.divide(files, {"tests/test_3.py": 90, "tests/test_7.py": 80}, 5)
    assert sorted(name for part in parts for name in part) == sorted(files)
    assert not any({"tests/test_3.py", "tests/test_7.py"} <= set(part) for part in parts)
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    python, browser = (json.loads(found) for found in re.findall(r"^        part: (\[.*\])$", workflow, re.M))
    assert python == list(range(hosted.PYTHON_PARTS))
    assert browser == [*range(1, hosted.BROWSER_PARTS + 1), "other"]

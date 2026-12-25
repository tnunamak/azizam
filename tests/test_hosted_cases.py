"""Hosted policy must reject absent reports and ordinary incomplete case lists."""
import datetime as dt
import importlib.util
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

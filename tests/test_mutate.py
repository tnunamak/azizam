"""Self-tests for scripts/mutate (docs/design/TEST_STRATEGY.md 4.5).

Each test runs the mutation engine on a small throwaway project, so the real
pytest subprocesses, the line tracer and the kill confirmation all run.
"""

from __future__ import annotations

import os
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "mutation"))
import driver  # noqa: E402
import mutgen  # noqa: E402

CALC = textwrap.dedent('''\
    def clamp(value, low, high):
        if value < low:
            return low
        if value > high:
            return high
        return value


    def label(n):
        return "big" if n >= 10 else "small"
''')
OWN_TESTS = textwrap.dedent('''\
    from calc import clamp, label


    def test_clamp_inside():
        assert clamp(5, 0, 10) == 5


    def test_clamp_below():
        assert clamp(-3, 0, 10) == 0


    def test_label_far_from_the_boundary():
        assert label(20) == "big"
        assert label(1) == "small"
''')
BOUNDARY_TEST = textwrap.dedent('''\
    from calc import label


    def test_label_at_the_boundary():
        assert label(10) == "big"
''')

BOUNDARY = "calc.py:10:cmp:>=->>"
RETURN_LOW = "calc.py:3:return->None:low->None"
CLAMP_LOW = "calc.py:2:cmp:<-><="


def make_project(root: Path, own_tests: str = OWN_TESTS, other_tests: dict[str, str] | None = None) -> Path:
    (root / "tests").mkdir(parents=True)
    (root / "calc.py").write_text(CALC)
    (root / "tests" / "test_calc.py").write_text(own_tests)
    for name, text in (other_tests or {}).items():
        (root / "tests" / name).write_text(text)
    return root


def engine(tmp_path: Path, project: Path, workers: int = 2) -> driver.Engine:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    return driver.Engine(project, tmp_path / "work", workers=workers, base_env=env,
                         pytest_cmd=[sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "xdist"],
                         min_limit=60.0, max_limit=120.0)


SPEC = {"path": "calc.py", "own_tests": [r"^tests/test_calc\b"]}


def score(tmp_path: Path, project: Path, only: set[str], survivors: dict | None = None, workers: int = 1) -> dict:
    # One worker: a single mutant needs no pool and no xdist; the xdist baseline runs in the shared session below.
    run = engine(tmp_path, project, workers)
    base = run.baseline(["calc.py"], [])
    return run.module("calc", SPEC, base, survivors or {}, only)


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    """One xdist baseline of the default project, scored by several tests (each restores the slots it uses)."""
    tmp_path = tmp_path_factory.mktemp("mutate-session")
    run = engine(tmp_path, make_project(tmp_path / "p"))
    return run, run.baseline(["calc.py"], [])


def score_in(session, only: set[str], survivors: dict | None = None) -> dict:
    run, base = session
    return run.module("calc", SPEC, base, survivors or {}, only)


def by_id(report: dict) -> dict[str, dict]:
    return {m["id"]: m for m in report["mutants"]}


def test_a_failing_selected_test_refuses_the_module(tmp_path):
    project = make_project(tmp_path / "p", OWN_TESTS.replace("clamp(5, 0, 10) == 5", "clamp(5, 0, 10) == 6"))

    report = score(tmp_path, project, {BOUNDARY})

    assert report["refused"] == "1 selected tests fail on clean code"
    assert report["baseline"]["failed"] == ["tests/test_calc.py::test_clamp_inside"]
    assert "mutants" not in report and "score" not in report


def test_a_collection_error_refuses_the_whole_run(tmp_path):
    project = make_project(tmp_path / "p", other_tests={"test_broken.py": "import does_not_exist\n"})

    with pytest.raises(driver.Refused, match="collection errors"):
        engine(tmp_path, project).baseline(["calc.py"], [])


def test_mutant_ids_name_the_change_and_survive_edits_elsewhere(tmp_path):
    path = tmp_path / "calc.py"
    path.write_text(CALC)
    first = [m["id"] for m in mutgen.generate(str(path), "calc.py")[1]]
    again = [m["id"] for m in mutgen.generate(str(path), "calc.py")[1]]
    # Rewriting line 6 changes its mutants and nothing else's.
    path.write_text(CALC.replace("    return value\n", "    return int(value) + 0\n"))
    edited = [m["id"] for m in mutgen.generate(str(path), "calc.py")[1]]

    assert first == again
    assert len(set(first)) == len(first)
    assert {BOUNDARY, RETURN_LOW, CLAMP_LOW} <= set(first)
    assert [i for i in first if ":6:" not in i] == [i for i in edited if ":6:" not in i]


@pytest.fixture(scope="module")
def combined_report(session):
    """One scoring run for the survivor, kill and equivalent cases below: each used to
    re-run its own mutants through pytest subprocesses to prove one row of the report."""
    survivors = {CLAMP_LOW: {"id": CLAMP_LOW, "class": "equivalent", "reason": "clamp(low) is low"}}
    return score_in(session, {BOUNDARY, RETURN_LOW, CLAMP_LOW}, survivors)


def test_a_planted_survivor_is_reported_and_a_kill_names_its_test(combined_report):
    report = combined_report
    mutants = by_id(report)

    assert mutants[BOUNDARY]["status"] == "survived"
    assert report["unclassified"] == [BOUNDARY]
    assert mutants[RETURN_LOW]["status"] == "killed"
    assert mutants[RETURN_LOW]["killers"] == ["tests/test_calc.py::test_clamp_below"]
    assert report["counts"]["survived"] == 1 and report["counts"]["killed"] == 1


def test_a_survivor_of_its_own_tests_is_killed_by_the_wide_pass(tmp_path):
    project = make_project(tmp_path / "p", other_tests={"test_boundary.py": BOUNDARY_TEST})

    mutant = by_id(score(tmp_path, project, {BOUNDARY}))[BOUNDARY]

    assert (mutant["status"], mutant["phase"]) == ("killed", "wide")
    assert mutant["killers"] == ["tests/test_boundary.py::test_label_at_the_boundary"]


def test_an_equivalent_classification_leaves_the_score_denominator(combined_report):
    report = combined_report

    assert by_id(report)[CLAMP_LOW]["status"] == "equivalent"
    assert report["counts"]["equivalent"] == 1
    # One killed, one survived, one equivalent: the score is 1/2, not 1/3.
    assert report["score"] == 0.5


def test_a_killer_id_with_spaces_in_its_parameter_is_read_whole():
    out = ("FAILED tests/test_a.py::test_x[input fails: a b] - assert 1 == 2\n"
           "ERROR tests/test_b.py - ValueError: boom\n"
           "SUBFAILED(case=1) tests/test_c.py::test_y - AssertionError\n")
    assert driver.KILLER.findall(out) == ["tests/test_a.py::test_x[input fails: a b]", "tests/test_b.py",
                                          "tests/test_c.py::test_y"]


def test_a_dead_owners_mutation_scratch_directory_is_swept_and_a_live_one_is_not(tmp_path):
    import subprocess
    import scratch_owner
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    started = scratch_owner.start_time(dead.pid)
    dead.wait()
    stale = tmp_path / "mutate-stale"
    (stale / "w0").mkdir(parents=True)
    (stale / ".scratch-owner").write_text(f"{dead.pid}-{started}\n")
    live = tmp_path / "mutate-live"
    live.mkdir()
    scratch_owner.mark(live)
    unrelated = tmp_path / "other-stale"
    unrelated.mkdir()
    (unrelated / ".scratch-owner").write_text(f"{dead.pid}-{started}\n")
    work = driver.new_work_dir(tmp_path)
    try:
        assert not stale.exists() and live.is_dir() and unrelated.is_dir()
        assert work.parent == tmp_path and work.name.startswith("mutate-")
        assert (work / ".scratch-owner").read_text().startswith(f"{os.getpid()}-")
    finally:
        driver._work_dirs.remove(work)
        import shutil
        shutil.rmtree(work)

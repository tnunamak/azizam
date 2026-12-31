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
    def run(args, **kwargs):
        # The commit check and any failed job logs.
        assert args[0] == "gh" and kwargs.get("timeout") == 120
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(command.subprocess, "run", run)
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


def test_a_stalled_test_map_lookup_explains_the_timeout(command, monkeypatch):
    def stalled(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))

    monkeypatch.setattr(command.subprocess, "run", stalled)
    with pytest.raises(SystemExit, match="no answer for two minutes"):
        command.map_runs()


def test_a_map_of_a_commit_that_head_does_not_contain_is_refused(command, monkeypatch):
    monkeypatch.setenv("AZIZAM_TEST_MAP", "other.json.gz")
    monkeypatch.setattr(command.testmap_select, "load", lambda path: {"base": "a" * 40, "tests": {}})
    monkeypatch.setattr(command.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, "", ""))
    with pytest.raises(SystemExit, match="does not contain"):
        command.fetched_map()


def real_git(root: Path):
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(root), *args], check=True, text=True, capture_output=True).stdout
    return git


@pytest.fixture
def worktree(command, monkeypatch, tmp_path):
    """The command's files committed to a real repository, so that the working tree can differ from HEAD."""
    git = real_git(tmp_path)
    monkeypatch.setattr(command, "git", git)
    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    for name, body in {".gitignore": "*.log\n", "gateway/people.py": "A = 1\n", "docs/notes.md": "notes\n"}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(body)
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    return tmp_path


def test_local_counts_staged_unstaged_and_new_files_and_not_ignored_ones(command, worktree):
    (worktree / "docs" / "notes.md").write_text("staged only\n")
    command.git("add", "docs/notes.md")
    (worktree / "gateway" / "people.py").write_text("A = 2\n")
    command.git("add", "gateway/people.py")
    (worktree / "gateway" / "people.py").write_text("A = 3\n")  # staged and unstaged differ
    (worktree / "web" / "src" / "lib" / "files.ts").write_text("readFileSync()")  # unstaged
    (worktree / "docs" / "new.md").write_text("new\n")  # not tracked
    (worktree / "debug.log").write_text("ignored\n")
    tree = command.testmap_select.WorkTree(worktree)
    assert [name for _, name in tree.changed_since("main")] == [
        "docs/new.md", "docs/notes.md", "gateway/people.py", "web/src/lib/files.ts"]
    assert command.changed_files("main") == []  # by commit nothing changed yet


def test_a_clean_tree_gives_the_same_list_in_both_modes(command, worktree):
    (worktree / "gateway" / "people.py").write_text("A = 2\n")
    command.git("commit", "-q", "-am", "change")
    command.git("branch", "-f", "base", "HEAD~1")
    tree = command.testmap_select.WorkTree(worktree)
    assert [name for _, name in tree.changed_since("base")] == command.changed_files("base") == ["gateway/people.py"]


def test_local_feeds_one_list_to_python_web_and_the_count(command, worktree, monkeypatch, capsys):
    (worktree / "docs" / "new.md").write_text("new\n")
    (worktree / "gateway" / "people.py").write_text("A = 2\n")
    seen: dict[str, list[str]] = {}

    def python(changed):
        seen["python"] = changed
        return []

    def web(changed):
        seen["web"] = changed
        return [], "no web file changed"

    monkeypatch.setattr(command, "affected_python_tests", python)
    monkeypatch.setattr(command, "web_tests", web)
    monkeypatch.setattr(command.sys, "argv", ["test-affected", "--local", "--list", "--base", "main"])
    assert command.main() == 0
    out = capsys.readouterr().out
    assert seen["python"] == seen["web"] == ["docs/new.md", "gateway/people.py"]
    assert "2 changed file(s)" in out and "checked: the working tree as it stands" in out
    assert command.git("status", "--porcelain") == " M gateway/people.py\n?? docs/new.md\n"  # nothing staged


def test_github_runs_a_pushed_commit_so_it_refuses_local(command, monkeypatch, capsys):
    monkeypatch.setattr(command.sys, "argv", ["test-affected", "--github", "--local"])
    with pytest.raises(SystemExit):
        command.main()
    assert "takes no --local" in capsys.readouterr().err


def test_local_runs_a_new_test_when_a_shared_file_changes(command, worktree, monkeypatch, capsys):
    (worktree / "tests").mkdir()
    (worktree / "tests" / "conftest.py").write_text("")
    (worktree / "tests" / "test_new.py").write_text("def test_new(): pass\n")
    monkeypatch.setattr(command.sys, "argv", ["test-affected", "--local", "--list", "--base", "main"])
    assert command.main() == 0
    out = capsys.readouterr().out
    assert "everything runs" in out and "  tests/test_new.py" in out


def test_local_web_selection_does_not_rely_on_vitest_to_find_new_files(command, worktree, monkeypatch, capsys):
    (worktree / "web" / "src" / "lib" / "new.spec.ts").write_text("test('new', () => {})")
    monkeypatch.setattr(command.sys, "argv", ["test-affected", "--local", "--list", "--base", "main"])
    assert command.main() == 0
    assert "web: all; web code changed in the working tree" in capsys.readouterr().out

@pytest.fixture
def map_history(command, worktree, monkeypatch):
    """A frozen train commit merged without a fast-forward, followed by a correction."""
    git = command.git
    base = git("rev-parse", "HEAD").strip()
    git("update-ref", "refs/remotes/origin/main", base)
    git("checkout", "-q", "-b", "train/1")
    (worktree / "gateway" / "people.py").write_text("A = 2\n")
    (worktree / "docs" / "notes.md").write_text("release\n")
    git("commit", "-qam", "freeze")
    frozen = git("rev-parse", "HEAD").strip()
    git("checkout", "-q", "main")
    git("merge", "-q", "--no-ff", "train/1", "-m", "release")
    live = git("rev-parse", "HEAD").strip()
    assert git("rev-parse", f"{live}^{{tree}}") == git("rev-parse", f"{frozen}^{{tree}}")
    (worktree / "gateway" / "people.py").write_text("A = 3\n")
    git("commit", "-qam", "correction")
    monkeypatch.delenv("AZIZAM_TEST_MAP", raising=False)
    monkeypatch.setattr(command, "CACHE", worktree / "cache")
    return base, frozen, live


@pytest.fixture
def fake_gh(command, monkeypatch, worktree):
    """Only a map artifact can be downloaded; a call for any other run fails the test."""
    runs, artifacts, downloaded = {}, [], []
    real_run = subprocess.run

    def record(run_id, commit, event="workflow_dispatch", artifact=True, recorded=None):
        runs[run_id] = {"path": ".github/workflows/small-change.yml", "conclusion": "success",
                        "event": event, "head_sha": commit, "map_base": recorded or commit}
        if artifact:
            artifacts.append({"name": "test-map", "expired": False,
                              "workflow_run": {"id": run_id, "head_sha": commit}})

    def run(args, **kwargs):
        if args[0] != "gh":
            return real_run(args, **kwargs)
        assert kwargs.get("timeout") == 120
        if args[1] == "api" and "/actions/artifacts?" in args[-1]:
            body = [{"artifacts": artifacts}]
        elif args[1] == "api" and "/actions/runs/" in args[-1]:
            body = runs[int(args[-1].rsplit("/", 1)[1])]
        elif args[1:3] == ["run", "list"]:
            body = [{"databaseId": key, "headSha": value["head_sha"]} for key, value in runs.items()
                    if value["event"] == "push"]
        elif args[1:3] == ["run", "download"]:
            run_id = int(args[3])
            downloaded.append(run_id)
            assert any(row["workflow_run"]["id"] == run_id for row in artifacts)
            directory = Path(args[args.index("--dir") + 1])
            directory.mkdir(parents=True, exist_ok=True)
            command.testmap_select.save(directory / "test-map.json.gz", runs[run_id]["map_base"], {})
            body = ""
        else:
            pytest.fail(f"unexpected gh call: {args}")
        return subprocess.CompletedProcess(args, 0, json.dumps(body), "")

    monkeypatch.setattr(command.subprocess, "run", run)
    return record, downloaded


def test_frozen_dispatch_map_names_the_live_merge(command, map_history, fake_gh, monkeypatch, capsys):
    _, frozen, live = map_history
    record, downloads = fake_gh
    record(1, frozen)
    for run_id in range(2, 42):
        record(run_id, frozen, artifact=False)
    monkeypatch.setattr(command.sys, "argv", ["test-affected", "--list"])
    assert command.main() == 0
    message = capsys.readouterr().out
    assert f"compared with {live[:9]}, whose test map is" in message
    assert f"recorded at {frozen[:9]}, same tree" in message
    assert downloads == [1]


def test_the_map_with_the_fewest_changed_files_wins(command, map_history, fake_gh):
    base, frozen, _ = map_history
    record, downloads = fake_gh
    record(1, base, event="push")
    record(2, frozen)
    assert len(command.changed_files(frozen)) < len(command.changed_files(base))
    assert command.fetched_map().name == f"test-map-{frozen}.json.gz"
    assert downloads == [2]


def test_dispatch_without_map_is_not_downloaded(command, map_history, fake_gh):
    _, frozen, _ = map_history
    record, downloads = fake_gh
    record(1, frozen, artifact=False)
    assert command.fetched_map() is None
    assert downloads == []


def test_dispatch_with_another_checkout_is_not_used(command, map_history, fake_gh):
    base, frozen, _ = map_history
    record, downloads = fake_gh
    record(1, base, event="push")
    record(2, frozen, recorded="a" * 40)
    assert command.fetched_map().name == f"test-map-{base}.json.gz"
    assert downloads == [2, 1]


def test_no_map_leaves_the_existing_fallback(command, map_history, fake_gh):
    assert command.fetched_map() is None
    assert fake_gh[1] == []


def test_a_dropped_question_to_github_does_not_end_the_wait(command, monkeypatch):
    clock = [0.0]
    answers = iter([SystemExit("gh run view: no network"), '{"status": "queued", "jobs": []}',
                    SystemExit("gh run view: HTTP 404"), '{"status": "completed", "jobs": [{"name": "one"}]}'])

    def gh(*_args):
        answer = next(answers)
        if isinstance(answer, SystemExit):
            raise answer
        return answer

    monkeypatch.setattr(command, "gh", gh)
    monkeypatch.setattr(command.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(command.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    assert command.wait_for("1")["jobs"] == [{"name": "one"}]


def test_github_that_never_answers_ends_the_wait(command, monkeypatch):
    clock = [0.0]

    def gh(*_args):
        raise SystemExit("gh run view: no network")

    monkeypatch.setattr(command, "gh", gh)
    monkeypatch.setattr(command.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(command.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    with pytest.raises(SystemExit, match="no network"):
        command.wait_for("1")
    assert 600 < clock[0] < 700

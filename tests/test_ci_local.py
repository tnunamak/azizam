"""scripts/ci-local's signoff, host lock and run-directory lifecycle.

Each test runs the real ci-local, merge_cases.py and policy.py
in a throwaway repository whose test runners, installers, `node`, `gh` and
fresh-instance journey are stubs that finish in milliseconds. The origin is a
local bare repository, so `git ls-remote` is real; `gh` only records what it
was asked to post. FAKE_DURING_RUN is shell that the native fresh-instance
stub runs while the browser lanes run, to change the world mid-run; it
also delivers the signals, since the hermetic guard forbids os.kill here.
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COPIED = ("scripts/ci/install_cached.py", "scripts/ci-local", "scripts/lib/scratch.sh", "scripts/low-priority", "scripts/ci/gate_cost.py", "scripts/ci/merge_cases.py", "scripts/ci/policy.py", "scripts/ci/prune_receipts.py", "scripts/ci/replay_scan.py", "scripts/ci/public_leak_scan.py", "scripts/ci/pi-unit", "scripts/ci/journey_clock.py", "scripts/ci/quiet_network.py")

STUBS = {
    # Tools on PATH.
    # World lives on the hermetic runner's tmpfs; its fake host cache is disk-backed.
    "stat": 'if [[ $1 == -f && $2 == -c && $3 == %T ]]; then echo ext4; else exec /usr/bin/stat "$@"; fi',
    "findmnt": 'echo /dev/sda1',
    "npm": """
case "$1 ${2:-}" in
  "ci "*) mkdir -p node_modules/.bin && cp "$FAKE_BIN/playwright" node_modules/.bin/ && cp "$FAKE_BIN/playwright" node_modules/.bin/pi ;;
  "run build") echo build-log; eval "${FAKE_WEB_BUILD:-:}" ;;
  "run lint") [[ "$*" == "run lint -- --no-cache" ]] || exit 91; echo lint-log; exit "${FAKE_LINT_RC:-0}" ;;
  "run doctor") echo doctor-log; exit "${FAKE_DOCTOR_RC:-0}" ;;
esac""",
    "npx": """
if [[ $1 == tsc && $PWD == */integrations/pi ]]; then
  [[ "$*" == "tsc --noEmit" ]] || exit 92
  exit "${FAKE_PI_TYPE_RC:-0}"
fi
if [[ $1 == tsc ]]; then
  [[ "$*" == "tsc --noEmit --incremental false" ]] || exit 92
  echo type-log
  eval "${FAKE_STATIC_CHECK:-:}"
  exit "${FAKE_TYPE_RC:-0}"
fi
if [[ $1 == vitest ]]; then
  printf '{"framework":"vitest","config":"vitest.config.ts","project":"","id":"v1","file":"%s","titles":["a"],"status":"%s","duration_ms":5}\\n' \\
    "$PWD/tests/a.spec.ts" "${FAKE_VITEST_STATUS:-passed}" >> "$CASE_RECEIPTS_FILE"
  [[ ${FAKE_VITEST_STATUS:-passed} == passed ]]
fi""",
    "uv": """if [[ $1 == python ]]; then echo /usr/bin/python3; elif [[ $1 == venv ]]; then for arg; do dir=$arg; done; mkdir -p "$dir/bin"; ln -sf /usr/bin/python3 "$dir/bin/python"; fi""",
    "node": """if [[ $1 == --version ]]; then echo v0-fake
elif [[ $1 == --test ]]; then
  printf '{"framework":"node","config":"","project":"","id":"%s","file":"%s","titles":["g"],"status":"passed","duration_ms":5}\\n' \\
    "${!#}" "$PWD/${!#}" >> "$CASE_RECEIPTS_FILE"
else echo "$FAKE_BIN/chrome"; fi""",
    "chrome": "echo Fake Chromium 1",
    "ffmpeg": "echo ffmpeg version fake",
    "gh": """
echo "$*" >> "$FAKE_GH_LOG"
if [[ "$1 $2" == "issue list" ]]; then echo "${FAKE_NIGHTLY_RED:-}"; fi
if [[ $1 == api && -n ${FAKE_GH_NO_COMMIT:-} && $2 == repos/*/commits/* ]]; then exit 1; fi
if [[ $1 == api ]]; then for arg; do [[ $arg == repos/* ]] && echo "https://api.github.test/${arg/\\{owner\\}\\/\\{repo\\}/o/r}"; done; fi
exit 0""",
    # Copied into web/node_modules/.bin by the npm stub.
    "playwright": """
[[ $1 == test ]] || exit 0
eval "${FAKE_BROWSER_GATE:-:}" || exit $?
if [[ -n ${FAKE_TREE_WRITE:-} ]]; then touch "$PWD/$FAKE_TREE_WRITE"; fi
case $3 in
  playwright.config.ts) file=e2e/a.spec.ts ;;
  playwright.live-data.config.ts) file=e2e/live-data-scoping.spec.ts ;;
  *) file=e2e/b.household.ts ;;
esac
if [[ -n ${PLAYWRIGHT_PROJECTS_FILE:-} && ${FAKE_NO_PROJECT_CONFIG:-} != "$3" ]]; then
  case $3 in
    playwright.config.ts)
      projects='["chromium-global-state","chromium-global-state-2","chromium-try","chromium-people","chromium","chromium-first-run"'
      if [[ ${UI_E2E_POOL:-1} -ge 2 ]]; then projects+=',"chromium-pool-1"'; fi
      if [[ ${UI_E2E_POOL:-1} -ge 3 ]]; then projects+=',"chromium-pool-2"'; fi
      projects+=']'
      ;;
    playwright.live-data.config.ts) projects='["chromium","firefox"]' ;;
    *) projects='["chromium"]' ;;
  esac
  printf '%s\\n' "$projects" > "$PLAYWRIGHT_PROJECTS_FILE"
fi
if [[ ${FAKE_NO_CASE_CONFIG:-} != "$3" ]]; then
  printf '{"framework":"playwright","config":"%s","project":"chromium","id":"%s","file":"%s","titles":["a"],"status":"passed","duration_ms":5}\\n' \\
    "$3" "$3" "$PWD/$file" >> "$CASE_RECEIPTS_FILE"
fi
# web/e2e/first-run.spec.ts writes its time where the gate asks (main config only).
if [[ $3 == playwright.config.ts && -n ${FIRST_RUN_TIMING_OUT:-} && -z ${FAKE_NO_FIRST_RUN_TIME:-} ]]; then
  printf '{"elapsed_seconds": %s}\\n' "${FAKE_FIRST_RUN_S:-8}" > "$FIRST_RUN_TIMING_OUT"
fi
""",
}
REPO_FILES = {
    "scripts/run-hermetic-pytest.sh": """#!/usr/bin/env bash
sleep "${FAKE_PYTEST_SECONDS:-0}"
printf '<testsuites><testsuite name="pytest"><testcase classname="tests.test_ok" name="test_ok" time="0.1"/></testsuite></testsuites>\\n' > "$2"
""",
    "scripts/ci/mcp-conformance": "#!/usr/bin/env bash\n",
    "scripts/e2e/fresh_instance.sh": """#!/usr/bin/env bash
if [[ ${1:-} != --compose && -n ${FAKE_DURING_RUN:-} ]]; then eval "$FAKE_DURING_RUN" || exit $?; fi
if [[ ${1:-} == --compose && -n ${FRESH_INSTANCE_TIMING_OUT:-} ]]; then
  printf '{"pull_s": 1.0, "build_s": 2.0, "up_s": 3.0, "bringup_s": %s}\\n' "${FAKE_COMPOSE_S:-120}" > "$FRESH_INSTANCE_TIMING_OUT"
fi
""",
    "tests/test_ok.py": "def test_ok():\n    pass\n",
    "tests/suites.toml": "",
    "tests/budgets.toml": "[ceilings]\npytest = 10\nvitest = 10\nplaywright = 10\nnode = 10\n[hygiene]\nwaitForTimeout = 0\nnetworkidle = 0\nforce_true = 0\none_shot_expect = 0\nbare_isVisible = 0\nabsolute_home_path = 0\nraw_fulfil = 0\nmalformed_stub = 0\nunprobed_endpoint = 0\n[time]\npytest_case_max_s = 5.0\npytest_total_s = 6000\n",
    "tests/requirements-hermetic.lock": "",
    "tests/compat/node/probe-gates.test.mjs": "",
    "integrations/pi/test/a.test.ts": "",
    "web/package.json": "{}\n",
    "web/package-lock.json": '{"packages":{"node_modules/example":{"hasInstallScript":true}}}\n',
    "web/vitest.config.ts": "export default { test: { retry: 0 } };\n",
    "web/playwright.config.ts": "export default { retries: 0 };\n",
    "web/playwright.live-data.config.ts": "export default { retries: 0 };\n",
    "web/playwright.household.config.ts": "export default { retries: 0 };\n",
    "web/tests/a.spec.ts": "",
    "web/e2e/a.spec.ts": "",
    "web/e2e/live-data-scoping.spec.ts": "",
    "web/e2e/b.household.ts": "",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True, capture_output=True).stdout.strip()


class World:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.home = tmp / "home"
        self.bin = tmp / "bin"
        self.origin = tmp / "origin.git"
        self.repo = tmp / "repo"
        self.gh_log = tmp / "gh.log"
        self.bin.mkdir()
        # A quiet host by default: the step limits stay at their base.
        self.loadavg = tmp / "loadavg"
        self.loadavg.write_text("0.50 0.40 0.30 1/100 1\n")
        for name, body in STUBS.items():
            (self.bin / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
            (self.bin / name).chmod(0o755)
        # The sandbox binds /usr/bin but not /etc/alternatives, where awk points.
        (self.bin / "awk").symlink_to(next(filter(None, map(shutil.which, ("mawk", "gawk", "original-awk")))))
        for relative, body in REPO_FILES.items():
            (self.repo / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / relative).write_text(body)
        for relative in COPIED:
            (self.repo / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / relative, self.repo / relative)
        for script in ("scripts/run-hermetic-pytest.sh", "scripts/e2e/fresh_instance.sh", "scripts/ci/mcp-conformance"):
            (self.repo / script).chmod(0o755)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        _git(self.repo, "config", "user.name", "Gate Tester")
        _git(self.repo, "config", "user.email", "gate@example.test")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "base")
        _git(self.repo, "remote", "add", "origin", str(self.origin))
        _git(self.repo, "push", "-q", "origin", "main")
        self.candidate("change")

    def candidate(self, message: str) -> str:
        """Make HEAD a merge candidate: one commit on top of origin/main."""
        _git(self.repo, "reset", "-q", "--hard", "origin/main")
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", message)
        return _git(self.repo, "rev-parse", "HEAD")

    def env(self, **extra: str) -> dict[str, str]:
        return {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "LANG": "C.UTF-8",
                "FAKE_BIN": str(self.bin), "FAKE_GH_LOG": str(self.gh_log),
                "AZIZAM_CI_LOADAVG_FILE": str(self.loadavg), **extra}

    def args(self, *extra: str) -> list[str]:
        return [str(self.repo / "scripts/ci-local"), "--force", "--browser-workers", "1", "--order-seed", "5", *extra]

    def run(self, *extra: str, **env: str) -> subprocess.CompletedProcess[str]:
        # Files, not pipes: jobs a killed controller leaves behind keep its
        # output open, and a pipe would wait for them.
        out, err = self.tmp / "stdout", self.tmp / "stderr"
        with out.open("w") as stdout, err.open("w") as stderr:
            process = subprocess.run(self.args(*extra), cwd=self.repo, env=self.env(**env), stdout=stdout,
                                     stderr=stderr, timeout=300)
        return subprocess.CompletedProcess(process.args, process.returncode, out.read_text(), err.read_text())

    def start(self, *extra: str, **env: str) -> subprocess.Popen[str]:
        return subprocess.Popen(self.args(*extra), cwd=self.repo, env=self.env(**env), text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    @property
    def receipts(self) -> Path:
        return self.home / ".tmp" / "azizam-ci-receipts" / _git(self.repo, "rev-parse", "HEAD^{tree}")

    def run_dirs(self) -> list[Path]:
        return sorted(path for path in (self.home / ".tmp").glob("azizam-ci-local.*") if path.is_dir())

    def lock_is_free(self) -> bool:
        with (self.home / ".tmp" / "azizam-ci.lock").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            fcntl.flock(handle, fcntl.LOCK_UN)
            return True

    def kill_lock_holders(self) -> None:
        lock = self.home / ".tmp" / "azizam-ci.lock"
        if lock.exists():
            subprocess.run(["fuser", "-s", "-k", "-KILL", str(lock)], capture_output=True)

    def posts(self) -> list[str]:
        return [line for line in self.gh_log.read_text().splitlines() if line.startswith("api --method POST")] \
            if self.gh_log.exists() else []


@pytest.fixture
def world(tmp_path: Path):
    world = World(tmp_path)
    yield world
    world.kill_lock_holders()  # anything a killed controller left behind


def test_signoff_posts_to_the_tested_sha_then_writes_the_receipt(world: World) -> None:
    sha = _git(world.repo, "rev-parse", "HEAD")
    result = world.run("--signoff", "--target", "main")
    assert result.returncode == 0, (result.stdout + result.stderr
        + (world.receipts / "logs/web-npm-ci.log").read_text())
    assert world.posts() == [f"api --method POST repos/{{owner}}/{{repo}}/statuses/{sha} -f state=success "
                             "-f context=signoff -f description=Gate Tester signed off --jq .url"]
    receipt = dict(line.split("\t", 1) for line in (world.receipts / f"signoff-{sha}.tsv").read_text().splitlines())
    assert receipt["sha"] == sha
    assert receipt["target_tip"] == _git(world.repo, "rev-parse", "origin/main")
    assert receipt["seed"] == "5"
    assert receipt["status_url"] == f"https://api.github.test/repos/o/r/statuses/{sha}"
    assert receipt["steps"].split(",") == sorted([
        "cases", "compat-node", "e2e-browser", "e2e-household", "e2e-live-data", "e2e-main", "e2e-tree-unchanged", "e2e-venv",
        "fresh-compose", "fresh-native", "fresh-venv", "journey-clock", "mcp-conformance", "pi-unit", "policy", "python-hermetic",
        "sweep-report-node", "web-build", "web-check", "web-npm-ci", "web-unit"])
    assert receipt["policy"].startswith("policy: ok:")
    assert world.run_dirs() == []  # a passed run removes its directory


def test_signoff_refuses_a_candidate_github_has_not_received_before_running(world: World) -> None:
    result = world.run("--signoff", "--target", "main", FAKE_GH_NO_COMMIT="1")
    assert result.returncode == 3
    assert "GitHub has no commit" in result.stderr and "push the merge candidate" in result.stderr
    assert world.run_dirs() == []  # refused before any work
    assert world.posts() == [] and not list(world.receipts.glob("signoff-*"))


@pytest.mark.parametrize(("during_run", "message"), [
    ('git -C "$FAKE_REPO" push -q "$FAKE_ORIGIN" "$FAKE_MOVED:refs/heads/main"', "origin/main moved from"),
    ('git -C "$FAKE_REPO" checkout -q --detach HEAD^', "the checkout moved from"),
])
def test_signoff_refuses_what_moved_during_the_run(world: World, during_run: str, message: str) -> None:
    moved = world.candidate("main moves on")  # a commit that will become origin/main mid-run
    world.candidate("change")
    receipts = world.receipts
    result = world.run("--signoff", "--target", "main", FAKE_DURING_RUN=during_run, FAKE_REPO=str(world.repo),
                       FAKE_ORIGIN=str(world.origin), FAKE_MOVED=moved)
    assert result.returncode == 3, result.stdout + result.stderr
    assert f"signoff refused: {message}" in result.stderr
    assert "ci-local PASSED" in result.stdout  # the tests passed; only the signoff is refused
    assert world.posts() == []
    assert not list(receipts.glob("signoff-*"))


def test_nightly_red_bypass_needs_a_commit_that_closes_the_issue(world: World) -> None:
    result = world.run("--signoff", "--target", "main", "--closes-nightly-red", "7", FAKE_NIGHTLY_RED="7")
    assert result.returncode == 3
    assert "no commit in" in result.stderr and "closes nightly-red issue #7" in result.stderr
    assert world.run_dirs() == []  # refused before any work
    sha = world.candidate("Fix the red night\n\nFixes #7")
    result = world.run("--signoff", "--target", "main", "--closes-nightly-red", "7", FAKE_NIGHTLY_RED="7")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "nightly_red_closed\t7" in (world.receipts / f"signoff-{sha}.tsv").read_text()


def test_failed_runs_keep_logs_without_scratch(world: World) -> None:
    for _ in range(2):
        result = world.run(FAKE_VITEST_STATUS="failed")
        assert result.returncode == 1, result.stdout + result.stderr
        assert world.run_dirs() == []
        assert (world.receipts / "logs" / "web-unit.log").is_file()
        assert (world.receipts / "cases.jsonl").is_file()
        assert not (world.receipts / "test-results").exists()
    assert world.run().returncode == 0
    assert world.run_dirs() == []


def test_run_receipt_records_configuration_projects_and_cleanup(world: World) -> None:
    result = world.run("--browser-servers", "3", "--py-workers", "2", "--port", "18720")
    assert result.returncode == 0, result.stdout + result.stderr

    receipt = world.receipts / "run.tsv"
    lines = receipt.read_text().splitlines()
    rows = [line.split("\t", 1) for line in lines]
    fields = [field for field, _ in rows]
    values = dict(rows)

    assert len(fields) == len(set(fields))
    assert values["browser_servers"] == "3"
    assert values["py_workers"] == "2"
    assert values["base_port"] == "18720"
    assert re.fullmatch(r"\d+", values["lock_wait_s"])
    assert values["playwright_projects"] == (
        "e2e-main=chromium,chromium-first-run,chromium-global-state,chromium-global-state-2,"
        "chromium-people,chromium-pool-1,chromium-pool-2,chromium-try;"
        "e2e-live-data=chromium,firefox;e2e-household=chromium"
    )
    assert values["playwright_case_projects"] == (
        "e2e-main=chromium;e2e-live-data=chromium;e2e-household=chromium"
    )

    lifecycle = [
        "started", "execution_started", "finished", "execution_finished",
        "cleanup_started", "cleanup_finished",
    ]
    assert [fields.index(field) for field in lifecycle] == sorted(
        fields.index(field) for field in lifecycle
    )
    timestamps = [values[field] for field in lifecycle]
    assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value) for value in timestamps)
    assert timestamps == sorted(timestamps)
    assert world.run_dirs() == []


def test_run_receipt_keeps_resolved_projects_when_config_has_no_case_receipts(world: World) -> None:
    result = world.run(
        "--browser-servers", "3", FAKE_NO_CASE_CONFIG="playwright.live-data.config.ts"
    )
    assert result.returncode == 1, result.stdout + result.stderr

    steps = dict(
        line.split("\t", 1)
        for line in (world.receipts / "steps.tsv").read_text().splitlines()
    )
    assert steps["policy"].startswith("1\t")

    receipt = world.receipts / "run.tsv"
    values = dict(line.split("\t", 1) for line in receipt.read_text().splitlines())
    assert values["playwright_projects"] == (
        "e2e-main=chromium,chromium-first-run,chromium-global-state,chromium-global-state-2,"
        "chromium-people,chromium-pool-1,chromium-pool-2,chromium-try;"
        "e2e-live-data=chromium,firefox;e2e-household=chromium"
    )
    assert values["playwright_case_projects"] == (
        "e2e-main=chromium;e2e-live-data=-;e2e-household=chromium"
    )
    assert "cleanup_finished" in values
    assert world.run_dirs() == []


def test_run_receipt_marks_missing_project_metadata_unknown(world: World) -> None:
    result = world.run(
        "--browser-servers", "3", FAKE_NO_PROJECT_CONFIG="playwright.live-data.config.ts"
    )
    assert result.returncode == 0, result.stdout + result.stderr

    values = dict(
        line.split("\t", 1)
        for line in (world.receipts / "run.tsv").read_text().splitlines()
    )
    assert values["playwright_projects"] == (
        "e2e-main=chromium,chromium-first-run,chromium-global-state,chromium-global-state-2,"
        "chromium-people,chromium-pool-1,chromium-pool-2,chromium-try;"
        "e2e-live-data=?;e2e-household=chromium"
    )
    assert values["playwright_case_projects"] == (
        "e2e-main=chromium;e2e-live-data=chromium;e2e-household=chromium"
    )
    assert world.run_dirs() == []


@pytest.mark.parametrize("timeout_rc, limit, delay, message", [
    (124, "1200", "", "exceeded the 1200-second step limit"),
    (137, "1200", "", "was killed by SIGKILL (possibly OOM)"),
    (137, "0.2", "sleep .3", "exceeded the 0.2-second step limit"),
])
def test_a_timed_out_step_fails_with_its_name_and_receipt(
    world: World, timeout_rc: int, limit: str, delay: str, message: str
) -> None:
    timeout = world.bin / "timeout"
    timeout.write_text("#!/usr/bin/env bash\n"
                       f"if [[ $* == *run-hermetic-pytest.sh* ]]; then {delay + '; ' if delay else ''}exit {timeout_rc}; fi\n"
                       f"while [[ $1 != {limit}s ]]; do shift; done\n"
                       "shift; exec \"$@\"\n")
    timeout.chmod(0o755)
    result = world.run(AZIZAM_CI_STEP_TIMEOUT_S=limit)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"python-hermetic {message}" in result.stdout
    assert f"python-hermetic\t{timeout_rc}\t" in (world.receipts / "steps.tsv").read_text()


def test_step_limit_is_clamped_to_one_hour(world: World) -> None:
    timeout = world.bin / "timeout"
    timeout.write_text("#!/usr/bin/env bash\n"
                       "[[ $* == *3600s* ]] || exit 92\n"
                       "while [[ $1 != 3600s ]]; do shift; done\n"
                       "shift; exec \"$@\"\n")
    timeout.chmod(0o755)
    result = world.run(AZIZAM_CI_STEP_TIMEOUT_S="9000")
    assert result.returncode == 0, result.stdout + result.stderr


# One load per behaviour: below the base (the floor), scaled, and capped at an hour.
@pytest.mark.parametrize("load, limit", [("0.50", "100"), ("9.00", "150"), ("400.00", "3600")])
def test_step_limit_scales_with_host_load_and_the_receipt_keeps_the_load(world: World, load: str, limit: str) -> None:
    # 12 cores: the limit is the base times 2 x load1 / 12 when that is more than 1, at most an hour.
    world.loadavg.write_text(f"{load} 1.00 1.00 1/100 1\n")
    (world.bin / "nproc").write_text("#!/usr/bin/env bash\necho 12\n")
    (world.bin / "nproc").chmod(0o755)
    timeout = world.bin / "timeout"
    timeout.write_text("#!/usr/bin/env bash\n"
                       f"[[ $3 == {limit}s ]] || exit 92\n"
                       "if [[ $* == *run-hermetic-pytest.sh* ]]; then exit 124; fi\n"
                       "shift 3; exec \"$@\"\n")
    timeout.chmod(0o755)
    result = world.run(AZIZAM_CI_STEP_TIMEOUT_S="100")
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"python-hermetic exceeded the {limit}-second step limit (host load {load} at start, {load} at end)" in result.stdout
    assert "exit 92" not in result.stdout and "\t92\t" not in (world.receipts / "steps.tsv").read_text()
    assert (world.receipts / "steps/python-hermetic.load").read_text() == f"{load}\t{load}\t{limit}\n"
    cost = json.loads((world.receipts / "cost.json").read_text())["steps"]["python-hermetic"]
    assert (cost["load_start"], cost["load_end"], cost["limit_s"]) == (float(load), float(load), float(limit))


@pytest.mark.skipif(shutil.which("gawk") is None, reason="needs GNU awk")
def test_step_limit_works_under_gnu_awk(world: World) -> None:
    # GNU awk refuses some builtin names as -v variables; the gate runs whatever awk the host has.
    (world.bin / "awk").unlink()
    (world.bin / "awk").symlink_to(shutil.which("gawk"))
    world.loadavg.write_text("18.00 1.00 1.00 1/100 1\n")
    (world.bin / "nproc").write_text("#!/usr/bin/env bash\necho 12\n")
    (world.bin / "nproc").chmod(0o755)
    result = world.run(AZIZAM_CI_STEP_TIMEOUT_S="100")
    assert "awk: fatal" not in result.stdout + result.stderr
    assert (world.receipts / "steps/python-hermetic.load").read_text() == "18.00\t18.00\t300\n"


def _step_with_unrelated_grandchild(world: World) -> Path:
    script = world.repo / "scripts/run-hermetic-pytest.sh"
    script.write_text("#!/usr/bin/env bash\n"
                      "bash -c 'trap \"\" TERM; exec sleep 90' &\n"
                      "echo $! > \"$HOME/step-grandchild.pid\"\n"
                      "wait $!\n")
    _git(world.repo, "add", "scripts/run-hermetic-pytest.sh")
    _git(world.repo, "commit", "-qm", "step with a grandchild")
    return world.home / "step-grandchild.pid"


def _grandchild_has_exited(pid_file: Path) -> bool:
    pid = pid_file.read_text().strip()
    process = Path("/proc") / pid / "stat"
    return not process.exists() or process.read_text().split()[2] == "Z"


def test_interrupt_kills_step_grandchild_without_run_dir_in_command_line(world: World) -> None:
    grandchild = _step_with_unrelated_grandchild(world)
    signal_after_spawn = ("until [[ -s $HOME/step-grandchild.pid ]]; do sleep .01; done; "
                          + SIGNAL_CONTROLLER.format("TERM") + "; sleep 60")
    result = world.run(FAKE_DURING_RUN=signal_after_spawn)
    assert result.returncode == 143, result.stdout + result.stderr
    assert grandchild.is_file() and _grandchild_has_exited(grandchild)
    assert world.lock_is_free(), "the grandchild must release the host lock"


def test_interrupt_stops_multistep_jobs_before_sweeping_step_groups(world: World) -> None:
    # fresh-venv can finish while cleanup sweeps timeout groups. Its still-live
    # supervisor would then start fresh-compose in a group the sweep never saw.
    uv = world.bin / "uv"
    uv.write_text("#!/usr/bin/env bash\n"
                  "if [[ $1 == python ]]; then echo /usr/bin/python3\n"
                  "elif [[ $1 == venv ]]; then\n"
                  "  for arg; do dir=$arg; done; mkdir -p \"$dir/bin\"\n"
                  "  ln -sf /usr/bin/python3 \"$dir/bin/python\"\n"
                  "  sleep 80 & echo $! > \"$HOME/venv-grandchild.pid\"\n"
                  "  wait $!\n"
                  "fi\n")
    fresh = world.repo / "scripts/e2e/fresh_instance.sh"
    fresh.write_text("#!/usr/bin/env bash\n"
                     "if [[ ${1:-} == --compose ]]; then\n"
                     "  bash -c 'trap \"\" TERM; exec sleep 85' &\n"
                     "  echo $! > \"$HOME/compose-grandchild.pid\"\n"
                     "  wait $!\n"
                     "fi\n")
    _git(world.repo, "add", "scripts/e2e/fresh_instance.sh")
    _git(world.repo, "commit", "-qm", "multi-step interrupt fixture")
    process = world.start(AZIZAM_CI_STEP_TIMEOUT_S="60")
    try:
        first_child = world.home / "venv-grandchild.pid"
        deadline = time.monotonic() + 30
        while not first_child.is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert first_child.is_file(), "the first step did not start"
        subprocess.run(["bash", "-c", SIGNAL_CONTROLLER.format("TERM")], env=world.env(), check=True)
        assert process.wait(timeout=40) == 143
        assert _grandchild_has_exited(first_child)
        next_child = world.home / "compose-grandchild.pid"
        assert not next_child.exists() or _grandchild_has_exited(next_child)
        assert world.lock_is_free(), "a later step still holds the host lock"
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        process.stdout.close()


def test_expiry_kills_step_grandchild_without_run_dir_in_command_line(world: World) -> None:
    grandchild = _step_with_unrelated_grandchild(world)
    result = world.run(AZIZAM_CI_STEP_TIMEOUT_S="0.2")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "python-hermetic exceeded the 0.2-second step limit" in result.stdout
    assert grandchild.is_file() and _grandchild_has_exited(grandchild)
    assert world.lock_is_free(), "the grandchild must release the host lock"


def test_abandoned_and_legacy_kept_scratch_are_swept(world: World) -> None:
    root = world.home / ".tmp"
    for name in ("SIGKILLED", "OLDFAILURE"):
        directory = root / f"azizam-ci-local.{name}"
        (directory / "python").mkdir(parents=True)
        (directory / ".ci-local-run").touch()
        (directory / "python" / "copy").write_text("x")
    # A stale legacy pointer is not a reason to keep a complete failed build.
    (root / "azizam-ci-local.kept").write_text(str(root / "azizam-ci-local.OLDFAILURE"))
    untouched = root / "azizam-ci-local.UNMARKED"
    untouched.mkdir()
    assert world.run().returncode == 0
    assert world.run_dirs() == [untouched]


def test_native_journey_hook_failure_fails_the_gate(world: World) -> None:
    result = world.run(FAKE_DURING_RUN="false")
    assert result.returncode == 1, result.stdout + result.stderr
    step = (world.receipts / "steps/fresh-native.tsv").read_text().split("\t")
    assert step[:2] == ["fresh-native", "1"]
    assert (world.receipts / "FAIL").is_file()
    assert not (world.receipts / "PASS").exists()
    assert world.run_dirs() == []


def test_finished_installs_are_released_before_native_journey(world: World) -> None:
    result = world.run(FAKE_DURING_RUN=(
        'test ! -d ../web-build/tests/compat/node/node_modules && '
        'test ! -d ../web-build/integrations/pi/node_modules && '
        'test -d ../web-build/web/node_modules && '
        'test -d .ci-fresh-venv && test -d ../python'
    ))
    assert result.returncode == 0, result.stdout + result.stderr
    assert world.run_dirs() == []


def test_the_gate_compacts_old_receipts_at_start(world: World) -> None:
    root = world.home / ".tmp" / "azizam-ci-receipts"
    old = []
    for index in range(25):
        run = root / f"{index:040x}"
        (run / "logs").mkdir(parents=True)
        (run / "logs" / "a.log").write_text("log")
        (run / "run.tsv").write_text("sha\tx\n")
        (run / "PASS").write_text("x")
        stamp = time.time() - (100 + index) * 3600
        os.utime(run / "run.tsv", (stamp, stamp))
        old.append(run)
    assert world.run().returncode == 0
    assert (old[0] / "logs" / "a.log").is_file() and (old[18] / "logs" / "a.log").is_file()
    assert not (old[24] / "logs").exists() and (old[24] / "PASS").is_file() and (old[24] / "run.tsv").is_file()
    assert (world.receipts / "cases.jsonl").is_file()


def test_a_failed_gate_keeps_the_failed_e2e_artifacts(world: World) -> None:
    case = "$PWD/test-results/artifacts-18200/a-spec-case-chromium"
    result = world.run(FAKE_BROWSER_GATE=(
        f'mkdir -p "{case}" && echo ctx > "{case}/error-context.md" && echo png > "{case}/test-failed-1.png" '
        f'&& echo zip > "{case}/trace.zip" && echo skip > "{case}/video.webm"; false'
    ))
    assert result.returncode == 1, result.stdout + result.stderr
    assert (world.receipts / "FAIL").is_file() and not (world.receipts / "PASS").exists()
    kept = world.receipts / "e2e-failures" / "artifacts-18200" / "a-spec-case-chromium"
    assert sorted(path.name for path in kept.iterdir()) == ["error-context.md", "test-failed-1.png", "trace.zip"]
    assert world.run_dirs() == []
    # The next passing run of the same tree starts clean.
    assert world.run().returncode == 0
    assert (world.receipts / "PASS").is_file() and not (world.receipts / "FAIL").exists()
    assert not (world.receipts / "e2e-failures").exists()


# ci-local writes "pid <pid> sha ..." into the lock file it holds.
SIGNAL_CONTROLLER = 'kill -{} "$(cut -d" " -f2 "$HOME/.tmp/azizam-ci.lock")"'


def test_interrupted_signoff_run_writes_no_receipt_and_frees_the_host(world: World) -> None:
    result = world.run("--signoff", "--target", "main", FAKE_DURING_RUN=SIGNAL_CONTROLLER.format("TERM") + "; sleep 60")
    assert result.returncode == 143, result.stdout + result.stderr
    assert not list(world.receipts.glob("signoff-*")) and world.posts() == []
    assert world.run_dirs() == [] and world.lock_is_free()


def test_a_second_gate_waits_for_the_host_lock(world: World) -> None:
    lock = world.home / ".tmp" / "azizam-ci.lock"
    lock.parent.mkdir(parents=True)
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        process = world.start()
        # A scheduled run starts no new task while a gate waits (TEST_STRATEGY.md 1.2).
        waiting = world.home / ".tmp" / "azizam-ci.gate-waiting"
        deadline = time.monotonic() + 10
        while not waiting.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert waiting.exists()
        assert process.poll() is None and world.run_dirs() == []
        fcntl.flock(handle, fcntl.LOCK_UN)
        output = process.communicate(timeout=300)[0]
    assert process.returncode == 0, output
    assert "waiting for the host CI lock" in output
    assert not waiting.exists()


def test_a_killed_controller_keeps_the_lock_until_its_jobs_end(world: World) -> None:
    result = world.run(FAKE_DURING_RUN=SIGNAL_CONTROLLER.format("KILL") + "; sleep 60")
    assert result.returncode == -9  # SIGKILL: no cleanup ran
    [orphaned] = world.run_dirs()
    assert not world.lock_is_free()  # the surviving journey still holds it
    world.kill_lock_holders()  # what the waiting message suggests: fuser on the lock
    deadline = time.monotonic() + 30
    while not world.lock_is_free():
        assert time.monotonic() < deadline
        time.sleep(0.2)
    assert world.run().returncode == 0
    assert world.run_dirs() == []  # the next run removed the killed run's directory
    assert not os.path.exists(orphaned)


def test_a_browser_write_into_the_shared_build_fails_the_run(world: World) -> None:
    """Browser tests share one build tree: runner output goes to the linked
    test-results directory, and any other write into web/ fails the gate."""
    result = world.run(FAKE_TREE_WRITE="test-results/report.html")
    assert result.returncode == 0, result.stdout + result.stderr
    result = world.run(FAKE_TREE_WRITE="stray-output.json")
    assert result.returncode == 1, result.stdout + result.stderr
    log = (world.receipts / "logs" / "e2e-tree-unchanged.log").read_text()
    assert "browser tests wrote into the shared build tree:" in log and "web/stray-output.json" in log


NETLINK = "import socket; socket.socket(socket.AF_NETLINK, socket.SOCK_RAW).close()"
LOOPBACK = """
import socket
with socket.create_server(("127.0.0.1", 0)) as server, socket.create_connection(server.getsockname()):
    print("connected")
"""


def test_a_quiet_network_hides_interface_changes_and_keeps_local_connections() -> None:
    quiet = [sys.executable, "-I", str(ROOT / "scripts/ci/quiet_network.py")]
    subprocess.run([sys.executable, "-c", NETLINK], check=True)  # allowed outside, so the refusal below is the filter's
    child = f"import subprocess, sys; sys.exit(subprocess.run([sys.executable, '-c', {NETLINK!r}]).returncode)"
    for code in (NETLINK, child):
        refused = subprocess.run([*quiet, sys.executable, "-c", code], capture_output=True, text=True)
        assert refused.returncode == 1 and "Address family not supported" in refused.stderr
    local = subprocess.run([*quiet, sys.executable, "-c", LOOPBACK], capture_output=True, text=True)
    assert (local.returncode, local.stdout, local.stderr) == (0, "connected\n", "")
    assert subprocess.run([*quiet, "sh", "-c", "exit 7"]).returncode == 7
    missing = subprocess.run([*quiet, "./no-such-command"], capture_output=True, text=True)
    assert (missing.returncode, missing.stderr) == (127, "quiet_network: ./no-such-command: No such file or directory\n")
    signals = subprocess.run([*quiet, "grep", "SigIgn", "/proc/self/status"], capture_output=True, text=True)
    assert int(signals.stdout.split()[1], 16) & (1 << 12 | 1 << 24) == 0  # SIGPIPE and SIGXFSZ


def test_the_browser_lanes_run_in_a_quiet_network(world: World) -> None:
    """A container that starts elsewhere on the host once cancelled a page load and failed the gate."""
    result = world.run(FAKE_BROWSER_GATE=f'! python3 -c "{NETLINK}" 2>/dev/null')
    assert result.returncode == 0, result.stdout + result.stderr


# These barriers prove actual overlap without depending on scheduler speed.
# A wrong ordering fails in five seconds instead of hanging the gate.
def _await_marker(name: str) -> str:
    return (f'for attempt in {{1..100}}; do test -f "$FAKE_SYNC/{name}" && break; sleep .05; done; '
            f'test -f "$FAKE_SYNC/{name}" || exit 93; ')


def test_static_checks_overlap_browsers_after_build_in_native_slot(world: World) -> None:
    sync = world.tmp / "sync"
    sync.mkdir()
    result = world.run(
        FAKE_SYNC=str(sync),
        FAKE_WEB_BUILD='touch "$FAKE_SYNC/build"',
        FAKE_STATIC_CHECK=(
            'test -f "$FAKE_SYNC/build" || exit 94; touch "$FAKE_SYNC/static"; '
            + _await_marker("browser") + 'touch "$FAKE_SYNC/static-done"'
        ),
        FAKE_BROWSER_GATE=(
            'test -f "$FAKE_SYNC/build" || exit 95; touch "$FAKE_SYNC/browser"; '
            + _await_marker("static")
        ),
        FAKE_DURING_RUN='test -f "$FAKE_SYNC/static-done" || exit 96',
    )
    assert result.returncode == 0, result.stdout + result.stderr
    rows = [line.split("\t") for line in (world.receipts / "steps.tsv").read_text().splitlines()]
    names = [row[0] for row in rows]
    assert names == sorted(names)
    assert len(names) == len(set(names)) == 21
    assert all(row[1] == "0" for row in rows)
    assert (world.receipts / "logs/web-build.log").read_text() == "build-log\n"
    assert (world.receipts / "logs/web-check.log").read_text() == "type-log\nlint-log\ndoctor-log\n"


# TYPE proves the short-circuit (no lint or doctor log), DOCTOR proves all three ran in
# order (a lint/doctor reorder loses the lint log); LINT was the same branch again.
@pytest.mark.parametrize("stage", ["TYPE", "DOCTOR"])
def test_static_check_failure_is_fatal_with_its_own_receipt(world: World, stage: str) -> None:
    result = world.run(**{f"FAKE_{stage}_RC": "17"})
    assert result.returncode == 1, result.stdout + result.stderr
    assert (world.receipts / "steps/web-check.tsv").read_text().split("\t")[:2] == ["web-check", "17"]
    assert (world.receipts / "steps/e2e-main.tsv").read_text().split("\t")[1] == "0"
    assert (world.receipts / "steps/fresh-native.tsv").read_text().split("\t")[1] == "0"
    assert not (world.receipts / "PASS").exists()
    log = (world.receipts / "logs/web-check.log").read_text()
    assert "type-log" in log
    assert ("lint-log" in log) == (stage != "TYPE")
    assert ("doctor-log" in log) == (stage == "DOCTOR")


def test_failed_build_skips_browsers_but_still_checks_static_sources(world: World) -> None:
    result = world.run(FAKE_WEB_BUILD="exit 18")
    assert result.returncode == 1, result.stdout + result.stderr
    assert (world.receipts / "steps/web-build.tsv").read_text().split("\t")[1] == "18"
    assert (world.receipts / "steps/web-check.tsv").read_text().split("\t")[1] == "0"
    assert not (world.receipts / "steps/e2e-main.tsv").exists()
    assert not (world.receipts / "PASS").exists()


def test_static_checks_reuse_the_existing_native_job() -> None:
    script = (ROOT / "scripts/ci-local").read_text()
    native_job = script[script.rindex('start_job "$run/fresh"'):].split('for pid in "${pids[@]}"', 1)[0]
    assert native_job.index("step web-check ") < native_job.index("step fresh-native ")
    assert native_job.count("start_job ") == 1
    # Four preparation jobs and the same browser-loop/native launch sites.
    assert script.count("\nstart_job ") == 5
    assert script.count("\n    start_job ") == 1


def test_pi_typecheck_failure_stays_fatal_and_separate_from_web(world: World) -> None:
    result = world.run(FAKE_PI_TYPE_RC="19")
    assert result.returncode == 1, result.stdout + result.stderr
    assert (world.receipts / "steps/pi-unit.tsv").read_text().split("\t")[1] == "19"
    assert (world.receipts / "steps/web-check.tsv").read_text().split("\t")[1] == "0"
    assert (world.receipts / "steps/e2e-main.tsv").read_text().split("\t")[1] == "0"
    assert not (world.receipts / "PASS").exists()
    assert world.run_dirs() == []


def test_static_check_write_into_shared_build_is_fatal(world: World) -> None:
    result = world.run(FAKE_STATIC_CHECK='touch "$PWD/static-output.json"')
    assert result.returncode == 1, result.stdout + result.stderr
    assert (world.receipts / "steps/web-check.tsv").read_text().split("\t")[1] == "0"
    assert (world.receipts / "steps/e2e-tree-unchanged.tsv").read_text().split("\t")[1] == "1"
    assert "web/static-output.json" in (world.receipts / "logs/e2e-tree-unchanged.log").read_text()
    assert not (world.receipts / "PASS").exists()
    assert world.run_dirs() == []


def load_gate_cost():
    spec = importlib.util.spec_from_file_location("gate_cost", ROOT / "scripts/ci/gate_cost.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_each_step_records_wall_cpu_and_peak_rss(world: World) -> None:
    result = world.run()
    assert result.returncode == 0, result.stdout + result.stderr
    rows = [line.split("\t") for line in (world.receipts / "steps.tsv").read_text().splitlines()]
    assert len(rows) == 21
    for name, rc, seconds, wall, cpu, peak_kb in rows:
        assert rc == "0" and seconds.isdigit(), name
        assert re.fullmatch(r"\d+\.\d{2}", wall) and re.fullmatch(r"\d+\.\d{2}", cpu), name
        assert peak_kb.isdigit() and int(peak_kb) > 0, name


def test_a_skipped_compose_step_keeps_the_same_columns(world: World) -> None:
    result = world.run("--skip-compose")
    assert result.returncode == 1, result.stdout + result.stderr
    assert (world.receipts / "steps/fresh-compose.tsv").read_text() == "fresh-compose\tskipped\t0\t-\t-\t-\n"


def test_cost_json_has_totals_and_the_critical_path(world: World) -> None:
    result = world.run()
    assert result.returncode == 0, result.stdout + result.stderr
    gate_cost = load_gate_cost()
    cost = json.loads((world.receipts / "cost.json").read_text())
    steps = cost["steps"]
    assert cost["measure"] == "gnu-time"
    assert set(steps) == set(gate_cost.GATE_DEPS)
    assert cost["totals"]["cpu_s"] == pytest.approx(sum(step["cpu_s"] for step in steps.values()), abs=0.01)
    assert cost["totals"]["max_step_rss_kb"] == max(step["max_rss_kb"] for step in steps.values())
    path = cost["critical_path"]["steps"]
    assert path[-1] == "policy"
    # Each step on the path waits for the one before it.
    assert all(before in gate_cost.GATE_DEPS[after] for before, after in zip(path, path[1:]))
    assert cost["critical_path"]["wall_s"] == pytest.approx(sum(steps[name]["wall_s"] for name in path), abs=0.01)
    assert cost["elapsed_s"] + 1 >= cost["critical_path"]["wall_s"]  # elapsed has whole seconds


def test_the_critical_path_follows_pytest_when_it_is_slowest(world: World) -> None:
    # The web chain is several short fake steps; under a heavy host load their start-up costs add up
    # to more than a second, so pytest leads by several seconds, not one.
    result = world.run(FAKE_PYTEST_SECONDS="5", FAKE_WEB_BUILD="sleep 0.5", FAKE_BROWSER_GATE="sleep 0.3")
    assert result.returncode == 0, result.stdout + result.stderr
    path = json.loads((world.receipts / "cost.json").read_text())["critical_path"]["steps"]
    assert path == ["python-hermetic", "e2e-tree-unchanged", "journey-clock", "cases", "policy"]


def test_the_cost_table_is_sorted_by_wall_clock(world: World) -> None:
    result = world.run(FAKE_PYTEST_SECONDS="1.5", FAKE_WEB_BUILD="sleep 0.5")
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    header = next(line for line in lines if line.startswith("step "))
    assert header.split() == ["step", "rc", "wall_s", "cpu_s", "peak_mb", "load_start", "load_end"]
    rows = []
    for line in lines[lines.index(header) + 1:]:
        if line.startswith("critical path"):
            break
        rows.append(line.split())
    assert len(rows) == 21
    walls = [float(row[2]) for row in rows]
    assert walls == sorted(walls, reverse=True)
    assert rows[0][0] == "python-hermetic"


def test_without_gnu_time_a_wait4_fallback_measures_each_step(world: World) -> None:
    result = world.run(AZIZAM_CI_TIME=str(world.tmp / "no-such-time"), FAKE_TYPE_RC="17")
    assert result.returncode == 1, result.stdout + result.stderr
    assert (world.receipts / "steps/web-check.tsv").read_text().split("\t")[:2] == ["web-check", "17"]
    # The fallback adds nothing to the step's log: no GNU time message.
    assert (world.receipts / "logs/web-check.log").read_text() == "type-log\n"
    cost = json.loads((world.receipts / "cost.json").read_text())
    assert cost["measure"] == "wait4"
    assert cost["steps"]["web-check"]["rc"] == 17
    assert all(step["cpu_s"] is not None and step["max_rss_kb"] > 0 for step in cost["steps"].values())


def test_the_wait4_wrapper_returns_a_signalled_steps_shell_status(tmp_path: Path) -> None:
    cost = tmp_path / "step.cost"
    result = subprocess.run([sys.executable, str(ROOT / "scripts/ci/gate_cost.py"), "run", str(cost), "--",
                             "sh", "-c", "kill -TERM $$"], capture_output=True, text=True, timeout=60)
    assert result.returncode == 143  # 128 + SIGTERM, as the shell reports it
    assert result.stderr == ""
    wall, user, system, peak_kb = cost.read_text().split()
    assert float(wall) >= 0 and float(user) >= 0 and float(system) >= 0 and int(peak_kb) > 0


def test_gate_cost_prints_the_median_and_worst_of_the_last_runs(tmp_path: Path) -> None:
    root = tmp_path / "receipts"
    for index, (wall, started) in enumerate([(10, "2026-10-01T00:00:00Z"), (20, "2026-10-02T00:00:00Z"),
                                             (90, "2026-10-03T00:00:00Z")]):
        run = root / f"{index:040x}"
        run.mkdir(parents=True)
        (run / "run.tsv").write_text(f"started\t{started}\nfinished\t{started}\n")
        (run / "steps.tsv").write_text(f"python-hermetic\t0\t{wall}\t{wall}.00\t1.00\t2048\n")
    for runs, median in ((2, "55.00"), (3, "20.00")):
        result = subprocess.run([sys.executable, str(ROOT / "scripts/gate-cost"), "-n", str(runs),
                                 "--receipts", str(root)], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        row = next(line.split() for line in result.stdout.splitlines() if line.startswith("python-hermetic "))
        assert row[1] == str(runs) and row[2] == median and row[3] == "90.00"


def test_critical_path_takes_the_longest_chain_and_ignores_unmeasured_predecessors() -> None:
    gate_cost = load_gate_cost()
    durations = {"a": 1.0, "b": 2.0, "c": 4.0, "d": 0.5, "e": 6.0}
    deps = {"a": (), "b": ("a",), "c": ("a", "b"), "d": ("missing",), "e": ()}
    assert gate_cost.critical_path(durations, deps) == (["a", "b", "c"], 7.0)
    # The web build slowest, on the real gate graph: fabricated durations, no gate run.
    # (The pytest-slowest run above is the end-to-end proof real durations feed this.)
    durations = {name: 0.1 for name in gate_cost.GATE_DEPS}
    durations.update({"web-npm-ci": 1.0, "web-build": 2.5, "e2e-main": 0.3,
                      "e2e-live-data": 0.3, "e2e-household": 0.3})
    path, _seconds = gate_cost.critical_path(durations, gate_cost.GATE_DEPS)
    assert path[:2] == ["web-npm-ci", "web-build"], path
    assert path[2] in ("e2e-main", "e2e-live-data", "e2e-household"), path  # the three browser lanes tie
    assert path[3:] == ["e2e-tree-unchanged", "journey-clock", "cases", "policy"], path


@pytest.mark.parametrize(("existing", "version", "install_rc"), [
    (False, "3.12.13", 0),
    (True, "3.12.13", 0),
    (False, "3.12.12", 0),
    (True, "3.12.12", 0),
    (False, "3.12.13", 19),
])
def test_hermetic_runner_self_heals_pinned_python(
    tmp_path: Path, existing: bool, version: str, install_rc: int,
) -> None:
    repo, home, bin_dir = (tmp_path / name for name in ("repo", "home", "bin"))
    (repo / "scripts/lib").mkdir(parents=True)
    (repo / "tests/fixtures/config_homes").mkdir(parents=True)
    bin_dir.mkdir()
    runner = repo / "scripts/run-hermetic-pytest.sh"
    shutil.copy2(ROOT / "scripts/run-hermetic-pytest.sh", runner)
    (repo / "scripts/lib/scratch.sh").write_text("")
    for relative in ("tests/requirements-hermetic.lock", "tests/requirements-hermetic.in",
                     "requirements.txt", "tests/fixtures/config_homes/deployment_startup.yml"):
        (repo / relative).write_text("")
    log = bin_dir / "calls"
    store = home / ".tmp/azizam-hermetic-python"
    python = store / "cpython-3.12.13-linux-x86_64-gnu/bin/python3.12"
    interpreter = f'#!/bin/bash\n[[ $1 == --version ]] || exit 91\necho "Python {version}"\n'

    def script(path: Path, body: str) -> None:
        path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
        path.chmod(0o755)

    script(repo / "scripts/hermetic_source_preflight.sh", ":")
    for name in ("bwrap", "git", "ip"):
        script(bin_dir / name, "exit 92")  # No sandbox, checkout or network is needed.
    script(bin_dir / "uv", f"""
calls="$(dirname "$0")/calls"
printf '%s\\n' "$@" >> "$calls"
[[ $# == 5 && $1 == python && $2 == install && $3 == 3.12.13 && $4 == --install-dir ]] || exit 93
exit_code={install_rc}
((exit_code == 0)) || exit "$exit_code"
root="$5/cpython-3.12.13-linux-x86_64-gnu"
mkdir -p "$root/bin"
cat > "$root/bin/python3.12" <<'PYTHON'
{interpreter}PYTHON
chmod +x "$root/bin/python3.12"
""")
    # Stop at the first operation after bootstrap; no packages are installed.
    script(bin_dir / "sha256sum", 'echo continued >> "$(dirname "$0")/calls"; exit 73')
    (bin_dir / "awk").symlink_to(next(filter(None, map(shutil.which, ("mawk", "gawk", "original-awk")))))
    if existing:
        python.parent.mkdir(parents=True)
        python.write_text(interpreter)
        python.chmod(0o755)
    result = subprocess.run(
        ["bash", str(runner)], text=True, capture_output=True, timeout=10,
        env={"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "AZIZAM_PRIORITY_SET": "1"},
    )
    calls = log.read_text().splitlines() if log.exists() else []
    expected = [] if existing else ["python", "install", "3.12.13", "--install-dir", str(store)]
    if install_rc:
        assert result.returncode == install_rc, result.stderr
        assert not python.exists()
    elif version != "3.12.13":
        assert result.returncode == 1, result.stderr
        assert "requires Python 3.12.13" in result.stderr
    else:
        assert result.returncode == 73, result.stderr
        assert python.is_file()
        expected.append("continued")
    assert calls == expected
    assert result.stderr.count("hermetic pytest: reinstalling Python 3.12.13") == int(not existing)
@pytest.mark.parametrize("offline_error", ["", "not found in the cache", "the lock file is malformed"])
def test_hermetic_runner_warms_a_cold_uv_cache_once_from_the_hashed_lock(tmp_path: Path, offline_error: str) -> None:
    # Each uv version reads its own cache layout, so a uv upgrade leaves a full cache cold: the offline
    # install fails. The runner fills the cache online from the same lock, with hashes, then installs
    # offline. Any other install failure is reported as it is.
    repo, home, bin_dir = (tmp_path / name for name in ("repo", "home", "bin"))
    (repo / "scripts/lib").mkdir(parents=True)
    (repo / "tests/fixtures/config_homes").mkdir(parents=True)
    bin_dir.mkdir()
    runner = repo / "scripts/run-hermetic-pytest.sh"
    shutil.copy2(ROOT / "scripts/run-hermetic-pytest.sh", runner)
    (repo / "scripts/lib/scratch.sh").write_text("scratch_reap_on_death() { :; }\nscratch_on_signal() { :; }\n")
    for relative in ("tests/requirements-hermetic.lock", "tests/requirements-hermetic.in",
                     "requirements.txt", "tests/fixtures/config_homes/deployment_startup.yml"):
        (repo / relative).write_text("")
    python = home / ".tmp/azizam-hermetic-python/cpython-3.12.13-linux-x86_64-gnu/bin/python3.12"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/bash\necho "Python 3.12.13"\n')
    python.chmod(0o755)
    cache = home / ".tmp/hermetic-uv-cache"

    def script(path: Path, body: str) -> None:
        path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
        path.chmod(0o755)

    script(repo / "scripts/hermetic_source_preflight.sh", ":")
    for name in ("bwrap", "ip"):
        script(bin_dir / name, "exit 92")  # No sandbox or network namespace is needed.
    script(bin_dir / "git", f"""
case $3 in
  rev-parse) echo 0123abcd ;;
  archive) tar -cf - -C "{repo}" tests/fixtures/config_homes/deployment_startup.yml ;;
  *) exit 93 ;;
esac""")
    # Stop at the first operation after the install; no tests run.
    script(bin_dir / "find", 'echo continued >> "$(dirname "$0")/calls"; exit 74')
    script(bin_dir / "uv", f"""
calls="$(dirname "$0")/calls"
case "$1 ${{2:-}}" in
  "--version ") echo "uv 9.9.9" ;;
  "venv --no-project") for dir; do :; done; mkdir -p "$dir/bin"; echo venv >> "$calls" ;;
  "pip sync")
    [[ " $* " == *" --require-hashes "* && " $* " == *" --no-build "* && " $* " == *" {repo}/tests/requirements-hermetic.lock "* ]] || exit 94
    if [[ " $* " != *" --offline "* ]]; then echo "sync online" >> "$calls"; mkdir -p "$UV_CACHE_DIR"; : > "$UV_CACHE_DIR/warm"; exit 0; fi
    echo "sync offline" >> "$calls"
    error="{offline_error}"
    if [[ -n $error && ! -e $UV_CACHE_DIR/warm ]]; then echo "error: $error" >&2; exit 2; fi ;;
  *) exit 95 ;;
esac""")
    (bin_dir / "awk").symlink_to(next(filter(None, map(shutil.which, ("mawk", "gawk", "original-awk")))))

    def run() -> tuple[subprocess.CompletedProcess[str], list[str]]:
        (bin_dir / "calls").unlink(missing_ok=True)
        result = subprocess.run(
            ["bash", str(runner)], text=True, capture_output=True, timeout=30,
            env={"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "AZIZAM_PRIORITY_SET": "1"},
        )
        return result, (bin_dir / "calls").read_text().splitlines()

    result, calls = run()
    warmed = "hermetic pytest: warming the uv cache online: uv 9.9.9 has no cached copy of the lock"
    if offline_error == "the lock file is malformed":
        assert result.returncode == 2, result.stderr  # uv's own exit status
        assert "error: the lock file is malformed" in result.stderr
        assert calls == ["venv", "sync offline"]
        assert warmed not in result.stderr and not (cache / "warm").exists()
        return
    assert result.returncode == 74, result.stderr
    if offline_error:
        assert calls == ["venv", "sync offline", "venv", "sync online", "sync offline", "continued"]
        assert result.stderr.count(warmed) == 1
        result, calls = run()  # The cache is now warm for this uv: no second warm-up.
        assert result.returncode == 74, result.stderr
    assert calls == ["venv", "sync offline", "continued"]
    assert warmed not in result.stderr


def test_the_first_run_journey_is_timed_end_to_end_into_cost_json(world: World) -> None:
    result = world.run(FAKE_COMPOSE_S="200", FAKE_FIRST_RUN_S="12.5")
    assert result.returncode == 0, result.stdout + result.stderr
    cost = json.loads((world.receipts / "cost.json").read_text())
    assert cost["journey"] == {"compose_bringup_s": 200.0, "first_run_ui_s": 12.5, "total_s": 212.5, "limit_s": 600, "passed": True}
    # One file: gate_cost.py's schema, with the journey section journey-clock wrote kept.
    assert cost["schema"] == 1 and set(cost["steps"]) >= {"journey-clock", "fresh-compose", "e2e-main"}
    assert cost["steps"]["journey-clock"]["rc"] == 0
    path = cost["critical_path"]["steps"]
    assert path[-3:] == ["journey-clock", "cases", "policy"]


def test_a_journey_over_the_bar_or_missing_a_half_fails(tmp_path: Path, monkeypatch) -> None:
    """journey_clock is pure file-to-file; the timed end-to-end journey above proves the
    wiring, and a step failing the gate is proven generically.  Both failure rows here."""
    spec = importlib.util.spec_from_file_location("journey_clock", ROOT / "scripts/ci/journey_clock.py")
    assert spec is not None and spec.loader is not None
    journey_clock = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(journey_clock)
    compose = tmp_path / "compose.json"
    compose.write_text(json.dumps({"bringup_s": 595.0}))
    first_run = tmp_path / "first-run.json"
    first_run.write_text(json.dumps({"elapsed_seconds": 5.0}))
    out = tmp_path / "cost.json"
    argv = ["journey_clock", "--compose", str(compose), "--first-run", str(first_run), "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as stopped:  # 595 + 5 is not strictly under the 600 bar
        journey_clock.main()
    assert "took 600" in str(stopped.value)
    journey = json.loads(out.read_text())["journey"]
    assert journey["total_s"] == 600.0 and journey["limit_s"] == 600 and journey["passed"] is False

    first_run.unlink()
    out.write_text(json.dumps({"schema": 1}))
    with pytest.raises(SystemExit) as stopped:
        journey_clock.main()
    assert "no usable" in str(stopped.value)
    assert "journey" not in json.loads(out.read_text())


def test_target_without_signoff_runs_budget_comparison(world: World) -> None:
    result = world.run("--target", "main")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (world.receipts / "base-budgets.toml").is_file()
    assert not world.gh_log.exists()


def test_dependencies_are_private_and_warm_runs_still_test(world: World) -> None:
    first = world.run(CODEX_TOOL_CALL_ID="first-invocation", CLAUDE_CODE_SESSION_ID="first-session", UNRELATED_VARIABLE="first")
    assert first.returncode == 0, first.stdout + first.stderr
    assert "cache miss: node" in (world.receipts / "logs/web-npm-ci.log").read_text()
    cases = (world.receipts / "cases.jsonl").read_text()
    second = world.run(CODEX_TOOL_CALL_ID="second-invocation", CLAUDE_CODE_SESSION_ID="second-session", UNRELATED_VARIABLE="second")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "cache hit: node" in (world.receipts / "logs/web-npm-ci.log").read_text()
    assert (world.receipts / "cases.jsonl").read_text() == cases
    cache = world.home / ".cache/azizam/ci-cache"
    assert not list(cache.glob("node-*/environment/.cache"))
    snapshot = next(cache.glob("node-*/environment/.bin/playwright"))
    snapshot.write_text("corrupted cache content")
    repaired = world.run()
    assert repaired.returncode == 0, repaired.stdout + repaired.stderr
    assert "cache miss: node" in (world.receipts / "logs/web-npm-ci.log").read_text()
    assert snapshot.read_text().startswith("#!/usr/bin/env bash")

    # Retention is per kind and must not evict another active cache key.
    older = cache / ("node-" + "0" * 64)
    recent = cache / ("node-" + "1" * 64)
    for index, entry in enumerate((older, recent), 1):
        entry.mkdir()
        (entry / "complete").write_text("old fixture")
        os.utime(entry / "complete", (index, index))
    with (cache / f"{older.name}.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = world.run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert older.is_dir()  # an active publisher/reader is never removed
    result = world.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not older.exists() and recent.is_dir()
    assert len(list(cache.glob("node-*/complete"))) == 2
    assert not list(cache.glob("venv-*/complete"))
    assert cache.stat().st_mode & 0o777 == 0o700
    destination = world.tmp / "existing-node-modules"
    destination.mkdir()
    sentinel = destination / "keep"
    sentinel.write_text("unchanged")
    result = subprocess.run([sys.executable, str(world.repo / "scripts/ci/install_cached.py"),
                             "node", str(destination)], cwd=world.repo / "web",
                            env=world.env(), text=True, capture_output=True)
    assert result.returncode != 0 and "destination already exists" in result.stderr
    assert list(destination.iterdir()) == [sentinel]
    assert sentinel.read_text() == "unchanged"


def test_cache_does_not_publish_failed_install(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    npm = world.bin / "npm"
    npm.write_text(npm.read_text().replace('mkdir -p node_modules/.bin', 'exit 41; mkdir -p node_modules/.bin'))
    result = world.run()
    assert result.returncode == 1
    assert not list((world.home / ".cache/azizam/ci-cache").glob("node-*/complete"))
    spec = importlib.util.spec_from_file_location("install_cached", ROOT / "scripts/ci/install_cached.py")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    custom_root = world.tmp / "custom-cache"
    custom_root.mkdir()
    monkeypatch.setenv("AZIZAM_CI_CACHE", str(custom_root))
    monkeypatch.setattr(helper, "output", lambda *args: "ext4" if args[0] == "stat" else "/dev/sda1")
    monkeypatch.setattr(helper.os, "getuid", lambda: custom_root.stat().st_uid + 1)
    with pytest.raises(PermissionError, match="owned by the current user"):
        helper.install("node", world.tmp / "new-node-modules")
    assert not list(custom_root.iterdir())


def test_lockfile_change_invalidates_node_cache(world: World) -> None:
    assert world.run().returncode == 0
    (world.repo / "web/package-lock.json").write_text('{"packages":{"node_modules/example":{"hasInstallScript":true}},"changed":true}\n')
    _git(world.repo, "add", "web/package-lock.json")
    _git(world.repo, "commit", "-qm", "change dependency lock")
    result = world.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "cache miss: node" in (world.receipts / "logs/web-npm-ci.log").read_text()

    (world.repo / "install-input.txt").write_text("dependency hook input changed")
    _git(world.repo, "add", "install-input.txt")
    _git(world.repo, "commit", "-qm", "change project input read by dependency hooks")
    result = world.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "cache miss: node" in (world.receipts / "logs/web-npm-ci.log").read_text()

    result = world.run(npm_config_registry="https://registry.example.test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "cache miss: node" in (world.receipts / "logs/web-npm-ci.log").read_text()
    result = world.run(npm_config_registry="https://registry.example.test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "cache hit: node" in (world.receipts / "logs/web-npm-ci.log").read_text()


# Focused, offline cache regressions: no World fixture or external installer.
@pytest.fixture
def cache_unit(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cache_unit", ROOT / "scripts/ci/install_cached.py")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    root = tmp_path / "cache"
    monkeypatch.setenv("AZIZAM_CI_CACHE", str(root))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "package-lock.json").write_text('{"packages":{}}')
    monkeypatch.setattr(helper, "output", lambda *args: "ext4" if args[0] == "stat"
                        else "/dev/sda1" if args[0] == "findmnt" else "fixed")
    monkeypatch.setattr(helper.platform, "platform", lambda: "test-platform")
    monkeypatch.setattr(helper.platform, "machine", lambda: "test-machine")
    monkeypatch.setattr(helper.platform, "libc_ver", lambda: ("test-libc", "1"))
    calls = []
    def run(command, **kwargs):
        if command[0] == "npm":
            calls.append(tuple(command))
            (tmp_path / "node_modules").mkdir()
            (tmp_path / "node_modules/payload").write_text("installed")
        elif command[0] == "cp":
            shutil.copytree(command[-2], command[-1])
        else:
            raise AssertionError(command)
    monkeypatch.setattr(helper.subprocess, "run", run)
    def install():
        destination = tmp_path / "node_modules"
        if destination.exists():
            shutil.rmtree(destination)
        helper.install("node", destination)
    return helper, root, calls, install


def test_cache_unit_binary_environment(cache_unit, monkeypatch):
    # The code joins on the _BINARY_PATH/_BROWSERS_PATH suffix, so custom names prove
    # both branches and that it is not an allowlist of the two known names.
    helper, root, calls, install = cache_unit
    for name in ("CUSTOM_BINARY_PATH", "CUSTOM_BROWSERS_PATH"):
        before = len(calls)
        monkeypatch.setenv(name, "/first")
        install()
        install()
        assert len(calls) == before + 1, name
        monkeypatch.setenv(name, "/second")
        install()
        assert len(calls) == before + 2, name


def test_cache_unit_refuses_memory_filesystems(cache_unit, monkeypatch):
    helper, root, calls, install = cache_unit
    wrong = []
    for filesystem, device in [("tmpfs", "tmpfs"), ("ramfs", "ramfs"), ("devtmpfs", "udev"),
                               ("ext4", "/dev/ram0"), ("ext4", "/dev/zram1")]:
        monkeypatch.setattr(helper, "output", lambda *args, fs=filesystem, dev=device:
                            fs if args[0] == "stat" else dev if args[0] == "findmnt" else "fixed")
        try:
            with pytest.raises(ValueError, match="memory-backed"):
                install()
            assert not root.exists() and not calls
        except Exception as error:  # noqa: BLE001 - every row is named
            wrong.append(f"{filesystem} {device}: {error}")
    assert not wrong, "memory filesystems not refused:\n" + "\n".join(wrong)


def test_cache_unit_preserves_unmarked_directory(cache_unit):
    helper, root, calls, install = cache_unit
    root.mkdir(mode=0o755)
    (root / "unrelated").write_text("keep")
    before = root.stat().st_mode
    with pytest.raises(PermissionError, match="unmarked"):
        install()
    assert root.stat().st_mode == before
    assert (root / "unrelated").read_text() == "keep"
    assert list(root.iterdir()) == [root / "unrelated"]
    assert not calls


def test_cache_unit_uses_existing_private_unmarked_cache_without_chmod(cache_unit, monkeypatch):
    helper, root, calls, install = cache_unit
    root.mkdir(mode=0o700)
    def unexpected_chmod(*_args, **_kwargs):
        raise AssertionError("existing unmarked cache must not be chmodded")
    monkeypatch.setattr(Path, "chmod", unexpected_chmod)
    install()
    assert len(calls) == 1
    assert root.stat().st_mode & 0o777 == 0o700
    assert not (root / helper.CACHE_MARKER).exists()


def test_cache_unit_marks_and_secures_owned_root(cache_unit):
    helper, root, calls, install = cache_unit
    install()
    assert (root / ".azizam-ci-cache").is_file()
    root.chmod(0o755)
    install()
    assert root.stat().st_mode & 0o777 == 0o700
    assert len(calls) == 1


def test_cache_unit_recreated_empty_entry(cache_unit, monkeypatch):
    helper, root, calls, install = cache_unit
    original = helper.shutil.rmtree
    def recreate(path, *args, **kwargs):
        if Path(path).parent == root:
            original(path, ignore_errors=True)
            Path(path).mkdir()
        else:
            original(path, *args, **kwargs)
    monkeypatch.setattr(helper.shutil, "rmtree", recreate)
    install()
    assert len(calls) == 1
    assert len(list(root.glob("node-*/complete"))) == 1


def test_cache_unit_does_not_hide_removal_errors(cache_unit, monkeypatch):
    helper, root, calls, install = cache_unit
    install()
    entry = next(root.glob("node-*/complete")).parent
    (entry / "complete").unlink()
    original = helper.shutil.rmtree
    def denied(path, *args, **kwargs):
        if Path(path) == entry:
            if not kwargs.get("ignore_errors"):
                raise PermissionError("fixture removal denied")
        else:
            original(path, *args, **kwargs)
    monkeypatch.setattr(helper.shutil, "rmtree", denied)
    with pytest.raises(PermissionError, match="fixture removal denied"):
        install()
    assert len(calls) == 1


def test_cache_unit_prunes_only_idle_empty_locks(cache_unit):
    helper, root, calls, install = cache_unit
    install()
    current = next(root.glob("node-*/complete")).parent
    stale = root / ("node-" + "0" * 64 + ".lock")
    active = root / ("node-" + "1" * 64 + ".lock")
    nonempty = root / ("node-" + "2" * 64 + ".lock")
    stale.touch()
    nonempty.write_text("keep")
    with active.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        helper.prune(root, "node", current)
        assert not stale.exists()
        assert active.exists() and nonempty.read_text() == "keep"
    helper.prune(root, "node", current)
    assert not active.exists()
    assert (root / ".prune.lock").exists()


def test_cache_unit_key_open_is_guarded_against_unlink(cache_unit, monkeypatch):
    helper, root, calls, install = cache_unit
    original = Path.open
    observed = []
    def checked_open(path, *args, **kwargs):
        if path.parent == root and re.fullmatch(r"node-[a-f0-9]{64}\.lock", path.name):
            with original(root / ".prune.lock", "a") as competing:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
            observed.append(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", checked_open)
    install()
    assert observed


def test_cache_unit_releases_key_before_pruning(cache_unit, monkeypatch):
    helper, root, calls, install = cache_unit
    original = helper.prune
    visited = []
    def checked_prune(root, kind, current):
        with (root / f"{current.name}.lock").open("a") as competing:
            # A blocking waiter holds the shared registry lock. Pruning while
            # retaining this key would deadlock with that waiter.
            fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        visited.append(current)
        original(root, kind, current)
    monkeypatch.setattr(helper, "prune", checked_prune)
    install()
    assert visited


def test_cache_unit_pruned_entries_lose_their_lock(cache_unit):
    helper, root, calls, install = cache_unit
    install()
    current = next(root.glob("node-*/complete")).parent
    old = root / ("node-" + "a" * 64)
    recent = root / ("node-" + "b" * 64)
    for stamp, entry in enumerate((old, recent), 1):
        entry.mkdir()
        (entry / "complete").write_text("fixture")
        os.utime(entry / "complete", (stamp, stamp))
        (root / f"{entry.name}.lock").touch()
    helper.prune(root, "node", current)
    assert not old.exists()
    assert not (root / f"{old.name}.lock").exists()
    assert recent.exists() and (root / f"{recent.name}.lock").exists()


@pytest.mark.parametrize(("left_over_s", "failed"), [("0.6", "0"), ("60", "1")])
def test_a_job_fails_only_for_a_process_that_stays(left_over_s: str, failed: str) -> None:
    """A finished job whose last helper is still ending passed; one that leaves a process running did not."""
    text = (ROOT / "scripts" / "ci-local").read_text(encoding="utf-8")
    wait_job = text[text.index("wait_job() {"):]
    wait_job = wait_job[:wait_job.index("\n}\n") + 3]
    script = (f"failed=0; stop_recorded_groups() {{ :; }}\n{wait_job}"
              f"setsid bash -c 'sleep {left_over_s} & exit 0' & pids=($!)\n"
              "job=${pids[0]}; wait_job \"$job\"\n"
              "kill -0 -- \"-$job\" 2>/dev/null && echo still running\n"
              "echo \"failed=$failed jobs=${#pids[@]}\"\n")
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=40, check=False)
    assert done.stdout == f"failed={failed} jobs=0\n", done.stderr

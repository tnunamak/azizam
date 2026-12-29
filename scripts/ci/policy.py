#!/usr/bin/env python3
"""Check one gate run against the test policy (docs/design/TEST_STRATEGY.md 3, 6).

Usage: policy.py --root CHECKOUT --cases cases.jsonl [--base-budgets FILE] [--today YYYY-MM-DD]

CHECKOUT is the clean tree the gate ran; cases.jsonl comes from
merge_cases.py. Rules, each failing the step with one line per violation:

- retries: no rerun plugin in tests/requirements-hermetic.lock; no flaky or
  rerun marker in Python test code; no --retries/--retry/--reruns flag in
  the gate scripts; in web test code and test configs every retry, retries
  or repeats value is the literal 0 (or false), so a computed value fails;
  `retries: 0` in every Playwright config the run used and `retry: 0` in the
  vitest config; no attempt index above 0 in cases.jsonl, which also
  catches a second run into the same receipts.
- discovery: every test file under CHECKOUT ran in this gate, or is listed in
  tests/suites.toml: an [[orphan]] whose expires_on has not passed, a
  [[scheduled]] file that `scripts/test-scheduled` runs (its `task` must be a
  task that script knows), or a [[live]] file that needs real upstreams
  (TEST_STRATEGY.md 1.3, 1.4). An entry for a file that ran in the gate, no
  longer exists, or is listed twice is stale and fails too.
- skips: every skipped (xfailed) case is a [[skip]] ([[xfail]]) entry in
  tests/suites.toml for its framework, config and project, and every entry
  was skipped (xfailed) in this run.
- quarantine: no quarantine manifest file and no quarantine marker in test
  code (test files, conftest.py, tests/**/*.py, test configs).
- counts: first-attempt cases per framework stay within tests/budgets.toml
  [ceilings], in the units of TEST_STRATEGY.md 6.
- ratchets: with --base-budgets FILE (the target branch's tests/budgets.toml),
  no [ratchets] value is above its value there and none was removed, so a
  ratchet can only fall. The ratchet's own test checks the real count against
  the value.
- hygiene: in browser test code (web/e2e and *.e2e.* / *.playwright.* files
  under web/src) each pattern of TEST_STRATEGY.md 3.4 rules 1-3 occurs no
  more often than its tests/budgets.toml [hygiene] ceiling. The ceilings only
  fall; they are all 0 but unprobed_endpoint (malformed_stub counts the stubs
  that say why they are unlike the server; unprobed_endpoint counts the
  registry endpoints that have no structural oracle).
- time: every first-attempt pytest case takes at most tests/budgets.toml
  [time] pytest_case_max_s (setup, call and teardown, as cases.jsonl records
  it), unless a [time.slow] entry matches its ID (`*` matches any text) with a
  max_s it stays within and a reason. When the cases together take more than
  pytest_total_s, the summary names the five slowest files; that never fails
  the gate, because the sum is as much the machine's speed as the suite's. A case over its limit but within pytest_case_fail_factor
  times it is a warning in the summary, not a failure (wall time moves with
  host load). The failure factor alone is scaled by the run's total relative
  to pytest_usual_s, clamped to 1.0–1.6; without it the pace is 1.0.
  An entry whose file is gone is stale. With --base-budgets, no limit may
  rise, and pytest_usual_s may not fall (a smaller denominator loosens case limits).
- replay: no credential prefix (opk_, oak_, sk-), bearer token, home path or
  private (LAN) address in a replay transcript, its media or any fixtures
  directory; at most 256 KiB of metadata per transcript and 20 MiB for the whole
  corpus (scripts/ci/replay_scan.py, TEST_STRATEGY.md 4.7). A line names the
  file and the category, never the value. Every synthetic request set also has
  one cell in tests/live/rp_cells.toml: recorded (its transcript exists) or
  pending with owner, reason and an unexpired expires_on within 90 days.
- leaks: no tracked file holds, in its text or its name, a private (LAN or
  CGNAT) address, a home path or a non-documentation email address, unless
  scripts/ci/public_leak_allowlist.tsv excuses that file and rule; and none
  matches a private pattern from the file named by $AZIZAM_PUBLIC_LEAK_PATTERNS
  (scripts/ci-local sets it from ${XDG_CONFIG_HOME:-~/.config}/azizam/public-leak-patterns.txt
  when that file exists). The last line says "private patterns: N checked" or
  "private patterns: not configured" (scripts/ci/public_leak_scan.py).
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import public_leak_scan  # noqa: E402
import replay_scan  # noqa: E402

# Dependencies and tool output only: a pruned name hides any test file below it.
PRUNED_DIRS = {".git", "node_modules", "__pycache__", "venv", ".venv", ".ci-fresh-venv",
               ".next", "test-results"}
PYTHON_TEST = re.compile(r"^(test_.*|.*_test)\.py$")
WEB_TEST = re.compile(r"^.*\.(spec|test|e2e)\.[cm]?[jt]sx?$|^.*\.household\.ts$")
TEST_CONFIG = re.compile(r"^(playwright|vitest)\b.*\.config\.[cm]?[jt]s$")
# The tasks scripts/test-scheduled runs (tests/test_test_scheduled.py keeps this set
# equal to the script's own). "perf" lists no test files: its verdict is scripts/perf/run.py's.
SCHEDULED_TASKS = {"sdk-probes", "sweep", "perf"}
RERUN_PACKAGES = {"pytest-rerunfailures", "pytest-retry", "flaky", "pytest-flaky"}
PYTHON_RETRY_MARKER = re.compile(r"\bmark\.flaky\b|@flaky\b|\breruns\s*=")
RETRY_FLAG = re.compile(r"--(retries|retry|reruns)\b")
RETRY_FLAG_FILES = ("scripts/ci-local", "scripts/test-affected", "web/package.json")
RETRY_SETTING = re.compile(r"\b(retry|retries|repeats)\s*:\s*([^,}\n]*)")
# An object-literal shorthand ({ retries }); `={retry}` is a JSX prop, not one.
RETRY_SHORTHAND = re.compile(r"(?:(?<!=)\{|,)\s*(retry|retries|repeats)\s*[,}]")
QUARANTINE_MANIFEST = re.compile(r"^quarantine.*\.(json|toml|ya?ml|txt)$", re.IGNORECASE)
# TEST_STRATEGY.md 3.4 rules 1-3, as ratchets. These are lexical: they tolerate
# whitespace and optional chaining, and count comments and strings too (the
# safe direction). They do not see aliased calls or helpers outside web/e2e.
HYGIENE_PATTERNS = {
    "waitForTimeout": re.compile(r"\bwaitForTimeout\s*\("),
    "networkidle": re.compile(r"""waitForLoadState\s*\(\s*["']networkidle"""),
    "force_true": re.compile(r"\bforce\s*:\s*true\b|\[\s*[\"']force[\"']\s*\]\s*=\s*true\b"),
    # A one-shot read of page state inside expect(); expect(await response.json())
    # and other awaited values are fine.
    "one_shot_expect": re.compile(
        r"\bexpect\s*\(\s*await\s[^;]{0,200}?\??\.(isVisible|isHidden|isEnabled|isDisabled|isChecked|isEditable"
        r"|textContent|innerText|innerHTML|inputValue|count|getAttribute|allTextContents|allInnerTexts)\s*\("),
    # A path outside the run directory escapes the tree-unchanged check and
    # lets two copies of a case overwrite each other.
    "absolute_home_path": re.compile(r"""["'`]/home/[A-Za-z0-9_.-]+/"""),
    "bare_isVisible": re.compile(r"\??\.isVisible\s*\("),
    # A stub answered with route.fulfill() skips the check against the real
    # gateway that web/e2e/fixtures/intercept.ts (fulfilJson, fulfilBytes) makes.
    "raw_fulfil": re.compile(r"\.fulfill\s*\("),
    # A JSON stub marked as deliberately unlike the server (a resilience test).
    "malformed_stub": re.compile(r"\bmalformed\s*:"),
    # An endpoint of the stub registry with no structural oracle: its stubs are
    # only checked to be JSON. Counted in the registry file alone (call sites of
    # the unprobed() helper).
    "unprobed_endpoint": re.compile(r"\bunprobed\s*\("),
}
# Patterns that look only at TypeScript files outside the intercept helper.
INTERCEPT_HELPER = "web/e2e/fixtures/intercept"
STUB_PATTERNS = {"raw_fulfil", "malformed_stub"}
REGISTRY_PATTERNS = {"unprobed_endpoint"}
INTERCEPT_REGISTRY = "web/e2e/fixtures/intercept-registry.ts"
BROWSER_CODE = re.compile(r"\.(e2e|playwright)\.|\.household\.ts$")
QUARANTINE_MARKER = re.compile(r"\bmark\.quarantine\b|@quarantine\b|\btest(\.describe)?\.quarantine\b")


def all_files(root: Path) -> list[str]:
    """Every file under root outside dependency and output directories, root-relative."""
    found = []
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name not in PRUNED_DIRS]
        found += [Path(directory, name).relative_to(root).as_posix() for name in files]
    return sorted(found)


def discover(files: list[str]) -> list[str]:
    """The test files among files."""
    return [path for path in files if PYTHON_TEST.match(Path(path).name) or WEB_TEST.match(Path(path).name)]


def test_code(files: list[str]) -> list[str]:
    """Files whose text can configure retries or markers: test files, test
    configs, conftest.py files and Python support code under tests/."""
    tests = set(discover(files))
    return [path for path in files if path in tests or TEST_CONFIG.match(Path(path).name)
            or Path(path).name == "conftest.py" or (path.startswith("tests/") and path.endswith(".py"))]


def load_cases(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def read(root: Path, relative: str) -> str:
    path = root / relative
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def check_retries(root: Path, code: list[str], cases: list[dict]) -> list[str]:
    problems = []
    for line in read(root, "tests/requirements-hermetic.lock").splitlines():
        package = re.split(r"[=<>~!\[ ;]", line.strip(), maxsplit=1)[0].lower().replace("_", "-")
        if package in RERUN_PACKAGES:
            problems.append(f"retries: rerun plugin {package} is in tests/requirements-hermetic.lock")
    for relative in RETRY_FLAG_FILES:
        if match := RETRY_FLAG.search(read(root, relative)):
            problems.append(f"retries: {relative} passes {match.group(0)}")
    for relative in code:
        text = read(root, relative)
        if relative.endswith(".py"):
            # Every marker alternative names "flaky" or "reruns"; the plain substring test skips the slow regex.
            if ("flaky" in text or "reruns" in text) and (match := PYTHON_RETRY_MARKER.search(text)):
                problems.append(f"retries: {relative} uses {match.group(0)}")
            continue
        if "retr" not in text and "repeats" not in text:  # RETRY_SETTING and RETRY_SHORTHAND name one of these words
            continue
        for match in RETRY_SETTING.finditer(text):
            if match.group(2).strip() not in ("0", "false"):
                problems.append(f"retries: {relative} sets {match.group(0).strip()}; only a literal 0 is allowed")
        if match := RETRY_SHORTHAND.search(text):
            problems.append(f"retries: {relative} passes {match.group(1)} by shorthand; only a literal 0 is allowed")
    used = {f"web/{row['config']}" for row in cases if row["framework"] == "playwright"}
    for relative in sorted(used):
        if not re.search(r"\bretries\s*:\s*0\b", read(root, relative)):
            problems.append(f"retries: {relative} must set retries: 0")
    if not re.search(r"\bretry\s*:\s*0\b", read(root, "web/vitest.config.ts")):
        problems.append("retries: web/vitest.config.ts must set retry: 0")
    for row in cases:
        if row["attempt"] > 0:
            problems.append(f"retries: {row['framework']} {row['case']} ran attempt {row['attempt']}")
    return problems


def check_discovery(tests: list[str], cases: list[dict], suites: dict, today: datetime.date) -> list[str]:
    problems = []
    ran = {row["file"] for row in cases}
    listed: dict[str, str] = {}

    def list_file(table: str, entry: dict) -> str:
        path = entry.get("path", "")
        if path in listed:
            problems.append(f"discovery: {path} is listed in [[{listed[path]}]] and [[{table}]]; list it once")
        listed.setdefault(path, table)
        if path in ran:
            problems.append(f"discovery: {table} {path} now runs in the gate; remove its tests/suites.toml entry")
        elif path not in tests:
            problems.append(f"discovery: {table} {path} does not exist; remove its tests/suites.toml entry")
        if not entry.get("reason"):
            problems.append(f"discovery: {table} {path} needs a reason")
        return path

    for entry in suites.get("orphan", []):
        path = list_file("orphan", entry)
        expires = entry.get("expires_on")
        if not isinstance(expires, datetime.date):
            problems.append(f"discovery: orphan {path} needs an expires_on date")
        elif expires < today:
            problems.append(f"discovery: orphan {path} expired on {expires}; run it in a gate step or delete it")
    for entry in suites.get("scheduled", []):
        path = list_file("scheduled", entry)
        if entry.get("task") not in SCHEDULED_TASKS:
            problems.append(f"discovery: scheduled {path} has task {entry.get('task')!r}; "
                            f"scripts/test-scheduled runs {sorted(SCHEDULED_TASKS)}")
    for entry in suites.get("live", []):
        list_file("live", entry)
    for path in tests:
        if path not in ran and path not in listed:
            problems.append(f"discovery: {path} ran in no gate step; run it in the gate, list it as a "
                            "[[scheduled]] file that scripts/test-scheduled runs or a [[live]] file, "
                            "or as an [[orphan]] with expires_on")
    return problems


def check_skips(cases: list[dict], suites: dict) -> list[str]:
    def name(key: tuple[str, str, str, str]) -> str:
        return " ".join(part for part in key if part)

    problems = []
    for outcome, table in (("skipped", "skip"), ("xfailed", "xfail")):
        allowed = {(entry.get("framework", ""), entry.get("config", ""), entry.get("project", ""),
                    entry.get("case", "")) for entry in suites.get(table, [])}
        observed = {(row["framework"], row["config"], row["project"], row["case"])
                    for row in cases if row["outcome"] == outcome}
        for key in sorted(observed - allowed):
            problems.append(f"skips: {name(key)} was {outcome} but is not a [[{table}]] entry in tests/suites.toml")
        # Such a case skips only in one kind of run (the parts on GitHub, or the undivided run), so passing is right too.
        either = {(entry.get("framework", ""), entry.get("config", ""), entry.get("project", ""), entry.get("case", ""))
                  for entry in suites.get(table, []) if entry.get("in_some_runs") is True}
        for key in sorted(allowed - observed - either):
            problems.append(f"skips: [[{table}]] {name(key)} was not {outcome} in this run; remove the entry")
    return problems


def check_quarantine(root: Path, files: list[str], code: list[str]) -> list[str]:
    problems = []
    for relative in files:
        if QUARANTINE_MANIFEST.match(Path(relative).name):
            problems.append(f"quarantine: manifest {relative} exists; fix or revert the flake (TEST_STRATEGY.md 3.2)")
    for relative in code:
        text = read(root, relative)
        if "quarantine" in text and (match := QUARANTINE_MARKER.search(text)):  # the substring test skips the slow regex
            problems.append(f"quarantine: {relative} uses {match.group(0)}")
    return problems


def check_counts(cases: list[dict], budgets: dict) -> tuple[list[str], dict[str, int]]:
    # First attempts count: a case ID can repeat (a vitest it.each title), and
    # retries, which are banned anyway, must not inflate the count. A Python module that skips itself
    # whole is one row named by its file; it holds no collected case, so --collect-only does not count it.
    counts: dict[str, int] = defaultdict(int)
    for row in cases:
        whole_module = row["framework"] == "pytest" and row["case"] == row["file"]
        counts[row["framework"]] += row["attempt"] == 0 and not whole_module
    counts = dict(sorted(counts.items()))
    ceilings = budgets.get("ceilings", {})
    problems = []
    for framework, count in counts.items():
        ceiling = ceilings.get(framework)
        if ceiling is None:
            problems.append(f"counts: tests/budgets.toml has no ceiling for {framework}")
        elif count > ceiling:
            problems.append(f"counts: {framework} has {count} cases, over its ceiling {ceiling}")
    return problems, counts


def check_ratchets(budgets: dict, base: dict) -> list[str]:
    ratchets = budgets.get("ratchets", {})
    problems = []
    for name, base_value in base.get("ratchets", {}).items():
        value = ratchets.get(name)
        if value is None:
            problems.append(f"ratchets: {name} was removed from tests/budgets.toml (the target branch has {base_value})")
        elif value > base_value:
            problems.append(f"ratchets: {name} is {value}, above {base_value} on the target branch; a ratchet only falls")
    return problems
def _case_pattern(pattern: str) -> re.Pattern[str]:
    """A [time.slow] key as a regex: ``*`` matches any text; everything else, brackets included, is literal."""
    return re.compile(".*".join(re.escape(part) for part in pattern.split("*")))


def check_time(cases: list[dict], budgets: dict, files: list[str], base: dict | None = None) -> tuple[list[str], str]:
    """The per-case ceiling of the Python tier, and a remark when the whole tier takes long, in seconds of test time."""
    limits = budgets.get("time")
    if not isinstance(limits, dict) or "pytest_case_max_s" not in limits or "pytest_total_s" not in limits:
        return ["time: tests/budgets.toml [time] needs pytest_case_max_s and pytest_total_s"], "time unchecked"
    case_max, total_max = float(limits["pytest_case_max_s"]), float(limits["pytest_total_s"])
    # Wall time on a shared host moves with load (one guard case took 70 s quiet and 183 s under load), so a case
    # over its ceiling is a warning, and fails only past pytest_case_fail_factor times that ceiling.
    factor = float(limits.get("pytest_case_fail_factor", 1.0))
    problems, warnings = [], []
    slow = limits.get("slow", {})
    for pattern, entry in slow.items():
        if not (isinstance(entry, dict) and isinstance(entry.get("max_s"), (int, float))
                and isinstance(entry.get("reason"), str) and entry["reason"].strip()):
            problems.append(f"time: [time.slow] {pattern!r} needs a numeric max_s and a reason")
    pytest_rows = [row for row in cases if row.get("framework") == "pytest" and row.get("attempt") == 0]
    total = sum(float(row.get("duration_s") or 0.0) for row in pytest_rows)
    usual = limits.get("pytest_usual_s")
    valid_usual = (isinstance(usual, (int, float)) and not isinstance(usual, bool)
                   and math.isfinite(usual) and usual > 0)
    if "pytest_usual_s" in limits and not valid_usual:
        problems.append("time: pytest_usual_s must be a positive finite number")
    pace = min(1.6, max(1.0, total / usual)) if valid_usual else 1.0
    failure_factor = factor * pace
    slowest = ("", 0.0)
    per_file: dict[str, float] = {}
    for row in pytest_rows:
        seconds = float(row.get("duration_s") or 0.0)
        name = row["case"].split("::", 1)[0]
        per_file[name] = per_file.get(name, 0.0) + seconds
        slowest = max(slowest, (row["case"], seconds), key=lambda item: item[1])
        match = next((pattern for pattern in slow if _case_pattern(pattern).fullmatch(row["case"])), None)
        if seconds <= case_max:
            continue
        if match is None:
            limit = case_max
            line = (f"time: {row['case']} took {seconds:.1f} s, over the {case_max:g} s case ceiling; make it "
                    "faster, or list it in tests/budgets.toml [time.slow] with max_s and a reason")
        elif isinstance(slow[match], dict) and seconds > float(slow[match].get("max_s") or 0):
            limit = float(slow[match].get("max_s") or 0)
            line = f"time: {row['case']} took {seconds:.1f} s, over its [time.slow] max_s {slow[match].get('max_s')}"
        else:
            continue
        if seconds > limit * failure_factor:
            problems.append(line + (f" (fails past {failure_factor:g}x)" if failure_factor != 1.0 else ""))
        else:
            warnings.append(row["case"])
    present = set(files)
    problems += [f"time: [time.slow] {pattern!r} names a file that no longer exists; remove it"
                 for pattern in slow if pattern.split("::", 1)[0] not in present]
    base_limits = (base or {}).get("time", {})
    for name in ("pytest_case_max_s", "pytest_total_s", "pytest_case_fail_factor"):
        if name in base_limits and float(limits.get(name, 1.0)) > float(base_limits[name]):
            problems.append(f"time: {name} is {limits.get(name, 1.0)}, above {base_limits[name]} on the target branch; it only falls")
    # This denominator works in the opposite direction to the other ceilings:
    # lowering it increases the pace and relaxes the per-case failure limit.
    if valid_usual and "pytest_usual_s" in base_limits and usual < base_limits["pytest_usual_s"]:
        problems.append(f"time: pytest_usual_s is {usual:g}, below {base_limits['pytest_usual_s']:g} "
                        "on the target branch; lowering it loosens the case failure limit")
    summary = f"time pytest {total:.0f}/{total_max:g} s, slowest {slowest[1]:.1f} s"
    if pace > 1.0:
        summary += f"; pace {pace:.3f}"
    if warnings:
        summary += f"; {len(warnings)} over their ceiling under {failure_factor:g}x (warning): {', '.join(warnings[:3])}"
    if total > total_max:
        top = sorted(per_file.items(), key=lambda item: -item[1])[:5]
        summary += f"; over {total_max:g} s, slowest files: {', '.join(f'{name} {seconds:.0f} s' for name, seconds in top)}"
    return problems, summary


def browser_code(files: list[str]) -> list[str]:
    """Playwright test code: everything under web/e2e, and browser specs under web/src."""
    code = re.compile(r"\.[cm]?[jt]sx?$")
    return [path for path in files if code.search(path) and (
        path.startswith("web/e2e/") or (path.startswith("web/src/") and BROWSER_CODE.search(Path(path).name)))]


def check_hygiene(root: Path, files: list[str], budgets: dict) -> tuple[list[str], dict[str, int]]:
    counts = dict.fromkeys(HYGIENE_PATTERNS, 0)
    for relative in browser_code(files):
        text = read(root, relative)
        stubs_checked = relative.endswith((".ts", ".tsx")) and not relative.startswith(INTERCEPT_HELPER)
        for name, pattern in HYGIENE_PATTERNS.items():
            if name in STUB_PATTERNS and not stubs_checked:
                continue
            if name in REGISTRY_PATTERNS and relative != INTERCEPT_REGISTRY:
                continue
            counts[name] += len(pattern.findall(text))
    ceilings = budgets.get("hygiene", {})
    problems = []
    for name, count in counts.items():
        ceiling = ceilings.get(name)
        if ceiling is None:
            problems.append(f"hygiene: tests/budgets.toml [hygiene] has no ceiling for {name}")
        elif count > ceiling:
            problems.append(f"hygiene: {name} occurs {count} times in browser test code, over its ceiling {ceiling} "
                            "(TEST_STRATEGY.md 3.4 rules 1-3)")
    return problems, counts


BARE_TEST_IMPORT = re.compile(r"import\s*\{[^}]*\btest\b[^}]*\}\s*from\s*[\"']@playwright/test[\"']")
# These run against other fixture servers and keep Playwright's own `test`.
OWN_FIXTURE_SPECS = ("web/e2e/live-data-", "web/e2e/sweep/", "web/e2e/first-run.spec.ts")


def check_fixture_import(root: Path, files: list[str]) -> list[str]:
    """Every gated browser spec takes `test` from e2e/fixtures/isolation.ts, which
    adds the teardown guard and spreads workers over the pool's servers."""
    return [f"fixture: {relative} imports test from @playwright/test; import it from ./fixtures/isolation"
            for relative in files
            if relative.startswith("web/e2e/") and relative.endswith(".spec.ts")
            and not relative.startswith(OWN_FIXTURE_SPECS)
            and BARE_TEST_IMPORT.search(read(root, relative))]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--cases", required=True, type=Path)
    parser.add_argument("--base-budgets", type=Path, help="the target branch's tests/budgets.toml")
    parser.add_argument("--today", type=datetime.date.fromisoformat, default=datetime.date.today())
    args = parser.parse_args()
    root = args.root.resolve()
    suites = tomllib.loads(read(root, "tests/suites.toml"))
    budgets = tomllib.loads(read(root, "tests/budgets.toml"))
    cases = load_cases(args.cases)
    files = all_files(root)
    tests = discover(files)
    code = test_code(files)
    count_problems, counts = check_counts(cases, budgets)
    base = tomllib.loads(args.base_budgets.read_text(encoding="utf-8")) if args.base_budgets else None
    if base is not None:
        count_problems += check_ratchets(budgets, base)
    time_problems, time_summary = check_time(cases, budgets, files, base)
    hygiene_problems, hygiene = check_hygiene(root, files, budgets)
    leak_problems, leak_summary = public_leak_scan.check_root(root)
    problems = (check_retries(root, code, cases) + check_discovery(tests, cases, suites, args.today)
                + check_skips(cases, suites) + check_quarantine(root, files, code) + count_problems
                + hygiene_problems + check_fixture_import(root, files) + replay_scan.check_root(root)
                + replay_scan.check_cells(root, args.today) + leak_problems + time_problems)
    for problem in problems:
        print(f"policy: {problem}")
    summary = ", ".join(f"{framework} {count}" for framework, count in counts.items())
    patterns = ", ".join(f"{name} {count}" for name, count in hygiene.items())
    print(f"policy: {'FAILED' if problems else 'ok'}: {len(tests)} test files; cases {summary}; {time_summary}; hygiene {patterns}; {leak_summary}")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()

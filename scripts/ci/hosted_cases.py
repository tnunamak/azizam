#!/usr/bin/env python3
"""Join all required hosted case reports and apply the local case policy."""
import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

# How many machines share the Python tests and the main browser journeys: the same numbers as in .github/workflows/ci.yml.
PYTHON_PARTS, BROWSER_PARTS = 5, 8
SHARED = {("pytest", ""), ("playwright", "playwright.config.ts")}
REPORTS = {
    **{f"python-{part}": ("pytest.xml",) for part in range(PYTHON_PARTS)},
    "unit": ("vitest.jsonl", "compat.jsonl", "sweep.jsonl", "pi.jsonl"),
    **{f"browser-{part}": ("main.jsonl",) for part in range(1, BROWSER_PARTS + 1)},
    "browser-other": ("live-data.jsonl", "household.jsonl"),
}


def report_args(inputs: Path, root: Path) -> list[str]:
    args = []
    for job, names in REPORTS.items():
        directory = inputs / ("ci-cases-" + job)
        origin = directory / "root.txt"
        if not origin.is_file():
            raise ValueError(f"{job}: missing checkout identity")
        producer_root = Path(origin.read_text().strip())
        if not producer_root.is_absolute():
            raise ValueError(f"{job}: invalid checkout identity")
        for name in names:
            report = directory / name
            if not report.is_file() or report.stat().st_size == 0:
                raise ValueError(f"{job}: missing or empty case report {name}")
            if name.endswith(".xml"):
                has_cases = next(ET.parse(report).iter("testcase"), None) is not None
            else:
                has_cases = bool(report.read_text().strip())
            if not has_cases:
                raise ValueError(f"{job}: missing or empty case report {name}")
            # JUnit resolves module paths against the checked-out source;
            # other reporters carry absolute paths from the producing checkout.
            args += (["--pytest", str(report), str(root)] if name.endswith(".xml")
                     else ["--receipts", str(report), str(producer_root)])
    return args


def refuse_doubles(cases: Path) -> None:
    """A case that two machines ran means the parts overlap, and then the counts and times are wrong too.

    Only the two shared sets are read. The web unit tests run on one machine, and there a name may appear twice."""
    first = Counter()
    for line in cases.read_text().splitlines():
        row = json.loads(line)
        if row["attempt"] == 0 and (row["framework"], row["config"]) in SHARED:
            first[row["framework"], row["config"], row["project"], row["case"]] += 1
    doubled = [key[-1] for key, times in first.items() if times > 1]
    if doubled:
        raise ValueError(f"{len(doubled)} case(s) ran on more than one machine: {', '.join(sorted(doubled)[:5])}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--inputs", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--seed", required=True, type=int)
    options = parser.parse_args()
    root = options.root.resolve()
    try:
        args = report_args(options.inputs, root)
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    scripts = root / "scripts/ci"
    subprocess.run([sys.executable, str(scripts / "merge_cases.py"),
                    "--sha", options.sha, "--seed", str(options.seed),
                    "--out", str(options.out), *args], check=True)
    try:
        refuse_doubles(options.out)
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    subprocess.run([sys.executable, str(scripts / "policy.py"),
                    "--root", str(root), "--cases", str(options.out)], check=True)


if __name__ == "__main__":
    main()

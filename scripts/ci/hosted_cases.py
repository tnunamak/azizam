#!/usr/bin/env python3
"""Join all required hosted case reports and apply the local case policy."""
import argparse
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

REPORTS = {
    "python": ("pytest.xml",),
    "unit": ("vitest.jsonl", "compat.jsonl", "sweep.jsonl", "pi.jsonl"),
    "browser": ("main.jsonl", "live-data.jsonl", "household.jsonl"),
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
    subprocess.run([sys.executable, str(scripts / "policy.py"),
                    "--root", str(root), "--cases", str(options.out)], check=True)


if __name__ == "__main__":
    main()

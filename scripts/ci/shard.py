#!/usr/bin/env python3
"""The Python test files of one part of the full run: shard.py INDEX COUNT, INDEX from 0.

Every test file is in exactly one part, and each machine works out the same division for itself. The costliest file goes
first, each to the part with the least to do. ``tests/ci_seconds.json`` holds the seconds of the slow files, as a full run
measured them; a wrong or missing number only makes the parts less even. Whether every file ran is not decided here: the
"Case policy" job refuses a release when one did not (hosted_cases.py, policy.py).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import policy  # noqa: E402

OTHER_SECONDS = 1.5  # a file that is not listed


def divide(files: list[str], seconds: dict[str, float], count: int) -> list[list[str]]:
    parts: list[tuple[float, list[str]]] = [(0.0, []) for _ in range(count)]
    for name in sorted(files, key=lambda name: (-seconds.get(name, OTHER_SECONDS), name)):
        at = min(range(count), key=lambda index: parts[index][0])
        parts[at] = (parts[at][0] + seconds.get(name, OTHER_SECONDS), [*parts[at][1], name])
    return [names for _, names in parts]


def python_files(root: Path = ROOT) -> list[str]:
    tracked = subprocess.run(["git", "ls-files"], cwd=root, check=True, capture_output=True, text=True).stdout.splitlines()
    return [name for name in policy.discover(tracked) if name.endswith(".py")]


def main() -> None:
    index, count = int(sys.argv[1]), int(sys.argv[2])
    if not 0 <= index < count:
        raise SystemExit(f"part {index} of {count} does not exist")
    print("\n".join(divide(python_files(), json.loads((ROOT / "tests/ci_seconds.json").read_text()), count)[index]))


if __name__ == "__main__":
    main()

"""start.sh marks its Python packages as installed only when they are."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
# Stands in for uv: "venv" makes the folder, "pip" ends as the test says and notes that it ran.
UV = """#!/bin/bash
echo "$1" >> calls
if [ "$1" = venv ]; then mkdir -p venv/bin; echo : > venv/bin/activate; exit 0; fi
exit "$UV_PIP_EXIT"
"""


@pytest.fixture
def start(tmp_path):
    """Run the first part of start.sh, up to the point where it starts the gateway."""
    script = (ROOT / "start.sh").read_text()
    (tmp_path / "start.sh").write_text(script[:script.index("# Sweep under the lifetime lock")] + "echo STARTS\n")
    (tmp_path / "requirements.txt").write_text("one\n")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/uv").write_text(UV)
    (tmp_path / "bin/uv").chmod(0o755)

    def run(pip_exit: int) -> subprocess.CompletedProcess:
        env = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "UV_PIP_EXIT": str(pip_exit)}
        return subprocess.run([shutil.which("bash"), "start.sh"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)

    return run


def test_a_first_installation_that_failed_is_tried_again(start, tmp_path):
    failed = start(1)
    assert failed.returncode == 1 and "STARTS" not in failed.stdout and "start again" in failed.stderr
    assert not (tmp_path / "venv/.requirements.sha256").exists()
    assert "STARTS" in start(0).stdout
    assert (tmp_path / "venv/.requirements.sha256").read_text().strip() == hashlib.sha256(b"one\n").hexdigest()
    assert (tmp_path / "calls").read_text().split() == ["venv", "pip", "pip"]


def test_an_update_that_failed_starts_with_the_old_packages_and_is_tried_again(start, tmp_path):
    start(0)
    (tmp_path / "requirements.txt").write_text("two\n")
    assert "STARTS" in start(1).stdout
    assert "STARTS" in start(0).stdout
    assert "STARTS" in start(1).stdout, "nothing is installed when nothing changed"
    assert (tmp_path / "calls").read_text().split() == ["venv", "pip", "pip", "pip"]


def test_a_port_for_this_computer_does_not_reach_the_container():
    gateway = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["gateway"]
    assert gateway["environment"]["AZIZAM_PORT"] == "5000" and gateway["ports"] == ["127.0.0.1:${AZIZAM_PORT-5000}:5000"]

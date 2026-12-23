"""A command such as `proxy.py generate-admin-key` never rewrites the settings file the running router reads.

The command loads the whole gateway module, which writes that file when it starts. From a shell with other
settings the written file could differ, and the running gateway's router would reload with it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNNING = "# the running router's settings\n"


def test_a_command_leaves_the_running_routers_settings_file_as_it_is(tmp_path):
    settings = tmp_path / "litellm.config.yaml"
    settings.write_text(RUNNING)
    env = {**os.environ, "PYTHONPATH": str(ROOT), "HOME": str(tmp_path)}
    for name in ("admin", "metrics", "receipts", "media_jobs", "responses"):
        env[f"AZIZAM_{name.upper()}_DB"] = str(tmp_path / f"{name}.db")

    def run(*args: str) -> str:
        done = subprocess.run([sys.executable, *args], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=180)
        assert done.returncode == 0, done.stderr[-2000:]
        return done.stdout

    assert "Usage: python3 proxy.py generate-admin-key" in run(str(ROOT / "proxy.py"), "generate-admin-key", "--help")
    assert settings.read_text() == RUNNING
    run("-c", "import proxy")  # the gateway itself still writes it, at this path
    assert settings.read_text() != RUNNING

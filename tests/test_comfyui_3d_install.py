"""Installer rollback contracts with a fake checkout and no package installs."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest


OLD_SHA = "a" * 40


@pytest.fixture
def install(tmp_path):
    source = Path(__file__).resolve().parents[1] / "services/comfyui-3d/install.sh"
    script = tmp_path / "install.sh"
    shutil.copyfile(source, script)
    (tmp_path / "ultratex-egl.patch").touch()
    (tmp_path / "requirements.txt").touch()
    comfy = tmp_path / "comfy"
    pack = comfy / "custom_nodes/ComfyUI-UltraTex"
    (pack / ".git").mkdir(parents=True)
    (pack / "HEAD").write_text(OLD_SHA)
    (pack / "patched").touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git = bin_dir / "git"
    git.write_text("""#!/bin/bash
set -eu
[ "$1" = "-C" ]
cd "$2"
shift 2
case "$1" in
  status) echo " M ultratex_core/render.py" ;;
  fetch) ;;
  rev-parse) cat HEAD ;;
  checkout)
    shift
    while [[ "$1" == --* ]]; do shift; done
    printf '%s' "$1" > HEAD
    ;;
  apply)
    if [[ " $* " == *" --reverse "* ]]; then
      [[ " $* " == *" --check "* ]] || rm -f patched
    else
      echo apply >> attempts
      if [[ "$(cat HEAD)" != "$OLD_SHA" || "$FAIL_RESTORE" == 1 ]]; then
        echo "fixture patch does not apply" >&2
        exit 42
      fi
      touch patched
    fi
    ;;
  *) echo "unexpected git command: $*" >&2; exit 90 ;;
esac
""")
    git.chmod(0o755)
    python = bin_dir / "python"
    python.write_text("#!/bin/sh\nexit 0\n")
    python.chmod(0o755)

    def run(*, fail_restore=False):
        env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}",
                   OLD_SHA=OLD_SHA, FAIL_RESTORE=str(int(fail_restore)))
        result = subprocess.run(
            ["bash", str(script), str(comfy), str(python)],
            env=env, capture_output=True, text=True,
        )
        # Both the target patch and EXIT restoration were attempted.
        assert (pack / "attempts").read_text().splitlines() == ["apply", "apply"]
        return result, pack

    return run


def test_failed_target_patch_restores_previous_commit(install):
    result, pack = install()
    assert (result.returncode, (pack / "HEAD").read_text(),
            (pack / "patched").exists()) == (42, OLD_SHA, True)


def test_failed_restore_is_reported(install):
    result, _ = install(fail_restore=True)
    assert result.returncode == 42
    assert any(line.startswith("install.sh: failed to restore")
               for line in result.stderr.splitlines())

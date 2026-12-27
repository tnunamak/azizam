"""Journeys through the web console: this checkout's own build, the real gateway and a real browser."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
WEB = ROOT / "web"


def build(blocked):
    """Build the console once for each state of its source, in a copy under venv: the checkout's own web/out stays as it is."""
    packages = (WEB / "node_modules").resolve()
    if not (packages / "@playwright").is_dir():
        raise blocked("the console's packages are missing: run npm ci --prefix web")
    listed = subprocess.check_output(["git", "ls-files", "-coz", "--exclude-standard", "web", "registry", "gateway/*.json"], cwd=ROOT).decode().split("\0")
    names = sorted(name for name in listed if name and (ROOT / name).is_file() and not Path(name).name.startswith(".env"))
    digest = hashlib.sha256()
    for name in names:
        digest.update(name.encode() + b"\0" + (ROOT / name).read_bytes() + b"\0")
    kept = ROOT / "venv" / "console-builds"
    ready = kept / digest.hexdigest()[:20]
    if ready.is_dir():
        return ready
    kept.mkdir(exist_ok=True)
    print("OBSERVED building the console, about two minutes", flush=True)
    with tempfile.TemporaryDirectory(prefix="building-", dir=kept) as folder:
        copy = Path(folder)
        for name in names:
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, copy / name)
        shutil.copytree(packages, copy / "web" / "node_modules", symlinks=True, copy_function=link)
        (copy / "home").mkdir()
        # No settings, tokens or home of the caller reach the build.
        env = {"PATH": os.environ["PATH"], "HOME": str(copy / "home"), "LANG": "C.UTF-8", "CI": "1", "NEXT_TELEMETRY_DISABLED": "1"}
        process = subprocess.Popen(["npm", "run", "build"], cwd=copy / "web", env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        out = finish(process, 400)[0]
        if process.returncode:
            raise blocked("the console does not build: " + out[-600:])
        try:
            (copy / "web" / "out").rename(ready)
        except OSError:
            if not ready.is_dir():  # otherwise another run has just built the same
                raise
    return ready


def link(source, target):
    """The packages are large: share their files where the disk allows it."""
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def finish(process, seconds):
    """Wait for a program that has its own process group. When time is up, or this run is stopped, end the whole group."""
    try:
        return process.communicate(timeout=seconds)
    except BaseException as error:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        said = process.communicate()
        if not isinstance(error, subprocess.TimeoutExpired):
            raise
        return said[0] + f" stopped after {seconds} s", (said[1] or "") + f" stopped after {seconds} s"


def walk(run, name, told, blocked, meanwhile=None, seconds=170):
    """Run one walk of pages.mjs. It writes one JSON line for each claim; screens go to the evidence folder."""
    env = {"PATH": os.environ["PATH"], "HOME": str(run.home), "LANG": "C.UTF-8", "TZ": "UTC",
           "PLAYWRIGHT_BROWSERS_PATH": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache/ms-playwright"))}
    if os.environ.get("VERIFY_BROWSER"):
        env["VERIFY_BROWSER"] = os.environ["VERIFY_BROWSER"]
    told = {**told, "base": run.url, "evidence": str(run.evidence), "web": str(WEB)}
    process = subprocess.Popen(["node", str(HERE / "pages.mjs"), name], env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    run.browser = process
    process.stdin.write(json.dumps(told))
    process.stdin.close()
    process.stdin = None
    if meanwhile:
        meanwhile(process)
    out, err = finish(process, seconds)
    rows = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    if process.returncode or not rows:
        raise blocked(f"the browser stopped: {err.strip()[-500:]}")
    return rows


def add_work(run, person, app):
    """Finished, failed and waiting work, written through the gateway's own store: no engine here can make a video."""
    done = subprocess.run([sys.executable, str(HERE / "add_work.py"), str(run.source / "data"), person, app],
                          cwd=run.source, env=run.env, text=True, capture_output=True)
    if done.returncode:
        raise RuntimeError(done.stderr[-600:])
    return json.loads(done.stdout.splitlines()[-1])


def copy_build(run, blocked):
    shutil.copytree(build(blocked), run.source / "web" / "out", dirs_exist_ok=True)

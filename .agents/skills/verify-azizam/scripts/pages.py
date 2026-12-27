"""Journeys through the web console: this checkout's own build, the real gateway and a real browser."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
WEB = ROOT / "web"


def build(blocked):
    """Build the console once for each state of its source. The stamp lies beside the build, which Git ignores."""
    if not (WEB / "node_modules" / "@playwright").is_dir():
        raise blocked("the console's packages are missing: run npm ci --prefix web")
    digest = hashlib.sha256()
    for name in sorted(subprocess.check_output(["git", "ls-files", "-coz", "--exclude-standard", "web", "registry"], cwd=ROOT).decode().split("\0")):
        if name and (ROOT / name).is_file():
            digest.update(name.encode() + b"\0" + (ROOT / name).read_bytes() + b"\0")
    stamp = WEB / "out" / ".verify-source"
    if not stamp.is_file() or stamp.read_text() != digest.hexdigest():
        print("OBSERVED building the console, about two minutes", flush=True)
        done = subprocess.run(["npm", "run", "build"], cwd=WEB, text=True, capture_output=True)
        if done.returncode:
            raise blocked("the console does not build: " + (done.stdout + done.stderr)[-600:])
        stamp.write_text(digest.hexdigest())
    return WEB / "out"


def walk(run, name, told, blocked, meanwhile=None):
    """Run one walk of pages.mjs. It writes one JSON line for each claim; screens go to the evidence folder."""
    env = {"PATH": os.environ["PATH"], "HOME": str(run.home), "LANG": "C.UTF-8", "TZ": "UTC",
           "PLAYWRIGHT_BROWSERS_PATH": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache/ms-playwright"))}
    if os.environ.get("VERIFY_BROWSER"):
        env["VERIFY_BROWSER"] = os.environ["VERIFY_BROWSER"]
    told = {**told, "base": run.url, "evidence": str(run.evidence), "web": str(WEB)}
    process = subprocess.Popen(["node", str(HERE / "pages.mjs"), name], env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    run.browser = process
    process.stdin.write(json.dumps(told))
    process.stdin.close()
    process.stdin = None
    if meanwhile:
        meanwhile(process)
    try:
        out, err = process.communicate(timeout=170)
    except subprocess.TimeoutExpired:
        process.kill()
        out, err = process.communicate()
        err += " stopped after 170 s"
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

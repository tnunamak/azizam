"""Puts work into a disposable browser-test gateway: jobs that failed, wait or are being made, and the requests they came
from. Used by fixtures/work-seed.ts.

The fixture has no engine that makes pictures, videos or songs, so nothing can fail or run in it by itself. This writes
through the gateway's own job store and request history, as its routes do. The page then reads real answers, with the
gateway's own rules on who may see and cancel what.

    python job_walks_seed.py STATE_DIR < commands.json
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from gateway import job_times, media_jobs, request_history, retention  # noqa: E402

NOW = int(time.time())
KEPT_S = 7 * 86_400


def add(db: Path, job: dict) -> str:
    """One job of one person, ``ago`` seconds old, and with ``request`` the kept request that made it."""
    metadata = {"model": job.get("model")}
    if "making_for" in job:
        metadata[job_times.MAKING_STARTED_KEY] = NOW - job["making_for"]
    if "reading" in job:
        metadata[job_times.PROGRESS_READING_KEY] = job["reading"]
    asked = NOW - job.get("ago", 0)
    made = media_jobs.create(
        media_jobs.MediaJob(
            intent=job["intent"], workflow=job.get("workflow"), backend=job.get("engine"), status=job["status"],
            error=job.get("error"), created_at=asked, updated_at=asked + 30 if job["status"] == "failed" else NOW,
            metadata=metadata, maker_person_id=job["person"], app_id=job.get("app"), **job.get("error_info", {}),
        ),
        path=db, maker_from_request=False,
    )
    if "request" in job:
        keep(db, job, made.job_id, asked)
    return made.job_id


def keep(db: Path, job: dict, job_id: str, asked: int) -> None:
    """The request as the history keeps it, read by the same code that reads a real one, so secrets are taken out."""
    sent = request_history.BodyCapture("application/json", limit=1_000_000)
    sent.feed(json.dumps(job["request"]["body"]).encode())
    part, omissions = request_history.capture_request({}, sent)
    route = job["request"]["route"]
    request_history.insert({
        "record_id": request_history.new_record_id(), "request_id": None, "person_id": job["person"],
        "app_id": job.get("app"), "origin_kind": "app_key", "origin_id": None, "created_at": asked,
        "kept_until": asked + KEPT_S, "parts": {"accepted": part}, "omissions": sorted(omissions),
        "policy_version": int(retention.bundled().data["format_version"]),
        "summary": request_history.summarize(route, part["body"], 202, 40), "job_id": job_id,
    }, path=db)


def end(db: Path, change: dict) -> None:
    media_jobs.update_status(change["job_id"], change["status"], error=change.get("error"),
                             error_info=change.get("error_info"), path=db)


if __name__ == "__main__":
    store = Path(sys.argv[1]) / "media_jobs.db"
    commands = json.load(sys.stdin)
    for item in commands.get("end", []):
        end(store, item)
    print(json.dumps([add(store, item) for item in commands.get("add", [])]))

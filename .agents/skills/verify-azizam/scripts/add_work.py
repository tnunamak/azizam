"""Put one person's work into the throwaway gateway, through its own store: a finished video and jobs that failed, wait or run."""
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path.cwd()))
from gateway import media_jobs, private_io  # noqa: E402

data, person, app = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
now = int(time.time())
VIDEO = bytes.fromhex("000000186674797069736f6d0000020069736f6d69736f32") + b"\x00\x00\x00\x08mdat"
digest = "ab" * 32
images = Path("cache/images")
private_io.ensure_private_dir(images)
private_io.atomic_write_bytes(images / f"{digest}.mp4", VIDEO)
private_io.atomic_write_text(images / f"{digest}.meta.json", json.dumps({"asset_id": f"vid_{digest}", "owner_key_hashes": [], "updated_at": now}))


def add(**fields):
    made = media_jobs.create(media_jobs.MediaJob(app_id=app, maker_person_id=person, **fields), path=data / "media_jobs.db", maker_from_request=False)
    return made.job_id


# Untidy on purpose: work that waits its turn, work part-way (40 percent),
# work done and work failed. A job holds no words of a person: the store refuses them.
print(json.dumps({
    "video": add(intent="video.generate", status="succeeded", progress=100, assets=[{"asset_id": f"vid_{digest}", "media_type": "video/mp4"}],
                 metadata={"model": "fixture-video", "completion_remark": "Some parts of this fixture repeat."},
                 created_at=now - 900, updated_at=now - 600),
    "busy": add(intent="video.generate", status="failed", error="The gateway is too busy to run this job now. Try again later.",
                error_code="capacity", error_category="capacity", retryable=True, created_at=now - 500, updated_at=now - 400),
    "refused": add(intent="audio.generate", status="failed", error="The gateway did not accept this job's inputs.",
                   error_code="invalid_input", error_category="invalid_input", retryable=False, created_at=now - 300, updated_at=now - 200),
    "running": add(intent="image.generate", status="running", progress=40, created_at=now - 100, updated_at=now,
                   metadata={"model": "fixture-image"}),
    "waiting": add(intent="image.generate", status="queued", created_at=now - 90, updated_at=now - 90,
                   metadata={"model": "fixture-image"}),
    "unknown": add(intent="audio.transcribe", status="failed",
                   error="The fixture ears could not hear track 7: silence where speech was promised.",
                   error_code="fixture_cannot_hear", error_category="invalid_input", retryable=False,
                   created_at=now - 80, updated_at=now - 70,
                   metadata={"model": "fixture-ears"}),
}))

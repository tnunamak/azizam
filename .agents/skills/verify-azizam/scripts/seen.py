"""Every page as a person sees it, compared with what the repository says a person should see.

The gateway is filled with untidy but always equal data. The browser opens every page of the console, each tab and each
details panel, at desktop and phone width, and writes down what is there: words, order, states, values, cut text, broken
words, the length of bars. ``pages-seen.txt`` beside this folder holds the same for the version in the repository. A line
that differs is red and is printed, so a change that somebody can see never passes unnoticed. When the change is wanted,
run the journey with VERIFY_KEEP_PAGES=1 and commit the file: that run is red once more and shows the difference.
"""
import difflib
import os
from pathlib import Path
import struct
import time
import zlib

import media
import pages
import plan

KEPT = Path(__file__).resolve().parents[1] / "pages-seen.txt"
LONG = "A paper boat with a very long name crosses the wide and quiet harbour at first light"


def photo():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    row = b"\0" + bytes((40, 120, 200)) * 64
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * 64)) + chunk(b"IEND", b""))


def fill(run, say, stand_in, engine):
    """A person's ordinary, untidy week. Each step says whether it ended as it should."""
    def ended(name, wanted, response):
        run.next_second()
        say(f"filled/{name}", response.status_code in wanted, f"HTTP {wanted}", f"{response.status_code} {response.text[:300]}" if response.status_code not in wanted else "as expected")
        return response

    def service(name, protocol, capabilities, models, **more):
        registry = run.expect(run.client.get("/admin/api/operator/service-registry"), 200)
        return ended("engine " + name, (201,), run.client.post("/admin/api/operator/services", headers={**run.csrf, "If-Match": registry.headers["etag"]}, json={
            "name": name, "protocol": protocol, "base_url": f"http://127.0.0.1:{engine.port}", "health_endpoint": "/health",
            "capabilities": capabilities, "models": models, "model_policy_schema_version": 1, "enabled": True, **more}))

    def model(name, capability, kind):
        return {"public": name, "upstream": name, "capabilities": [capability], "capability": kind}

    service("Fixture graph engine with a long name", "node-graph", ["images", "videos", "audio.generate", "image", "video", "music"],
            [model("krea2-turbo", "image", "image"), model("ltx-2.5", "video", "video")], base_path="/")
    service("Fixture voice engine", "openai-compatible", ["audio.speech", "audio.transcriptions"],
            [model("fixture-voice", "audio.speech", "speech"), model("fixture-ears", "audio.transcriptions", "transcribe")])
    run.client.post("/admin/api/config/reload", headers=run.csrf, json={})

    # One after another, so that every list has one order.
    for question in ("What does the harbour master say?", "And what does the lighthouse keeper answer to the harbour master?"):
        ended("chat", (200,), run.chat(question, run.key))
    run.fail = True
    ended("chat that fails", range(400, 600), run.chat("A question that the engine refuses", run.key))
    run.fail = False
    ask = run.app_http
    ended("picture", (200,), ask("POST", "/openai/v1/images/generations", json={"model": "krea2-turbo", "prompt": LONG, "size": "1024x1024"}))
    ended("changed picture", (200,), ask("POST", "/openai/v1/images/edits", data={"prompt": "Make the harbour a little darker"},
                                        files={"image": ("holiday photograph from the northern harbour.png", photo(), "image/png")}))
    video = ended("video", (200, 201, 202), ask("POST", "/openai/v1/videos", json={"model": "ltx-2.5", "prompt": "The boat arrives", "size": "720x1280", "seconds": 2}))
    if video.status_code < 300:
        end = time.monotonic() + 40
        while time.monotonic() < end and ask("GET", "/openai/v1/videos/" + video.json()["id"]).json().get("status") not in ("completed", "failed"):
            time.sleep(0.25)
    ended("speech", (200,), ask("POST", "/openai/v1/audio/speech", json={"model": "fixture-voice", "voice": "alloy", "input": "The harbour is quiet tonight.", "response_format": "wav"}))
    ended("transcript", (200,), ask("POST", "/openai/v1/audio/transcriptions", files={"file": ("meeting.wav", media._wav(7), "audio/wav")}, data={"model": "fixture-ears"}))
    ended("transcript that fails", range(400, 600), ask("POST", "/openai/v1/audio/transcriptions", files={"file": ("fixture-fail.wav", media._wav(7), "audio/wav")}, data={"model": "fixture-ears"}))

    def row(name, expected, saw, known=False):
        say("filled/" + name, expected == saw, expected, saw)
    plan.connect(run, row)
    plan.ask(run, row, stand_in)
    plan.wait_for_counts(run)
    pages.add_work(run, run.actor["subject"], run.first_app["id"])


def compare(rows, lines):
    """One claim for each place whose lines differ, with the lines."""
    def places(text):
        found, name = {}, None
        for line in text:
            if line.startswith("## "):
                name = line[3:]
                found[name] = []
            elif name:
                found[name].append(line)
        return found
    wanted, saw = places(KEPT.read_text().splitlines() if KEPT.exists() else []), places(lines)
    if os.environ.get("VERIFY_KEEP_PAGES") == "1":  # read first: the run that keeps the pages still shows what changed
        KEPT.write_text("\n".join(lines) + "\n")
        print(f"OBSERVED kept {len(lines)} lines in {KEPT.name}", flush=True)
    rows.append({"name": "every-place-is-there", "ok": list(wanted) == list(saw), "expected": f"{len(wanted)} places",
                 "saw": "; ".join([f"gone: {name}" for name in wanted if name not in saw] + [f"new: {name}" for name in saw if name not in wanted])[:900] or "another order"})
    for name in wanted:
        if name in saw:
            # Several rows of Activity come from one second, in any order: there only what is said counts.
            before, now = [sorted(place[name]) if name.startswith("/activity/") else place[name] for place in (wanted, saw)]
            # The first two lines name the files. A line of a page starts with a dash too, so it is known by its place.
            changed = [line for line in list(difflib.unified_diff(before, now, lineterm="", n=0))[2:] if not line.startswith("@@")]
            rows.append({"name": "seen " + name, "ok": not changed, "expected": "the same as in pages-seen.txt", "saw": " | ".join(changed)[:1500]})


def pages_as_seen(run, rows, blocked, cookies):
    def say(name, ok, expected, saw):
        rows.append({"name": name, "ok": bool(ok), "expected": expected, "saw": str(saw)[:400]})
    pages.copy_build(run, blocked)
    engine = media.Engine()
    try:
        with plan.plan_ready(run) as stand_in:
            run.one_a_second = True
            run.first(lifecycle=True)
            fill(run, say, stand_in, engine)
            seen = pages.walk(run, "seen", {"cookies": cookies(run)}, blocked, seconds=400)
        lines = [line for row in seen if row["name"] == "lines" for line in row["lines"]]
        rows += [row for row in seen if row["name"] != "lines"]
        (run.evidence / "pages-seen.txt").write_text("\n".join(lines) + "\n")
        compare(rows, lines)
    finally:
        engine.close()

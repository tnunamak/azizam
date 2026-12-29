"""The selected transcription protocol controls the audio an engine receives."""
import io
import wave

import httpx
import pytest
import yaml

from gateway.engine_protocol import description, reviewed
from tests.support.fake_upstream import fake_upstreams  # noqa: F401
from tests.test_engine_protocol_adapter import STT_CONN, _serve_stt, _stt_run, _Upload, run


def document():
    return yaml.safe_load((description.REGISTRY_DIR / "chunked-stt.yml").read_text())


@pytest.mark.parametrize("normalize", [False, True])
@pytest.mark.parametrize("timestamps", ["PTS+10/TB", r"PTS+10/TB*gte(T\,30)"])
# The smaller limit is below the whole recording at 48 kHz, so its pieces are cut from the upload itself.
@pytest.mark.parametrize("max_decoded_bytes", [16 * 1024**2, 6_000_000])
def test_a_late_start_or_gap_keeps_all_the_audio(fake_upstreams, tmp_path, normalize, timestamps, max_decoded_bytes):
    import subprocess
    from gateway import stt_chunking as stt
    from gateway.engine_protocol.chunked_stt import ChunkedSttAdapter

    # The video starts at zero. Writing to a pipe leaves this WebM without a duration.
    source = tmp_path / "late.webm"
    source.write_bytes(subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=16x16:r=1:d=1",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=100", "-af", f"asetpts={timestamps}",
        "-c:a", "libopus", "-c:v", "libvpx", "-f", "webm", "pipe:1"]))
    seen = _serve_stt(fake_upstreams, lambda request: httpx.Response(200, json={"text": "words"}))

    async def go():
        upload = _Upload(source)
        call, _ = _stt_run(tmp_path, [("file", upload)], enabled=True, min_free_bytes=1,
                           threshold_seconds=70, target_seconds=50, search_seconds=0,
                           max_segment_seconds=65, max_duration_seconds=150, max_decoded_bytes=max_decoded_bytes)
        call.wav16k_input = normalize
        call.resource_lease = stt.SttResourceGate().acquire(
            request_id="late", config=call.execution, upload_bytes=source.stat().st_size)
        call.resource_lease.workspace = tmp_path
        try:
            return await ChunkedSttAdapter().invoke(STT_CONN, "stt.transcribe", call)
        finally:
            await call.cleanup.aclose()
            call.resource_lease.release()
            upload.file.close()

    assert run(go()).mode == "chunked"
    assert len(seen) == 2
    for request in seen:
        with wave.open(io.BytesIO(request.content[request.content.index(b"RIFF"):])) as wav:
            assert wav.getframerate() == (16000 if normalize else 48000)
            assert wav.getnframes() == 50 * wav.getframerate()


@pytest.mark.parametrize("field,bad", [
    ("sample_rate", 0), ("sample_rate", 48001), ("sample_rate", "16000"),
    ("channels", True), ("channels", 3), ("channels", 1.5), ("rate", 16000),
])
def test_bad_audio_format_refused_when_loading_protocol(field, bad):
    doc = document()
    doc["normalized_wav"] = {"sample_rate": 16000, "channels": 1, field: bad}
    with pytest.raises(description.DescriptionError, match="normalized_wav"):
        description.parse_description(doc, source="test.yml")


@pytest.mark.parametrize("custom,normalize,shared", [
    (False, True, True), (True, True, True), (False, False, True), (True, False, True), (True, False, False),
])
def test_service_wav_has_requested_frames_and_continuous_times(fake_upstreams, tmp_path, monkeypatch, custom, normalize, shared):
    doc = document()
    doc.update(id="dictation", executor="adapter:dictation")
    rate, channels = (24000, 2) if custom else (16000, 1)
    if custom:
        doc["normalized_wav"] = {"sample_rate": rate, "channels": channels}
    else:
        doc.pop("normalized_wav", None)  # an existing owner's description
    protocol = description.parse_description(doc, source="dictation.yml")
    monkeypatch.setattr(reviewed, "_documents", lambda directory: {"dictation": protocol})
    adapter = reviewed.adapter_for_backend({"protocol": "dictation"}, "transcriptions")
    source = tmp_path / "recording.wav"
    with wave.open(str(source), "wb") as wav:
        wav.setparams((1, 2, 96000, 0, "NONE", ""))
        wav.writeframes(bytes(96000 * 2 * 5))
    seen = _serve_stt(fake_upstreams, lambda request: httpx.Response(200, json={
        "text": "words", "segments": [{"start": 0, "end": 9, "text": "words"}]}))

    async def go():
        upload = _Upload(source)
        call, _ = _stt_run(tmp_path, [("file", upload)], enabled=True, threshold_seconds=3,
                           target_seconds=2, search_seconds=0, max_segment_seconds=2,
                           max_decoded_bytes=2_000_000 if shared else 250_000)
        call.wav16k_input = normalize
        call.fields = [("response_format", "verbose_json")]
        call.multipart_fields = dict(call.fields)
        try:
            return await adapter.invoke(STT_CONN, "stt.transcribe", call)
        finally:
            await call.cleanup.aclose()
            upload.file.close()

    reply = run(go())
    assert reply.mode == "chunked"
    assert reply.body["duration"] == 5
    assert [(s["start"], s["end"]) for s in reply.body["segments"]] == [(0, 2), (2, 4), (4, 5)]
    assert len(seen) == 3
    for request, seconds in zip(seen, (2, 2, 1)):
        with wave.open(io.BytesIO(request.content[request.content.index(b"RIFF"):])) as wav:
            assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (rate, channels, 2)
            assert wav.getnframes() == seconds * rate


@pytest.mark.parametrize("extra_frame", [False, True])
def test_whole_stereo_wav_obeys_the_duration_limit_to_one_frame(fake_upstreams, tmp_path, extra_frame):
    from gateway import stt_chunking as stt
    from gateway.engine_protocol.chunked_stt import ChunkedSttAdapter

    doc = document()
    doc["normalized_wav"] = {"sample_rate": 24000, "channels": 2}
    adapter = ChunkedSttAdapter(description.parse_description(doc, source="stereo.yml"))
    source = tmp_path / "recording.wav"
    with wave.open(str(source), "wb") as wav:
        wav.setparams((2, 2, 24000, 0, "NONE", ""))
        wav.writeframes(b"\x00\x00\x01\x00" * (12000 + extra_frame))
    seen = _serve_stt(fake_upstreams, lambda request: httpx.Response(200, json={"text": "words"}))

    async def go():
        upload = _Upload(source)
        call, _ = _stt_run(tmp_path, [("file", upload)], max_duration_seconds=0.5)
        call.wav16k_input = True
        try:
            return await adapter.invoke(STT_CONN, "stt.transcribe", call)
        finally:
            await call.cleanup.aclose()
            upload.file.close()

    if extra_frame:
        with pytest.raises(stt.SttResourceLimitExceeded):
            run(go())
        assert not seen
    else:
        assert run(go()).status == 200
        data = seen[0].content
        with wave.open(io.BytesIO(data[data.index(b"RIFF"):])) as wav:
            assert (wav.getframerate(), wav.getnchannels(), wav.getnframes()) == (24000, 2, 12000)
            assert wav.readframes(12000) == b"\x00\x00\x01\x00" * 12000


@pytest.mark.parametrize("normalize", [False, True])
def test_short_browser_recording_fits_small_spool(fake_upstreams, tmp_path, monkeypatch, normalize):
    import subprocess
    from gateway import stt_chunking as stt
    from gateway.engine_protocol.chunked_stt import ChunkedSttAdapter

    source = tmp_path / "browser.webm"
    source.write_bytes(subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-t", "0.2", "-c:a", "libopus", "-f", "webm", "pipe:1"]))
    monkeypatch.setattr(stt, "_disk_free_bytes", lambda path: 4 * 1024**2)
    seen = _serve_stt(fake_upstreams, lambda request: httpx.Response(200, json={"text": "short"}))
    gate = stt.SttResourceGate()

    async def go():
        upload = _Upload(source)
        call, _ = _stt_run(tmp_path, [("file", upload)], enabled=True, min_free_bytes=1)
        call.wav16k_input = normalize
        call.resource_lease = gate.acquire(request_id="short", config=call.execution, upload_bytes=source.stat().st_size)
        call.resource_lease.workspace = tmp_path
        try:
            return await ChunkedSttAdapter().invoke(STT_CONN, "stt.transcribe", call)
        finally:
            await call.cleanup.aclose()
            call.resource_lease.release()
            upload.file.close()

    assert run(go()).status == 200
    assert len(seen) == 1
    assert gate.active_count == 0

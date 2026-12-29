"""One row in ``registry/media_metadata_formats.yml`` is enough for every place that names or accepts a file kind."""
from gateway import asset_types, audio_media_jobs, media_ingestion, video_inputs, video_media_jobs, voices_api, workflows_catalog


def test_one_added_row_is_named_accepted_and_served_everywhere(monkeypatch):
    table = {**asset_types.SUFFIX_MEDIA_TYPES, ".newv": "video/x-new", ".newa": "audio/x-new"}
    monkeypatch.setattr(asset_types, "SUFFIX_MEDIA_TYPES", table)

    assert video_inputs.suffix_for_video("clip.newv") == ".newv"
    assert video_inputs.suffix_for_video(None, "video/x-new") == ".newv"
    assert video_media_jobs.media_type_for_video_filename("clip.newv") == "video/x-new"
    assert media_ingestion._media_type_for_asset("vid_x", {"filename": "clip.newv"}) == "video/x-new"
    assert media_ingestion._supported_audio_media_type("audio/x-new")
    assert media_ingestion._audio_suffix("audio/x-new") == ".newa"
    assert media_ingestion._normalize_audio_media_type("audio/x-new") == "audio/x-new"
    assert audio_media_jobs.suffix_for_response_format("newa") == ".newa"
    assert voices_api.sample_extension("audio/x-new", "") == "newa"


def test_known_aliases_keep_their_kind_and_per_use_names_stay():
    assert audio_media_jobs.suffix_for_response_format("aac") == ".aac"
    assert audio_media_jobs.audio_artifacts_from_result(b"unknown", media_type="audio/x-wav", response_format="mp3")[0].suffix == ".wav"
    assert media_ingestion._audio_suffix("audio/x-flac") == ".flac"
    assert not media_ingestion._supported_audio_media_type("audio/x-matroska")  # no stored suffix serves it
    # A voice recording keeps its own naming for containers that also hold video.
    assert [voices_api.sample_extension(mime, "") for mime in ("video/mp4", "audio/webm", "video/webm", "audio/x-wav")] == [
        "m4a", "webm", "webm", "wav"]
    assert voices_api.sample_extension("application/octet-stream", "a.opus") == "opus"
    assert workflows_catalog._example_file_for("source_image", "image/*") == "./source-image.png"
    assert workflows_catalog._example_file_for("clip", "video/*") == "./clip.mp4"


def test_a_picture_is_not_called_png_when_it_is_not_one():
    import proxy

    jpeg, unknown = b"\xff\xd8\xff" + b"0" * 64, b"0" * 64
    kind = proxy._reference_name_and_type
    assert kind("a.jpg", unknown) == ("a.jpg", "image/jpeg")
    assert kind("a.bmp", unknown) == ("a.bmp", "image/bmp")
    assert kind("download.zzz", jpeg) == ("download.jpg", "image/jpeg")
    assert kind("download.zzz", unknown) == ("download.zzz", "application/octet-stream")
    assert kind("reference.png", b"RIFF" + b"0" * 4 + b"WAVE" + b"0" * 64) == ("reference.wav", "audio/wav")


def test_an_mp4_file_with_only_a_sound_track_is_sound():
    from gateway.workflow_call import sniff

    def track(kind: bytes) -> bytes:
        return b"\x00\x00\x00\x20hdlr" + b"\x00" * 8 + kind + b"\x00" * 12

    head = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp42"
    assert sniff(head + track(b"soun")) == ("audio/mp4", ".m4a")
    assert sniff(head + track(b"soun") + track(b"vide")) == ("video/mp4", ".mp4")
    assert sniff(head + track(b"mdir")) == sniff(head) == ("video/mp4", ".mp4")

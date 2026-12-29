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


def box(name: bytes, body: bytes = b"") -> bytes:
    return (8 + len(body)).to_bytes(4, "big") + name + body


HEAD = box(b"ftyp", b"isom\x00\x00\x02\x00isommp42")


def movie(*kinds: bytes, padding: int = 0) -> bytes:
    """The box that lists the tracks, one per kind, each with ``padding`` bytes of its own tables."""
    tracks = (box(b"trak", box(b"tkhd", b"\x00" * 84) + box(b"mdia", box(b"hdlr", b"\x00" * 8 + kind + b"\x00" * 12)
                                                          + box(b"minf", b"\x00" * padding))) for kind in kinds)
    return box(b"moov", box(b"mvhd", b"\x00" * 100) + b"".join(tracks))


def test_an_mp4_file_with_only_a_sound_track_is_sound():
    from gateway.workflow_call import sniff

    sound, video = ("audio/mp4", ".m4a"), ("video/mp4", ".mp4")
    assert sniff(HEAD + movie(b"soun")) == sniff(HEAD + movie(b"soun", b"text", b"meta")) == sound
    assert sniff(HEAD + movie(b"soun", b"vide")) == sniff(HEAD + movie(b"soun", b"pict")) == video
    assert sniff(HEAD + movie(b"meta")) == sniff(HEAD + movie()) == sniff(HEAD) == video
    # A phone writes the sound first and the list of tracks last; a long box carries its size after its name.
    long_box = b"\x00\x00\x00\x01mdat" + (16 + 9000).to_bytes(8, "big") + b"hdlr" * 2250
    assert sniff(HEAD + long_box + movie(b"soun")) == sound
    assert sniff(HEAD + box(b"mdat", b"\x00\x00\x00\x20hdlr" + b"\x00" * 8 + b"soun") + movie(b"vide")) == video


def test_an_mp4_file_that_is_cut_or_crafted_stays_a_video():
    from gateway import workflow_call

    whole = HEAD + movie(b"soun", b"vide")
    assert {workflow_call.sniff(whole[:end])[0] for end in range(12, len(whole) + 1)} == {"video/mp4"}
    for bad in (b"\x00\x00\x00\x02moov", b"\x00\x00\x00\x01moov", b"\xff\xff\xff\xffmoov", b"\x00\x00\x00\x00free"):
        assert workflow_call.sniff(HEAD + bad + movie(b"soun"))[0] == "video/mp4"
    many = box(b"free") * workflow_call._MP4_BOXES_READ
    assert workflow_call.sniff(HEAD + many + movie(b"soun"))[0] == "video/mp4"


def test_an_upload_is_measured_whole_and_not_by_its_start(tmp_path):
    import asyncio

    from gateway.request_spool import FileRequestSpool

    async def staged(data: bytes) -> str:
        async def chunks():
            yield data
        spool = FileRequestSpool(tmp_path, max_bytes=1 << 20)
        try:
            return (await spool.stage("clip", chunks(), filename="a.mp4", wire_media_type="video/mp4")).media_type
        finally:
            spool.release()

    late = HEAD + box(b"mdat", b"\x00" * 9000)
    assert asyncio.run(staged(late + movie(b"soun"))) == "audio/mp4"
    # The picture's track comes after more than 4 KB of the sound's: the file is still a video.
    assert asyncio.run(staged(HEAD + movie(b"soun", b"vide", padding=9000))) == "video/mp4"
    assert asyncio.run(staged(b"")) == "application/octet-stream"

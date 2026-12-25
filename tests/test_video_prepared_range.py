"""Byte-range framing of already prepared invented bytes, without media or service calls."""
from starlette.requests import Request
from starlette.responses import Response
from gateway import media_delivery


def request(**headers):
    return Request({"type":"http", "headers":[(k.replace("_","-").encode(),v.encode()) for k,v in headers.items()]})


def test_prepared_video_range_slices_only_success_and_preserves_headers():
    original=Response(b"abcdef",media_type="video/mp4",headers={"Cache-Control":"private, no-store",
                                                                "X-Fixture":"keep", "ETag":'"fixture"'})
    result=media_delivery.range_prepared_video_response(request(range="bytes=1-3"), original)
    assert result.status_code == 206
    assert result.body == b"bcd"
    assert result.headers["content-length"] == "3"
    assert result.headers["content-range"] == "bytes 1-3/6"
    assert result.headers["cache-control"] == "private, no-store"
    assert result.headers["x-fixture"] == "keep"
    assert result.headers["etag"] == '"fixture"'


def test_prepared_video_range_keeps_unmodified_responses_and_validator_contract():
    original=Response(b"abcdef",media_type="video/mp4")
    assert media_delivery.range_prepared_video_response(request(),original) is original
    assert media_delivery.range_prepared_video_response(request(range="bytes=2-",if_range='"other"'),original) is original
    for unread in ("bytes=0-1,3-4", "items=0-1", "bytes=abc", "bytes=-"):
        assert media_delivery.range_prepared_video_response(request(range=unread),original) is original
    failure=Response(b"error",status_code=404,media_type="video/mp4")
    assert media_delivery.range_prepared_video_response(request(range="bytes=2-"),failure) is failure
    invalid=media_delivery.range_prepared_video_response(request(range="bytes=99-"),original)
    assert invalid.status_code == 416
    assert invalid.headers["content-range"] == "bytes */6"
    assert media_delivery.range_prepared_video_response(request(range="bytes=-2"),original).body == b"ef"

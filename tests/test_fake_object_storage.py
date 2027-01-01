import base64
import hashlib
from http.client import HTTPConnection
import io
import time
from urllib.parse import urlsplit

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from tests.support.fake_upstream.object_storage import FakeObjectStorage


def client(store, *, key=None):
    return boto3.client(
        "s3", endpoint_url=store.endpoint, region_name="us-east-1",
        aws_access_key_id=key or store.access_key, aws_secret_access_key=store.secret_key,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                      retries={"max_attempts": 1}, connect_timeout=.15, read_timeout=.15,
                      response_checksum_validation="when_required"),
    )


def sha(data):
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def put(c, s, key="a", data=b"abcdef", **kw):
    return c.put_object(Bucket=s.bucket, Key=key, Body=data, **kw)


def get(c, s, key="a", **kw):
    result = c.get_object(Bucket=s.bucket, Key=key, **kw)
    body = result["Body"]
    try:
        return body.read()
    finally:
        body.close()


def error(code, action):
    with pytest.raises(ClientError) as caught:
        action()
    assert caught.value.response["Error"]["Code"] == code


def test_operations_and_checksums():
    with FakeObjectStorage() as s:
        c = client(s)
        c.head_bucket(Bucket=s.bucket)
        put(c, s, "folder/a", ChecksumSHA256=sha(b"abcdef"))
        put(c, s, "other", data=b"else")
        head = c.head_object(Bucket=s.bucket, Key="folder/a", ChecksumMode="ENABLED")
        assert head["ContentLength"] == 6 and head["ChecksumSHA256"] == sha(b"abcdef")
        assert get(c, s, "folder/a") == b"abcdef"
        assert get(c, s, "folder/a", Range="bytes=1-3") == b"bcd"
        assert get(c, s, "folder/a", Range="bytes=-2") == b"ef"
        assert get(c, s, "folder/a", Range="bytes=3-") == b"def"
        listed = c.list_objects_v2(Bucket=s.bucket, Prefix="folder/")
        assert listed["KeyCount"] == 1 and listed["Contents"][0]["Key"] == "folder/a"
        error("InvalidDigest", lambda: put(c, s, ChecksumSHA256=sha(b"wrong")))
        assert "a" not in s.objects
        s.checks_bytes = False
        put(c, s, ChecksumSHA256=sha(b"wrong"))
        assert "ChecksumSHA256" not in c.head_object(Bucket=s.bucket, Key="a", ChecksumMode="ENABLED")
        assert get(c, s) == b"abcdef"
        for _ in range(2):
            assert c.delete_object(Bucket=s.bucket, Key="a")["ResponseMetadata"]["HTTPStatusCode"] == 204
        error("NoSuchKey", lambda: get(c, s))
        assert ("GET", "folder/a") in s.requests and ("DELETE", "a") in s.requests


def test_refusal_full_bucket():
    with FakeObjectStorage() as s:
        c = client(s)
        error("InvalidAccessKeyId", lambda: put(client(s, key="made-up-wrong"), s))
        s.refuse_keys = True
        error("AccessDenied", lambda: put(c, s))
        s.refuse_keys = False
        s.full = True
        error("QuotaExceeded", lambda: put(c, s))
        s.full = False
        s.slow_down = True
        error("SlowDown", lambda: put(c, s))
        s.slow_down = False
        s.bucket_exists = False
        error("NoSuchBucket", lambda: put(c, s))
        assert not s.objects


def test_damage_loss_wipe():
    with FakeObjectStorage() as s:
        c = client(s)
        put(c, s, ChecksumSHA256=sha(b"abcdef"))
        s.damage("a")
        assert get(c, s) != b"abcdef"
        assert c.head_object(Bucket=s.bucket, Key="a", ChecksumMode="ENABLED")["ChecksumSHA256"] == sha(b"abcdef")
        s.lose("a")
        error("NoSuchKey", lambda: get(c, s))
        put(c, s, "x")
        put(c, s, "y")
        s.wipe()
        assert c.list_objects_v2(Bucket=s.bucket)["KeyCount"] == 0


def test_down_hang_and_slow():
    with FakeObjectStorage() as s:
        c = client(s)
        s.down = True
        with pytest.raises(BotoCoreError):
            c.head_bucket(Bucket=s.bucket)
        s.down = False
        s.hang_s = .02
        start = time.monotonic()
        c.head_bucket(Bucket=s.bucket)
        assert time.monotonic() - start >= .02
        s.hang_s = 0
        put(c, s, data=b"x" * 120)
        s.bytes_per_s = 1200
        start = time.monotonic()
        assert get(c, s) == b"x" * 120
        assert time.monotonic() - start >= .09


def test_late_effects():
    with FakeObjectStorage() as s:
        c = client(s)
        s.late_puts = True
        with pytest.raises(BotoCoreError):
            put(c, s)
        assert "a" not in s.objects
        s.deliver_late()
        assert get(c, s) == b"abcdef"
        s.late_puts = False
        s.late_deletes = True
        with pytest.raises(BotoCoreError):
            c.delete_object(Bucket=s.bucket, Key="a")
        assert get(c, s) == b"abcdef"
        s.deliver_late()
        error("NoSuchKey", lambda: get(c, s))


def test_cut_body():
    with FakeObjectStorage() as s:
        c = client(s)
        put(c, s)
        s.cut_after = 2
        with pytest.raises(BotoCoreError):
            get(c, s)


def test_chunked_trailer_and_stream():
    with FakeObjectStorage() as s:
        c = client(s)
        put(c, s, "stream", data=io.BytesIO(b"streamed"), ChecksumAlgorithm="SHA256")
        assert get(c, s, "stream") == b"streamed"
        # An exact aws-chunked trailer fixture, even on SDK releases that choose
        # a checksum header instead of a trailer for plain HTTP.
        for checksum, status in [(sha(b"abc"), 200), (sha(b"wrong"), 400)]:
            body = b"3\r\nabc\r\n0\r\nx-amz-checksum-sha256:" + checksum.encode() + b"\r\n\r\n"
            addr = urlsplit(s.endpoint)
            conn = HTTPConnection(addr.hostname, addr.port, timeout=1)
            try:
                conn.request("PUT", f"/{s.bucket}/trailer", body,
                             {"Authorization": f"AWS4-HMAC-SHA256 Credential={s.access_key}/test",
                              "Content-Encoding": "aws-chunked", "x-amz-decoded-content-length": "3"})
                response = conn.getresponse()
                assert response.status == status
                response.read()
            finally:
                conn.close()
        assert get(c, s, "trailer") == b"abc"

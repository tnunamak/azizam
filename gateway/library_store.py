"""Moves bytes to and from one S3-compatible bucket (docs/design/LIBRARY_STORAGE.md, 4.1).

It knows nothing of the Library. Every failure is a ``StoreError`` with one of a few codes, so a caller can tell "the
storage does not answer" from "the storage says there is no such object". ``not_there`` is only ever said for a definite
answer of the storage.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Protocol

MAX_OBJECT_BYTES = 5 * 1024 ** 3     # the largest single PUT that S3 allows
CONTROL_FILE_BYTES = 256 * 1024 ** 2
_CHUNK = 1024 * 1024
_REFUSED = {"AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "AllAccessDisabled", "Forbidden", "401", "403",
            "AuthorizationHeaderMalformed", "InvalidToken", "ExpiredToken", "RequestTimeTooSkewed"}
_TOO_LARGE = {"EntityTooLarge", "413"}
_FULL = {"QuotaExceeded", "XMinioStorageFull", "InsufficientStorage", "507"}
_WRONG_BYTES = {"BadDigest", "InvalidDigest", "XAmzContentSHA256Mismatch", "XAmzContentChecksumMismatch"}
_NOT_THERE = {"NoSuchKey", "404", "NotFound"}
_BUSY = {"SlowDown", "ServiceUnavailable", "InternalError", "RequestTimeout", "500", "502", "503", "504"}


class StoreError(Exception):
    """``code``: unreachable, refused, no_bucket, full, too_large, wrong_bytes, not_there or other. It holds no text of the storage.
    ``no_connection``: not even a connection could be made. A single slow or broken answer is not that."""

    def __init__(self, code: str, *, no_connection: bool = False) -> None:
        super().__init__(f"library storage: {code}")
        self.code, self.no_connection = code, no_connection


@dataclass(frozen=True)
class Stat:
    size: int
    sha256: str | None      # None when the storage does not report one


@dataclass(frozen=True)
class Place:
    """Where the files go. ``folder`` is a prefix inside the bucket, or empty."""

    address: str
    bucket: str
    folder: str = ""
    region: str = ""


class LibraryStore(Protocol):
    def put(self, key: str, source: Path, *, sha256: str, size: int) -> None: ...
    def stat(self, key: str) -> Stat | None: ...
    def fetch(self, key: str, target: BinaryIO, *, size: int) -> str: ...
    def delete(self, key: str) -> None: ...
    def read_text(self, key: str) -> str | None: ...
    def write_text(self, key: str, text: str) -> None: ...
    def check(self) -> bool: ...


@contextmanager
def _errors() -> Iterator[None]:
    from botocore import exceptions as failure

    try:
        yield
    except failure.ClientError as exc:
        error = exc.response.get("Error") or {}
        code, status = str(error.get("Code") or ""), str((exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or "")
        for names, meaning in ((_REFUSED, "refused"), (_FULL, "full"), (_TOO_LARGE, "too_large"), (_WRONG_BYTES, "wrong_bytes"),
                               ({"NoSuchBucket"}, "no_bucket"), (_NOT_THERE, "not_there"), (_BUSY, "unreachable")):
            if code in names:
                raise StoreError(meaning) from None
        raise StoreError("unreachable" if status in _BUSY else "refused" if status in _REFUSED else
                         "too_large" if status in _TOO_LARGE else "other") from None
    except failure.ConnectionError as exc:
        raise StoreError("unreachable", no_connection=True) from exc
    except (failure.HTTPClientError, failure.IncompleteReadError) as exc:
        raise StoreError("unreachable") from exc
    except failure.BotoCoreError as exc:
        raise StoreError("other") from exc


class S3Store:
    def __init__(self, place: Place, access_key_id: str, secret_access_key: str, *, connect_s: float = 5, read_s: float = 30,
                 attempts: int = 3) -> None:
        # Imported here: a gateway without a connected storage does not pay for loading it.
        import boto3
        from botocore.config import Config

        self._bucket = place.bucket
        self._prefix = f"{place.folder.strip('/')}/" if place.folder.strip("/") else ""
        with _errors():
            self._client: Any = boto3.session.Session().client(
                "s3", endpoint_url=place.address, region_name=place.region or "us-east-1",
                aws_access_key_id=access_key_id, aws_secret_access_key=secret_access_key,
                config=Config(
                    signature_version="s3v4", s3={"addressing_style": "path"}, connect_timeout=connect_s, read_timeout=read_s,
                    retries={"total_max_attempts": attempts, "mode": "standard"}, max_pool_connections=8,
                    # Newer defaults send checksums that many S3-compatible servers do not know. We send our own.
                    request_checksum_calculation="when_required", response_checksum_validation="when_required"))

    def _at(self, key: str) -> dict[str, str]:
        return {"Bucket": self._bucket, "Key": self._prefix + key}

    def put(self, key: str, source: Path, *, sha256: str, size: int) -> None:
        with source.open("rb") as body:
            self._put(key, body, sha256=sha256, size=size)

    def _put(self, key: str, body: Any, *, sha256: str, size: int) -> None:
        with _errors():
            self._client.put_object(**self._at(key), Body=body, ContentLength=size, ContentType="application/octet-stream",
                                    ChecksumSHA256=base64.b64encode(bytes.fromhex(sha256)).decode())

    def stat(self, key: str) -> Stat | None:
        try:
            with _errors():
                head = self._client.head_object(**self._at(key), ChecksumMode="ENABLED")
        except StoreError as exc:
            if exc.code == "not_there":
                return None
            raise
        return Stat(int(head["ContentLength"]), _hex(head.get("ChecksumSHA256")))

    def fetch(self, key: str, target: BinaryIO, *, size: int) -> str:
        """Write the object to ``target`` and return the SHA-256 of what arrived. An object that is larger than ``size`` is
        not the promised one; it is not read further, so it cannot fill the disk."""
        digest, arrived = hashlib.sha256(), 0
        with _errors():
            body = self._client.get_object(**self._at(key))["Body"]
            try:
                for chunk in body.iter_chunks(_CHUNK):
                    arrived += len(chunk)
                    if arrived > size:
                        raise StoreError("wrong_bytes")
                    digest.update(chunk)
                    target.write(chunk)
            finally:
                body.close()
        return digest.hexdigest()

    def delete(self, key: str) -> None:
        try:
            with _errors():
                self._client.delete_object(**self._at(key))
        except StoreError as exc:
            if exc.code != "not_there":
                raise

    def read_text(self, key: str) -> str | None:
        try:
            with _errors():
                answer = self._client.get_object(**self._at(key))
                with answer["Body"] as body:
                    text = body.read(CONTROL_FILE_BYTES + 1)
                    if len(text) > CONTROL_FILE_BYTES:
                        raise StoreError("other")
                    return text.decode("utf-8")
        except StoreError as exc:
            if exc.code == "not_there":
                return None
            raise
        except UnicodeDecodeError:
            raise StoreError("other") from None

    def write_text(self, key: str, text: str) -> None:
        data = text.encode("utf-8")
        self._put(key, data, sha256=hashlib.sha256(data).hexdigest(), size=len(data))

    def check(self) -> bool:
        """Write, read and delete one small object. Returns whether the storage refuses bytes that do not match their
        SHA-256 and reports the right one; when it does not, a copy has to be read back to be believed."""
        key, data = f"check-{secrets.token_hex(8)}", secrets.token_bytes(4096)
        digest = hashlib.sha256(data).hexdigest()
        try:
            self._put(key, data, sha256=digest, size=len(data))
            back = Nowhere()
            if self.fetch(key, back, size=len(data)) != digest:
                raise StoreError("wrong_bytes")
            found = self.stat(key)
            if found is None or found.size != len(data):
                raise StoreError("other")
            reports = found.sha256 == digest
            try:
                self._put(key + "-wrong", data, sha256=hashlib.sha256(b"other").hexdigest(), size=len(data))
                refuses = False
            except StoreError as exc:
                if exc.code == "unreachable":
                    raise
                refuses = True
            return reports and refuses
        finally:
            for made in (key, key + "-wrong"):
                self.delete(made)


class Nowhere:
    """Where bytes go that are only counted and checked."""

    def write(self, chunk: bytes) -> int:
        return len(chunk)


def _hex(checksum: str | None) -> str | None:
    """The SHA-256 of a whole object as hex. A checksum of several parts (``...-3``) says nothing about the whole."""
    try:
        raw = base64.b64decode(checksum or "", validate=True)
    except ValueError:
        return None
    return raw.hex() if len(raw) == 32 else None

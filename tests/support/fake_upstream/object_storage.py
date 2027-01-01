"""Loopback-only, in-memory S3 test fixture. Never use with real keys or data."""
from __future__ import annotations

import base64
import hashlib
import io
import re
import socket
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

_NS = "http://s3.amazonaws.com/doc/2006-03-01/"


def _sha(data):
    return base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")


def _chunks(stream):
    """Read a chunked body and collect any trailer fields."""
    out, trailers = bytearray(), {}
    while True:
        line = stream.readline(4096)
        if not line:
            raise ValueError("missing chunk size")
        size = int(line.split(b";", 1)[0].strip(), 16)
        if size < 0:
            raise ValueError("negative chunk")
        if not size:
            while True:
                line = stream.readline(4096)
                if line in (b"\r\n", b"\n"):
                    return bytes(out), trailers
                if not line:
                    raise ValueError("missing trailer terminator")
                key, value = line.decode("ascii").split(":", 1)
                trailers[key.lower()] = value.strip()
        block = stream.read(size)
        if len(block) != size or stream.read(2) != b"\r\n":
            raise ValueError("incomplete chunk")
        out.extend(block)


def _xml(tag, fields, *, ns=False):
    root = ET.Element(tag, {"xmlns": _NS} if ns else {})
    for key, value in fields.items():
        ET.SubElement(root, key).text = str(value)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


class FakeObjectStorage:
    bucket = "test-bucket"
    access_key = "test-access"
    secret_key = "test-secret"

    def __init__(self):
        self.checks_bytes = True
        self.down = False
        self.hang_s = 0
        self.bytes_per_s = 0
        self.refuse_keys = False
        self.full = False
        self.slow_down = False
        self.bucket_exists = True
        self.late_puts = False
        self.late_deletes = False
        self.cut_after = None
        self.requests = []
        self.objects = {}
        self._checksums = {}
        self._late = []
        self._lock = threading.RLock()
        self._server = None

    def __enter__(self):
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.fixture = self
        self.endpoint = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": .02}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def lose(self, key):
        with self._lock:
            self.objects.pop(key, None)
            self._checksums.pop(key, None)

    def damage(self, key):
        with self._lock:
            data = self.objects[key]
            if not data:
                raise ValueError("cannot flip a byte in an empty object")
            self.objects[key] = bytes([data[0] ^ 1]) + data[1:]

    def wipe(self):
        with self._lock:
            self.objects.clear()
            self._checksums.clear()

    def _put(self, key, data, sha):
        self.objects[key] = data
        self._checksums[key] = sha

    def deliver_late(self):
        with self._lock:
            for operation, key, data, sha in self._late:
                if operation == "PUT":
                    self._put(key, data, sha)
                else:
                    self.lose(key)
            self._late.clear()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    @property
    def fixture(self):
        return self.server.fixture

    def _drop(self):
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _reply(self, status, body=b"", *, headers=None, cut=None, rate=0):
        headers = dict(headers or {})
        headers.setdefault("Content-Length", str(len(body)))
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, str(value))
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            data = body if cut is None else body[:cut]
            if rate and data:
                # A small fixture, not a bandwidth simulator for arbitrary workloads.
                step = max(1, min(65536, int(rate / 20)))
                for i in range(0, len(data), step):
                    block = data[i:i + step]
                    time.sleep(len(block) / rate)
                    self.wfile.write(block)
            elif data:
                self.wfile.write(data)
            if cut is not None and cut < len(body):
                self._drop()
        except OSError:
            self.close_connection = True

    def _error(self, status, code):
        # HEAD has no XML body; boto3 reports its HTTP status in that case.
        self.close_connection = True
        self._reply(status, _xml("Error", {"Code": code, "Message": code}),
                    headers={"Content-Type": "application/xml", "Connection": "close"})

    def _route(self):
        parsed = urlsplit(self.path)
        bucket, _, key = parsed.path.lstrip("/").partition("/")
        key = unquote(key)
        f = self.fixture
        with f._lock:
            f.requests.append((self.command, key))
            down, delay, refused, exists, slow = f.down, f.hang_s, f.refuse_keys, f.bucket_exists, f.slow_down
        if down:
            self._drop()
            return None
        if delay:
            time.sleep(delay)
        # Deliberately no signature verification; accepts only the made-up fixture ID.
        match = re.search(r"\bCredential=([^/, ]+)/", self.headers.get("Authorization", ""))
        if match is None or match[1] != f.access_key:
            self._error(403, "InvalidAccessKeyId")
            return None
        if refused:
            self._error(403, "AccessDenied")
            return None
        if slow:
            self._error(503, "SlowDown")
            return None
        if not exists or bucket != f.bucket:
            self._error(404, "NoSuchBucket")
            return None
        return key, parse_qs(parsed.query, keep_blank_values=True)

    def _body(self):
        trailers = {}
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            data, trailers = _chunks(self.rfile)
        else:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError("negative length")
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError("incomplete body")
        if "aws-chunked" in self.headers.get("Content-Encoding", "").lower():
            decoded = self.headers.get("x-amz-decoded-content-length")
            # The AWS body may itself be the HTTP chunk stream or be wrapped in one.
            if decoded is None or len(data) != int(decoded):
                data, inner = _chunks(io.BytesIO(data))
                trailers.update(inner)
            if decoded is not None and len(data) != int(decoded):
                raise ValueError("wrong decoded length")
        return data, trailers

    def do_PUT(self):
        route = self._route()
        if route is None:
            return
        key, _ = route
        try:
            data, trailers = self._body()
        except (OSError, ValueError):
            self._error(400, "InvalidDigest")
            return
        f = self.fixture
        supplied = self.headers.get("x-amz-checksum-sha256") or trailers.get("x-amz-checksum-sha256")
        checksum = _sha(data)
        with f._lock:
            full, checks, late = f.full, f.checks_bytes, f.late_puts
            if not full and (not checks or supplied is None or supplied == checksum):
                if late:
                    f._late.append(("PUT", key, data, checksum if checks else None))
                else:
                    f._put(key, data, checksum if checks else None)
        if full:
            self._error(507, "QuotaExceeded")
        elif checks and supplied is not None and supplied != checksum:
            self._error(400, "InvalidDigest")
        elif late:
            self._drop()
        else:
            headers = {"ETag": '"' + hashlib.md5(data, usedforsecurity=False).hexdigest() + '"'}
            if checks:
                headers["x-amz-checksum-sha256"] = checksum
            self._reply(200, headers=headers)

    def do_HEAD(self):
        self._read()

    def do_GET(self):
        self._read()

    def _read(self):
        route = self._route()
        if route is None:
            return
        key, query = route
        f = self.fixture
        with f._lock:
            data = f.objects.get(key)
            sha = f._checksums.get(key) if f.checks_bytes else None
            cut, rate = f.cut_after, f.bytes_per_s
            keys = sorted((k, len(v)) for k, v in f.objects.items()
                          if k.startswith(query.get("prefix", [""])[0])) if "list-type" in query else []
        if not key and self.command == "HEAD":
            self._reply(200)
            return
        if not key and query.get("list-type") == ["2"]:
            root = ET.Element("ListBucketResult", {"xmlns": _NS})
            for name, value in {"Name": f.bucket, "Prefix": query.get("prefix", [""])[0],
                                "KeyCount": len(keys), "MaxKeys": 1000, "IsTruncated": "false"}.items():
                ET.SubElement(root, name).text = str(value)
            for name, size in keys:
                entry = ET.SubElement(root, "Contents")
                ET.SubElement(entry, "Key").text = name
                ET.SubElement(entry, "Size").text = str(size)
            self._reply(200, ET.tostring(root), headers={"Content-Type": "application/xml"})
            return
        if data is None:
            self._error(404, "NoSuchKey")
            return
        headers = {"Content-Type": "application/octet-stream", "Accept-Ranges": "bytes",
                   "ETag": '"' + hashlib.md5(data, usedforsecurity=False).hexdigest() + '"'}
        if sha is not None and self.headers.get("x-amz-checksum-mode") == "ENABLED":
            headers["x-amz-checksum-sha256"] = sha
        status = 200
        if self.headers.get("Range") and self.command == "GET":
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers["Range"])
            if not m or not any(m.groups()):
                self._error(416, "InvalidRange")
                return
            a, b = m.groups()
            start = int(a) if a else max(0, len(data) - int(b))
            end = min(int(b), len(data)-1) if a and b else len(data)-1
            if start > end:
                self._error(416, "InvalidRange")
                return
            headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
            headers.pop("x-amz-checksum-sha256", None)
            data, status = data[start:end+1], 206
        self._reply(status, data, headers=headers, cut=cut if self.command == "GET" else None, rate=rate)

    def do_DELETE(self):
        route = self._route()
        if route is None:
            return
        key, _ = route
        f = self.fixture
        with f._lock:
            late = f.late_deletes
            if late:
                f._late.append(("DELETE", key, None, None))
            else:
                f.lose(key)
        if late:
            self._drop()
        else:
            self._reply(204)

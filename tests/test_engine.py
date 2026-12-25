from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import random
import re
import threading

import pytest

from src.engine import DownloadEngine
from src.prober import probe_url

_PAYLOAD = random.Random(42).randbytes(1_500_000)
_PAYLOAD_SHA256 = hashlib.sha256(_PAYLOAD).hexdigest()
_ETAG = '"test-etag-42"'
_LAST_MODIFIED = "Wed, 21 Oct 2015 07:28:00 GMT"
_FILENAME = "sample.bin"
_RANGE_RE = re.compile(r"^bytes=(\d+)-(\d*)$")


@dataclass
class ServerConfig:
    mode: str = "normal_range"
    head_status: int = 405
    requests: list[tuple[str, str | None]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, method: str, range_header: str | None) -> None:
        with self.lock:
            self.requests.append((method, range_header))


def _make_handler(cfg: ServerConfig) -> type[BaseHTTPRequestHandler]:
    class TestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_common_headers(self) -> None:
            self.send_header("Content-Disposition", f'attachment; filename="{_FILENAME}"')
            self.send_header("ETag", _ETAG)
            self.send_header("Last-Modified", _LAST_MODIFIED)
            self.send_header("Content-Type", "application/octet-stream")

        def _write_body(self, data: bytes) -> None:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def do_HEAD(self) -> None:
            cfg.record("HEAD", self.headers.get("Range"))
            if cfg.mode == "head_blocked":
                self.send_response(cfg.head_status)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            self.send_response(200)
            self._send_common_headers()
            self.send_header("Content-Length", str(len(_PAYLOAD)))
            if cfg.mode in {"normal_range", "lying_head_200"}:
                self.send_header("Accept-Ranges", "bytes")
            else:
                self.send_header("Accept-Ranges", "none")
            self.end_headers()

        def do_GET(self) -> None:
            range_header = self.headers.get("Range")
            cfg.record("GET", range_header)

            if cfg.mode in {"no_range_200", "lying_head_200"} or not range_header:
                self.send_response(200)
                self._send_common_headers()
                self.send_header("Content-Length", str(len(_PAYLOAD)))
                self.end_headers()
                self._write_body(_PAYLOAD)
                return

            match = _RANGE_RE.match(range_header.strip())
            if not match:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(_PAYLOAD)}")
                self.end_headers()
                return

            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else len(_PAYLOAD) - 1
            if start >= len(_PAYLOAD) or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(_PAYLOAD)}")
                self.end_headers()
                return

            end = min(end, len(_PAYLOAD) - 1)
            chunk = _PAYLOAD[start : end + 1]
            self.send_response(206)
            self._send_common_headers()
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(_PAYLOAD)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self._write_body(chunk)

    return TestHandler


class LocalServer:
    def __init__(self, mode: str, head_status: int = 405) -> None:
        self.cfg = ServerConfig(mode=mode, head_status=head_status)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.cfg))
        self.httpd.daemon_threads = True
        host, port = self.httpd.server_address
        self.url = f"http://{host}:{port}/files/raw-name.dat"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> LocalServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5.0)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(65_536):
            digest.update(chunk)
    return digest.hexdigest()


@pytest.mark.asyncio
async def test_segmented_8_connections_sha256_and_no_part_left(tmp_path: Path) -> None:
    with LocalServer(mode="normal_range") as server:
        engine = DownloadEngine(connections=8)
        result = await engine.download(server.url, output_path=tmp_path)

        assert result.segmented is True
        assert result.connections_used == 8
        assert result.total_bytes == len(_PAYLOAD)
        assert result.output_path == tmp_path / _FILENAME
        assert result.output_path.exists()
        assert _sha256_file(result.output_path) == _PAYLOAD_SHA256
        assert list(tmp_path.glob("*.part")) == []

        range_gets = [
            rng for method, rng in server.cfg.requests if method == "GET" and rng is not None
        ]
        assert len(range_gets) == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("head_status", [405, 403, 501])
async def test_head_blocked_fallback_to_get_range_0_0(
    tmp_path: Path, head_status: int
) -> None:
    with LocalServer(mode="head_blocked", head_status=head_status) as server:
        probe = await probe_url(server.url)
        assert probe.accepts_ranges is True
        assert probe.total_size == len(_PAYLOAD)
        assert probe.filename == _FILENAME
        assert probe.etag == _ETAG
        assert probe.last_modified == _LAST_MODIFIED
        assert ("HEAD", None) in server.cfg.requests
        assert ("GET", "bytes=0-0") in server.cfg.requests

        server.cfg.requests.clear()
        engine = DownloadEngine(connections=8)
        result = await engine.download(server.url, output_path=tmp_path)

        assert result.segmented is True
        assert result.connections_used == 8
        assert ("GET", "bytes=0-0") in server.cfg.requests
        assert _sha256_file(result.output_path) == _PAYLOAD_SHA256
        assert list(tmp_path.glob("*.part")) == []


@pytest.mark.asyncio
async def test_non_range_http_200_single_stream_fallback(tmp_path: Path) -> None:
    with LocalServer(mode="no_range_200") as server:
        engine = DownloadEngine(connections=8)
        result = await engine.download(server.url, output_path=tmp_path)

        assert result.segmented is False
        assert result.connections_used == 1
        assert result.total_bytes == len(_PAYLOAD)
        assert result.output_path == tmp_path / _FILENAME
        assert _sha256_file(result.output_path) == _PAYLOAD_SHA256
        assert list(tmp_path.glob("*.part")) == []


@pytest.mark.asyncio
async def test_lying_head_http_200_single_stream_fallback(tmp_path: Path) -> None:
    with LocalServer(mode="lying_head_200") as server:
        engine = DownloadEngine(connections=8)
        result = await engine.download(server.url, output_path=tmp_path)

        assert result.segmented is False
        assert result.connections_used == 1
        assert result.total_bytes == len(_PAYLOAD)
        assert result.output_path == tmp_path / _FILENAME
        assert _sha256_file(result.output_path) == _PAYLOAD_SHA256
        assert list(tmp_path.glob("*.part")) == []

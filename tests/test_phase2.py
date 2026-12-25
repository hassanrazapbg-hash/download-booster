from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import socket
import threading
import time

import pytest

from src import cli
from src.engine import DownloadEngine, DownloadPaused
from src.storage import StateStore

_RANGE_RE = re.compile(r"^bytes=(\d+)-(\d+)$")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_payload(size: int, seed: int = 0) -> bytes:
    block = hashlib.sha256(f"seed-{seed}".encode()).digest()
    out = bytearray()
    counter = 0
    while len(out) < size:
        out.extend(hashlib.sha256(block + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:size])


@dataclass
class _ServerState:
    payload: bytes
    etag: str | None = '"v1"'
    last_modified: str | None = "Mon, 01 Jan 2024 00:00:00 GMT"
    chunk_size: int = 4096
    chunk_delay: float = 0.0
    delay_predicate: Callable[[int, int], float] | None = None
    on_range: Callable[[int, int], str | None] | None = None
    drop_once_for_start: dict[int, int] = field(default_factory=dict)
    dropped_starts: set[int] = field(default_factory=set)
    range_requests: list[tuple[int, int]] = field(default_factory=list)
    bytes_served: int = 0
    status_responses: list[tuple[int, int, int]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def reset_stats(self) -> None:
        with self.lock:
            self.range_requests.clear()
            self.bytes_served = 0
            self.status_responses.clear()


class _ControlledServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, state: _ServerState) -> None:
        self.state = state
        super().__init__(("127.0.0.1", 0), _ControlledHandler)


class _ControlledHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _common_headers(self) -> None:
        state: _ServerState = self.server.state  # type: ignore[attr-defined]
        self.send_header("Accept-Ranges", "bytes")
        if state.etag is not None:
            self.send_header("ETag", state.etag)
        if state.last_modified is not None:
            self.send_header("Last-Modified", state.last_modified)
        self.send_header("Content-Type", "application/octet-stream")

    def do_HEAD(self) -> None:
        state: _ServerState = self.server.state  # type: ignore[attr-defined]
        with state.lock:
            total = len(state.payload)
        self.send_response(200)
        self._common_headers()
        self.send_header("Content-Length", str(total))
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self) -> None:
        state: _ServerState = self.server.state  # type: ignore[attr-defined]
        range_header = self.headers.get("Range")
        with state.lock:
            payload = state.payload
        total = len(payload)

        if not range_header:
            self.send_response(200)
            self._common_headers()
            self.send_header("Content-Length", str(total))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            with state.lock:
                state.bytes_served += total
            return

        match = _RANGE_RE.match(range_header.strip())
        if not match:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return

        start = int(match.group(1))
        end = min(int(match.group(2)), total - 1)
        if start >= total or start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return

        with state.lock:
            state.range_requests.append((start, end))

        if state.on_range is not None:
            action = state.on_range(start, end)
            if action == "503":
                with state.lock:
                    state.status_responses.append((503, start, end))
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return

        drop_after: int | None = None
        with state.lock:
            if start in state.drop_once_for_start and start not in state.dropped_starts:
                drop_after = state.drop_once_for_start[start]
                state.dropped_starts.add(start)

        length = end - start + 1
        with state.lock:
            state.status_responses.append((206, start, end))
        self.send_response(206)
        self._common_headers()
        self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("Content-Length", str(length))
        self.send_header("Connection", "close")
        self.end_headers()

        pos = start
        sent = 0
        try:
            while pos <= end:
                if drop_after is not None and sent >= drop_after:
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    self.connection.close()
                    return

                chunk_len = min(state.chunk_size, end - pos + 1)
                if drop_after is not None:
                    chunk_len = min(chunk_len, drop_after - sent)
                chunk = payload[pos : pos + chunk_len]
                self.wfile.write(chunk)
                self.wfile.flush()
                pos += chunk_len
                sent += chunk_len
                with state.lock:
                    state.bytes_served += chunk_len

                delay = state.chunk_delay
                if state.delay_predicate is not None:
                    delay = state.delay_predicate(start, end)
                if delay > 0:
                    time.sleep(delay)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return


@pytest.fixture
def make_server():
    servers: list[_ControlledServer] = []
    threads: list[threading.Thread] = []

    def _create(state: _ServerState) -> str:
        srv = _ControlledServer(state)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        servers.append(srv)
        threads.append(thread)
        host, port = srv.server_address
        return f"http://{host}:{port}/file.bin"

    try:
        yield _create
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()
        for thread in threads:
            thread.join(timeout=2.0)


def test_pause_and_resume(tmp_path: Path, make_server) -> None:
    payload = _make_payload(512 * 1024, seed=1)
    state = _ServerState(payload=payload, chunk_size=4096, chunk_delay=0.01)
    url = make_server(state)
    db_path = tmp_path / "state.db"
    dest = tmp_path / "paused.bin"
    part = tmp_path / "paused.bin.part"

    engine = DownloadEngine(
        connections=4,
        chunk_size=4096,
        db_path=db_path,
        checkpoint_interval=0.0,
    )
    pause_event = asyncio.Event()

    def on_progress(info) -> None:
        if info.downloaded_bytes >= 64 * 1024:
            pause_event.set()

    with pytest.raises(DownloadPaused) as exc_info:
        asyncio.run(
            engine.download(
                url,
                output_path=dest,
                on_progress=on_progress,
                pause_event=pause_event,
            )
        )

    download_id = exc_info.value.download_id
    assert download_id is not None
    assert part.exists()
    assert not dest.exists()

    with StateStore(db_path) as store:
        rec = store.get_download(download_id)
        assert rec is not None
        assert rec.status == "paused"
        saved_segments = store.get_segments(download_id)
        saved_total = sum(seg.current_offset - seg.start_byte for seg in saved_segments)
        assert 0 < saved_total < len(payload)
        expected_resume_starts = {
            seg.current_offset for seg in saved_segments if seg.current_offset <= seg.end_byte
        }

    state.chunk_delay = 0.0
    state.reset_stats()

    result = asyncio.run(engine.resume(download_id))
    assert result.restarted is False
    assert result.status == "completed"
    assert dest.exists()
    assert not part.exists()
    assert _sha256(dest.read_bytes()) == _sha256(payload)

    resumed_starts = {start for start, _ in state.range_requests}
    assert expected_resume_starts.issubset(resumed_starts)

    with StateStore(db_path) as store:
        rec = store.get_download(download_id)
        assert rec is not None
        assert rec.status == "completed"


def test_crash_recovery_resumes_from_saved_offsets(tmp_path: Path, make_server) -> None:
    total = 256 * 1024
    seg_size = total // 4  # 64 KB
    payload = _make_payload(total, seed=2)
    state = _ServerState(payload=payload, chunk_size=4096)
    url = make_server(state)
    db_path = tmp_path / "crash.db"
    dest = tmp_path / "recovered.bin"
    part = tmp_path / "recovered.bin.part"

    # Simulate partial .part left behind by a crash:
    # seg 0: half done (32 KB), seg 1: complete (64 KB), seg 2: half done (32 KB), seg 3: empty (0)
    buf = bytearray(total)
    buf[0 : 32 * 1024] = payload[0 : 32 * 1024]
    buf[seg_size : seg_size * 2] = payload[seg_size : seg_size * 2]
    buf[seg_size * 2 : seg_size * 2 + 32 * 1024] = payload[
        seg_size * 2 : seg_size * 2 + 32 * 1024
    ]
    part.write_bytes(buf)

    with StateStore(db_path) as store:
        rec = store.create_download(
            url=url,
            dest_path=dest,
            temp_path=part,
            total_size=total,
            etag=state.etag,
            last_modified=state.last_modified,
            status="downloading",
        )
        download_id = rec.id
        segs = store.create_segments(
            download_id,
            [
                (0, seg_size - 1),
                (seg_size, seg_size * 2 - 1),
                (seg_size * 2, seg_size * 3 - 1),
                (seg_size * 3, total - 1),
            ],
            status="downloading",
        )
        store.checkpoint_segments(
            [
                (segs[0].id, 32 * 1024, "downloading"),
                (segs[1].id, seg_size * 2, "completed"),
                (segs[2].id, seg_size * 2 + 32 * 1024, "downloading"),
                (segs[3].id, seg_size * 3, "pending"),
            ],
            download_id=download_id,
        )

    engine = DownloadEngine(
        connections=4,
        chunk_size=4096,
        db_path=db_path,
        enable_dynamic_splitting=False,
    )
    result = asyncio.run(engine.resume(download_id))

    assert result.restarted is False
    assert dest.exists()
    assert not part.exists()
    assert _sha256(dest.read_bytes()) == _sha256(payload)

    requested_starts = {start for start, _ in state.range_requests}
    assert 0 not in requested_starts
    assert seg_size not in requested_starts
    assert {32 * 1024, seg_size * 2 + 32 * 1024, seg_size * 3}.issubset(requested_starts)
    assert state.bytes_served == 128 * 1024


def test_remote_etag_change_triggers_safe_restart(tmp_path: Path, make_server) -> None:
    size = 256 * 1024
    payload_v1 = _make_payload(size, seed=10)
    payload_v2 = _make_payload(size, seed=20)
    assert payload_v1 != payload_v2

    state = _ServerState(payload=payload_v1, etag='"etag-v1"', chunk_size=4096, chunk_delay=0.02)
    url = make_server(state)
    db_path = tmp_path / "etag.db"
    dest = tmp_path / "etag.bin"
    part = tmp_path / "etag.bin.part"

    engine = DownloadEngine(
        connections=4,
        chunk_size=4096,
        db_path=db_path,
        checkpoint_interval=0.0,
    )
    pause_event = asyncio.Event()

    def on_progress(info) -> None:
        if info.downloaded_bytes >= 32 * 1024:
            pause_event.set()

    with pytest.raises(DownloadPaused) as exc_info:
        asyncio.run(
            engine.download(
                url,
                output_path=dest,
                on_progress=on_progress,
                pause_event=pause_event,
            )
        )

    download_id = exc_info.value.download_id
    assert download_id is not None
    assert part.exists()

    # Replace remote payload with same size but new ETag.
    with state.lock:
        state.payload = payload_v2
        state.etag = '"etag-v2"'
        state.chunk_delay = 0.0
    state.reset_stats()

    result = asyncio.run(engine.resume(download_id))
    assert result.restarted is True
    assert dest.exists()
    assert not part.exists()
    assert _sha256(dest.read_bytes()) == _sha256(payload_v2)

    with StateStore(db_path) as store:
        rec = store.get_download(download_id)
        assert rec is not None
        assert rec.etag == '"etag-v2"'
        assert rec.status == "completed"


def test_per_segment_retry_on_503_and_connection_drop(tmp_path: Path, make_server) -> None:
    size = 128 * 1024
    payload = _make_payload(size, seed=3)
    fail_counts = {0: 0}
    lock = threading.Lock()

    def on_range(start: int, end: int) -> str | None:
        if start == 0:
            with lock:
                if fail_counts[0] < 2:
                    fail_counts[0] += 1
                    return "503"
        return None

    state = _ServerState(
        payload=payload,
        chunk_size=4096,
        on_range=on_range,
        drop_once_for_start={65536: 16384},
    )
    url = make_server(state)
    db_path = tmp_path / "retry.db"
    dest = tmp_path / "retried.bin"
    part = tmp_path / "retried.bin.part"

    engine = DownloadEngine(
        connections=4,
        chunk_size=4096,
        db_path=db_path,
        max_retries=3,
        retry_backoff_base=0.01,
        enable_dynamic_splitting=False,
    )
    result = asyncio.run(engine.download(url, output_path=dest))

    assert dest.exists()
    assert not part.exists()
    assert _sha256(dest.read_bytes()) == _sha256(payload)
    assert result.status == "completed"

    num_503 = sum(1 for status, start, _ in state.status_responses if status == 503 and start == 0)
    assert num_503 == 2
    assert 65536 in state.dropped_starts
    # Verify retry resumed from 65536 + 16384 = 81920 instead of re-fetching from 65536.
    assert any(start == 81920 for start, _ in state.range_requests)


def test_dynamic_segment_splitting(tmp_path: Path, make_server) -> None:
    size = 256 * 1024
    half = size // 2
    payload = _make_payload(size, seed=4)

    def delay_predicate(start: int, end: int) -> float:
        # Throttle only the original second segment so worker 0 finishes early and splits it.
        return 0.015 if start == half else 0.0

    state = _ServerState(
        payload=payload,
        chunk_size=4096,
        delay_predicate=delay_predicate,
    )
    url = make_server(state)
    db_path = tmp_path / "split.db"
    dest = tmp_path / "split.bin"
    part = tmp_path / "split.bin.part"

    engine = DownloadEngine(
        connections=2,
        chunk_size=4096,
        db_path=db_path,
        min_split_size=16 * 1024,
        enable_dynamic_splitting=True,
    )
    result = asyncio.run(engine.download(url, output_path=dest))

    assert result.splits_performed >= 1
    assert result.download_id is not None
    assert dest.exists()
    assert not part.exists()
    assert _sha256(dest.read_bytes()) == _sha256(payload)

    with StateStore(db_path) as store:
        segments = store.get_segments(result.download_id)
        assert len(segments) >= 3
        expected_start = 0
        for seg in segments:
            assert seg.start_byte == expected_start
            assert seg.end_byte >= seg.start_byte
            assert seg.status == "completed"
            assert seg.current_offset == seg.end_byte + 1
            expected_start = seg.end_byte + 1
        assert expected_start == size


def test_cli_resume_with_custom_db(tmp_path: Path, make_server) -> None:
    payload = _make_payload(256 * 1024, seed=5)
    state = _ServerState(payload=payload, chunk_size=4096, chunk_delay=0.02)
    url = make_server(state)
    db_path = tmp_path / "cli_state.db"
    dest = tmp_path / "cli_file.bin"
    part = tmp_path / "cli_file.bin.part"

    engine = DownloadEngine(
        connections=4,
        chunk_size=4096,
        db_path=db_path,
        checkpoint_interval=0.0,
    )
    pause_event = asyncio.Event()

    def on_progress(info) -> None:
        if info.downloaded_bytes >= 32 * 1024:
            pause_event.set()

    with pytest.raises(DownloadPaused) as exc_info:
        asyncio.run(
            engine.download(
                url,
                output_path=dest,
                on_progress=on_progress,
                pause_event=pause_event,
            )
        )

    download_id = exc_info.value.download_id
    assert download_id is not None
    assert part.exists()
    assert not dest.exists()

    state.chunk_delay = 0.0
    exit_code = cli.main(["--resume", download_id, "--db", str(db_path)])
    assert exit_code == 0
    assert dest.exists()
    assert not part.exists()
    assert _sha256(dest.read_bytes()) == _sha256(payload)

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import urlsplit

import pytest

from src.categorizer import (
    DEFAULT_CATEGORY,
    categorize_filename,
    resolve_duplicate_path,
)
from src.queue_manager import QueueManager
from src.storage import StateStore
from src.throttle import BandwidthLimiter


@dataclass
class _ServedFile:
    data: bytes
    etag: str = '"v1"'
    content_disposition: str | None = None
    chunk_delay: float = 0.0
    stream_chunk_size: int = 16_384


class _LocalTestServer:
    def __init__(self, files: dict[str, _ServedFile]) -> None:
        self.files = files

        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def _resolve(self) -> _ServedFile | None:
                path = urlsplit(self.path).path
                return server_ref.files.get(path)

            def _write_common_headers(self, item: _ServedFile, length: int) -> None:
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", item.etag)
                self.send_header("Content-Length", str(length))
                self.send_header("Content-Type", "application/octet-stream")
                if item.content_disposition is not None:
                    self.send_header("Content-Disposition", item.content_disposition)

            def do_HEAD(self) -> None:  # noqa: N802
                item = self._resolve()
                if item is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self._write_common_headers(item, len(item.data))
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                item = self._resolve()
                if item is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                data = item.data
                total = len(data)
                range_header = self.headers.get("Range")
                if range_header and range_header.startswith("bytes="):
                    spec = range_header[6:].strip()
                    start_str, end_str = spec.split("-", 1)
                    start = int(start_str) if start_str else 0
                    end = int(end_str) if end_str else total - 1
                    end = min(end, total - 1)
                    if start > end or start >= total:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    payload = data[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self._write_common_headers(item, len(payload))
                    self.end_headers()
                else:
                    payload = data
                    self.send_response(200)
                    self._write_common_headers(item, len(payload))
                    self.end_headers()

                try:
                    pos = 0
                    step = item.stream_chunk_size
                    while pos < len(payload):
                        if item.chunk_delay > 0:
                            time.sleep(item.chunk_delay)
                        chunk = payload[pos : pos + step]
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        pos += len(chunk)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
                    return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5.0)


def _make_payload(seed: int, size: int) -> bytes:
    block = hashlib.sha256(f"seed-{seed}".encode()).digest()
    repeats = (size + len(block) - 1) // len(block)
    return (block * repeats)[:size]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_concurrency_cap_and_priority(tmp_path: Path) -> None:
    size = 64 * 1024
    payloads = {
        "/f1.bin": _make_payload(1, size),
        "/f2.bin": _make_payload(2, size),
        "/f3.bin": _make_payload(3, size),
        "/f4.bin": _make_payload(4, size),
    }
    server = _LocalTestServer(
        {
            name: _ServedFile(data=data, chunk_delay=0.025, stream_chunk_size=16_384)
            for name, data in payloads.items()
        }
    )
    server.start()
    try:
        async def _run() -> None:
            active_now = 0
            peak_active = 0
            started_order: list[str] = []
            id_to_name: dict[str, str] = {}

            def on_status(dl_id: str, status: str) -> None:
                nonlocal active_now, peak_active
                if status == "downloading":
                    active_now += 1
                    peak_active = max(peak_active, active_now)
                    started_order.append(id_to_name[dl_id])
                elif status in {"completed", "paused", "failed", "cancelled"}:
                    active_now = max(0, active_now - 1)

            db_path = tmp_path / "state.db"
            async with QueueManager(
                tmp_path / "downloads",
                db_path=db_path,
                max_concurrent=2,
                connections=2,
                on_status_change=on_status,
            ) as qm:
                r1 = qm.enqueue(f"{server.base_url}/f1.bin", priority=5, auto_start=False)
                r2 = qm.enqueue(f"{server.base_url}/f2.bin", priority=5, auto_start=False)
                r3 = qm.enqueue(f"{server.base_url}/f3.bin", priority=1, auto_start=False)
                r4 = qm.enqueue(f"{server.base_url}/f4.bin", priority=10, auto_start=False)
                id_to_name[r1.id] = "f1.bin"
                id_to_name[r2.id] = "f2.bin"
                id_to_name[r3.id] = "f3.bin"
                id_to_name[r4.id] = "f4.bin"

                results = await qm.wait_all(timeout=15.0)

                assert peak_active == 2
                assert started_order == ["f4.bin", "f1.bin", "f2.bin", "f3.bin"]
                assert len(results) == 4
                for rec, url_path in (
                    (r1, "/f1.bin"),
                    (r2, "/f2.bin"),
                    (r3, "/f3.bin"),
                    (r4, "/f4.bin"),
                ):
                    saved = qm.get_download(rec.id)
                    assert saved is not None and saved.status == "completed"
                    out_path = results[rec.id].output_path
                    assert out_path.exists()
                    assert _sha256_file(out_path) == _sha256_bytes(payloads[url_path])

        asyncio.run(_run())
    finally:
        server.stop()


def test_queue_reprioritize_pause_resume_cancel(tmp_path: Path) -> None:
    size = 96 * 1024
    payloads = {
        "/a.bin": _make_payload(10, size),
        "/b.bin": _make_payload(11, size),
        "/c.bin": _make_payload(12, size),
    }
    server = _LocalTestServer(
        {
            name: _ServedFile(data=data, chunk_delay=0.05, stream_chunk_size=16_384)
            for name, data in payloads.items()
        }
    )
    server.start()
    try:
        async def _run() -> None:
            started_order: list[str] = []
            id_to_name: dict[str, str] = {}

            def on_status(dl_id: str, status: str) -> None:
                if status == "downloading":
                    started_order.append(id_to_name[dl_id])

            async with QueueManager(
                tmp_path / "downloads",
                db_path=tmp_path / "queue.db",
                max_concurrent=1,
                connections=1,
                on_status_change=on_status,
            ) as qm:
                ra = qm.enqueue(f"{server.base_url}/a.bin", priority=5, auto_start=False)
                rb = qm.enqueue(f"{server.base_url}/b.bin", priority=2, auto_start=False)
                rc = qm.enqueue(f"{server.base_url}/c.bin", priority=1, auto_start=False)
                id_to_name[ra.id] = "a.bin"
                id_to_name[rb.id] = "b.bin"
                id_to_name[rc.id] = "c.bin"

                # Reprioritize c.bin above b.bin before slots open.
                qm.reprioritize(rc.id, 9)
                await qm.start()
                await asyncio.sleep(0.08)

                paused_ids = await qm.pause_all()
                assert rc.id in paused_ids
                assert qm.active_count == 0
                assert qm.get_download(rc.id).status == "paused"  # type: ignore[union-attr]

                # Delete b.bin and verify record + temp file removal.
                deleted = await qm.delete(rb.id, delete_files=True)
                assert deleted is True
                assert qm.get_download(rb.id) is None
                assert not Path(rb.temp_path).exists()

                # Resume remaining downloads and confirm completion.
                await qm.resume(rc.id)
                await qm.resume(ra.id)
                results = await qm.wait_all(timeout=15.0)
                assert started_order[0] == "c.bin"
                assert _sha256_file(results[rc.id].output_path) == _sha256_bytes(payloads["/c.bin"])
                assert _sha256_file(results[ra.id].output_path) == _sha256_bytes(payloads["/a.bin"])

        asyncio.run(_run())
    finally:
        server.stop()


def test_per_download_throttling_accuracy(tmp_path: Path) -> None:
    size = 200 * 1024
    target_bps = 160 * 1024
    payload = _make_payload(20, size)
    server = _LocalTestServer({"/throttled.bin": _ServedFile(data=payload)})
    server.start()
    try:
        async def _run() -> None:
            async with QueueManager(
                tmp_path / "downloads",
                db_path=tmp_path / "throttle.db",
                max_concurrent=1,
                connections=4,
            ) as qm:
                rec = qm.enqueue(
                    f"{server.base_url}/throttled.bin",
                    speed_limit_bps=target_bps,
                    auto_start=False,
                )
                start = time.monotonic()
                results = await qm.wait_all(timeout=15.0)
                elapsed = time.monotonic() - start
                actual_bps = size / elapsed

                assert 0.65 * target_bps <= actual_bps <= 1.25 * target_bps, (
                    f"Per-download rate {actual_bps:.0f} B/s outside tolerance of {target_bps} B/s "
                    f"(elapsed={elapsed:.3f}s)"
                )
                assert _sha256_file(results[rec.id].output_path) == _sha256_bytes(payload)

        asyncio.run(_run())
    finally:
        server.stop()


def test_global_throttling_accuracy(tmp_path: Path) -> None:
    size = 160 * 1024
    total_size = size * 2
    target_bps = 240 * 1024
    p1 = _make_payload(30, size)
    p2 = _make_payload(31, size)
    server = _LocalTestServer(
        {
            "/g1.bin": _ServedFile(data=p1),
            "/g2.bin": _ServedFile(data=p2),
        }
    )
    server.start()
    try:
        async def _run() -> None:
            async with QueueManager(
                tmp_path / "downloads",
                db_path=tmp_path / "global_throttle.db",
                max_concurrent=2,
                global_speed_limit_bps=target_bps,
                connections=4,
            ) as qm:
                r1 = qm.enqueue(f"{server.base_url}/g1.bin", auto_start=False)
                r2 = qm.enqueue(f"{server.base_url}/g2.bin", auto_start=False)
                start = time.monotonic()
                results = await qm.wait_all(timeout=15.0)
                elapsed = time.monotonic() - start
                actual_bps = total_size / elapsed

                assert 0.65 * target_bps <= actual_bps <= 1.25 * target_bps, (
                    f"Global rate {actual_bps:.0f} B/s outside tolerance of {target_bps} B/s "
                    f"(elapsed={elapsed:.3f}s)"
                )
                assert _sha256_file(results[r1.id].output_path) == _sha256_bytes(p1)
                assert _sha256_file(results[r2.id].output_path) == _sha256_bytes(p2)

        asyncio.run(_run())
    finally:
        server.stop()


def test_live_speed_limit_update(tmp_path: Path) -> None:
    async def _run() -> None:
        limiter = BandwidthLimiter(10_000)
        start = time.monotonic()
        task = asyncio.create_task(limiter.acquire(20_000))
        await asyncio.sleep(0.15)
        limiter.set_limit(None)
        await task
        elapsed = time.monotonic() - start
        assert elapsed < 0.6, f"Expected immediate wakeup after unlimiting, got {elapsed:.3f}s"

        with QueueManager(tmp_path / "downloads", db_path=tmp_path / "live.db") as qm:
            qm.set_global_speed_limit(50_000)
            assert qm.global_limiter.rate_bps == 50_000
            qm.set_global_speed_limit(0)
            assert qm.global_limiter.rate_bps is None

            rec = qm.enqueue("http://127.0.0.1:9/sample.bin", speed_limit_bps=25_000)
            assert qm.get_download(rec.id).speed_limit_bps == 25_000  # type: ignore[union-attr]
            qm.set_download_speed_limit(rec.id, 100_000)
            assert qm.get_download(rec.id).speed_limit_bps == 100_000  # type: ignore[union-attr]
            qm.set_download_speed_limit(rec.id, 0)
            assert qm.get_download(rec.id).speed_limit_bps is None  # type: ignore[union-attr]

    asyncio.run(_run())


def test_auto_categorization_and_duplicate_naming(tmp_path: Path) -> None:
    assert categorize_filename("archive.zip") == "Compressed"
    assert categorize_filename("backup.tar.gz") == "Compressed"
    assert categorize_filename("report.PDF") == "Documents"
    assert categorize_filename("track.mp3") == "Music"
    assert categorize_filename("setup.exe") == "Programs"
    assert categorize_filename("movie.mp4") == "Video"
    assert categorize_filename("blob.xyz") == DEFAULT_CATEGORY
    assert categorize_filename("README") == DEFAULT_CATEGORY

    files = {
        "/archive.zip": _ServedFile(data=_make_payload(40, 8192)),
        "/report.pdf": _ServedFile(data=_make_payload(41, 8192)),
        "/song.mp3": _ServedFile(data=_make_payload(42, 8192)),
        "/installer.exe": _ServedFile(data=_make_payload(43, 8192)),
        "/clip.mp4": _ServedFile(data=_make_payload(44, 8192)),
        "/misc.xyz": _ServedFile(data=_make_payload(45, 8192)),
    }
    expected_categories = {
        "/archive.zip": "Compressed",
        "/report.pdf": "Documents",
        "/song.mp3": "Music",
        "/installer.exe": "Programs",
        "/clip.mp4": "Video",
        "/misc.xyz": "General",
    }

    server = _LocalTestServer(files)
    server.start()
    try:
        async def _run() -> None:
            download_root = tmp_path / "downloads"
            async with QueueManager(
                download_root,
                db_path=tmp_path / "cat.db",
                max_concurrent=2,
            ) as qm:
                records = {
                    path: qm.enqueue(f"{server.base_url}{path}", auto_start=False)
                    for path in files
                }
                dup1 = qm.enqueue(f"{server.base_url}/report.pdf", auto_start=False)
                dup2 = qm.enqueue(f"{server.base_url}/report.pdf", auto_start=False)

                results = await qm.wait_all(timeout=15.0)

                for path, rec in records.items():
                    cat = expected_categories[path]
                    out_path = results[rec.id].output_path
                    assert out_path.parent == download_root / cat
                    assert qm.get_download(rec.id).category == cat  # type: ignore[union-attr]
                    assert _sha256_file(out_path) == _sha256_bytes(files[path].data)

                doc_names = sorted(p.name for p in (download_root / "Documents").iterdir())
                assert doc_names == ["report (1).pdf", "report (2).pdf", "report.pdf"]
                assert _sha256_file(results[dup1.id].output_path) == _sha256_bytes(
                    files["/report.pdf"].data
                )
                assert _sha256_file(results[dup2.id].output_path) == _sha256_bytes(
                    files["/report.pdf"].data
                )

            # Custom conflict resolver hook
            existing = download_root / "Documents" / "report.pdf"
            custom = resolve_duplicate_path(
                existing,
                conflict_resolver=lambda p: p.with_name(f"custom_{p.name}"),
            )
            assert custom == existing.with_name("custom_report.pdf")

        asyncio.run(_run())
    finally:
        server.stop()


def test_storage_idempotent_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE downloads (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                dest_path TEXT NOT NULL,
                temp_path TEXT NOT NULL,
                total_size INTEGER,
                etag TEXT,
                last_modified TEXT,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO downloads (
                id, url, dest_path, temp_path, total_size,
                etag, last_modified, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy123456",
                "http://example.com/old.bin",
                str(tmp_path / "old.bin"),
                str(tmp_path / "old.bin.part"),
                1024,
                '"old"',
                None,
                "paused",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    with StateStore(db_path) as store:
        rec = store.get_download("legacy123456")
        assert rec is not None
        assert rec.priority == 0
        assert rec.category == "General"
        assert rec.speed_limit_bps is None

    # Re-opening must remain idempotent.
    with StateStore(db_path) as store:
        rec = store.get_download("legacy123456")
        assert rec is not None
        assert rec.priority == 0
        assert rec.category == "General"
        assert rec.speed_limit_bps is None

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from src import media_engine, queue_manager
from src.media_engine import MediaError, merge_media_streams, resolve_media_streams
from src.queue_manager import QueueManager

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class _RangeMediaServer:
    """Offline HTTP server supporting HEAD/GET, Range requests, ETags, and byte accounting."""

    def __init__(self, assets: dict[str, tuple[bytes, str]], *, slow_paths: set[str] | None = None) -> None:
        self.assets = assets
        self.slow_paths = slow_paths or set()
        self.lock = threading.Lock()
        self.bytes_served: dict[str, int] = {path: 0 for path in assets}
        self.range_requests: dict[str, list[str | None]] = {path: [] for path in assets}

        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _resolve(self) -> tuple[str, bytes, str] | None:
                path = self.path.split("?", 1)[0]
                item = parent.assets.get(path)
                if item is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return None
                return path, item[0], item[1]

            def do_HEAD(self) -> None:  # noqa: N802
                resolved = self._resolve()
                if resolved is None:
                    return
                _path, data, etag = resolved
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("ETag", etag)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                resolved = self._resolve()
                if resolved is None:
                    return
                path, data, etag = resolved
                total = len(data)
                range_hdr = self.headers.get("Range")
                with parent.lock:
                    parent.range_requests[path].append(range_hdr)

                start = 0
                end = total - 1
                status = 200
                if range_hdr:
                    match = _RANGE_RE.match(range_hdr.strip())
                    if not match:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    raw_start, raw_end = match.group(1), match.group(2)
                    if raw_start == "" and raw_end:
                        suffix = int(raw_end)
                        start = max(0, total - suffix)
                    else:
                        start = int(raw_start) if raw_start else 0
                        end = int(raw_end) if raw_end else total - 1
                    end = min(end, total - 1)
                    if start > end or start >= total:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    status = 206

                payload = data[start : end + 1]
                self.send_response(status)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", etag)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.end_headers()

                chunk_size = 32_768 if path in parent.slow_paths else 131_072
                offset = 0
                while offset < len(payload):
                    piece = payload[offset : offset + chunk_size]
                    try:
                        self.wfile.write(piece)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                    with parent.lock:
                        parent.bytes_served[path] += len(piece)
                    offset += len(piece)
                    if path in parent.slow_paths:
                        time.sleep(0.03)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> _RangeMediaServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def test_resolve_media_streams_direct_pinned_and_hls(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_opts: list[dict[str, Any]] = []

    class FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = dict(opts)
            seen_opts.append(self.opts)

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            assert download is False
            fmt = self.opts.get("format")
            if fmt == "999+888":
                raise RuntimeError("Pinned format unavailable")
            if "hls" in url:
                return {
                    "title": "HLS Stream",
                    "requested_formats": [
                        {
                            "format_id": "hls-1080",
                            "url": "https://cdn.example.com/master.m3u8",
                            "protocol": "m3u8_native",
                            "ext": "mp4",
                            "vcodec": "avc1",
                            "acodec": "mp4a",
                        }
                    ],
                }
            if "dash" in url:
                return {
                    "title": "DASH Stream",
                    "requested_formats": [
                        {
                            "format_id": "dash-1080",
                            "url": "https://cdn.example.com/manifest.mpd",
                            "protocol": "http_dash_segments",
                            "ext": "mp4",
                            "vcodec": "avc1",
                            "acodec": "none",
                        }
                    ],
                }
            return {
                "title": "Direct Video",
                "http_headers": {"User-Agent": "TestUA"},
                "requested_formats": [
                    {
                        "format_id": "137",
                        "url": "https://cdn.example.com/video.mp4",
                        "protocol": "https",
                        "ext": "mp4",
                        "filesize": 123456,
                        "vcodec": "avc1.640028",
                        "acodec": "none",
                    },
                    {
                        "format_id": "140",
                        "url": "https://cdn.example.com/audio.m4a",
                        "protocol": "https",
                        "ext": "m4a",
                        "filesize": 34567,
                        "vcodec": "none",
                        "acodec": "mp4a.40.2",
                    },
                ],
            }

    fake_yt_dlp = type("FakeYtDlpModule", (), {"YoutubeDL": FakeYDL})
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_yt_dlp)

    # 1. Direct HTTPS video+audio + YouTube cookie stripping + remote_components.
    res = resolve_media_streams(
        "https://www.youtube.com/watch?v=abc123",
        "bestvideo[height<=1080]+bestaudio",
        mode="video",
        headers={
            "Cookie": "secret=1",
            "User-Agent": "CustomUA",
            "Referer": "https://www.youtube.com/",
            "X-Evil": "drop-me",
        },
        pinned_format_ids=["137", "140"],
    )
    assert res["title"] == "Direct Video"
    assert res["is_direct"] is True
    assert [s["role"] for s in res["streams"]] == ["video", "audio"]
    assert [s["format_id"] for s in res["streams"]] == ["137", "140"]
    assert seen_opts[0]["format"] == "137+140"
    assert seen_opts[0]["remote_components"] == ["ejs:github"]
    assert "Cookie" not in (seen_opts[0].get("http_headers") or {})
    assert "X-Evil" not in (seen_opts[0].get("http_headers") or {})
    assert seen_opts[0]["http_headers"]["User-Agent"] == "CustomUA"

    # 2. Pinned IDs unavailable -> falls back to format_selector.
    seen_opts.clear()
    res_fallback = resolve_media_streams(
        "https://example.com/video",
        "bestvideo[height<=720]+bestaudio",
        pinned_format_ids=["999", "888"],
    )
    assert res_fallback["is_direct"] is True
    assert seen_opts[0]["format"] == "999+888"
    assert seen_opts[1]["format"] == "bestvideo[height<=720]+bestaudio/best"

    # 3. HLS m3u8_native and DASH -> is_direct=False.
    hls = resolve_media_streams("https://example.com/hls", "best")
    assert hls["is_direct"] is False
    dash = resolve_media_streams("https://example.com/dash", "best")
    assert dash["is_direct"] is False


def test_merge_media_streams_copy_retry_and_audio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def _make_fake_run(results: list[int]):
        idx = {"i": 0}

        def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            calls.append((list(cmd), dict(kwargs)))
            code = results[idx["i"]]
            idx["i"] += 1
            if code == 0:
                Path(cmd[-1]).write_bytes(b"merged-data")
            return subprocess.CompletedProcess(cmd, code, stdout=b"", stderr=b"err" if code else b"")

        return fake_run

    v_file = tmp_path / "v.mp4"
    a_file = tmp_path / "a.webm"
    v_file.write_bytes(b"video")
    a_file.write_bytes(b"audio")
    out_mp4 = tmp_path / "out.mp4"

    # Fast -c copy succeeds.
    monkeypatch.setattr(media_engine.subprocess, "run", _make_fake_run([0]))
    result = merge_media_streams(v_file, a_file, out_mp4, mode="video", ffmpeg_path="ffmpeg")
    assert result == out_mp4
    assert out_mp4.read_bytes() == b"merged-data"
    assert "-c" in calls[0][0] and "copy" in calls[0][0]
    assert "-movflags" in calls[0][0] and "+faststart" in calls[0][0]
    if sys.platform == "win32":
        assert calls[0][1].get("creationflags") == getattr(subprocess, "CREATE_NO_WINDOW", 0)

    # -c copy fails -> retries with -c:v copy -c:a aac -b:a 192k.
    calls.clear()
    out_retry = tmp_path / "out_retry.mp4"
    monkeypatch.setattr(media_engine.subprocess, "run", _make_fake_run([1, 0]))
    result = merge_media_streams(v_file, a_file, out_retry, mode="video", ffmpeg_path="ffmpeg")
    assert result == out_retry
    assert len(calls) == 2
    assert "-c:v" in calls[1][0] and "copy" in calls[1][0]
    assert "-c:a" in calls[1][0] and "aac" in calls[1][0]
    assert "-b:a" in calls[1][0] and "192k" in calls[1][0]

    # Single MP4 video stream moves directly without invoking ffmpeg.
    calls.clear()
    single_v = tmp_path / "single.mp4"
    single_v.write_bytes(b"single-mp4")
    single_out = tmp_path / "single_out.mp4"
    result = merge_media_streams(single_v, None, single_out, mode="video", ffmpeg_path="ffmpeg")
    assert result == single_out
    assert single_out.read_bytes() == b"single-mp4"
    assert not calls

    # Audio mode with ffmpeg -> MP3 libmp3lame.
    calls.clear()
    audio_in = tmp_path / "track.m4a"
    audio_in.write_bytes(b"raw-audio")
    audio_out = tmp_path / "track.mp3"
    monkeypatch.setattr(media_engine.subprocess, "run", _make_fake_run([0]))
    result = merge_media_streams(None, audio_in, audio_out, mode="audio", ffmpeg_path="ffmpeg")
    assert result == audio_out
    assert "-vn" in calls[0][0]
    assert "libmp3lame" in calls[0][0]
    assert "-qscale:a" in calls[0][0] and "2" in calls[0][0]

    # Audio mode without ffmpeg -> moves stream directly.
    monkeypatch.setattr(media_engine, "resolve_ffmpeg_path", lambda: None)
    audio_in2 = tmp_path / "track2.m4a"
    audio_in2.write_bytes(b"raw-m4a")
    audio_out2 = tmp_path / "track2.m4a"
    result = merge_media_streams(None, audio_in2, audio_out2, mode="audio", ffmpeg_path=None)
    assert result == audio_out2
    assert audio_out2.read_bytes() == b"raw-m4a"

    # Both ffmpeg calls fail -> raises MediaError.
    monkeypatch.setattr(media_engine.subprocess, "run", _make_fake_run([1, 1]))
    with pytest.raises(MediaError):
        merge_media_streams(v_file, a_file, tmp_path / "fail.mp4", mode="video", ffmpeg_path="ffmpeg")


def test_segmented_media_pause_resume_with_url_rotation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video_bytes = bytes((i % 251) for i in range(2 * 1024 * 1024))  # 2 MiB
    audio_bytes = bytes(((i * 7) % 251) for i in range(512 * 1024))  # 512 KiB

    server = _RangeMediaServer(
        {
            "/v1/video.mp4": (video_bytes, '"etag-v1"'),
            "/v2/video.mp4": (video_bytes, '"etag-v2"'),
            "/v1/audio.m4a": (audio_bytes, '"etag-a1"'),
            "/v2/audio.m4a": (audio_bytes, '"etag-a2"'),
        },
        slow_paths={"/v1/video.mp4"},
    ).start()

    try:
        version_state = {"version": "v1"}
        pinned_calls: list[list[str] | None] = []
        merged_inputs: dict[str, bytes] = {}

        def fake_resolve(
            url: str,
            format_selector: str,
            mode: str = "video",
            headers: dict[str, str] | None = None,
            pinned_format_ids: list[str] | None = None,
            timeout: float = 20.0,
        ) -> dict[str, Any]:
            pinned_calls.append(pinned_format_ids)
            ver = version_state["version"]
            return {
                "title": "Sample Clip",
                "is_direct": True,
                "streams": [
                    {
                        "role": "video",
                        "format_id": "137",
                        "url": f"{server.base_url}/{ver}/video.mp4",
                        "ext": "mp4",
                        "filesize": len(video_bytes),
                        "http_headers": {},
                        "vcodec": "avc1",
                        "acodec": "none",
                    },
                    {
                        "role": "audio",
                        "format_id": "140",
                        "url": f"{server.base_url}/{ver}/audio.m4a",
                        "ext": "m4a",
                        "filesize": len(audio_bytes),
                        "http_headers": {},
                        "vcodec": "none",
                        "acodec": "mp4a",
                    },
                ],
            }

        def fake_merge(
            video_path: Path | None,
            audio_path: Path | None,
            output_path: Path,
            mode: str = "video",
            ffmpeg_path: str | None = None,
        ) -> Path:
            assert video_path is not None and video_path.exists()
            assert audio_path is not None and audio_path.exists()
            merged_inputs["video"] = video_path.read_bytes()
            merged_inputs["audio"] = audio_path.read_bytes()
            output_path.write_bytes(b"MUXED:" + merged_inputs["video"][:16] + merged_inputs["audio"][:16])
            return output_path

        monkeypatch.setattr(queue_manager, "resolve_media_streams", fake_resolve)
        monkeypatch.setattr(queue_manager, "merge_media_streams", fake_merge)

        async def scenario() -> None:
            pause_ready = asyncio.Event()

            def on_progress(_dl_id: str, info: Any) -> None:
                if info.downloaded_bytes >= 256_000 and not pause_ready.is_set():
                    pause_ready.set()

            with QueueManager(
                tmp_path / "downloads",
                db_path=tmp_path / "state.db",
                connections=4,
                checkpoint_interval=0.05,
                enable_dynamic_splitting=False,
                on_progress=on_progress,
            ) as qm:
                rec = qm.enqueue_media(
                    "https://example.com/watch?v=1",
                    "bestvideo[height<=1080]+bestaudio",
                    mode="video",
                    quality_label="1080p",
                    title="Sample Clip",
                    save_dir=tmp_path / "downloads",
                    auto_start=True,
                )

                await asyncio.wait_for(pause_ready.wait(), timeout=10.0)
                live_segs = qm.store.get_segments(rec.id)
                assert len(live_segs) > 1

                await qm.pause(rec.id)

                paused_rec = qm.get_download(rec.id)
                assert paused_rec is not None
                assert paused_rec.status == "paused"
                opts = paused_rec.media_options or {}
                assert opts.get("pinned_format_ids") == ["137", "140"]
                assert opts.get("video_total_bytes") == len(video_bytes)
                assert opts.get("stage") == "paused"
                assert opts.get("video_temp_path")

                video_part = Path(f"{opts['video_temp_path']}.part")
                assert video_part.exists()

                paused_segs = qm.store.get_segments(rec.id)
                assert len(paused_segs) > 1
                saved_downloaded = sum(
                    max(0, min(s.current_offset, s.end_byte + 1) - s.start_byte)
                    for s in paused_segs
                )
                assert 0 < saved_downloaded < len(video_bytes)

                # Rotate URL & ETag to simulate YouTube signed URL rotation.
                version_state["version"] = "v2"
                await qm.resume(rec.id)
                result = await qm.wait_for(rec.id, timeout=15.0)

                assert result is not None
                assert result.status == "completed"
                assert result.output_path.exists()
                assert pinned_calls[0] is None
                assert pinned_calls[1] == ["137", "140"]

                # Proves true resume: v2 served strictly fewer bytes than full video size,
                # and requested ranges match only the remaining bytes.
                with server.lock:
                    v2_served = server.bytes_served["/v2/video.mp4"]
                    v2_ranges = list(server.range_requests["/v2/video.mp4"])
                assert 0 < v2_served < len(video_bytes)
                assert v2_served == len(video_bytes) - saved_downloaded
                assert all(r is not None and not r.startswith("bytes=0-") for r in v2_ranges)

                # Merged inputs match exact original bytes.
                assert merged_inputs["video"] == video_bytes
                assert merged_inputs["audio"] == audio_bytes

                # Temp files & segment rows cleaned up after successful merge.
                leftovers = [
                    p.name
                    for p in result.output_path.parent.iterdir()
                    if p.name.startswith(f".db_tmp_{rec.id}_") or p.name.endswith(".part")
                ]
                assert leftovers == []
                assert qm.store.get_segments(rec.id) == []

        asyncio.run(scenario())
    finally:
        server.stop()


def test_media_pause_then_cancel_and_delete_cleans_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video_bytes = bytes((i % 251) for i in range(2 * 1024 * 1024))
    server = _RangeMediaServer(
        {"/v1/video.mp4": (video_bytes, '"etag-c1"')},
        slow_paths={"/v1/video.mp4"},
    ).start()

    try:
        def fake_resolve(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "title": "Cancel Me",
                "is_direct": True,
                "streams": [
                    {
                        "role": "video",
                        "format_id": "22",
                        "url": f"{server.base_url}/v1/video.mp4",
                        "ext": "mp4",
                        "filesize": len(video_bytes),
                        "http_headers": {},
                        "vcodec": "avc1",
                        "acodec": "mp4a",
                    }
                ],
            }

        monkeypatch.setattr(queue_manager, "resolve_media_streams", fake_resolve)

        async def scenario() -> None:
            pause_ready = asyncio.Event()

            def on_progress(_dl_id: str, info: Any) -> None:
                if info.downloaded_bytes >= 128_000 and not pause_ready.is_set():
                    pause_ready.set()

            with QueueManager(
                tmp_path / "dl",
                db_path=tmp_path / "state.db",
                connections=4,
                checkpoint_interval=0.05,
                on_progress=on_progress,
            ) as qm:
                rec1 = qm.enqueue_media(
                    "https://example.com/c1",
                    "best",
                    title="Cancel Me",
                    save_dir=tmp_path / "dl",
                    auto_start=True,
                )
                await asyncio.wait_for(pause_ready.wait(), timeout=10.0)
                await qm.pause(rec1.id)

                dest_dir = Path(qm.get_download(rec1.id).dest_path).parent  # type: ignore[union-attr]
                assert any(p.name.startswith(f".db_tmp_{rec1.id}_") for p in dest_dir.iterdir())

                await qm.cancel(rec1.id, delete_files=True, remove_record=False)
                after_cancel = qm.get_download(rec1.id)
                assert after_cancel is not None
                assert after_cancel.status == "cancelled"
                assert not any(p.name.startswith(f".db_tmp_{rec1.id}_") for p in dest_dir.iterdir())
                assert qm.store.get_segments(rec1.id) == []

                # Also verify delete() removes record and cleans temp files.
                pause_ready.clear()
                rec2 = qm.enqueue_media(
                    "https://example.com/c2",
                    "best",
                    title="Delete Me",
                    save_dir=tmp_path / "dl",
                    auto_start=True,
                )
                await asyncio.wait_for(pause_ready.wait(), timeout=10.0)
                await qm.pause(rec2.id)
                assert any(p.name.startswith(f".db_tmp_{rec2.id}_") for p in dest_dir.iterdir())

                await qm.delete(rec2.id, delete_files=True)
                assert qm.get_download(rec2.id) is None
                assert not any(p.name.startswith(f".db_tmp_{rec2.id}_") for p in dest_dir.iterdir())

        asyncio.run(scenario())
    finally:
        server.stop()


def test_nondirect_hls_fallback_uses_resume_stem_and_continuedl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_download_opts: list[dict[str, Any]] = []

    class FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = dict(opts)

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            if not download:
                return {
                    "title": "HLS Episode",
                    "requested_formats": [
                        {
                            "format_id": "hls-720",
                            "url": "https://cdn.example.com/index.m3u8",
                            "protocol": "m3u8_native",
                            "ext": "mp4",
                            "vcodec": "avc1",
                            "acodec": "mp4a",
                        }
                    ],
                }
            captured_download_opts.append(dict(self.opts))
            outtmpl = str(self.opts["outtmpl"])
            out_file = Path(outtmpl.replace("%(ext)s", "mp4"))
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(b"hls-payload")
            return {
                "title": "HLS Episode",
                "ext": "mp4",
                "filepath": str(out_file),
                "requested_downloads": [{"filepath": str(out_file)}],
            }

        def prepare_filename(self, info: dict[str, Any]) -> str:
            return str(info.get("filepath") or "")

    fake_yt_dlp = type("FakeYtDlpModule", (), {"YoutubeDL": FakeYDL})
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_yt_dlp)

    async def scenario() -> None:
        with QueueManager(
            tmp_path / "dl",
            db_path=tmp_path / "state.db",
        ) as qm:
            rec = qm.enqueue_media(
                "https://example.com/hls-video",
                "best",
                mode="video",
                title="HLS Episode",
                save_dir=tmp_path / "dl",
                auto_start=True,
            )
            result = await qm.wait_for(rec.id, timeout=10.0)
            assert result is not None
            assert result.status == "completed"
            assert result.output_path.exists()
            assert result.output_path.read_bytes() == b"hls-payload"
            assert not result.output_path.name.startswith(f".db_tmp_{rec.id}_")

            assert len(captured_download_opts) == 1
            dl_opts = captured_download_opts[0]
            assert dl_opts["continuedl"] is True
            assert dl_opts["nopart"] is False
            assert dl_opts["overwrites"] is False
            assert f".db_tmp_{rec.id}_fallback" in str(dl_opts["outtmpl"])

            stored = qm.get_download(rec.id)
            assert stored is not None
            assert stored.status == "completed"
            assert (stored.media_options or {}).get("fallback_stem") == f".db_tmp_{rec.id}_fallback"

    asyncio.run(scenario())

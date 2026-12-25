from __future__ import annotations

import asyncio
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any

import httpx
import pytest
import yt_dlp

from src import media_engine
from src.local_api import LocalApiServer
from src.media_engine import (
    MediaCancelled,
    MediaError,
    download_media,
    probe_media,
    resolve_ffmpeg_path,
    resolve_js_runtimes,
    sanitize_media_filename,
)
from src.queue_manager import QueueManager
from src.storage import StateStore


class _FakeYoutubeDL:
    def __init__(self, opts: dict[str, Any], info: dict[str, Any] | None = None, *, error: Exception | None = None, on_download: Any = None) -> None:
        self.opts = opts
        self._info = info or {}
        self._error = error
        self._on_download = on_download

    def __enter__(self) -> _FakeYoutubeDL:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        if download and self._on_download is not None:
            return self._on_download(self.opts, url)
        return self._info

    def prepare_filename(self, info: dict[str, Any]) -> str:
        ext = info.get("ext", "mp4")
        title = sanitize_media_filename(str(info.get("title") or "media"))
        outtmpl = str(self.opts.get("outtmpl", ""))
        base = Path(outtmpl).parent if outtmpl else Path(".")
        return str(base / f"{title}.{ext}")


def _sample_probe_info() -> dict[str, Any]:
    return {
        "title": "Sample Demo Video",
        "duration": 185,
        "thumbnail": "https://example.com/thumb.jpg",
        "uploader": "Example Channel",
        "webpage_url": "https://example.com/watch?v=abc",
        "formats": [
            {"format_id": "v2160", "height": 2160, "vcodec": "vp9", "acodec": "none", "filesize": 500_000_000},
            {"format_id": "v1080a", "height": 1080, "vcodec": "avc1", "acodec": "none", "filesize": 120_000_000},
            {"format_id": "v1080b", "height": 1080, "vcodec": "avc1", "acodec": "mp4a", "filesize": 130_000_000},
            {"format_id": "v720", "height": 720, "vcodec": "avc1", "acodec": "mp4a", "filesize": 70_000_000},
            {"format_id": "v720dup", "height": 720, "vcodec": "vp9", "acodec": "none", "filesize": 60_000_000},
            {"format_id": "v480", "height": 480, "vcodec": "avc1", "acodec": "mp4a", "filesize": 35_000_000},
            {"format_id": "v360", "height": 360, "vcodec": "avc1", "acodec": "mp4a", "filesize_approx": 18_000_000},
            {"format_id": "a128", "height": None, "vcodec": "none", "acodec": "mp4a", "filesize": 3_000_000},
            {"format_id": "a160", "height": None, "vcodec": "none", "acodec": "opus", "filesize": 4_500_000},
        ],
    }


def test_resolve_ffmpeg_path_real_and_fallbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    resolved = resolve_ffmpeg_path()
    assert resolved is not None
    assert Path(resolved).is_file()

    # Check frozen / _MEIPASS precedence.
    meipass_dir = tmp_path / "meipass"
    meipass_dir.mkdir()
    fake_meipass_ffmpeg = meipass_dir / "ffmpeg.exe"
    fake_meipass_ffmpeg.write_bytes(b"fake")
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert resolve_ffmpeg_path() == str(fake_meipass_ffmpeg)

    # Check shutil.which fallback when not frozen and no _MEIPASS.
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(media_engine.shutil, "which", lambda name: r"C:\tools\ffmpeg.exe")
    assert resolve_ffmpeg_path() == r"C:\tools\ffmpeg.exe"


def test_probe_media_deduplicates_and_sorts_with_and_without_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_opts: dict[str, Any] = {}
    info = _sample_probe_info()

    def _factory(opts: dict[str, Any]) -> _FakeYoutubeDL:
        captured_opts.update(opts)
        return _FakeYoutubeDL(opts, info)

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _factory)
    monkeypatch.setattr(media_engine, "resolve_ffmpeg_path", lambda: r"C:\bin\ffmpeg.exe")

    result = probe_media("https://example.com/watch?v=abc", headers={"Referer": "https://example.com"}, timeout=12.0)

    assert captured_opts["quiet"] is True
    assert captured_opts["no_warnings"] is True
    assert captured_opts["noplaylist"] is True
    assert captured_opts["socket_timeout"] == 12.0
    assert captured_opts["http_headers"] == {"Referer": "https://example.com"}

    assert result["title"] == "Sample Demo Video"
    assert result["duration"] == 185
    assert result["uploader"] == "Example Channel"
    assert result["ffmpeg_available"] is True

    formats = result["formats"]
    video_formats = [f for f in formats if f["mode"] == "video"]
    audio_formats = [f for f in formats if f["mode"] == "audio"]

    assert [f["height"] for f in video_formats] == [2160, 1080, 720, 480, 360]
    assert [f["label"] for f in video_formats] == ["2160p (4K)", "1080p", "720p", "480p", "360p"]
    assert video_formats[0]["format_selector"] == "bestvideo[height<=2160]+bestaudio/best[height<=2160]"
    assert video_formats[0]["ext"] == "mp4"
    assert video_formats[0]["filesize_approx"] == 504_500_000

    assert len(audio_formats) == 1
    assert audio_formats[0]["label"] == "Audio Only (MP3)"
    assert audio_formats[0]["format_selector"] == "bestaudio/best"
    assert audio_formats[0]["ext"] == "mp3"
    assert audio_formats[0]["filesize_approx"] == 4_500_000

    # Without ffmpeg: progressive selector and M4A audio fallback.
    monkeypatch.setattr(media_engine, "resolve_ffmpeg_path", lambda: None)
    no_ff = probe_media("https://example.com/watch?v=abc")
    assert no_ff["ffmpeg_available"] is False
    v1080 = next(f for f in no_ff["formats"] if f["height"] == 1080)
    assert v1080["format_selector"] == "best[height<=1080]/best"
    assert v1080["filesize_approx"] == 130_000_000
    audio_no_ff = next(f for f in no_ff["formats"] if f["mode"] == "audio")
    assert audio_no_ff["ext"] == "m4a"
    assert audio_no_ff["label"] == "Audio Only (M4A)"


def test_download_media_sanitizes_and_avoids_collisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sanitize_media_filename('CON') == "CON_"
    assert sanitize_media_filename('My: Bad* Video?  Name..') == "My_ Bad_ Video_ Name"

    # Pre-create file to verify duplicate avoidance.
    (tmp_path / "Demo.mp4").write_bytes(b"existing")

    seen_opts: dict[str, Any] = {}

    def _on_download(opts: dict[str, Any], _url: str) -> dict[str, Any]:
        seen_opts.update(opts)
        stem = opts["outtmpl"].removesuffix(".%(ext)s")
        target = Path(f"{stem}.mp4")
        target.write_bytes(b"video-bytes-1234")
        for hook in opts["progress_hooks"]:
            hook({"status": "downloading", "downloaded_bytes": 8, "total_bytes": 16, "speed": 100.0, "eta": 1.0})
            hook({"status": "finished", "downloaded_bytes": 16, "total_bytes": 16, "speed": 0.0, "eta": 0.0})
        return {"title": "Demo", "ext": "mp4", "filepath": str(target)}

    monkeypatch.setattr(yt_dlp, "YoutubeDL", lambda opts: _FakeYoutubeDL(opts, on_download=_on_download))
    monkeypatch.setattr(media_engine, "resolve_ffmpeg_path", lambda: r"C:\bin\ffmpeg.exe")

    progress_events: list[tuple[int, int | None, float, float | None, str]] = []
    out = download_media(
        "https://example.com/v",
        tmp_path,
        "bestvideo[height<=720]+bestaudio/best[height<=720]",
        mode="video",
        title="Demo",
        progress_cb=lambda d, t, s, e, st: progress_events.append((d, t, s, e, st)),
    )

    assert out == tmp_path / "Demo (1).mp4"
    assert out.read_bytes() == b"video-bytes-1234"
    assert seen_opts["concurrent_fragment_downloads"] == 8
    assert seen_opts["merge_output_format"] == "mp4"
    assert seen_opts["ffmpeg_location"] == r"C:\bin\ffmpeg.exe"
    assert progress_events[-1][4] == "Completed"


def test_storage_migration_media_options_json_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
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
            id, url, dest_path, temp_path, total_size, etag, last_modified,
            status, created_at, updated_at
        ) VALUES ('old1', 'https://example.com/a.zip', 'a.zip', 'a.zip.part', 100, NULL, NULL,
                  'completed', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')
        """
    )
    conn.commit()
    conn.close()

    # Open twice to confirm idempotency.
    with StateStore(db_path) as store:
        cols = {row["name"] for row in store._conn.execute("PRAGMA table_info(downloads)").fetchall()}
        assert "media_options_json" in cols
        old = store.get_download("old1")
        assert old is not None
        assert old.media_options_json == ""
        assert old.is_media is False

    with StateStore(db_path) as store2:
        old2 = store2.get_download("old1")
        assert old2 is not None
        assert old2.media_options_json == ""
        rec = store2.create_download(
            url="https://example.com/video",
            dest_path=tmp_path / "Video" / "v.mp4",
            temp_path=tmp_path / "Video" / "v.mp4.part",
            total_size=None,
            status="queued",
            category="Video",
            media_options={"is_media": True, "mode": "video", "format_selector": "best"},
        )
        fetched = store2.get_download(rec.id)
        assert fetched is not None
        assert fetched.is_media is True
        assert fetched.media_options == {"is_media": True, "mode": "video", "format_selector": "best"}


@pytest.mark.asyncio
async def test_queue_manager_enqueue_media_complete_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    progress_seen: list[str] = []
    statuses: list[tuple[str, str]] = []

    def _fake_download(
        url: str,
        dest_dir: str | Path,
        format_selector: str,
        mode: str = "video",
        title: str | None = None,
        headers: dict[str, str] | None = None,
        progress_cb: Any = None,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        if "cancel-me" in url:
            for _ in range(100):
                if cancel_event is not None and cancel_event.is_set():
                    raise MediaCancelled("cancelled")
                time.sleep(0.01)
            raise AssertionError("cancel_event was never set")

        ext = "mp3" if mode == "audio" else "mp4"
        out = Path(dest_dir) / f"{title or 'media'}.{ext}"
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = b"0123456789" * 10
        out.write_bytes(payload)
        if progress_cb is not None:
            progress_cb(50, 100, 500.0, 0.1, "Downloading")
            progress_cb(len(payload), len(payload), 0.0, 0.0, "Completed")
        return out

    monkeypatch.setattr("src.queue_manager.download_media", _fake_download)

    async with QueueManager(
        tmp_path / "dl",
        db_path=tmp_path / "queue.db",
        max_concurrent=2,
        on_progress=lambda did, info: progress_seen.append(did),
        on_status_change=lambda did, st: statuses.append((did, st)),
    ) as qm:
        video_rec = qm.enqueue_media(
            "https://example.com/watch?v=1",
            "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
            mode="video",
            quality_label="1080p",
            title="Cool Clip",
        )
        audio_rec = qm.enqueue_media(
            "https://example.com/watch?v=2",
            "bestaudio/best",
            mode="audio",
            quality_label="Audio Only (MP3)",
            title="Cool Song",
        )

        assert video_rec.category == "Video"
        assert video_rec.is_media is True
        assert audio_rec.category == "Music"
        assert audio_rec.is_media is True

        qm.dispatch()
        await qm.wait_all(timeout=5.0)

        done_video = qm.get_download(video_rec.id)
        done_audio = qm.get_download(audio_rec.id)
        assert done_video is not None and done_video.status == "completed"
        assert Path(done_video.dest_path) == tmp_path / "dl" / "Video" / "Cool Clip.mp4"
        assert done_video.total_size == 100

        assert done_audio is not None and done_audio.status == "completed"
        assert Path(done_audio.dest_path) == tmp_path / "dl" / "Music" / "Cool Song.mp3"
        assert done_audio.total_size == 100
        assert video_rec.id in progress_seen
        assert qm.get_media_progress(video_rec.id) is not None

        # Cancel an in-flight media download cleanly.
        cancel_rec = qm.enqueue_media(
            "https://example.com/cancel-me",
            "best",
            mode="video",
            title="Will Cancel",
            auto_start=True,
        )
        await asyncio.sleep(0.05)
        assert await qm.cancel(cancel_rec.id) is True
        cancelled = qm.get_download(cancel_rec.id)
        assert cancelled is not None and cancelled.status == "cancelled"
        assert qm.active_count == 0
        assert (cancel_rec.id, "cancelled") in statuses


def test_local_api_media_endpoints_auth_and_responses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "secret-bearer-token"
    with QueueManager(tmp_path / "dl", db_path=tmp_path / "api.db") as qm:
        def _fake_probe(url: str, headers: dict[str, str] | None = None, timeout: float = 15.0) -> dict[str, Any]:
            if "fail" in url:
                raise MediaError("upstream error")
            return {
                "title": "API Video",
                "duration": 42,
                "thumbnail": "https://example.com/t.jpg",
                "uploader": "Tester",
                "webpage_url": url,
                "ffmpeg_available": True,
                "formats": [
                    {
                        "format_selector": "bestvideo[height<=720]+bestaudio/best[height<=720]",
                        "mode": "video",
                        "ext": "mp4",
                        "height": 720,
                        "filesize_approx": 1024,
                        "label": "720p",
                    }
                ],
            }

        monkeypatch.setattr("src.local_api.probe_media", _fake_probe)

        with LocalApiServer(port=0, token=token, queue_manager=qm) as server:
            base = f"http://{server.host}:{server.port}"
            with httpx.Client(timeout=5.0) as client:
                # Missing Bearer token -> 401
                assert client.post(f"{base}/api/media/probe", json={"url": "https://example.com/v"}).status_code == 401
                assert client.post(f"{base}/api/media/download", json={"url": "https://example.com/v", "format_selector": "best"}).status_code == 401

                # Invalid Bearer token -> 401
                bad_headers = {"Authorization": "Bearer wrong-token"}
                assert client.post(f"{base}/api/media/probe", headers=bad_headers, json={"url": "https://example.com/v"}).status_code == 401

                auth_headers = {"Authorization": f"Bearer {token}"}

                # Invalid URL -> 400
                r_bad = client.post(f"{base}/api/media/probe", headers=auth_headers, json={"url": "ftp://example.com/v"})
                assert r_bad.status_code == 400
                assert r_bad.json()["ok"] is False

                # Probe failure -> 502
                r_fail = client.post(f"{base}/api/media/probe", headers=auth_headers, json={"url": "https://example.com/fail"})
                assert r_fail.status_code == 502
                assert r_fail.json()["ok"] is False

                # Valid probe -> 200
                r_probe = client.post(f"{base}/api/media/probe", headers=auth_headers, json={"url": "https://example.com/ok"})
                assert r_probe.status_code == 200
                body = r_probe.json()
                assert body["ok"] is True
                assert body["title"] == "API Video"
                assert body["duration"] == 42
                assert len(body["formats"]) == 1

                # Download missing format_selector -> 400
                r_dl_bad = client.post(f"{base}/api/media/download", headers=auth_headers, json={"url": "https://example.com/ok"})
                assert r_dl_bad.status_code == 400
                assert r_dl_bad.json()["ok"] is False

                # Valid download -> 202
                r_dl = client.post(
                    f"{base}/api/media/download",
                    headers=auth_headers,
                    json={
                        "url": "https://example.com/ok",
                        "format_selector": "bestvideo[height<=720]+bestaudio/best[height<=720]",
                        "mode": "video",
                        "quality_label": "720p",
                        "title": "API Video",
                    },
                )
                assert r_dl.status_code == 202
                dl_body = r_dl.json()
                assert dl_body["ok"] is True
                rec = qm.get_download(dl_body["download_id"])
                assert rec is not None
                assert rec.category == "Video"
                assert rec.is_media is True


def test_resolve_js_runtimes_precedence_and_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meipass_dir = tmp_path / "meipass"
    meipass_dir.mkdir()
    fake_deno = meipass_dir / "deno.exe"
    fake_deno.write_bytes(b"deno")
    fake_qjs = meipass_dir / "qjs.exe"
    fake_qjs.write_bytes(b"qjs")

    monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(media_engine.shutil, "which", lambda name: None)
    monkeypatch.setattr(media_engine, "_COMMON_WINDOWS_NODE", tmp_path / "missing_node.exe")

    runtimes = resolve_js_runtimes()
    assert list(runtimes.keys()) == ["deno", "quickjs"]
    assert runtimes["deno"] == {"path": str(fake_deno)}
    assert runtimes["quickjs"] == {"path": str(fake_qjs)}

    # shutil.which fallback for node and qjs (mapped to 'quickjs').
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    which_map = {"node": r"C:\tools\node.exe", "qjs": r"C:\tools\qjs.exe"}
    monkeypatch.setattr(media_engine.shutil, "which", lambda name: which_map.get(name))
    runtimes_which = resolve_js_runtimes()
    assert list(runtimes_which.keys()) == ["node", "quickjs"]
    assert runtimes_which["node"] == {"path": r"C:\tools\node.exe"}
    assert runtimes_which["quickjs"] == {"path": r"C:\tools\qjs.exe"}

    # Common Windows node.exe fallback when shutil.which returns None.
    fake_common_node = tmp_path / "node.exe"
    fake_common_node.write_bytes(b"node")
    monkeypatch.setattr(media_engine.shutil, "which", lambda name: None)
    monkeypatch.setattr(media_engine, "_COMMON_WINDOWS_NODE", fake_common_node)
    runtimes_win = resolve_js_runtimes()
    assert runtimes_win == {"node": {"path": str(fake_common_node)}}


def test_probe_and_download_youtube_ejs_options_and_cookie_strip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_runtimes = {"node": {"path": r"C:\Program Files\nodejs\node.exe"}}
    monkeypatch.setattr(media_engine, "resolve_js_runtimes", lambda: fake_runtimes)
    monkeypatch.setattr(media_engine, "resolve_ffmpeg_path", lambda: r"C:\bin\ffmpeg.exe")

    captured_opts: list[dict[str, Any]] = []
    yt_info = {
        "title": "YT Test Video",
        "duration": 120,
        "formats": [
            {"format_id": "sb0", "ext": "mhtml", "protocol": "mhtml", "format_note": "storyboard", "vcodec": "images", "acodec": "none", "height": 90},
            {"format_id": "drm1", "ext": "mp4", "has_drm": True, "vcodec": "avc1", "acodec": "none", "height": 2160},
            {"format_id": "137", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "height": 1080, "filesize": 50_000_000},
            {"format_id": "18", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "height": 360, "filesize": 10_000_000},
            {"format_id": "251", "ext": "webm", "vcodec": "none", "acodec": "opus", "height": None, "filesize": 2_000_000},
        ],
    }

    def _probe_factory(opts: dict[str, Any]) -> _FakeYoutubeDL:
        captured_opts.append(dict(opts))
        return _FakeYoutubeDL(opts, yt_info)

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _probe_factory)

    res = probe_media(
        "https://www.youtube.com/watch?v=2_ZiNP7i7s4",
        headers={
            "Cookie": "SID=secret",
            "User-Agent": "TestAgent/1.0",
            "Referer": "https://www.youtube.com/",
            "X-Custom": "drop-me",
        },
    )
    opts = captured_opts[-1]
    assert opts["js_runtimes"] == fake_runtimes
    assert opts["remote_components"] == ["ejs:github"]
    assert opts["ignore_no_formats_error"] is True
    assert opts["format"] is None
    assert "Cookie" not in opts["http_headers"]
    assert "X-Custom" not in opts["http_headers"]
    assert opts["http_headers"] == {
        "User-Agent": "TestAgent/1.0",
        "Referer": "https://www.youtube.com/",
    }
    assert [f["label"] for f in res["formats"]] == ["1080p", "360p", "Audio Only (MP3)"]

    # youtu.be with only Cookie omits http_headers entirely.
    probe_media("https://youtu.be/2_ZiNP7i7s4", headers={"Cookie": "SID=secret"})
    assert "http_headers" not in captured_opts[-1]

    # download_media passes js_runtimes, remote_components, strips Cookie, and adds /best fallback.
    dl_opts: dict[str, Any] = {}

    def _on_download(opts: dict[str, Any], _url: str) -> dict[str, Any]:
        dl_opts.update(opts)
        stem = opts["outtmpl"].removesuffix(".%(ext)s")
        target = Path(f"{stem}.mp4")
        target.write_bytes(b"yt-bytes")
        return {"title": "YT Test Video", "ext": "mp4", "filepath": str(target)}

    monkeypatch.setattr(yt_dlp, "YoutubeDL", lambda opts: _FakeYoutubeDL(opts, on_download=_on_download))
    download_media(
        "https://www.youtube.com/watch?v=2_ZiNP7i7s4",
        tmp_path,
        "bestvideo[height<=720]+bestaudio/best[height<=720]",
        mode="video",
        title="YT Test Video",
        headers={"Cookie": "SID=secret", "User-Agent": "TestAgent/1.0"},
    )
    assert dl_opts["js_runtimes"] == fake_runtimes
    assert dl_opts["remote_components"] == ["ejs:github"]
    assert dl_opts["format"] == "bestvideo[height<=720]+bestaudio/best[height<=720]/best"
    assert dl_opts["http_headers"] == {"User-Agent": "TestAgent/1.0"}

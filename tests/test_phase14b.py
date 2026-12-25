from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
from typing import Any

import httpx
from PySide6.QtWidgets import QApplication
import pytest

from src import media_engine, queue_manager
from src.gui.bridge import AsyncDownloadBridge
from src.gui.dialogs import AddUrlDialog
from src.gui.main_window import MainWindow
from src.settings import AppSettings, SettingsManager

ROOT = Path(__file__).resolve().parents[1]
EXT_DIR = ROOT / "extension"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _wait_until(app: QApplication, predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    app.processEvents()
    return bool(predicate())


def _sample_probe_result(title: str = "Sample Video") -> dict[str, Any]:
    return {
        "title": title,
        "duration": 120,
        "thumbnail": None,
        "uploader": "Test Channel",
        "webpage_url": "https://example.com/watch?v=abc123",
        "ffmpeg_available": True,
        "formats": [
            {
                "format_selector": "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
                "mode": "video",
                "ext": "mp4",
                "height": 1080,
                "filesize_approx": 45 * 1024 * 1024,
                "label": "1080p MP4",
            },
            {
                "format_selector": "bestvideo[height<=720]+bestaudio/best[height<=720]",
                "mode": "video",
                "ext": "mp4",
                "height": 720,
                "filesize_approx": 25 * 1024 * 1024,
                "label": "720p MP4",
            },
            {
                "format_selector": "bestaudio/best",
                "mode": "audio",
                "ext": "mp3",
                "height": None,
                "filesize_approx": 4 * 1024 * 1024,
                "label": "Audio Only (MP3)",
            },
        ],
    }


def test_extension_manifest_and_assets_wiring() -> None:
    manifest_path = EXT_DIR / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    content_scripts = manifest.get("content_scripts")
    assert isinstance(content_scripts, list) and len(content_scripts) == 1
    entry = content_scripts[0]
    assert entry["matches"] == ["http://*/*", "https://*/*"]
    assert entry["js"] == ["content.js"]
    assert entry["css"] == ["content.css"]
    assert entry["run_at"] == "document_idle"
    assert entry["all_frames"] is False

    content_js = (EXT_DIR / "content.js").read_text(encoding="utf-8")
    content_css = (EXT_DIR / "content.css").read_text(encoding="utf-8")
    background_js = (EXT_DIR / "background.js").read_text(encoding="utf-8")
    popup_js = (EXT_DIR / "popup.js").read_text(encoding="utf-8")
    popup_html = (EXT_DIR / "popup.html").read_text(encoding="utf-8")

    # All CSS class selectors must be isolated with db-vid- prefix.
    css_classes = re.findall(r"\.([A-Za-z_-][A-Za-z0-9_-]*)", content_css)
    assert css_classes, "Expected CSS classes in content.css"
    for cls in css_classes:
        assert cls.startswith("db-vid-"), f"Unprefixed CSS class found: .{cls}"

    assert "PROBE_MEDIA" in background_js and "PROBE_MEDIA" in content_js
    assert "DOWNLOAD_MEDIA" in background_js and "DOWNLOAD_MEDIA" in content_js
    assert "showVideoButton" in content_js
    assert "showVideoButton" in popup_js
    assert "showVideoButton" in popup_html


def test_extension_js_syntax_with_node() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed on PATH")

    for filename in ("content.js", "background.js", "popup.js"):
        target = EXT_DIR / filename
        proc = subprocess.run(
            [node, "--check", str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed for {filename}: {proc.stderr}"


def test_bridge_and_local_api_media_live_sync_offscreen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _get_app()
    port = _free_port()
    token = "test-phase14b-token"
    download_dir = tmp_path / "downloads"
    settings_path = tmp_path / "settings.json"
    db_path = tmp_path / "booster.db"

    settings_mgr = SettingsManager(settings_path)
    settings_mgr.save(
        AppSettings(
            download_dir=str(download_dir),
            db_path=str(db_path),
            bridge_enabled=True,
            bridge_port=port,
            bridge_token=token,
        )
    )

    def fake_probe(
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        res = _sample_probe_result("Mocked Media Title")
        res["webpage_url"] = url
        return res

    def fake_download(
        url: str,
        dest_dir: Path | str,
        format_selector: str,
        mode: str = "video",
        title: str | None = None,
        headers: dict[str, str] | None = None,
        progress_cb=None,
        cancel_event=None,
    ) -> Path:
        out_dir = Path(dest_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        ext = "mp3" if mode == "audio" else "mp4"
        safe_title = (title or "media").replace(" ", "_")
        final_path = out_dir / f"{safe_title}.{ext}"
        payload = b"mock-media-bytes-123456"
        final_path.write_bytes(payload)
        if progress_cb is not None:
            progress_cb(len(payload) // 2, len(payload), 1024.0, 0.1, "downloading")
            progress_cb(len(payload), len(payload), 0.0, 0.0, "finished")
        return final_path

    monkeypatch.setattr(media_engine, "probe_media", fake_probe)
    monkeypatch.setattr(media_engine, "download_media", fake_download)
    monkeypatch.setattr(queue_manager, "download_media", fake_download)

    bridge = AsyncDownloadBridge(settings_mgr)
    window = MainWindow(settings_mgr, bridge=bridge, enable_startup_update_check=False)
    try:
        assert bridge.local_api_server is not None
        assert bridge.local_api_server._queue_manager is not None

        # 1. Direct bridge probe_media
        probe_res = bridge.probe_media("https://example.com/watch?v=1").result(timeout=5.0)
        assert probe_res["title"] == "Mocked Media Title"
        assert len(probe_res["formats"]) == 3

        # 2. Direct bridge enqueue_media emits live snapshot to MainWindow
        snap = bridge.enqueue_media(
            "https://example.com/watch?v=1",
            "bestvideo[height<=720]+bestaudio/best[height<=720]",
            mode="video",
            quality_label="720p MP4",
            title="Direct Bridge Video",
            auto_start=True,
        ).result(timeout=5.0)

        assert _wait_until(
            app,
            lambda: (
                (row := window.table_model.snapshot_by_id(snap.id)) is not None
                and row.status == "completed"
            ),
        )
        completed_direct = window.table_model.snapshot_by_id(snap.id)
        assert completed_direct is not None
        assert Path(completed_direct.dest_path).exists()

        # 3. Authenticated Local API /api/media/probe and /api/media/download
        with httpx.Client(timeout=5.0) as client:
            api_probe = client.post(
                f"http://127.0.0.1:{port}/api/media/probe",
                headers={"X-Auth-Token": token},
                json={"url": "https://example.com/watch?v=2"},
            )
            assert api_probe.status_code == 200
            probe_body = api_probe.json()
            assert probe_body["ok"] is True
            assert probe_body["title"] == "Mocked Media Title"

            api_dl = client.post(
                f"http://127.0.0.1:{port}/api/media/download",
                headers={"X-Auth-Token": token},
                json={
                    "url": "https://example.com/watch?v=2",
                    "format_selector": "bestaudio/best",
                    "mode": "audio",
                    "quality_label": "Audio Only (MP3)",
                    "title": "API Audio Track",
                },
            )
            assert api_dl.status_code == 202
            dl_body = api_dl.json()
            assert dl_body["ok"] is True
            api_id = dl_body["download_id"]

        assert _wait_until(
            app,
            lambda: (
                (row := window.table_model.snapshot_by_id(api_id)) is not None
                and row.status == "completed"
            ),
        )
        api_snap = window.table_model.snapshot_by_id(api_id)
        assert api_snap is not None
        api_file = Path(api_snap.dest_path)
        assert api_file.exists()

        # Delete removes row and file
        assert bridge.delete(api_id, delete_files=True).result(timeout=5.0) is True
        assert _wait_until(app, lambda: window.table_model.snapshot_by_id(api_id) is None)
        assert not api_file.exists()
    finally:
        window.close()
        bridge.shutdown(timeout=5.0)


def test_add_url_dialog_video_quality_picker_offscreen(tmp_path: Path) -> None:
    app = _get_app()

    def fake_probe(url: str) -> dict[str, Any]:
        return _sample_probe_result("Picked Video Title")

    dialog = AddUrlDialog(str(tmp_path), probe_media_fn=fake_probe)
    try:
        # Direct file URL leaves quality picker hidden and omits media payload
        dialog.url_edit.setText("https://example.com/archive.zip")
        assert dialog.quality_combo.isHidden() is True
        direct_values = dialog.get_values()
        assert set(direct_values.keys()) == {
            "url",
            "filename",
            "folder",
            "priority",
            "start_now",
        }

        # Video URL fetch populates quality selector cleanly
        dialog.url_edit.setText("https://example.com/watch?v=xyz")
        dialog.fetch_qualities_button.click()
        assert _wait_until(app, lambda: not dialog.quality_combo.isHidden())
        assert dialog.quality_combo.count() == 3

        labels = [dialog.quality_combo.itemText(i) for i in range(3)]
        assert "1080p MP4" in labels[0]
        assert "720p MP4" in labels[1]
        assert "Audio Only (MP3)" in labels[2]

        dialog.quality_combo.setCurrentIndex(2)
        dialog._validate_and_accept()
        media_values = dialog.get_values()
        assert "media" in media_values
        assert media_values["media"] == {
            "format_selector": "bestaudio/best",
            "mode": "audio",
            "quality_label": "Audio Only (MP3)",
            "title": "Picked Video Title",
        }

        # Changing URL clears and hides quality selector again
        dialog.url_edit.setText("https://example.com/other-file.iso")
        assert dialog.quality_combo.isHidden() is True
        assert "media" not in dialog.get_values()
    finally:
        dialog.close()

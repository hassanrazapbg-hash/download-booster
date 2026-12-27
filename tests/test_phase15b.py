from __future__ import annotations

import asyncio
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from src.categorizer import is_generic_filename, parse_content_disposition_filename
from src.gui.bridge import DownloadSnapshot, SegmentSnapshot
from src.gui.dialogs import DetailsDialog, DownloadDetailsDialog
from src.queue_manager import QueueManager

ROOT = Path(__file__).resolve().parent.parent
EXT_DIR = ROOT / "extension"


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class _DummyBridge(QObject):
    download_progress = Signal(str, object)
    download_updated = Signal(object)
    segments_updated = Signal(str, list)
    download_removed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.is_running = False

    def request_segments(self, _download_id: str) -> None:
        return None


def _start_cd_server(payload: bytes, *, support_ranges: bool, head_cd: bool) -> tuple[ThreadingHTTPServer, str]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_HEAD(self) -> None:  # noqa: N802
            if not support_ranges and not head_cd:
                self.send_response(405)
                self.end_headers()
                return
            self.send_response(200)
            if head_cd:
                self.send_header(
                    "Content-Disposition",
                    'attachment; filename="Report_2026.pdf"',
                )
            self.send_header("Content-Length", str(len(payload)))
            if support_ranges:
                self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            range_header = self.headers.get("Range")
            if support_ranges and range_header and range_header.startswith("bytes="):
                spec = range_header[len("bytes="):].split(",", 1)[0].strip()
                start_s, end_s = spec.split("-", 1)
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else len(payload) - 1
                end = min(end, len(payload) - 1)
                chunk = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Disposition", 'attachment; filename="Report_2026.pdf"')
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(chunk)
                return

            self.send_response(200)
            self.send_header("Content-Disposition", 'attachment; filename="Report_2026.pdf"')
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/download"


def test_parse_content_disposition_variants() -> None:
    assert (
        parse_content_disposition_filename(
            "attachment; filename*=UTF-8''Quarterly%20Report%202026.pdf"
        )
        == "Quarterly Report 2026.pdf"
    )
    assert (
        parse_content_disposition_filename(
            "attachment; filename*=UTF-8''caf%C3%A9%20notes.txt"
        )
        == "café notes.txt"
    )
    assert (
        parse_content_disposition_filename(
            'attachment; filename="fallback.bin"; filename*=UTF-8\'\'preferred_real.zip'
        )
        == "preferred_real.zip"
    )
    assert (
        parse_content_disposition_filename('attachment; filename="Report_2026.pdf"')
        == "Report_2026.pdf"
    )
    assert (
        parse_content_disposition_filename("attachment; filename=archive.zip")
        == "archive.zip"
    )
    assert (
        parse_content_disposition_filename('attachment; filename="../../etc/passwd"')
        == "passwd"
    )
    assert (
        parse_content_disposition_filename(r'attachment; filename="..\..\Report_2026.pdf"')
        == "Report_2026.pdf"
    )
    assert parse_content_disposition_filename('attachment; filename="../.."') is None
    assert (
        parse_content_disposition_filename('attachment; filename="bad:name*?.pdf"')
        == "bad_name__.pdf"
    )
    assert parse_content_disposition_filename(None) is None
    assert parse_content_disposition_filename("inline") is None

    assert is_generic_filename("download")
    assert is_generic_filename("download.bin")
    assert is_generic_filename("download (1).bin")
    assert is_generic_filename("uc")
    assert is_generic_filename("file_no_ext", "Report_2026.pdf")
    assert not is_generic_filename("Report_2026.pdf", "other.pdf")


@pytest.mark.parametrize(
    "support_ranges,head_cd",
    [
        (True, True),
        (False, False),
        (False, True),
    ],
)
def test_dynamic_download_url_preserves_content_disposition_filename(
    tmp_path: Path,
    support_ranges: bool,
    head_cd: bool,
) -> None:
    payload = b"%PDF-1.4\n" + (b"DownloadBoosterPhase15B" * 2048)
    server, url = _start_cd_server(payload, support_ranges=support_ranges, head_cd=head_cd)
    try:
        db_path = tmp_path / "state.db"
        dl_dir = tmp_path / "downloads"

        async def _run() -> None:
            async with QueueManager(dl_dir, db_path=db_path, connections=4) as qm:
                rec = qm.enqueue(url, auto_start=True)
                result = await qm.wait_for(rec.id, timeout=15.0)
                assert result is not None
                saved = qm.get_download(rec.id)
                assert saved is not None
                expected_path = dl_dir / "Documents" / "Report_2026.pdf"
                assert Path(saved.dest_path) == expected_path
                assert saved.category == "Documents"
                assert expected_path.is_file()
                assert expected_path.read_bytes() == payload

        asyncio.run(_run())
    finally:
        server.shutdown()
        server.server_close()


def test_extension_phase15b_contract_and_node_check() -> None:
    manifest = json.loads((EXT_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert "notifications" not in manifest["permissions"]

    bg = (EXT_DIR / "background.js").read_text(encoding="utf-8")
    assert "onDeterminingFilename" in bg
    assert "suggest(" in bg
    assert "Already sent to Download Booster" in bg
    assert "chrome.notifications.create" not in bg
    assert "SHOW_TOAST" in bg
    assert "OPEN_APP" in bg
    assert '"/show"' in bg or "/show`" in bg
    assert "setBadgeText" in bg
    assert "/add" in bg

    content = (EXT_DIR / "content.js").read_text(encoding="utf-8")
    assert "SHOW_TOAST" in content
    assert "OPEN_APP" in content
    assert "ensureToast" in content
    assert "db-vid-toast" in content

    node = shutil.which("node")
    assert node is not None, "node must be installed on PATH for syntax check"
    for js_file in sorted(EXT_DIR.glob("*.js")):
        proc = subprocess.run(
            [node, "--check", str(js_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed for {js_file.name}: {proc.stderr}"


def test_details_dialog_media_info_and_stage_fallback() -> None:
    _get_qapp()
    assert DownloadDetailsDialog is DetailsDialog

    bridge = _DummyBridge()
    media_opts_dl = json.dumps(
        {
            "is_media": True,
            "quality_label": "1080p",
            "mode": "video",
            "stage": "downloading",
            "active_stream_role": "video",
        }
    )
    snap_dl = DownloadSnapshot(
        id="m1",
        url="https://example.com/watch?v=1",
        filename="Sample Video.mp4",
        dest_path="C:/Downloads/Video/Sample Video.mp4",
        total_size=1024 * 1024,
        downloaded_bytes=256 * 1024,
        percent=25.0,
        speed_bps=100_000.0,
        eta_seconds=7.0,
        status="downloading",
        category="Video",
        priority=0,
        created_at="2026-12-25T10:00:00",
        updated_at="2026-12-25T10:00:05",
        speed_limit_bps=None,
        media_options_json=media_opts_dl,
    )
    dlg = DetailsDialog(bridge, snap_dl)  # type: ignore[arg-type]
    assert not dlg.media_label.isHidden()
    assert "1080p" in dlg.media_label.text()
    assert "Video" in dlg.media_label.text()
    assert "Downloading video (16 connections)" in dlg.media_label.text()
    assert dlg.empty_segments_label.text() != "No segment data recorded yet."
    assert "video" in dlg.empty_segments_label.text().lower()

    # Merging state
    media_opts_merge = json.dumps(
        {
            "is_media": True,
            "quality_label": "1080p",
            "mode": "video",
            "stage": "merging",
        }
    )
    snap_merge = replace(snap_dl, media_options_json=media_opts_merge)
    dlg.apply_snapshot(snap_merge)
    assert "Merging with FFmpeg..." in dlg.media_label.text()
    assert "Merging" in dlg.empty_segments_label.text()

    # Live segments hide fallback label
    dlg.apply_snapshot(snap_dl)
    dlg.apply_segments(
        [
            SegmentSnapshot(id=1, start_byte=0, end_byte=511, current_offset=256, status="downloading"),
            SegmentSnapshot(id=2, start_byte=512, end_byte=1023, current_offset=1024, status="completed"),
        ]
    )
    assert dlg.empty_segments_label.isHidden()
    assert "2 connections" in dlg.media_label.text()

    # Non-media hides media row and restores default empty text
    snap_plain = replace(snap_dl, media_options_json=None)
    dlg.apply_snapshot(snap_plain)
    dlg.apply_segments([])
    assert dlg.media_label.isHidden()
    assert dlg.empty_segments_label.text() == "No segment data recorded yet."
    dlg.close()


def test_tray_notifications_complete_click_and_local_api_show(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    import httpx
    from PySide6.QtWidgets import QSystemTrayIcon

    from src.gui.main_window import MainWindow
    from src.settings import AppSettings, SettingsManager

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
        probe_sock.bind(("127.0.0.1", 0))
        free_port = probe_sock.getsockname()[1]

    app = _get_qapp()
    settings_path = tmp_path / "settings.json"
    manager = SettingsManager(settings_path)
    manager.save(
        AppSettings(
            download_dir=str(tmp_path / "downloads"),
            db_path=str(tmp_path / "downloads.sqlite3"),
            bridge_enabled=True,
            bridge_port=free_port,
            bridge_token="test-show-token-123",
            minimize_to_tray=True,
            auto_check_updates=False,
        )
    )

    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))

    window = MainWindow(
        settings_manager=manager,
        enable_startup_update_check=False,
    )
    messages: list[tuple[str, str]] = []
    monkeypatch.setattr(window.tray_icon, "isVisible", lambda: True)
    monkeypatch.setattr(
        window.tray_icon,
        "showMessage",
        lambda title, msg, *_args: messages.append((title, msg)),
    )

    try:
        # Let initial async refresh_all() finish before injecting synthetic snapshots
        window.bridge.refresh_all().result(timeout=5.0)
        app.processEvents()

        # Window hidden in tray -> adding a download shows a single start notification
        window.hide()
        app.processEvents()
        snap_dl = DownloadSnapshot(
            id="dl-notif-1",
            url="https://example.com/archive.zip",
            filename="archive.zip",
            dest_path=str(tmp_path / "downloads" / "archive.zip"),
            total_size=2048,
            downloaded_bytes=0,
            percent=0.0,
            speed_bps=0.0,
            eta_seconds=None,
            status="downloading",
            category="Compressed",
            priority=0,
            created_at="2026-12-27T10:00:00",
            updated_at="2026-12-27T10:00:00",
            speed_limit_bps=None,
        )
        window._on_download_added(snap_dl)
        assert messages == [("Download Booster", "Download Started: archive.zip")]

        # Clicking the tray notification restores the window and selects the download
        window.select_status_filter("Completed")
        assert window.isVisible() is False
        window.tray_icon.messageClicked.emit()
        app.processEvents()
        assert window.isVisible() is True
        selected = window._selected_snapshot()
        assert selected is not None and selected.id == "dl-notif-1"

        # Completion fires exactly one "Download Complete" notification even when visible
        messages.clear()
        snap_done = replace(snap_dl, status="completed", downloaded_bytes=2048, percent=100.0)
        window._on_download_upserted(snap_done)
        window._on_status_changed("dl-notif-1", "completed")
        window._on_status_changed("dl-notif-1", "completed")
        assert messages == [("Download Complete", "archive.zip has finished downloading.")]

        # Clicking completion notification while hidden restores window and selects row
        window.hide()
        app.processEvents()
        assert window.isVisible() is False
        window.tray_icon.messageClicked.emit()
        app.processEvents()
        assert window.isVisible() is True
        selected_done = window._selected_snapshot()
        assert selected_done is not None and selected_done.id == "dl-notif-1"

        # Local API POST /show requires auth and restores hidden window
        port = window.bridge.local_api_port
        assert port is not None
        window.hide()
        app.processEvents()
        assert window.isVisible() is False

        resp_unauth = httpx.post(f"http://127.0.0.1:{port}/show", timeout=5.0)
        assert resp_unauth.status_code == 401
        app.processEvents()
        assert window.isVisible() is False

        resp_ok = httpx.post(
            f"http://127.0.0.1:{port}/show",
            headers={"X-Auth-Token": "test-show-token-123"},
            timeout=5.0,
        )
        assert resp_ok.status_code == 200
        assert resp_ok.json() == {"ok": True}
        app.processEvents()
        assert window.isVisible() is True
    finally:
        if not window._is_shutting_down:
            window.quit_application()

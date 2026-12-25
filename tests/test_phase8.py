from __future__ import annotations

from collections.abc import Generator
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import threading
import time
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from src.gui.dialogs import SettingsDialog, UpdateDialog
from src.gui.main_window import MainWindow
from src.settings import AppSettings, SettingsManager
from src.updater import (
    UpdateInfo,
    UpdateVerificationError,
    build_silent_install_command,
    check_for_updates,
    compute_sha256,
    download_and_verify_update,
    is_newer_version,
    launch_installer,
    parse_release_payload,
    parse_sha256sums,
    parse_version,
)
from src.version import APP_VERSION


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


class _MockServer:
    def __init__(self, routes: dict[str, tuple[int, bytes, str]]) -> None:
        self.routes = routes
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.host, self.port = self._server.server_address
        self.base_url = f"http://{self.host}:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        routes = self.routes

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                entry = routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                status, body, content_type = entry
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        return Handler

    def start(self) -> _MockServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.fixture
def closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def mock_release_server() -> Generator[tuple[_MockServer, bytes, str], None, None]:
    installer_bytes = b"MZ-fake-download-booster-installer-payload" * 512
    installer_sha = hashlib.sha256(installer_bytes).hexdigest().lower()
    sums_text = f"{installer_sha}  DownloadBooster-Setup-v1.2.0.exe\n".encode("utf-8")
    bad_sums_text = (f"{'0' * 64}  DownloadBooster-Setup-v1.2.0.exe\n").encode("utf-8")

    server = _MockServer({})
    base = server.base_url
    payload_new = {
        "tag_name": "v1.2.0",
        "body": "## Changes\n- Faster engine\n- Auto-updater",
        "html_url": f"{base}/releases/v1.2.0",
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": "DownloadBooster-Setup-v1.2.0.exe",
                "browser_download_url": f"{base}/downloads/DownloadBooster-Setup-v1.2.0.exe",
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": f"{base}/downloads/SHA256SUMS.txt",
            },
        ],
    }
    payload_same = dict(payload_new, tag_name="v1.0.0")
    server.routes.update(
        {
            "/repos/test/new/releases/latest": (
                200,
                json.dumps(payload_new).encode("utf-8"),
                "application/json",
            ),
            "/repos/test/same/releases/latest": (
                200,
                json.dumps(payload_same).encode("utf-8"),
                "application/json",
            ),
            "/repos/test/missing/releases/latest": (404, b'{"message":"Not Found"}', "application/json"),
            "/repos/test/ratelimit/releases/latest": (403, b'{"message":"Rate limit"}', "application/json"),
            "/downloads/DownloadBooster-Setup-v1.2.0.exe": (
                200,
                installer_bytes,
                "application/octet-stream",
            ),
            "/downloads/SHA256SUMS.txt": (200, sums_text, "text/plain"),
            "/downloads/BAD_SHA256SUMS.txt": (200, bad_sums_text, "text/plain"),
        }
    )
    server.start()
    try:
        yield server, installer_bytes, installer_sha
    finally:
        server.stop()


def test_semver_comparisons() -> None:
    assert is_newer_version("1.0.1", "1.0.0") is True
    assert is_newer_version("v1.0.1", "1.0.0") is True
    assert is_newer_version("v1.10.0", "v1.2.0") is True
    assert is_newer_version("1.0.0", "1.0.0") is False
    assert is_newer_version("v1.0.0", "1.0.0") is False
    assert is_newer_version("0.9.9", "1.0.0") is False
    assert is_newer_version("1.0.0", "1.0.0-beta.1") is True
    assert is_newer_version("invalid", "1.0.0") is False
    assert parse_version("v2.3.4") > parse_version("2.3.3")


def test_check_for_updates_parsing_and_failures(
    mock_release_server: tuple[_MockServer, bytes, str],
    closed_port: int,
) -> None:
    server, _bytes, _sha = mock_release_server

    info = check_for_updates(
        repo="test/new",
        current_version="1.0.0",
        api_base=server.base_url,
        timeout=3.0,
    )
    assert info is not None
    assert info.version == "1.2.0"
    assert "Faster engine" in info.release_notes
    assert info.installer_name == "DownloadBooster-Setup-v1.2.0.exe"
    assert info.installer_url.endswith("/downloads/DownloadBooster-Setup-v1.2.0.exe")
    assert info.checksums_url is not None
    assert info.checksums_url.endswith("/downloads/SHA256SUMS.txt")

    assert (
        check_for_updates(
            repo="test/same",
            current_version="1.0.0",
            api_base=server.base_url,
            timeout=3.0,
        )
        is None
    )
    assert (
        check_for_updates(
            repo="test/missing",
            current_version="1.0.0",
            api_base=server.base_url,
            timeout=3.0,
        )
        is None
    )
    assert (
        check_for_updates(
            repo="test/ratelimit",
            current_version="1.0.0",
            api_base=server.base_url,
            timeout=3.0,
        )
        is None
    )
    assert (
        check_for_updates(
            repo="test/offline",
            current_version="1.0.0",
            api_base=f"http://127.0.0.1:{closed_port}",
            timeout=1.0,
        )
        is None
    )

    draft_payload = {
        "tag_name": "v2.0.0",
        "draft": True,
        "prerelease": False,
        "assets": [
            {
                "name": "DownloadBooster-Setup-v2.0.0.exe",
                "browser_download_url": "http://127.0.0.1/draft.exe",
            }
        ],
    }
    assert parse_release_payload(draft_payload, current_version="1.0.0") is None


def test_download_and_verify_update_success_and_mismatch(
    mock_release_server: tuple[_MockServer, bytes, str],
    tmp_path: Path,
) -> None:
    server, installer_bytes, installer_sha = mock_release_server
    good_info = UpdateInfo(
        version="1.2.0",
        release_notes="notes",
        installer_url=f"{server.base_url}/downloads/DownloadBooster-Setup-v1.2.0.exe",
        installer_name="DownloadBooster-Setup-v1.2.0.exe",
        checksums_url=f"{server.base_url}/downloads/SHA256SUMS.txt",
    )

    progress_events: list[tuple[int, int | None]] = []
    statuses: list[str] = []
    dest_dir = tmp_path / "update_ok"
    downloaded = download_and_verify_update(
        good_info,
        dest_dir=dest_dir,
        progress_callback=lambda done, total: progress_events.append((done, total)),
        status_callback=statuses.append,
    )
    assert downloaded.is_file()
    assert downloaded.read_bytes() == installer_bytes
    assert compute_sha256(downloaded) == installer_sha
    assert progress_events and progress_events[-1][0] == len(installer_bytes)
    assert any("verifying" in s.lower() for s in statuses)

    # Checksum mismatch must raise and delete the downloaded file
    bad_info = UpdateInfo(
        version="1.2.0",
        release_notes="notes",
        installer_url=f"{server.base_url}/downloads/DownloadBooster-Setup-v1.2.0.exe",
        installer_name="DownloadBooster-Setup-v1.2.0.exe",
        checksums_url=f"{server.base_url}/downloads/BAD_SHA256SUMS.txt",
    )
    bad_dir = tmp_path / "update_bad"
    with pytest.raises(UpdateVerificationError, match="SHA-256 mismatch"):
        download_and_verify_update(bad_info, dest_dir=bad_dir)
    assert not (bad_dir / "DownloadBooster-Setup-v1.2.0.exe").exists()

    # Checksum parser supports binary-mode asterisk prefix
    assert (
        parse_sha256sums(
            f"{installer_sha} *DownloadBooster-Setup-v1.2.0.exe\n",
            "DownloadBooster-Setup-v1.2.0.exe",
        )
        == installer_sha
    )


def test_settings_persistence_and_backward_compatibility(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    # Legacy settings file without Phase 8 keys
    settings_path.write_text(
        json.dumps(
            {
                "download_dir": str(tmp_path / "downloads"),
                "max_connections": 8,
                "max_concurrent": 2,
                "global_speed_limit_kbps": 0,
                "db_path": str(tmp_path / "downloads.db"),
            }
        ),
        encoding="utf-8",
    )
    manager = SettingsManager(settings_path)
    loaded_legacy = manager.load()
    assert loaded_legacy.auto_check_updates is True
    assert loaded_legacy.skipped_update_version == ""

    updated = AppSettings(
        download_dir=str(tmp_path / "downloads"),
        db_path=str(tmp_path / "downloads.db"),
        auto_check_updates=False,
        skipped_update_version="1.2.0",
    )
    manager.save(updated)
    reloaded = manager.load()
    assert reloaded.auto_check_updates is False
    assert reloaded.skipped_update_version == "1.2.0"


def test_silent_installer_command_flags() -> None:
    inno_cmd = build_silent_install_command("C:/temp/setup.exe", installer_type="inno")
    assert inno_cmd == [
        str(Path("C:/temp/setup.exe")),
        "/SILENT",
        "/CLOSEAPPLICATIONS",
    ]
    nsis_cmd = build_silent_install_command("C:/temp/setup.exe", installer_type="nsis")
    assert nsis_cmd == [str(Path("C:/temp/setup.exe")), "/S"]
    with pytest.raises(ValueError):
        build_silent_install_command("C:/temp/setup.exe", installer_type="unknown")


def test_require_checksum_default_and_launch_installer_uac(
    mock_release_server: tuple[_MockServer, bytes, str],
    tmp_path: Path,
) -> None:
    server, _installer_bytes, _installer_sha = mock_release_server
    no_checksum_info = UpdateInfo(
        version="1.2.0",
        release_notes="notes",
        installer_url=f"{server.base_url}/downloads/DownloadBooster-Setup-v1.2.0.exe",
        installer_name="DownloadBooster-Setup-v1.2.0.exe",
        checksums_url=None,
    )
    no_sum_dir = tmp_path / "update_nosum"
    with pytest.raises(UpdateVerificationError, match="No SHA-256 checksum"):
        download_and_verify_update(no_checksum_info, dest_dir=no_sum_dir)
    assert not (no_sum_dir / "DownloadBooster-Setup-v1.2.0.exe").exists()

    fake_installer = tmp_path / "DownloadBooster-Setup-v1.2.0.exe"
    fake_installer.write_bytes(b"MZ-fake")

    calls: list[tuple[Any, str, str, str, str, int]] = []

    def ok_shell_exec(
        hwnd: Any, op: str, file: str, params: str, directory: str, show: int
    ) -> int:
        calls.append((hwnd, op, file, params, directory, show))
        return 42

    rc = launch_installer(
        fake_installer,
        installer_type="inno",
        shell_execute=ok_shell_exec,
        platform="win32",
    )
    assert rc == 42
    assert calls == [
        (
            None,
            "runas",
            str(fake_installer),
            "/SILENT /CLOSEAPPLICATIONS",
            str(fake_installer.parent),
            1,
        )
    ]

    with pytest.raises(RuntimeError, match="UAC elevation"):
        launch_installer(
            fake_installer,
            installer_type="inno",
            shell_execute=lambda *_args: 5,
            platform="win32",
        )


def test_gui_update_controls_offscreen(tmp_path: Path) -> None:
    _get_app()
    settings = AppSettings(
        download_dir=str(tmp_path / "downloads"),
        db_path=str(tmp_path / "downloads.db"),
        bridge_enabled=False,
        auto_check_updates=True,
        skipped_update_version="1.1.0",
    )
    settings_mgr = SettingsManager(tmp_path / "settings.json")
    settings_mgr.save(settings)

    dialog = SettingsDialog(settings)
    assert dialog.auto_check_updates_checkbox.isChecked() is True
    assert f"v{APP_VERSION}" in dialog.version_label.text()
    dialog.auto_check_updates_checkbox.setChecked(False)
    saved = dialog.get_settings()
    assert saved.auto_check_updates is False
    assert saved.skipped_update_version == "1.1.0"
    dialog.close()

    info = UpdateInfo(
        version="1.2.0",
        release_notes="New release notes",
        installer_url="http://127.0.0.1/setup.exe",
        installer_name="DownloadBooster-Setup-v1.2.0.exe",
    )
    upd_dialog = UpdateDialog(info, current_version="1.0.0")
    assert "New release notes" in upd_dialog.release_notes_edit.toPlainText()
    upd_dialog._on_skip_clicked()
    assert upd_dialog.skipped_version is True
    upd_dialog.close()

    window = MainWindow(
        settings_manager=settings_mgr,
        update_checker=lambda: None,
        enable_startup_update_check=False,
        auto_start_sync=lambda _e, _m: None,
    )
    try:
        tray_texts = [a.text() for a in window.tray_menu.actions() if a.text()]
        assert "Check for Updates" in tray_texts
        deadline = time.monotonic() + 2.0
        while not window.bridge.is_running and time.monotonic() < deadline:
            _get_app().processEvents()
            time.sleep(0.01)
    finally:
        window.shutdown()
        window.close()

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

from src.categorizer import CATEGORIES
from src.gui.dialogs import SettingsDialog
from src.gui.main_window import COLUMNS, MainWindow
from src.settings import AppSettings, SettingsManager
from src.storage import StateStore

_RANGE_RE = re.compile(r"^bytes=(\d+)-(\d*)$")


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def _pump_events() -> None:
    app = QApplication.instance()
    if app is not None:
        app.processEvents()


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
    interval: float = 0.02,
    message: str = "Condition not met before timeout",
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _pump_events()
        if predicate():
            return
        time.sleep(interval)
    _pump_events()
    assert predicate(), message


@contextmanager
def _range_server(payload: bytes, filename: str = "sample.bin") -> Iterator[str]:
    total = len(payload)
    etag = f'"{hashlib.md5(payload).hexdigest()}"'

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_common_headers(self) -> None:
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{filename}"',
            )
            self.send_header("Connection", "close")

        def do_HEAD(self) -> None:
            self.send_response(200)
            self._send_common_headers()
            self.send_header("Content-Length", str(total))
            self.end_headers()

        def do_GET(self) -> None:
            range_header = self.headers.get("Range")
            if range_header:
                match = _RANGE_RE.match(range_header.strip())
                if not match:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else total - 1
                end = min(end, total - 1)
                if start > end or start >= total:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = payload[start : end + 1]
                self.send_response(206)
                self._send_common_headers()
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                return

            self.send_response(200)
            self._send_common_headers()
            self.send_header("Content-Length", str(total))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/{filename}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _visible_filenames(window: MainWindow) -> list[str]:
    names: list[str] = []
    proxy = window.proxy_model
    for row in range(proxy.rowCount()):
        names.append(str(proxy.data(proxy.index(row, 0))))
    return names


def test_settings_persist_across_reload(qapp: QApplication, tmp_path: Path) -> None:
    settings_path = tmp_path / "config" / "settings.json"
    download_dir = tmp_path / "downloads"
    db_path = tmp_path / "state.db"

    manager = SettingsManager(settings_path)
    defaults = manager.load()
    assert defaults.max_connections == 16
    assert defaults.max_concurrent == 4
    assert defaults.global_speed_limit_kbps == 0
    assert defaults.global_speed_limit_bps is None

    custom = AppSettings(
        download_dir=str(download_dir),
        max_connections=12,
        max_concurrent=4,
        global_speed_limit_kbps=512,
        db_path=str(db_path),
    )
    manager.save(custom)
    assert settings_path.exists()

    # Reload via a brand-new SettingsManager instance.
    reloaded = SettingsManager(settings_path).load()
    assert reloaded == custom
    assert reloaded.global_speed_limit_bps == 512 * 1024

    # Round-trip through SettingsDialog.
    dialog = SettingsDialog(reloaded)
    dialog.max_connections_spin.setValue(6)
    dialog.max_concurrent_spin.setValue(3)
    dialog.speed_limit_spin.setValue(256)
    dialog_settings = dialog.get_settings()
    dialog.close()

    SettingsManager(settings_path).save(dialog_settings)
    final = SettingsManager(settings_path).load()
    assert final.download_dir == str(download_dir)
    assert final.db_path == str(db_path)
    assert final.max_connections == 6
    assert final.max_concurrent == 3
    assert final.global_speed_limit_kbps == 256


def test_main_window_loads_sqlite_and_sidebar_filters(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    download_dir = tmp_path / "downloads"
    settings_path = tmp_path / "settings.json"

    settings_mgr = SettingsManager(settings_path)
    settings_mgr.save(
        AppSettings(
            download_dir=str(download_dir),
            max_connections=4,
            max_concurrent=2,
            global_speed_limit_kbps=0,
            db_path=str(db_path),
        )
    )

    seeded = [
        ("archive.zip", "downloading", "Compressed", 1024),
        ("report.pdf", "queued", "Documents", 2048),
        ("track.mp3", "paused", "Music", 4096),
        ("setup.exe", "completed", "Programs", 8192),
        ("clip.mp4", "failed", "Video", 16384),
        ("blob.dat", "completed", "General", 512),
    ]
    with StateStore(db_path) as store:
        for fname, status, category, size in seeded:
            dest = download_dir / category / fname
            store.create_download(
                url=f"http://example.invalid/{fname}",
                dest_path=dest,
                temp_path=dest.with_name(f"{fname}.part"),
                total_size=size,
                status=status,
                category=category,
            )

    window = MainWindow(settings_manager=settings_mgr)
    try:
        assert window.table_model.columnCount() == len(COLUMNS)
        _wait_until(
            lambda: window.table_model.rowCount() == len(seeded),
            message="MainWindow did not load all seeded SQLite downloads",
        )
        assert window.proxy_model.rowCount() == len(seeded)

        # Verify every status filter item.
        expected_by_status = {
            "All": {row[0] for row in seeded},
            "Downloading": {"archive.zip"},
            "Queued": {"report.pdf"},
            "Paused": {"track.mp3"},
            "Completed": {"setup.exe", "blob.dat"},
            "Failed": {"clip.mp4"},
        }
        for label, expected_names in expected_by_status.items():
            window.select_status_filter(label)
            _pump_events()
            assert set(_visible_filenames(window)) == expected_names, f"Status filter {label} mismatch"

        # Verify every category filter item.
        expected_by_category = {
            "Compressed": {"archive.zip"},
            "Documents": {"report.pdf"},
            "Music": {"track.mp3"},
            "Programs": {"setup.exe"},
            "Video": {"clip.mp4"},
            "General": {"blob.dat"},
        }
        assert set(expected_by_category.keys()) == set(CATEGORIES)
        for category, expected_names in expected_by_category.items():
            window.select_category_filter(category)
            _pump_events()
            assert set(_visible_filenames(window)) == expected_names, f"Category filter {category} mismatch"
    finally:
        window.close()
        _pump_events()
        assert not window.bridge.is_running


def test_end_to_end_gui_bridge_download_and_reopen(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    payload = (b"DownloadBoosterPhase4Payload!" * 20_000)[: 512 * 1024]
    expected_sha256 = hashlib.sha256(payload).hexdigest()
    filename = "release_bundle.zip"

    db_path = tmp_path / "e2e_state.db"
    download_dir = tmp_path / "e2e_downloads"
    settings_path = tmp_path / "e2e_settings.json"

    settings_mgr = SettingsManager(settings_path)
    settings_mgr.save(
        AppSettings(
            download_dir=str(download_dir),
            max_connections=4,
            max_concurrent=2,
            global_speed_limit_kbps=0,
            db_path=str(db_path),
        )
    )

    with _range_server(payload, filename=filename) as url:
        window = MainWindow(settings_manager=settings_mgr)
        statuses_seen: list[tuple[str, str]] = []
        segments_seen: list[int] = []
        window.bridge.status_changed.connect(
            lambda did, st: statuses_seen.append((did, st))
        )
        window.bridge.segments_updated.connect(
            lambda _did, segs: segments_seen.append(len(segs))
        )

        try:
            future = window.bridge.enqueue(url, filename=filename, auto_start=True)
            snap = future.result(timeout=5.0)
            download_id = snap.id

            def _is_row_completed() -> bool:
                if window.proxy_model.rowCount() != 1:
                    return False
                status_text = window.proxy_model.data(window.proxy_model.index(0, 2))
                pct_text = window.proxy_model.data(window.proxy_model.index(0, 3))
                return status_text == "Completed" and pct_text == "100.0%"

            _wait_until(
                _is_row_completed,
                timeout=15.0,
                message="UI table row did not transition to Completed 100.0%",
            )

            assert (download_id, "completed") in statuses_seen
            assert any(count >= 1 for count in segments_seen)
            assert window.proxy_model.data(window.proxy_model.index(0, 0)) == filename
            assert window.proxy_model.data(window.proxy_model.index(0, 6)) == "Compressed"

            expected_path = download_dir / "Compressed" / filename
            assert expected_path.exists()
            actual_sha256 = hashlib.sha256(expected_path.read_bytes()).hexdigest()
            assert actual_sha256 == expected_sha256

            # Open DetailsDialog and verify overall + per-segment bars update.
            details = window.open_details_for(download_id)
            assert details is not None
            _wait_until(
                lambda: details.overall_progress.value() == 1000
                and len(details._segment_widgets) >= 1,
                timeout=5.0,
                message="DetailsDialog did not render completed progress and segments",
            )
            assert not details.toggle_button.isEnabled()
            details.close()
        finally:
            window.close()
            _pump_events()
            assert not window.bridge.is_running

    # Reopen against the same SQLite database and verify saved state is restored.
    reopened = MainWindow(settings_manager=settings_mgr)
    try:
        _wait_until(
            lambda: reopened.table_model.rowCount() == 1,
            timeout=5.0,
            message="Reopened MainWindow did not restore saved download state",
        )
        assert reopened.proxy_model.data(reopened.proxy_model.index(0, 0)) == filename
        assert reopened.proxy_model.data(reopened.proxy_model.index(0, 2)) == "Completed"
        assert reopened.proxy_model.data(reopened.proxy_model.index(0, 3)) == "100.0%"
    finally:
        reopened.close()
        _pump_events()
        assert not reopened.bridge.is_running


def test_status_bar_active_count_resets_after_completion(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    payload = b"ActiveCountResetPayload!" * 4096
    filename = "status_check.bin"

    db_path = tmp_path / "status_state.db"
    download_dir = tmp_path / "status_downloads"
    settings_path = tmp_path / "status_settings.json"

    settings_mgr = SettingsManager(settings_path)
    settings_mgr.save(
        AppSettings(
            download_dir=str(download_dir),
            max_connections=4,
            max_concurrent=2,
            global_speed_limit_kbps=0,
            db_path=str(db_path),
        )
    )

    with _range_server(payload, filename=filename) as url:
        window = MainWindow(settings_manager=settings_mgr)
        try:
            window.bridge.enqueue(url, filename=filename, auto_start=True).result(
                timeout=5.0
            )
            _wait_until(
                lambda: window.proxy_model.rowCount() == 1
                and window.proxy_model.data(window.proxy_model.index(0, 2))
                == "Completed"
                and window.proxy_model.data(window.proxy_model.index(0, 3)) == "100.0%",
                timeout=15.0,
                message="Download did not complete for status bar check",
            )
            assert window.active_count_label.text() == "Active: 0"
            assert window.total_speed_label.text() == "Total Speed: —"

            # Simulate a trailing stale bridge stats update after completion.
            window._on_stats_updated(1, 0.0)
            assert window.active_count_label.text() == "Active: 0"
            assert window.total_speed_label.text() == "Total Speed: —"
        finally:
            window.close()
            _pump_events()
            assert not window.bridge.is_running


def test_open_file_and_open_folder_actions_and_os_opener(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    import src.gui.dialogs as dialogs_mod

    db_path = tmp_path / "open_state.db"
    download_dir = tmp_path / "open_downloads"
    settings_path = tmp_path / "open_settings.json"

    settings_mgr = SettingsManager(settings_path)
    settings_mgr.save(
        AppSettings(
            download_dir=str(download_dir),
            max_connections=4,
            max_concurrent=2,
            global_speed_limit_kbps=0,
            db_path=str(db_path),
        )
    )

    completed_dir = download_dir / "Programs"
    completed_dir.mkdir(parents=True, exist_ok=True)
    completed_path = completed_dir / "installer.exe"
    completed_path.write_bytes(b"MZ-test")

    paused_path = download_dir / "Music" / "song.mp3"
    with StateStore(db_path) as store:
        paused_rec = store.create_download(
            url="http://example.invalid/song.mp3",
            dest_path=paused_path,
            temp_path=paused_path.with_name("song.mp3.part"),
            total_size=4096,
            status="paused",
            category="Music",
        )
        completed_rec = store.create_download(
            url="http://example.invalid/installer.exe",
            dest_path=completed_path,
            temp_path=completed_path.with_name("installer.exe.part"),
            total_size=completed_path.stat().st_size,
            status="completed",
            category="Programs",
        )

    startfile_calls: list[str] = []
    popen_calls: list[object] = []

    monkeypatch.setattr(
        dialogs_mod.os,
        "startfile",
        lambda path: startfile_calls.append(path),
        raising=False,
    )
    monkeypatch.setattr(
        dialogs_mod.subprocess,
        "Popen",
        lambda cmd, *args, **kwargs: popen_calls.append(cmd),
    )

    window = MainWindow(settings_manager=settings_mgr)
    try:
        _wait_until(
            lambda: window.proxy_model.rowCount() == 2,
            message="MainWindow did not load seeded rows for open-action test",
        )

        # No row selected -> disabled.
        assert not window.open_file_action.isEnabled()
        assert not window.open_folder_action.isEnabled()

        def _row_for_id(download_id: str) -> int:
            for row in range(window.proxy_model.rowCount()):
                src_idx = window.proxy_model.mapToSource(
                    window.proxy_model.index(row, 0)
                )
                snap = window.table_model.snapshot_at(src_idx.row())
                if snap is not None and snap.id == download_id:
                    return row
            raise AssertionError(f"Row not found for {download_id}")

        # Paused row selected -> toolbar and DetailsDialog buttons disabled.
        paused_row = _row_for_id(paused_rec.id)
        window.table_view.selectRow(paused_row)
        _pump_events()
        assert not window.open_file_action.isEnabled()
        assert not window.open_folder_action.isEnabled()

        paused_details = window.open_details_for(paused_rec.id)
        assert paused_details is not None
        assert not paused_details.open_file_button.isEnabled()
        assert not paused_details.open_folder_button.isEnabled()
        paused_details.close()

        # Completed row selected -> enabled and invokes OS opener with exact path.
        completed_row = _row_for_id(completed_rec.id)
        window.table_view.selectRow(completed_row)
        _pump_events()
        assert window.open_file_action.isEnabled()
        assert window.open_folder_action.isEnabled()

        norm_completed = os.path.normpath(str(completed_path))
        norm_parent = os.path.normpath(str(completed_dir))

        window.open_file_action.trigger()
        window.open_folder_action.trigger()
        if sys.platform == "win32":
            assert startfile_calls[-1] == norm_completed
            assert popen_calls[-1] == f'explorer /select,"{norm_completed}"'
        elif sys.platform == "darwin":
            assert popen_calls[-2] == ["open", norm_completed]
            assert popen_calls[-1] == ["open", "-R", str(completed_path)]
        else:
            assert popen_calls[-2] == ["xdg-open", norm_completed]
            assert popen_calls[-1] == ["xdg-open", str(completed_dir)]

        # DetailsDialog buttons enabled for completed row and invoke openers.
        startfile_calls.clear()
        popen_calls.clear()
        completed_details = window.open_details_for(completed_rec.id)
        assert completed_details is not None
        assert completed_details.open_file_button.isEnabled()
        assert completed_details.open_folder_button.isEnabled()
        completed_details.open_file_button.click()
        completed_details.open_folder_button.click()
        completed_details.close()
        if sys.platform == "win32":
            assert startfile_calls[-1] == norm_completed
            assert popen_calls[-1] == f'explorer /select,"{norm_completed}"'
        elif sys.platform == "darwin":
            assert popen_calls[-2] == ["open", norm_completed]
            assert popen_calls[-1] == ["open", "-R", str(completed_path)]
        else:
            assert popen_calls[-2] == ["xdg-open", norm_completed]
            assert popen_calls[-1] == ["xdg-open", str(completed_dir)]

        # Double-click completed row opens file; paused row opens DetailsDialog.
        startfile_calls.clear()
        popen_calls.clear()
        window._on_row_double_clicked(window.proxy_model.index(completed_row, 0))
        if sys.platform == "win32":
            assert startfile_calls == [norm_completed]
        elif sys.platform == "darwin":
            assert popen_calls == [["open", norm_completed]]
        else:
            assert popen_calls == [["xdg-open", norm_completed]]

        window._on_row_double_clicked(window.proxy_model.index(paused_row, 0))
        assert paused_rec.id in window._open_details
        window._open_details[paused_rec.id].close()

        # Moved/deleted file falls back to opening the parent folder.
        startfile_calls.clear()
        popen_calls.clear()
        completed_path.unlink()
        window.table_view.selectRow(completed_row)
        _pump_events()
        window.open_folder_action.trigger()
        if sys.platform == "win32":
            assert startfile_calls == [norm_parent]
        elif sys.platform == "darwin":
            assert popen_calls == [["open", str(completed_dir)]]
        else:
            assert popen_calls == [["xdg-open", str(completed_dir)]]
    finally:
        window.close()
        _pump_events()
        assert not window.bridge.is_running

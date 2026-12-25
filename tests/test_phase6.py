from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any
import uuid

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
import pytest

from src.app import create_application, parse_cli_args
from src.gui.dialogs import SettingsDialog
from src.gui.main_window import MainWindow
from src.settings import AppSettings, SettingsManager
from src.windows_integration import (
    APP_REGISTRY_VALUE_NAME,
    RUN_REGISTRY_SUBKEY,
    SingleInstanceGuard,
    build_startup_command,
    get_auto_start_command,
    is_auto_start_enabled,
    resolve_pythonw_executable,
    set_auto_start,
)


class _FakeKeyHandle:
    def __init__(self, store: dict[tuple[Any, str], dict[str, tuple[Any, int]]], root: Any, subkey: str) -> None:
        self._store = store
        self._root = root
        self._subkey = subkey

    def __enter__(self) -> _FakeKeyHandle:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_SET_VALUE = 2
    KEY_QUERY_VALUE = 1
    REG_SZ = 1

    def __init__(self) -> None:
        self.store: dict[tuple[Any, str], dict[str, tuple[Any, int]]] = {}

    def CreateKeyEx(self, root: Any, subkey: str, reserved: int, access: int) -> _FakeKeyHandle:
        self.store.setdefault((root, subkey), {})
        return _FakeKeyHandle(self.store, root, subkey)

    def OpenKey(self, root: Any, subkey: str, reserved: int, access: int) -> _FakeKeyHandle:
        if (root, subkey) not in self.store:
            raise FileNotFoundError(subkey)
        return _FakeKeyHandle(self.store, root, subkey)

    def SetValueEx(self, key: _FakeKeyHandle, value_name: str, reserved: int, reg_type: int, value: Any) -> None:
        self.store[(key._root, key._subkey)][value_name] = (value, reg_type)

    def QueryValueEx(self, key: _FakeKeyHandle, value_name: str) -> tuple[Any, int]:
        bucket = self.store.get((key._root, key._subkey), {})
        if value_name not in bucket:
            raise FileNotFoundError(value_name)
        return bucket[value_name]

    def DeleteValue(self, key: _FakeKeyHandle, value_name: str) -> None:
        bucket = self.store.get((key._root, key._subkey), {})
        if value_name not in bucket:
            raise FileNotFoundError(value_name)
        del bucket[value_name]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return create_application([])


def _pump_events_until(app: QApplication, predicate: Any, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def test_resolve_pythonw_and_build_startup_command(tmp_path: Path) -> None:
    python_exe = tmp_path / "python.exe"
    python_exe.write_text("", encoding="utf-8")
    launcher = tmp_path / "launcher.pyw"
    launcher.write_text("", encoding="utf-8")

    # Fallback when pythonw.exe does not exist alongside python.exe
    assert resolve_pythonw_executable(python_exe) == python_exe

    # Prefer sibling pythonw.exe when present
    pythonw_exe = tmp_path / "pythonw.exe"
    pythonw_exe.write_text("", encoding="utf-8")
    assert resolve_pythonw_executable(python_exe) == pythonw_exe
    assert resolve_pythonw_executable(pythonw_exe) == pythonw_exe

    cmd_min = build_startup_command(
        start_minimized=True,
        launcher_path=launcher,
        python_executable=python_exe,
    )
    assert cmd_min == f'"{pythonw_exe}" "{launcher.resolve()}" --minimized'

    cmd_normal = build_startup_command(
        start_minimized=False,
        launcher_path=launcher,
        python_executable=python_exe,
    )
    assert cmd_normal == f'"{pythonw_exe}" "{launcher.resolve()}"'


def test_winreg_auto_start_enable_disable_status(tmp_path: Path) -> None:
    fake_reg = _FakeWinreg()
    pythonw_exe = tmp_path / "pythonw.exe"
    pythonw_exe.write_text("", encoding="utf-8")
    launcher = tmp_path / "launcher.pyw"
    launcher.write_text("", encoding="utf-8")

    # Initially disabled
    assert is_auto_start_enabled(winreg_module=fake_reg) is False
    assert get_auto_start_command(winreg_module=fake_reg) is None

    # Enable with --minimized
    assert (
        set_auto_start(
            True,
            True,
            launcher_path=launcher,
            python_executable=pythonw_exe,
            winreg_module=fake_reg,
        )
        is True
    )
    assert is_auto_start_enabled(winreg_module=fake_reg) is True
    assert get_auto_start_command(winreg_module=fake_reg) == (
        f'"{pythonw_exe}" "{launcher.resolve()}" --minimized'
    )
    bucket = fake_reg.store[(fake_reg.HKEY_CURRENT_USER, RUN_REGISTRY_SUBKEY)]
    assert APP_REGISTRY_VALUE_NAME in bucket

    # Update to non-minimized
    set_auto_start(
        True,
        False,
        launcher_path=launcher,
        python_executable=pythonw_exe,
        winreg_module=fake_reg,
    )
    assert get_auto_start_command(winreg_module=fake_reg) == (
        f'"{pythonw_exe}" "{launcher.resolve()}"'
    )

    # Disable twice (idempotent)
    assert set_auto_start(False, winreg_module=fake_reg) is True
    assert is_auto_start_enabled(winreg_module=fake_reg) is False
    assert set_auto_start(False, winreg_module=fake_reg) is True


def test_single_instance_guard_primary_and_secondary(qapp: QApplication) -> None:
    key = f"DownloadBoosterTest_{uuid.uuid4().hex}"
    shown: list[bool] = []
    primary = SingleInstanceGuard(key=key, on_show_requested=lambda: shown.append(True))
    secondary = SingleInstanceGuard(key=key)

    try:
        assert primary.acquire() is True
        assert primary.is_primary is True
        assert primary.is_listening is True

        assert secondary.acquire() is False
        assert secondary.is_primary is False

        assert _pump_events_until(qapp, lambda: len(shown) == 1)
    finally:
        secondary.release()
        primary.release()

    # After primary releases, a fresh instance can acquire the key
    reacquired = SingleInstanceGuard(key=key)
    try:
        assert reacquired.acquire() is True
        assert reacquired.is_primary is True
    finally:
        reacquired.release()


def test_settings_windows_fields_persistence_and_dialog(qapp: QApplication, tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    # Legacy JSON without Phase 6 fields should load backward-compatible defaults
    settings_path.write_text(
        json.dumps(
            {
                "download_dir": str(tmp_path / "dl"),
                "max_connections": 4,
                "max_concurrent": 2,
                "global_speed_limit_kbps": 0,
                "db_path": str(tmp_path / "db.sqlite3"),
            }
        ),
        encoding="utf-8",
    )
    manager = SettingsManager(settings_path)
    loaded = manager.load()
    assert loaded.start_with_windows is False
    assert loaded.start_minimized is True
    assert loaded.minimize_to_tray is True

    # Persist custom values
    saved = manager.update(
        start_with_windows=True,
        start_minimized=False,
        minimize_to_tray=False,
    )
    assert saved.start_with_windows is True
    assert saved.start_minimized is False
    assert saved.minimize_to_tray is False

    reloaded = manager.load()
    assert reloaded.start_with_windows is True
    assert reloaded.start_minimized is False
    assert reloaded.minimize_to_tray is False

    # SettingsDialog exposes checkboxes and round-trips values
    dialog = SettingsDialog(reloaded)
    assert dialog.start_with_windows_checkbox.isChecked() is True
    assert dialog.start_minimized_checkbox.isChecked() is False
    assert dialog.minimize_to_tray_checkbox.isChecked() is False

    dialog.start_with_windows_checkbox.setChecked(False)
    dialog.start_minimized_checkbox.setChecked(True)
    dialog.minimize_to_tray_checkbox.setChecked(True)
    round_tripped = dialog.get_settings()
    assert round_tripped.start_with_windows is False
    assert round_tripped.start_minimized is True
    assert round_tripped.minimize_to_tray is True
    dialog.close()

    # CLI --minimized flag parser
    parsed_min, _ = parse_cli_args(["--minimized"])
    assert parsed_min.minimized is True
    parsed_normal, _ = parse_cli_args([])
    assert parsed_normal.minimized is False


def test_main_window_tray_close_to_tray_sync_and_quit(qapp: QApplication, tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    manager = SettingsManager(settings_path)
    manager.save(
        AppSettings(
            download_dir=str(tmp_path / "downloads"),
            db_path=str(tmp_path / "downloads.sqlite3"),
            bridge_enabled=False,
            start_with_windows=False,
            start_minimized=True,
            minimize_to_tray=True,
        )
    )

    sync_calls: list[tuple[bool, bool]] = []
    window = MainWindow(
        settings_manager=manager,
        auto_start_sync=lambda enabled, minimized: sync_calls.append((enabled, minimized)),
    )
    try:
        assert window.tray_icon.toolTip() == "Download Booster"
        menu_texts = [act.text() for act in window.tray_menu.actions() if act.text()]
        assert menu_texts == ["Open Download Booster", "Pause All", "Check for Updates", "Exit"]

        window.show()
        qapp.processEvents()
        assert window.isVisible() is True

        # closeEvent hides to tray when minimize_to_tray=True without shutting down bridge
        window.close()
        qapp.processEvents()
        assert window.isVisible() is False
        assert window._is_shutting_down is False
        assert window.bridge.is_running is True

        # restore_from_tray shows window again
        window.restore_from_tray()
        qapp.processEvents()
        assert window.isVisible() is True

        # apply_settings syncs Windows auto-start callback
        updated = AppSettings(
            download_dir=str(tmp_path / "downloads"),
            db_path=str(tmp_path / "downloads.sqlite3"),
            bridge_enabled=False,
            start_with_windows=True,
            start_minimized=False,
            minimize_to_tray=True,
        )
        window.apply_settings(updated)
        qapp.processEvents()
        assert sync_calls == [(True, False)]

        # quit_application performs full clean shutdown
        window.quit_application()
        qapp.processEvents()
        assert window._is_shutting_down is True
        assert window.bridge.is_running is False
    finally:
        if not window._is_shutting_down:
            window.quit_application()

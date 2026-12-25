from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from PySide6.QtWidgets import QApplication

from src.gui.main_window import load_app_icon, resolve_app_icon_path
from src.windows_integration import (
    build_startup_command,
    create_app_shortcuts,
    create_windows_shortcut,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ICO_HEADER = b"\x00\x00\x01\x00"


def test_icon_assets_and_manifest_valid() -> None:
    ico_path = PROJECT_ROOT / "assets" / "icon.ico"
    assert ico_path.is_file()
    ico_bytes = ico_path.read_bytes()
    assert len(ico_bytes) > 0
    assert ico_bytes[:4] == ICO_HEADER

    extension_dir = PROJECT_ROOT / "extension"
    for size in (16, 32, 48, 128):
        png_path = extension_dir / "icons" / f"icon{size}.png"
        assert png_path.is_file(), f"Missing {png_path}"
        png_bytes = png_path.read_bytes()
        assert len(png_bytes) > 0
        assert png_bytes[:8] == PNG_SIGNATURE

    manifest_path = extension_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for key in ("16", "32", "48", "128"):
        assert key in manifest["icons"]
        assert (extension_dir / manifest["icons"][key]).is_file()
    for key in ("16", "32", "48"):
        assert key in manifest["action"]["default_icon"]
        assert (extension_dir / manifest["action"]["default_icon"][key]).is_file()
    assert "128" not in manifest["action"]["default_icon"]
    assert manifest["homepage_url"].startswith("https://")
    assert (PROJECT_ROOT / "PRIVACY.md").is_file()


def test_resolve_and_load_app_icon(monkeypatch, tmp_path: Path) -> None:
    _app = QApplication.instance() or QApplication([])

    src_icon = resolve_app_icon_path()
    assert src_icon is not None
    assert src_icon.is_file()
    assert src_icon == PROJECT_ROOT / "assets" / "icon.ico"
    assert not load_app_icon().isNull()

    # Fallback programmatic icon when path does not exist.
    fallback_icon = load_app_icon(tmp_path / "does_not_exist.ico")
    assert not fallback_icon.isNull()

    # Frozen _MEIPASS resolution.
    meipass_icon = tmp_path / "bundle" / "assets" / "icon.ico"
    meipass_icon.parent.mkdir(parents=True)
    meipass_icon.write_bytes((PROJECT_ROOT / "assets" / "icon.ico").read_bytes())
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "bundle"), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "dist" / "DownloadBooster.exe"))
    assert resolve_app_icon_path() == meipass_icon


def test_build_startup_command_frozen_mode(monkeypatch) -> None:
    frozen_exe = r"C:\Apps\DownloadBooster\DownloadBooster.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", frozen_exe)

    cmd_min = build_startup_command(start_minimized=True)
    cmd_normal = build_startup_command(start_minimized=False)

    assert cmd_min == f'"{frozen_exe}" --minimized'
    assert cmd_normal == f'"{frozen_exe}"'
    assert "launcher.pyw" not in cmd_min.lower()
    assert "pythonw.exe" not in cmd_min.lower()
    assert "launcher.pyw" not in cmd_normal.lower()
    assert "pythonw.exe" not in cmd_normal.lower()


def test_create_windows_shortcut_builds_powershell_command(monkeypatch, tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    target = tmp_path / "DownloadBooster.exe"
    shortcut = tmp_path / "Desktop" / "Download Booster.lnk"
    icon = tmp_path / "assets" / "icon.ico"

    result = create_windows_shortcut(
        target_path=target,
        shortcut_path=shortcut,
        arguments="--minimized",
        working_dir=tmp_path,
        icon_path=icon,
        description="Download Booster app",
    )

    assert result == shortcut
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd[0] == "powershell"
    assert "-Command" in cmd
    assert kwargs["check"] is True
    ps_script = cmd[cmd.index("-Command") + 1]
    assert "WScript.Shell" in ps_script
    assert "CreateShortcut" in ps_script
    assert str(target) in ps_script
    assert str(shortcut) in ps_script
    assert "--minimized" in ps_script
    assert str(tmp_path) in ps_script
    assert f"{icon},0" in ps_script
    assert "Download Booster app" in ps_script
    assert ".Save()" in ps_script


def test_create_app_shortcuts_uses_mocked_subprocess(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    desk_dir = tmp_path / "Desktop"
    menu_dir = tmp_path / "StartMenu"
    exe_path = tmp_path / "DownloadBooster.exe"

    created = create_app_shortcuts(
        target_path=exe_path,
        icon_path=tmp_path / "icon.ico",
        desktop_dir=desk_dir,
        start_menu_dir=menu_dir,
    )

    assert created == {
        "desktop": desk_dir / "Download Booster.lnk",
        "start_menu": menu_dir / "Download Booster.lnk",
    }
    assert len(calls) == 2
    assert str(created["desktop"]) in calls[0][calls[0].index("-Command") + 1]
    assert str(created["start_menu"]) in calls[1][calls[1].index("-Command") + 1]


def test_high_speed_defaults_and_spinbox_caps(tmp_path: Path) -> None:
    from src.engine import DEFAULT_CONNECTIONS
    from src.gui.dialogs import SettingsDialog
    from src.queue_manager import QueueManager
    from src.settings import AppSettings

    _app = QApplication.instance() or QApplication([])
    defaults = AppSettings()
    assert DEFAULT_CONNECTIONS == 16
    assert defaults.max_connections == 16
    assert defaults.max_concurrent == 4

    with QueueManager(tmp_path / "dl", db_path=tmp_path / "state.db") as qm:
        assert qm.max_concurrent == 4

    dialog = SettingsDialog(defaults)
    try:
        assert dialog.max_concurrent_spin.maximum() == 10
        assert dialog.max_connections_spin.maximum() == 32
    finally:
        dialog.close()


def test_settings_dialog_dependent_toggles_and_validation() -> None:
    from src.gui.dialogs import SettingsDialog
    from src.settings import AppSettings

    _app = QApplication.instance() or QApplication([])
    settings = AppSettings(start_with_windows=False, bridge_enabled=False)
    dialog = SettingsDialog(settings)
    try:
        assert dialog.start_minimized_checkbox.isEnabled() is False
        dialog.start_with_windows_checkbox.setChecked(True)
        assert dialog.start_minimized_checkbox.isEnabled() is True

        assert dialog.bridge_port_spin.isEnabled() is False
        assert dialog.bridge_token_edit.isEnabled() is False
        assert dialog.copy_token_button.isEnabled() is False
        assert dialog.regenerate_token_button.isEnabled() is False
        dialog.bridge_enabled_checkbox.setChecked(True)
        assert dialog.bridge_port_spin.isEnabled() is True
        assert dialog.bridge_token_edit.isEnabled() is True
        assert dialog.copy_token_button.isEnabled() is True
        assert dialog.regenerate_token_button.isEnabled() is True

        dialog.download_dir_edit.setText("   ")
        dialog._validate_and_accept()
        assert dialog.error_label.isHidden() is False
        assert "empty" in dialog.error_label.text().lower()
    finally:
        dialog.close()


def test_settings_dialog_copy_token_feedback_and_escaped_groupbox() -> None:
    from src.gui.dialogs import SettingsDialog
    from src.settings import AppSettings

    _app = QApplication.instance() or QApplication([])
    settings = AppSettings(bridge_enabled=True)
    dialog = SettingsDialog(settings)
    try:
        assert dialog.windows_box.title() == "Windows && System Tray"
        assert "&&" in dialog.windows_box.title()

        dialog.copy_token_button.click()
        assert dialog.copy_token_button.text() == "Copied!"
        clipboard = QApplication.clipboard()
        assert clipboard is not None
        assert clipboard.text() == settings.bridge_token
    finally:
        dialog.close()

from __future__ import annotations

import argparse
import sys

from PySide6.QtWidgets import QApplication

from .gui.main_window import APP_STYLESHEET, MainWindow, _build_light_palette, load_app_icon
from .settings import SettingsManager
from .windows_integration import DEFAULT_INSTANCE_KEY, SingleInstanceGuard


def parse_cli_args(
    argv: list[str] | None = None,
) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--minimized", action="store_true", default=False)
    raw = sys.argv[1:] if argv is None else list(argv)
    return parser.parse_known_args(raw)


def create_application(argv: list[str] | None = None) -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        if app.windowIcon().isNull():
            app.setWindowIcon(load_app_icon())
        return app
    qt_argv = argv if argv else [sys.argv[0]]
    app = QApplication(qt_argv)
    app.setApplicationName("Download Booster")
    app.setOrganizationName("Download Booster")
    app.setWindowIcon(load_app_icon())
    app.setStyle("Fusion")
    app.setPalette(_build_light_palette())
    app.setStyleSheet(APP_STYLESHEET)
    return app


def main(
    argv: list[str] | None = None,
    *,
    instance_key: str = DEFAULT_INSTANCE_KEY,
    settings_manager: SettingsManager | None = None,
) -> int:
    parsed, remaining = parse_cli_args(argv)
    app = create_application([sys.argv[0], *remaining])
    app.setQuitOnLastWindowClosed(False)

    guard = SingleInstanceGuard(key=instance_key, parent=app)
    if not guard.acquire():
        return 0

    manager = settings_manager or SettingsManager()
    window = MainWindow(settings_manager=manager)
    guard.show_requested.connect(window.restore_from_tray)
    app.aboutToQuit.connect(window.shutdown)
    app.aboutToQuit.connect(guard.release)

    if parsed.minimized:
        window.hide()
    else:
        window.show()

    try:
        return app.exec()
    finally:
        guard.release()


if __name__ == "__main__":
    raise SystemExit(main())

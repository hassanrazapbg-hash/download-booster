from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import os
import subprocess
import sys
from typing import Any

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

RUN_REGISTRY_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_REGISTRY_VALUE_NAME = "Download Booster"
DEFAULT_INSTANCE_KEY = "DownloadBoosterSingleInstance"
SHOW_COMMAND = b"SHOW"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LAUNCHER_PATH = PROJECT_ROOT / "launcher.pyw"


def resolve_pythonw_executable(python_executable: str | Path | None = None) -> Path:
    """Resolve pythonw.exe alongside the active Python executable with safe fallback."""
    exe = Path(python_executable) if python_executable is not None else Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        return exe
    pythonw = exe.with_name("pythonw.exe")
    if pythonw.exists():
        return pythonw
    return exe


def build_startup_command(
    start_minimized: bool = True,
    *,
    launcher_path: str | Path | None = None,
    python_executable: str | Path | None = None,
) -> str:
    """Build the HKCU Run command launching the frozen EXE or launcher.pyw silently."""
    if getattr(sys, "frozen", False):
        exe = (
            Path(python_executable)
            if python_executable is not None
            else Path(sys.executable)
        )
        command = f'"{exe}"'
        if start_minimized:
            command = f"{command} --minimized"
        return command
    pythonw = resolve_pythonw_executable(python_executable)
    launcher = (
        Path(launcher_path).resolve()
        if launcher_path is not None
        else DEFAULT_LAUNCHER_PATH.resolve()
    )
    command = f'"{pythonw}" "{launcher}"'
    if start_minimized:
        command = f"{command} --minimized"
    return command


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def create_windows_shortcut(
    target_path: str | Path,
    shortcut_path: str | Path,
    arguments: str = "",
    working_dir: str | Path = "",
    icon_path: str | Path = "",
    description: str = "",
) -> Path:
    """Create a Windows .lnk shortcut using PowerShell WScript.Shell COM."""
    target = str(target_path)
    shortcut = Path(shortcut_path)
    work_dir = str(working_dir) if working_dir else str(Path(target_path).parent)
    icon_spec = str(icon_path)
    if icon_spec and "," not in icon_spec:
        icon_spec = f"{icon_spec},0"

    lines = [
        "$ErrorActionPreference = 'Stop'",
        f"$lnk = {_ps_single_quote(str(shortcut))}",
        "$lnkDir = Split-Path -Parent $lnk",
        "if ($lnkDir -and -not (Test-Path -LiteralPath $lnkDir)) { New-Item -ItemType Directory -Path $lnkDir -Force | Out-Null }",
        "$ws = New-Object -ComObject WScript.Shell",
        "$s = $ws.CreateShortcut($lnk)",
        f"$s.TargetPath = {_ps_single_quote(target)}",
        f"$s.WorkingDirectory = {_ps_single_quote(work_dir)}",
    ]
    if arguments:
        lines.append(f"$s.Arguments = {_ps_single_quote(arguments)}")
    if icon_spec:
        lines.append(f"$s.IconLocation = {_ps_single_quote(icon_spec)}")
    if description:
        lines.append(f"$s.Description = {_ps_single_quote(description)}")
    lines.append("$s.Save()")
    script = "; ".join(lines)

    subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return shortcut


def create_app_shortcuts(
    target_path: str | Path,
    *,
    app_name: str = APP_REGISTRY_VALUE_NAME,
    icon_path: str | Path = "",
    description: str = "Fast multi-connection download manager",
    arguments: str = "",
    working_dir: str | Path = "",
    desktop: bool = True,
    start_menu: bool = True,
    desktop_dir: str | Path | None = None,
    start_menu_dir: str | Path | None = None,
) -> dict[str, Path]:
    """Create Desktop and Start Menu shortcuts for Download Booster."""
    created: dict[str, Path] = {}
    if desktop:
        desk = Path(desktop_dir) if desktop_dir is not None else Path.home() / "Desktop"
        created["desktop"] = create_windows_shortcut(
            target_path=target_path,
            shortcut_path=desk / f"{app_name}.lnk",
            arguments=arguments,
            working_dir=working_dir,
            icon_path=icon_path,
            description=description,
        )
    if start_menu:
        if start_menu_dir is not None:
            menu = Path(start_menu_dir)
        else:
            appdata = os.environ.get("APPDATA")
            base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
            menu = base / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        created["start_menu"] = create_windows_shortcut(
            target_path=target_path,
            shortcut_path=menu / f"{app_name}.lnk",
            arguments=arguments,
            working_dir=working_dir,
            icon_path=icon_path,
            description=description,
        )
    return created


def _get_winreg_module(winreg_module: Any | None = None) -> Any | None:
    if winreg_module is not None:
        return winreg_module
    if sys.platform != "win32":
        return None
    import winreg

    return winreg


def set_auto_start(
    enabled: bool,
    start_minimized: bool = True,
    *,
    app_name: str = APP_REGISTRY_VALUE_NAME,
    launcher_path: str | Path | None = None,
    python_executable: str | Path | None = None,
    winreg_module: Any | None = None,
    subkey: str = RUN_REGISTRY_SUBKEY,
) -> bool:
    """Enable or disable Windows HKCU auto-start entry for Download Booster."""
    reg = _get_winreg_module(winreg_module)
    if reg is None:
        return False

    if enabled:
        command = build_startup_command(
            start_minimized=start_minimized,
            launcher_path=launcher_path,
            python_executable=python_executable,
        )
        with reg.CreateKeyEx(
            reg.HKEY_CURRENT_USER,
            subkey,
            0,
            reg.KEY_SET_VALUE,
        ) as key:
            reg.SetValueEx(key, app_name, 0, reg.REG_SZ, command)
        return True

    try:
        with reg.OpenKey(
            reg.HKEY_CURRENT_USER,
            subkey,
            0,
            reg.KEY_SET_VALUE,
        ) as key:
            try:
                reg.DeleteValue(key, app_name)
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        pass
    return True


def get_auto_start_command(
    *,
    app_name: str = APP_REGISTRY_VALUE_NAME,
    winreg_module: Any | None = None,
    subkey: str = RUN_REGISTRY_SUBKEY,
) -> str | None:
    """Return the configured HKCU Run command string, or None if not present."""
    reg = _get_winreg_module(winreg_module)
    if reg is None:
        return None

    try:
        with reg.OpenKey(
            reg.HKEY_CURRENT_USER,
            subkey,
            0,
            reg.KEY_QUERY_VALUE,
        ) as key:
            value, _value_type = reg.QueryValueEx(key, app_name)
    except (FileNotFoundError, OSError):
        return None

    if isinstance(value, str):
        return value
    return str(value) if value is not None else None


def is_auto_start_enabled(
    *,
    app_name: str = APP_REGISTRY_VALUE_NAME,
    winreg_module: Any | None = None,
    subkey: str = RUN_REGISTRY_SUBKEY,
) -> bool:
    """Return True when a non-empty auto-start command exists in HKCU Run."""
    cmd = get_auto_start_command(
        app_name=app_name,
        winreg_module=winreg_module,
        subkey=subkey,
    )
    return bool(cmd and cmd.strip())


class SingleInstanceGuard(QObject):
    """Enforces a single running instance via QLocalServer / QLocalSocket."""

    show_requested = Signal()

    def __init__(
        self,
        key: str = DEFAULT_INSTANCE_KEY,
        *,
        on_show_requested: Callable[[], None] | None = None,
        connect_timeout_ms: int = 500,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.key = key
        self._connect_timeout_ms = connect_timeout_ms
        self._server: QLocalServer | None = None
        self._is_primary = False
        self._notify_sockets: list[QLocalSocket] = []
        self._pending_clients: list[QLocalSocket] = []
        if on_show_requested is not None:
            self.show_requested.connect(on_show_requested)

    @property
    def is_primary(self) -> bool:
        return self._is_primary

    @property
    def is_listening(self) -> bool:
        return self._server is not None and self._server.isListening()

    def _notify_existing_instance(self) -> bool:
        socket = QLocalSocket(self)
        socket.connectToServer(self.key)
        if not socket.waitForConnected(self._connect_timeout_ms):
            socket.abort()
            socket.close()
            return False
        socket.write(SHOW_COMMAND + b"\n")
        socket.flush()
        socket.waitForBytesWritten(self._connect_timeout_ms)
        if socket.waitForReadyRead(min(100, self._connect_timeout_ms)):
            socket.readAll()
            socket.disconnectFromServer()
            socket.close()
            return True
        self._notify_sockets.append(socket)
        return True

    def acquire(self) -> bool:
        """Acquire primary lock or notify the running instance and return False."""
        if self._notify_existing_instance():
            self._is_primary = False
            return False

        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(self.key):
            QLocalServer.removeServer(self.key)
            if not server.listen(self.key):
                if self._notify_existing_instance():
                    self._is_primary = False
                    return False
                raise RuntimeError(
                    f"Failed to listen on local instance server '{self.key}': "
                    f"{server.errorString()}"
                )

        server.newConnection.connect(self._on_new_connection)
        self._server = server
        self._is_primary = True
        return True

    def _handle_client_data(self, client: QLocalSocket) -> bool:
        data = bytes(client.readAll()).strip().upper()
        if SHOW_COMMAND in data:
            self.show_requested.emit()
            client.write(b"OK\n")
            client.flush()
            client.disconnectFromServer()
            client.close()
            if client in self._pending_clients:
                self._pending_clients.remove(client)
            return True
        return False

    def _on_client_ready_read(self) -> None:
        sender = self.sender()
        if isinstance(sender, QLocalSocket):
            self._handle_client_data(sender)

    def _on_new_connection(self) -> None:
        server = self._server
        if server is None:
            return
        while server.hasPendingConnections():
            client = server.nextPendingConnection()
            if client is None:
                continue
            if client.bytesAvailable() == 0:
                client.waitForReadyRead(100)
            if (
                not self._handle_client_data(client)
                and client.state() == QLocalSocket.LocalSocketState.ConnectedState
            ):
                self._pending_clients.append(client)
                client.readyRead.connect(self._on_client_ready_read)

    def release(self) -> None:
        """Close the local server and remove its socket entry if primary."""
        for sock in list(self._notify_sockets):
            sock.abort()
            sock.close()
        self._notify_sockets.clear()
        for sock in list(self._pending_clients):
            sock.abort()
            sock.close()
        self._pending_clients.clear()
        server = self._server
        was_primary = self._is_primary
        self._server = None
        self._is_primary = False
        if server is not None:
            try:
                server.newConnection.disconnect(self._on_new_connection)
            except (RuntimeError, TypeError):
                pass
            server.close()
        if was_primary:
            QLocalServer.removeServer(self.key)

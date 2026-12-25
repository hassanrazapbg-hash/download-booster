from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import secrets
import tempfile
from typing import Any

from .storage import DEFAULT_DB_PATH

DEFAULT_SETTINGS_PATH = Path.home() / ".download_booster" / "settings.json"
DEFAULT_DOWNLOAD_DIR = Path.home() / "Downloads" / "Download Booster"
DEFAULT_BRIDGE_PORT = 45678


def generate_bridge_token() -> str:
    return secrets.token_hex(24)


@dataclass(slots=True)
class AppSettings:
    """Persistent desktop application configuration."""

    download_dir: str = field(default_factory=lambda: str(DEFAULT_DOWNLOAD_DIR))
    max_connections: int = 16
    max_concurrent: int = 4
    global_speed_limit_kbps: int = 0
    db_path: str = field(default_factory=lambda: str(DEFAULT_DB_PATH))
    bridge_enabled: bool = True
    bridge_port: int = DEFAULT_BRIDGE_PORT
    bridge_token: str = field(default_factory=generate_bridge_token)
    start_with_windows: bool = False
    start_minimized: bool = True
    minimize_to_tray: bool = True
    auto_check_updates: bool = True
    skipped_update_version: str = ""

    def __post_init__(self) -> None:
        self.download_dir = str(self.download_dir)
        self.db_path = str(self.db_path)
        self.max_connections = int(self.max_connections)
        self.max_concurrent = int(self.max_concurrent)
        self.global_speed_limit_kbps = int(self.global_speed_limit_kbps)
        self.bridge_enabled = bool(self.bridge_enabled)
        self.bridge_port = int(self.bridge_port)
        self.bridge_token = "" if self.bridge_token is None else str(self.bridge_token).strip()
        self.start_with_windows = bool(self.start_with_windows)
        self.start_minimized = bool(self.start_minimized)
        self.minimize_to_tray = bool(self.minimize_to_tray)
        self.auto_check_updates = bool(self.auto_check_updates)
        self.skipped_update_version = (
            ""
            if self.skipped_update_version is None
            else str(self.skipped_update_version).strip()
        )

        if self.max_connections < 1:
            raise ValueError("max_connections must be at least 1")
        if self.max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        if self.global_speed_limit_kbps < 0:
            raise ValueError("global_speed_limit_kbps must be non-negative")
        if not (1 <= self.bridge_port <= 65535):
            raise ValueError("bridge_port must be between 1 and 65535")

    @property
    def global_speed_limit_bps(self) -> int | None:
        if self.global_speed_limit_kbps <= 0:
            return None
        return self.global_speed_limit_kbps * 1024

    def to_dict(self) -> dict[str, Any]:
        return {
            "download_dir": self.download_dir,
            "max_connections": self.max_connections,
            "max_concurrent": self.max_concurrent,
            "global_speed_limit_kbps": self.global_speed_limit_kbps,
            "db_path": self.db_path,
            "bridge_enabled": self.bridge_enabled,
            "bridge_port": self.bridge_port,
            "bridge_token": self.bridge_token,
            "start_with_windows": self.start_with_windows,
            "start_minimized": self.start_minimized,
            "minimize_to_tray": self.minimize_to_tray,
            "auto_check_updates": self.auto_check_updates,
            "skipped_update_version": self.skipped_update_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AppSettings:
        defaults = cls()
        return cls(
            download_dir=data.get("download_dir", defaults.download_dir),
            max_connections=data.get("max_connections", defaults.max_connections),
            max_concurrent=data.get("max_concurrent", defaults.max_concurrent),
            global_speed_limit_kbps=data.get(
                "global_speed_limit_kbps",
                defaults.global_speed_limit_kbps,
            ),
            db_path=data.get("db_path", defaults.db_path),
            bridge_enabled=data.get("bridge_enabled", defaults.bridge_enabled),
            bridge_port=data.get("bridge_port", defaults.bridge_port),
            bridge_token=data.get("bridge_token", ""),
            start_with_windows=data.get(
                "start_with_windows",
                defaults.start_with_windows,
            ),
            start_minimized=data.get("start_minimized", defaults.start_minimized),
            minimize_to_tray=data.get("minimize_to_tray", defaults.minimize_to_tray),
            auto_check_updates=data.get(
                "auto_check_updates",
                defaults.auto_check_updates,
            ),
            skipped_update_version=data.get(
                "skipped_update_version",
                defaults.skipped_update_version,
            ),
        )


class SettingsManager:
    """JSON-backed persistence helper for :class:`AppSettings`."""

    def __init__(self, path: str | Path = DEFAULT_SETTINGS_PATH) -> None:
        self.path = Path(path)

    def load(self) -> AppSettings:
        if not self.path.exists():
            settings = AppSettings(bridge_token=generate_bridge_token())
            try:
                self.save(settings)
            except OSError:
                pass
            return settings
        try:
            raw = self.path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return AppSettings(bridge_token=generate_bridge_token())
        if not isinstance(parsed, Mapping):
            return AppSettings(bridge_token=generate_bridge_token())
        try:
            settings = AppSettings.from_dict(parsed)
        except (TypeError, ValueError):
            return AppSettings(bridge_token=generate_bridge_token())
        if not settings.bridge_token:
            settings.bridge_token = generate_bridge_token()
            try:
                self.save(settings)
            except OSError:
                pass
        return settings

    def save(self, settings: AppSettings) -> AppSettings:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(settings.to_dict(), indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent),
            prefix=f".{self.path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return settings

    def update(self, **kwargs: Any) -> AppSettings:
        current = self.load()
        updated = replace(current, **kwargs)
        return self.save(updated)

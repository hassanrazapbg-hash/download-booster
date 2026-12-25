from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import sqlite3
import threading
import time
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from PySide6.QtWidgets import QApplication

from src.gui.bridge import AsyncDownloadBridge
from src.gui.dialogs import SettingsDialog
from src.local_api import BridgeAddRequest, LocalApiServer
from src.settings import SettingsManager
from src.storage import StateStore

EXPECTED_COOKIE = "session=abc123; csrf=xyz789"
EXPECTED_REFERER = "https://portal.example.test/downloads/page"
EXPECTED_UA = "DownloadBoosterTestAgent/5.0"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            parsed = json.loads(body) if body else {}
        except json.JSONDecodeError:
            parsed = {"raw": body}
        return exc.code, parsed


class _AuthFileServer:
    """Localhost HTTP server serving a range-capable file only when exact headers match."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.sha256 = hashlib.sha256(payload).hexdigest()
        self.seen_requests: list[tuple[str, str, int]] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        port = self._server.server_address[1]
        return f"http://127.0.0.1:{port}/protected.bin"

    def start(self) -> None:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _authorized(self) -> bool:
                return (
                    self.headers.get("Cookie") == EXPECTED_COOKIE
                    and self.headers.get("Referer") == EXPECTED_REFERER
                    and self.headers.get("User-Agent") == EXPECTED_UA
                )

            def _record(self, status: int) -> None:
                with owner._lock:
                    owner.seen_requests.append((self.command, self.path, status))

            def do_HEAD(self) -> None:  # noqa: N802
                if not self._authorized():
                    self._record(403)
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._record(200)
                self.send_response(200)
                self.send_header("Content-Length", str(len(owner.payload)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", '"phase5-etag"')
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                if not self._authorized():
                    self._record(403)
                    body = b"Forbidden"
                    self.send_response(403)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                total = len(owner.payload)
                range_header = self.headers.get("Range")
                if range_header:
                    match = re.match(r"^bytes=(\d+)-(\d*)$", range_header.strip())
                    if not match:
                        self._record(416)
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    start = int(match.group(1))
                    end = int(match.group(2)) if match.group(2) else total - 1
                    end = min(end, total - 1)
                    if start > end or start >= total:
                        self._record(416)
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    chunk = owner.payload[start : end + 1]
                    self._record(206)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("ETag", '"phase5-etag"')
                    self.end_headers()
                    self.wfile.write(chunk)
                    return

                self._record(200)
                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", '"phase5-etag"')
                self.end_headers()
                self.wfile.write(owner.payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._server = server
        self._thread = thread
        thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        if self._server is not None:
            self._server.server_close()


def test_local_api_auth_and_validation() -> None:
    received: list[BridgeAddRequest] = []

    def _on_add(req: BridgeAddRequest) -> str:
        received.append(req)
        return "dl-test-001"

    with LocalApiServer(port=0, token="secret-phase5-token", on_add=_on_add) as api:
        assert api.host == "127.0.0.1"
        base = f"http://{api.host}:{api.port}"

        # Missing token rejected on /health and /add
        status, _ = _http_json(f"{base}/health")
        assert status == 401
        status, _ = _http_json(
            f"{base}/add",
            method="POST",
            payload={"url": "https://example.com/file.zip"},
        )
        assert status == 401

        # Wrong token rejected on /health and /add
        bad = {"X-Auth-Token": "wrong-token"}
        status, _ = _http_json(f"{base}/health", headers=bad)
        assert status == 401
        status, _ = _http_json(
            f"{base}/add",
            method="POST",
            headers=bad,
            payload={"url": "https://example.com/file.zip"},
        )
        assert status == 401

        # Valid token succeeds on /health
        good = {"X-Auth-Token": "secret-phase5-token"}
        status, body = _http_json(f"{base}/health", headers=good)
        assert status == 200
        assert body == {"status": "ok", "app": "Download Booster"}

        # Invalid URL schemes rejected
        for invalid_url in ("ftp://example.com/a.bin", "blob:https://example.com/123", "not-a-url"):
            status, _ = _http_json(
                f"{base}/add",
                method="POST",
                headers=good,
                payload={"url": invalid_url},
            )
            assert status == 400
        assert received == []


def test_authenticated_end_to_end_handoff_and_persistence(tmp_path: Path) -> None:
    payload = (b"DownloadBooster-Phase5-Auth-Block!" * 15500)[: 512 * 1024]
    auth_server = _AuthFileServer(payload)
    auth_server.start()
    try:
        # Confirm unauthenticated requests are rejected with 403.
        status, _ = _http_json(auth_server.url)
        assert status == 403

        settings_path = tmp_path / "settings.json"
        settings_manager = SettingsManager(settings_path)
        initial = settings_manager.load()
        assert len(initial.bridge_token) == 48
        persisted_raw = json.loads(settings_path.read_text(encoding="utf-8"))
        assert persisted_raw["bridge_token"] == initial.bridge_token

        free_port = _find_free_port()
        download_dir = tmp_path / "downloads"
        db_path = tmp_path / "state.db"
        settings = settings_manager.update(
            download_dir=str(download_dir),
            db_path=str(db_path),
            bridge_enabled=True,
            bridge_port=free_port,
        )

        bridge = AsyncDownloadBridge(
            settings_manager,
            manager_kwargs={"connections": 4},
        )
        bridge.start()
        try:
            assert bridge.local_api_port == free_port
            base = f"http://127.0.0.1:{free_port}"
            sent_headers = {
                "Cookie": EXPECTED_COOKIE,
                "Referer": EXPECTED_REFERER,
                "User-Agent": EXPECTED_UA,
            }
            status, body = _http_json(
                f"{base}/add",
                method="POST",
                headers={"X-Auth-Token": settings.bridge_token},
                payload={
                    "url": auth_server.url,
                    "filename": "protected_payload.bin",
                    "headers": sent_headers,
                    "priority": 1,
                },
            )
            assert status == 201
            assert body["status"] == "queued"
            download_id = body["download_id"]
            assert download_id

            # Wait for completion via StateStore polling
            deadline = time.monotonic() + 15.0
            final_record = None
            with StateStore(db_path) as store:
                while time.monotonic() < deadline:
                    rec = store.get_download(download_id)
                    if rec is not None and rec.status in {"completed", "failed"}:
                        final_record = rec
                        break
                    time.sleep(0.05)

            assert final_record is not None
            assert final_record.status == "completed"
            assert final_record.headers == sent_headers

            output_file = Path(final_record.dest_path)
            assert output_file.exists()
            actual_sha256 = hashlib.sha256(output_file.read_bytes()).hexdigest()
            assert actual_sha256 == auth_server.sha256
        finally:
            bridge.shutdown()
    finally:
        auth_server.stop()


def test_storage_migration_adds_headers_json_idempotently(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    with conn:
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
    conn.close()

    with StateStore(db_path) as store:
        rec = store.create_download(
            url="https://example.com/file.bin",
            dest_path=tmp_path / "file.bin",
            temp_path=tmp_path / "file.bin.part",
            total_size=10,
            headers={"Cookie": "a=1", "Referer": "https://example.com/"},
        )
        assert rec.headers == {"Cookie": "a=1", "Referer": "https://example.com/"}

    # Re-opening store must remain idempotent
    with StateStore(db_path) as store:
        loaded = store.get_download(rec.id)
        assert loaded is not None
        assert loaded.headers == {"Cookie": "a=1", "Referer": "https://example.com/"}


def test_settings_dialog_browser_integration_controls(monkeypatch, tmp_path: Path) -> None:
    from PySide6.QtWidgets import QMessageBox

    _app = QApplication.instance() or QApplication([])
    settings_manager = SettingsManager(tmp_path / "settings.json")
    initial = settings_manager.load()

    prompts: list[str] = []

    def fake_question(*args, **kwargs):
        prompts.append(str(args[1]) if len(args) > 1 else "")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", fake_question)

    dialog = SettingsDialog(initial)
    try:
        assert dialog.bridge_enabled_checkbox.isChecked() is True
        assert dialog.bridge_port_spin.value() == initial.bridge_port
        assert dialog.bridge_token_edit.isReadOnly() is True
        assert dialog.bridge_token_edit.text() == initial.bridge_token

        dialog.copy_token_button.click()
        clipboard = QApplication.clipboard()
        assert clipboard is not None
        assert clipboard.text() == initial.bridge_token

        dialog.regenerate_token_button.click()
        assert len(prompts) == 1
        new_token = dialog.bridge_token_edit.text()
        assert len(new_token) == 48
        assert new_token != initial.bridge_token

        dialog.bridge_enabled_checkbox.setChecked(False)
        dialog.bridge_port_spin.setValue(45700)
        updated = dialog.get_settings()
        assert updated.bridge_enabled is False
        assert updated.bridge_port == 45700
        assert updated.bridge_token == new_token
    finally:
        dialog.close()


def test_mv3_extension_manifest_and_assets() -> None:
    ext_dir = Path(__file__).resolve().parent.parent / "extension"
    manifest_path = ext_dir / "manifest.json"
    assert manifest_path.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert {"downloads", "cookies", "storage"}.issubset(set(manifest["permissions"]))
    assert manifest["host_permissions"] == ["http://*/*", "https://*/*"]
    assert "<all_urls>" not in manifest["host_permissions"]
    assert manifest["homepage_url"] == "https://github.com/hassanrazapbg-hash/download-booster"

    service_worker = manifest["background"]["service_worker"]
    popup_html = manifest["action"]["default_popup"]
    assert (ext_dir / service_worker).is_file()
    assert (ext_dir / popup_html).is_file()
    assert (ext_dir / "popup.js").is_file()
    assert 'src="popup.js"' in (ext_dir / popup_html).read_text(encoding="utf-8")

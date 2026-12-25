from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any
from urllib.parse import urlparse, urlsplit

LOCAL_API_HOST = "127.0.0.1"
DEFAULT_LOCAL_API_PORT = 45678
MAX_BODY_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class BridgeAddRequest:
    url: str
    filename: str | None = None
    headers: dict[str, str] | None = None
    save_dir: str | None = None
    priority: int = 0


class _ThreadingLocalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class LocalApiServer:
    """Lightweight stdlib HTTP API bridge bound strictly to 127.0.0.1."""

    def __init__(
        self,
        *,
        port: int = DEFAULT_LOCAL_API_PORT,
        token: str,
        on_add: Callable[[BridgeAddRequest], Any] | None = None,
    ) -> None:
        self._port = int(port)
        if not (0 <= self._port <= 65535):
            raise ValueError("port must be between 0 and 65535")
        self._token = str(token or "").strip()
        self._token_lock = threading.Lock()
        self._on_add = on_add

        self._server: _ThreadingLocalHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()

    @property
    def host(self) -> str:
        return LOCAL_API_HOST

    @property
    def port(self) -> int:
        server = self._server
        if server is not None:
            return int(server.server_address[1])
        return self._port

    @property
    def token(self) -> str:
        with self._token_lock:
            return self._token

    def set_token(self, token: str) -> None:
        with self._token_lock:
            self._token = str(token or "").strip()

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return self._server is not None and thread is not None and thread.is_alive()

    def _verify_token(self, provided: str | None) -> bool:
        expected = self.token
        if not expected or provided is None:
            return False
        return hmac.compare_digest(provided, expected)

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        bridge = self

        class _BridgeHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _authenticate(self) -> bool:
                provided = self.headers.get("X-Auth-Token")
                if not bridge._verify_token(provided):
                    self._send_json(401, {"error": "Unauthorized"})
                    return False
                return True

            def _normalized_path(self) -> str:
                raw = urlsplit(self.path).path
                return raw.rstrip("/") or "/"

            def _read_json_body(self) -> dict[str, Any] | None:
                raw_len = self.headers.get("Content-Length")
                if raw_len is None:
                    self._send_json(400, {"error": "Missing Content-Length header"})
                    return None
                try:
                    length = int(raw_len.strip())
                except ValueError:
                    self._send_json(400, {"error": "Invalid Content-Length header"})
                    return None
                if length < 0:
                    self._send_json(400, {"error": "Invalid Content-Length header"})
                    return None
                if length > MAX_BODY_BYTES:
                    self._send_json(413, {"error": "Request body too large"})
                    return None

                raw_bytes = self.rfile.read(length) if length > 0 else b""
                try:
                    parsed = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(400, {"error": "Invalid JSON body"})
                    return None
                if not isinstance(parsed, dict):
                    self._send_json(400, {"error": "JSON body must be an object"})
                    return None
                return parsed

            @staticmethod
            def _parse_add_request(data: dict[str, Any]) -> BridgeAddRequest:
                raw_url = data.get("url")
                if not isinstance(raw_url, str) or not raw_url.strip():
                    raise ValueError("url must be a non-empty HTTP/HTTPS URL")
                url = raw_url.strip()
                parsed = urlparse(url)
                if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                    raise ValueError("url must use http:// or https:// scheme")

                raw_filename = data.get("filename")
                if raw_filename is not None and not isinstance(raw_filename, str):
                    raise ValueError("filename must be a string")
                filename = raw_filename.strip() or None if raw_filename is not None else None

                raw_save_dir = data.get("save_dir")
                if raw_save_dir is not None and not isinstance(raw_save_dir, str):
                    raise ValueError("save_dir must be a string")
                save_dir = raw_save_dir.strip() or None if raw_save_dir is not None else None

                raw_priority = data.get("priority", 0)
                if raw_priority is None:
                    priority = 0
                elif isinstance(raw_priority, bool) or not isinstance(raw_priority, int):
                    raise ValueError("priority must be an integer")
                else:
                    priority = raw_priority

                raw_headers = data.get("headers")
                headers: dict[str, str] | None = None
                if raw_headers is not None:
                    if not isinstance(raw_headers, dict):
                        raise ValueError("headers must be an object mapping strings to strings")
                    cleaned: dict[str, str] = {}
                    for k, v in raw_headers.items():
                        if not isinstance(k, str) or not isinstance(v, str):
                            raise ValueError("headers keys and values must be strings")
                        key = k.strip()
                        if key:
                            cleaned[key] = v
                    headers = cleaned or None

                return BridgeAddRequest(
                    url=url,
                    filename=filename,
                    headers=headers,
                    save_dir=save_dir,
                    priority=priority,
                )

            def do_GET(self) -> None:  # noqa: N802
                if not self._authenticate():
                    return
                path = self._normalized_path()
                if path == "/health":
                    self._send_json(200, {"status": "ok", "app": "Download Booster"})
                    return
                if path == "/add":
                    self._send_json(405, {"error": "Method not allowed"})
                    return
                self._send_json(404, {"error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._authenticate():
                    return
                path = self._normalized_path()
                if path == "/health":
                    self._send_json(405, {"error": "Method not allowed"})
                    return
                if path != "/add":
                    self._send_json(404, {"error": "Not found"})
                    return

                payload = self._read_json_body()
                if payload is None:
                    return
                try:
                    req = self._parse_add_request(payload)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return

                if bridge._on_add is None:
                    self._send_json(503, {"error": "Download handler is not configured"})
                    return

                try:
                    result = bridge._on_add(req)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                    return

                download_id = (
                    result if isinstance(result, str) else getattr(result, "id", str(result))
                )
                self._send_json(201, {"status": "queued", "download_id": download_id})

            def _reject_other_method(self) -> None:
                if not self._authenticate():
                    return
                path = self._normalized_path()
                if path in {"/health", "/add"}:
                    self._send_json(405, {"error": "Method not allowed"})
                    return
                self._send_json(404, {"error": "Not found"})

            def do_PUT(self) -> None:  # noqa: N802
                self._reject_other_method()

            def do_DELETE(self) -> None:  # noqa: N802
                self._reject_other_method()

            def do_HEAD(self) -> None:  # noqa: N802
                self._reject_other_method()

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._reject_other_method()

            def do_PATCH(self) -> None:  # noqa: N802
                self._reject_other_method()

        return _BridgeHandler

    def start(self) -> int:
        with self._lifecycle_lock:
            if self._server is not None and self._thread is not None and self._thread.is_alive():
                return int(self._server.server_address[1])

            server = _ThreadingLocalHTTPServer(
                (LOCAL_API_HOST, self._port),
                self._make_handler(),
            )
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.2},
                name="DownloadBoosterLocalAPI",
                daemon=True,
            )
            self._server = server
            self._thread = thread
            thread.start()
            return int(server.server_address[1])

    def stop(self, timeout: float = 5.0) -> None:
        with self._lifecycle_lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None

        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
        if thread is not None:
            thread.join(timeout=timeout)
        if server is not None:
            try:
                server.server_close()
            except Exception:
                pass

    def __enter__(self) -> LocalApiServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any
from urllib.parse import urlparse, urlsplit

from .media_engine import MediaError, probe_media

LOCAL_API_HOST = "127.0.0.1"
DEFAULT_LOCAL_API_PORT = 45678
MAX_BODY_BYTES = 1024 * 1024
_POST_ONLY_PATHS = frozenset({"/add", "/show", "/api/media/probe", "/api/media/download"})


@dataclass(frozen=True, slots=True)
class BridgeAddRequest:
    url: str
    filename: str | None = None
    headers: dict[str, str] | None = None
    save_dir: str | None = None
    priority: int = 0


@dataclass(frozen=True, slots=True)
class BridgeMediaProbeRequest:
    url: str
    headers: dict[str, str] | None = None
    timeout: float = 15.0
    bypass_cache: bool = False
    min_height: int | None = None


@dataclass(frozen=True, slots=True)
class BridgeMediaDownloadRequest:
    url: str
    format_selector: str
    mode: str = "video"
    quality_label: str = ""
    title: str = ""
    save_dir: str | None = None
    headers: dict[str, str] | None = None


async def _run_probe_in_thread(
    url: str,
    headers: dict[str, str] | None,
    timeout: float,
    bypass_cache: bool = False,
    min_height: int | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
    if bypass_cache:
        kwargs["bypass_cache"] = True
    if min_height is not None and min_height > 0:
        kwargs["min_height"] = min_height
    return await asyncio.to_thread(probe_media, url, **kwargs)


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
        queue_manager: Any | None = None,
        on_media_probe: Callable[[BridgeMediaProbeRequest], Any] | None = None,
        on_media_download: Callable[[BridgeMediaDownloadRequest], Any] | None = None,
        on_show: Callable[[], Any] | None = None,
    ) -> None:
        self._port = int(port)
        if not (0 <= self._port <= 65535):
            raise ValueError("port must be between 0 and 65535")
        self._token = str(token or "").strip()
        self._token_lock = threading.Lock()
        self._on_add = on_add
        self._queue_manager = queue_manager
        self._on_media_probe = on_media_probe
        self._on_media_download = on_media_download
        self._on_show = on_show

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
                if status_code in {401, 405, 413}:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _drain_request_body(self) -> bool:
                raw_len = self.headers.get("Content-Length")
                if raw_len is None:
                    return True
                try:
                    length = int(raw_len.strip())
                except ValueError:
                    return False
                if length < 0 or length > MAX_BODY_BYTES:
                    return False
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        return False
                    remaining -= len(chunk)
                return True

            def _authenticate(self) -> bool:
                auth_header = self.headers.get("Authorization")
                if auth_header is not None:
                    parts = auth_header.strip().split(None, 1)
                    if len(parts) != 2 or parts[0].lower() != "bearer":
                        self._drain_request_body()
                        self._send_json(401, {"error": "Unauthorized"})
                        return False
                    provided: str | None = parts[1].strip()
                else:
                    provided = self.headers.get("X-Auth-Token")
                if not bridge._verify_token(provided):
                    self._drain_request_body()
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
            def _parse_url(data: dict[str, Any]) -> str:
                raw_url = data.get("url")
                if not isinstance(raw_url, str) or not raw_url.strip():
                    raise ValueError("url must be a non-empty HTTP/HTTPS URL")
                url = raw_url.strip()
                parsed = urlparse(url)
                if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                    raise ValueError("url must use http:// or https:// scheme")
                return url

            @staticmethod
            def _parse_headers(raw_headers: Any) -> dict[str, str] | None:
                if raw_headers is None:
                    return None
                if not isinstance(raw_headers, dict):
                    raise ValueError("headers must be an object mapping strings to strings")
                cleaned: dict[str, str] = {}
                for k, v in raw_headers.items():
                    if not isinstance(k, str) or not isinstance(v, str):
                        raise ValueError("headers keys and values must be strings")
                    key = k.strip()
                    if key:
                        cleaned[key] = v
                return cleaned or None

            @classmethod
            def _parse_add_request(cls, data: dict[str, Any]) -> BridgeAddRequest:
                url = cls._parse_url(data)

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

                headers = cls._parse_headers(data.get("headers"))

                return BridgeAddRequest(
                    url=url,
                    filename=filename,
                    headers=headers,
                    save_dir=save_dir,
                    priority=priority,
                )

            @classmethod
            def _parse_media_probe_request(cls, data: dict[str, Any]) -> BridgeMediaProbeRequest:
                url = cls._parse_url(data)
                headers = cls._parse_headers(data.get("headers"))

                raw_timeout = data.get("timeout", 15.0)
                if raw_timeout is None:
                    timeout = 15.0
                elif isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
                    raise ValueError("timeout must be a positive number")
                else:
                    timeout = float(raw_timeout)
                    if timeout <= 0:
                        raise ValueError("timeout must be a positive number")

                raw_bypass = data.get("bypass_cache", False)
                bypass_cache = bool(raw_bypass) if isinstance(raw_bypass, bool) else False

                raw_min_height = data.get("min_height")
                min_height: int | None = None
                if (
                    raw_min_height is not None
                    and not isinstance(raw_min_height, bool)
                    and isinstance(raw_min_height, (int, float))
                    and raw_min_height > 0
                ):
                    min_height = int(raw_min_height)

                return BridgeMediaProbeRequest(
                    url=url,
                    headers=headers,
                    timeout=timeout,
                    bypass_cache=bypass_cache,
                    min_height=min_height,
                )

            @classmethod
            def _parse_media_download_request(
                cls, data: dict[str, Any]
            ) -> BridgeMediaDownloadRequest:
                url = cls._parse_url(data)

                raw_selector = data.get("format_selector")
                if not isinstance(raw_selector, str) or not raw_selector.strip():
                    raise ValueError("format_selector must be a non-empty string")
                format_selector = raw_selector.strip()

                raw_mode = data.get("mode", "video")
                if raw_mode is None:
                    mode = "video"
                elif not isinstance(raw_mode, str):
                    raise ValueError("mode must be 'video' or 'audio'")
                else:
                    mode = raw_mode.strip().lower() or "video"
                if mode not in {"video", "audio"}:
                    raise ValueError("mode must be 'video' or 'audio'")

                raw_quality = data.get("quality_label", "")
                if raw_quality is None:
                    quality_label = ""
                elif not isinstance(raw_quality, str):
                    raise ValueError("quality_label must be a string")
                else:
                    quality_label = raw_quality.strip()

                raw_title = data.get("title", "")
                if raw_title is None:
                    title = ""
                elif not isinstance(raw_title, str):
                    raise ValueError("title must be a string")
                else:
                    title = raw_title.strip()

                raw_save_dir = data.get("save_dir")
                if raw_save_dir is not None and not isinstance(raw_save_dir, str):
                    raise ValueError("save_dir must be a string")
                save_dir = raw_save_dir.strip() or None if raw_save_dir is not None else None

                headers = cls._parse_headers(data.get("headers"))

                return BridgeMediaDownloadRequest(
                    url=url,
                    format_selector=format_selector,
                    mode=mode,
                    quality_label=quality_label,
                    title=title,
                    save_dir=save_dir,
                    headers=headers,
                )

            def do_GET(self) -> None:  # noqa: N802
                if not self._authenticate():
                    return
                path = self._normalized_path()
                if path == "/health":
                    self._send_json(200, {"status": "ok", "app": "Download Booster"})
                    return
                if path in _POST_ONLY_PATHS:
                    self._send_json(405, {"error": "Method not allowed"})
                    return
                self._send_json(404, {"error": "Not found"})

            def _handle_media_probe(self) -> None:
                payload = self._read_json_body()
                if payload is None:
                    return
                try:
                    req = self._parse_media_probe_request(payload)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return

                try:
                    if bridge._on_media_probe is not None:
                        result = bridge._on_media_probe(req)
                    else:
                        result = asyncio.run(
                            _run_probe_in_thread(
                                req.url,
                                req.headers,
                                req.timeout,
                                bypass_cache=req.bypass_cache,
                                min_height=req.min_height,
                            )
                        )
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                except TimeoutError:
                    self._send_json(
                        504,
                        {"ok": False, "error": "Timed out while fetching video qualities."},
                    )
                    return
                except MediaError as exc:
                    self._send_json(502, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:
                    msg = str(exc).strip() or "Failed to probe media URL."
                    self._send_json(502, {"ok": False, "error": msg})
                    return

                response: dict[str, Any] = {"ok": True}
                if isinstance(result, dict):
                    response.update(result)
                    response["ok"] = True
                self._send_json(200, response)

            def _handle_media_download(self) -> None:
                payload = self._read_json_body()
                if payload is None:
                    return
                try:
                    req = self._parse_media_download_request(payload)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return

                try:
                    if bridge._on_media_download is not None:
                        result = bridge._on_media_download(req)
                    elif bridge._queue_manager is not None:
                        result = bridge._queue_manager.enqueue_media(
                            req.url,
                            req.format_selector,
                            mode=req.mode,
                            quality_label=req.quality_label,
                            title=req.title,
                            save_dir=req.save_dir,
                            headers=req.headers,
                        )
                    else:
                        self._send_json(
                            503,
                            {"ok": False, "error": "Media download handler is not configured"},
                        )
                        return
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                    return

                download_id = (
                    result if isinstance(result, str) else getattr(result, "id", str(result))
                )
                self._send_json(202, {"ok": True, "download_id": download_id})

            def do_POST(self) -> None:  # noqa: N802
                if not self._authenticate():
                    return
                path = self._normalized_path()
                if path == "/health":
                    self._send_json(405, {"error": "Method not allowed"})
                    return
                if path == "/show":
                    self._drain_request_body()
                    if bridge._on_show is not None:
                        try:
                            bridge._on_show()
                        except Exception as exc:
                            self._send_json(500, {"ok": False, "error": str(exc)})
                            return
                    self._send_json(200, {"ok": True})
                    return
                if path == "/api/media/probe":
                    self._handle_media_probe()
                    return
                if path == "/api/media/download":
                    self._handle_media_download()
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
                if path == "/health" or path in _POST_ONLY_PATHS:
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

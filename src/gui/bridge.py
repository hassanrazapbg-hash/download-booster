from __future__ import annotations

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import Any

import httpx
from PySide6.QtCore import QObject, Signal

from .. import media_engine
from ..engine import ProgressInfo
from ..local_api import (
    BridgeAddRequest,
    BridgeMediaDownloadRequest,
    BridgeMediaProbeRequest,
    LocalApiServer,
)
from ..prober import _extract_filename
from ..queue_manager import QueueManager
from ..settings import AppSettings, SettingsManager
from ..storage import DownloadRecord

_PROGRESS_EMIT_INTERVAL = 0.08


@dataclass(frozen=True, slots=True)
class SegmentSnapshot:
    """Immutable view of a single download segment for the UI thread."""

    id: int
    start_byte: int
    end_byte: int
    current_offset: int
    status: str

    @property
    def total_bytes(self) -> int:
        if self.end_byte < self.start_byte:
            return 0
        return self.end_byte - self.start_byte + 1

    @property
    def downloaded_bytes(self) -> int:
        raw = max(0, self.current_offset - self.start_byte)
        total = self.total_bytes
        if total > 0:
            return min(total, raw)
        return raw

    @property
    def percent(self) -> float:
        if self.status == "completed":
            return 100.0
        total = self.total_bytes
        if total <= 0:
            return 0.0
        return min(100.0, (self.downloaded_bytes / total) * 100.0)


@dataclass(frozen=True, slots=True)
class DownloadSnapshot:
    """Immutable view of a download row safe to pass across Qt signals."""

    id: str
    url: str
    filename: str
    dest_path: str
    total_size: int | None
    downloaded_bytes: int
    percent: float | None
    speed_bps: float
    eta_seconds: float | None
    status: str
    category: str
    priority: int
    created_at: str
    updated_at: str
    speed_limit_bps: int | None
    error_message: str | None = None
    media_options_json: str | None = None


class AsyncDownloadBridge(QObject):
    """Runs QueueManager on a dedicated asyncio thread and emits Qt signals."""

    downloads_loaded = Signal(list)
    download_added = Signal(object)
    download_updated = Signal(object)
    download_progress = Signal(str, object)
    segments_updated = Signal(str, list)
    status_changed = Signal(str, str)
    download_removed = Signal(str)
    download_error = Signal(str, str)
    stats_updated = Signal(int, float)
    settings_applied = Signal(object)
    show_window_requested = Signal()

    def __init__(
        self,
        settings_manager: SettingsManager,
        *,
        parent: QObject | None = None,
        manager_kwargs: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings_manager = settings_manager
        self.settings: AppSettings = settings_manager.load()
        self._manager_kwargs = dict(manager_kwargs or {})

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._manager: QueueManager | None = None
        self._api_server: LocalApiServer | None = None
        self._api_error: BaseException | None = None
        self._ready_event = threading.Event()
        self._startup_error: BaseException | None = None
        self._stopping = False
        self._lock = threading.Lock()

        self._live_progress: dict[str, ProgressInfo] = {}
        self._live_speeds: dict[str, float] = {}
        self._last_progress_emit: dict[str, float] = {}

    @property
    def is_running(self) -> bool:
        thread = self._thread
        loop = self._loop
        return (
            thread is not None
            and thread.is_alive()
            and loop is not None
            and loop.is_running()
            and not self._stopping
        )

    @property
    def local_api_server(self) -> LocalApiServer | None:
        return self._api_server

    @property
    def local_api_port(self) -> int | None:
        server = self._api_server
        if server is not None and server.is_running:
            return server.port
        return None

    def _handle_api_add(self, req: BridgeAddRequest) -> str:
        fut = self.enqueue(
            req.url,
            filename=req.filename,
            folder=req.save_dir,
            priority=req.priority,
            headers=req.headers,
            auto_start=True,
        )
        snapshot = fut.result(timeout=10.0)
        return snapshot.id

    def _handle_api_media_probe(self, req: BridgeMediaProbeRequest) -> dict[str, Any]:
        fut = self.probe_media(
            req.url,
            headers=req.headers,
            timeout=req.timeout,
            bypass_cache=req.bypass_cache,
            min_height=req.min_height,
        )
        return fut.result(timeout=max(35.0, float(req.timeout) + 15.0))

    def _handle_api_media_download(self, req: BridgeMediaDownloadRequest) -> str:
        fut = self.enqueue_media(
            req.url,
            req.format_selector,
            mode=req.mode,
            quality_label=req.quality_label,
            title=req.title,
            folder=req.save_dir,
            headers=req.headers,
            auto_start=True,
        )
        snapshot = fut.result(timeout=10.0)
        return snapshot.id

    def _handle_api_show(self) -> None:
        self._safe_emit(self.show_window_requested)

    def _sync_local_api(self, settings: AppSettings) -> None:
        with self._lock:
            current = self._api_server
            if self._stopping or not settings.bridge_enabled or not settings.bridge_token:
                self._api_server = None
                self._api_error = None
                if current is not None:
                    current.stop()
                return

            if (
                current is not None
                and current.is_running
                and current.port == settings.bridge_port
            ):
                current.set_token(settings.bridge_token)
                self._api_error = None
                return

            if current is not None:
                self._api_server = None
                current.stop()

            server = LocalApiServer(
                port=settings.bridge_port,
                token=settings.bridge_token,
                on_add=self._handle_api_add,
                queue_manager=self._manager,
                on_media_probe=self._handle_api_media_probe,
                on_media_download=self._handle_api_media_download,
                on_show=self._handle_api_show,
            )
            try:
                server.start()
            except OSError as exc:
                self._api_error = exc
                self._api_server = None
                return
            self._api_error = None
            self._api_server = server

    def start(self, timeout: float = 10.0) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            self._startup_error = None
            self._ready_event.clear()
            thread = threading.Thread(
                target=self._run_loop,
                name="DownloadBoosterAsyncLoop",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        if not self._ready_event.wait(timeout=timeout):
            raise TimeoutError("Timed out starting async download bridge")
        if self._startup_error is not None:
            raise RuntimeError(
                f"Failed to start async download bridge: {self._startup_error}"
            ) from self._startup_error
        self._sync_local_api(self.settings)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        manager: QueueManager | None = None

        try:
            kwargs = dict(self._manager_kwargs)
            kwargs.setdefault("download_dir", self.settings.download_dir)
            kwargs.setdefault("db_path", self.settings.db_path)
            kwargs.setdefault("max_concurrent", self.settings.max_concurrent)
            kwargs.setdefault("connections", self.settings.max_connections)
            kwargs.setdefault(
                "global_speed_limit_bps",
                self.settings.global_speed_limit_bps,
            )
            kwargs["on_progress"] = self._on_progress
            kwargs["on_status_change"] = self._on_status_change

            manager = QueueManager(**kwargs)
            self._manager = manager
        except BaseException as exc:
            self._startup_error = exc
            self._ready_event.set()
            loop.close()
            self._loop = None
            return

        self._ready_event.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            except Exception:
                pass
            if manager is not None:
                try:
                    manager.close()
                except Exception:
                    pass
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()
            self._manager = None
            self._loop = None

    def _safe_emit(self, signal: Any, *args: Any) -> None:
        if self._stopping:
            return
        try:
            signal.emit(*args)
        except RuntimeError:
            pass

    def _submit(self, coro: Any) -> Future[Any]:
        loop = self._loop
        if loop is None or not loop.is_running() or self._stopping:
            coro.close()
            fut: Future[Any] = Future()
            fut.set_exception(RuntimeError("Async download bridge is not running"))
            return fut
        return asyncio.run_coroutine_threadsafe(coro, loop)

    def _read_segments(self, download_id: str) -> list[SegmentSnapshot]:
        manager = self._manager
        if manager is None:
            return []
        records = manager.store.get_segments(download_id)
        pending = manager.store._pending_checkpoints
        snapshots: list[SegmentSnapshot] = []
        for seg in records:
            override = pending.get(seg.id)
            if override is not None:
                offset, status = override
            else:
                offset, status = seg.current_offset, seg.status
            snapshots.append(
                SegmentSnapshot(
                    id=seg.id,
                    start_byte=seg.start_byte,
                    end_byte=seg.end_byte,
                    current_offset=offset,
                    status=status,
                )
            )
        return snapshots

    def _build_snapshot(
        self,
        record: DownloadRecord,
        progress: ProgressInfo | None = None,
        *,
        segments: list[SegmentSnapshot] | None = None,
    ) -> DownloadSnapshot:
        manager = self._manager
        filename = Path(record.dest_path).name or record.url
        total_size = record.total_size
        downloaded_bytes = 0
        percent: float | None = None
        speed_bps = 0.0
        eta_seconds: float | None = None
        error_message: str | None = None

        live = progress if progress is not None else self._live_progress.get(record.id)

        if record.status == "completed":
            if total_size is None and live is not None:
                total_size = live.total_bytes
            if total_size is None:
                dest = Path(record.dest_path)
                if dest.exists():
                    try:
                        total_size = dest.stat().st_size
                    except OSError:
                        total_size = None
            downloaded_bytes = total_size if total_size is not None else (
                live.downloaded_bytes if live is not None else 0
            )
            percent = 100.0
        elif record.status == "downloading" and live is not None:
            downloaded_bytes = live.downloaded_bytes
            total_size = live.total_bytes if live.total_bytes is not None else total_size
            speed_bps = max(0.0, float(live.speed_bps))
            percent = live.percent
            if percent is None and total_size and total_size > 0:
                percent = min(100.0, (downloaded_bytes / total_size) * 100.0)
            if total_size is not None and speed_bps > 0:
                eta_seconds = max(0.0, (total_size - downloaded_bytes) / speed_bps)
        else:
            segs = segments if segments is not None else self._read_segments(record.id)
            if segs:
                downloaded_bytes = sum(s.downloaded_bytes for s in segs)
                if total_size is None:
                    max_end = max(s.end_byte for s in segs)
                    if max_end >= 0:
                        total_size = max_end + 1
                if total_size and total_size > 0:
                    percent = min(100.0, (downloaded_bytes / total_size) * 100.0)
            elif live is not None:
                downloaded_bytes = live.downloaded_bytes
                total_size = live.total_bytes if live.total_bytes is not None else total_size
                percent = live.percent
            else:
                percent = 0.0 if (total_size is not None and total_size > 0) else None

        if record.status == "failed" and manager is not None:
            err = manager.get_error(record.id)
            if err is not None:
                error_message = str(err)

        return DownloadSnapshot(
            id=record.id,
            url=record.url,
            filename=filename,
            dest_path=record.dest_path,
            total_size=total_size,
            downloaded_bytes=downloaded_bytes,
            percent=percent,
            speed_bps=speed_bps,
            eta_seconds=eta_seconds,
            status=record.status,
            category=record.category,
            priority=record.priority,
            created_at=record.created_at,
            updated_at=record.updated_at,
            speed_limit_bps=record.speed_limit_bps,
            error_message=error_message,
            media_options_json=record.media_options_json,
        )

    def _emit_stats(self) -> None:
        manager = self._manager
        if manager is None:
            return
        active_count = manager.active_count
        total_speed = sum(self._live_speeds.values())
        self._safe_emit(self.stats_updated, active_count, total_speed)

    def _on_progress(self, download_id: str, info: ProgressInfo) -> None:
        self._live_progress[download_id] = info
        self._live_speeds[download_id] = max(0.0, float(info.speed_bps))

        now = time.monotonic()
        last = self._last_progress_emit.get(download_id, 0.0)
        is_complete = info.percent is not None and info.percent >= 100.0
        if last > 0.0 and not is_complete and (now - last) < _PROGRESS_EMIT_INTERVAL:
            return
        self._last_progress_emit[download_id] = now

        manager = self._manager
        if manager is None:
            return
        record = manager.get_download(download_id)
        if record is None:
            return

        segments = self._read_segments(download_id)
        snapshot = self._build_snapshot(record, info, segments=segments)
        self._safe_emit(self.download_progress, download_id, snapshot)
        self._safe_emit(self.segments_updated, download_id, segments)
        self._emit_stats()

    def _on_status_change(self, download_id: str, status: str) -> None:
        if status != "downloading":
            self._live_speeds.pop(download_id, None)
            self._last_progress_emit.pop(download_id, None)

        manager = self._manager
        if manager is None:
            return

        record = manager.get_download(download_id)
        if record is not None:
            segments = self._read_segments(download_id)
            snapshot = self._build_snapshot(record, segments=segments)
            self._safe_emit(self.download_updated, snapshot)
            self._safe_emit(self.segments_updated, download_id, segments)
            self._safe_emit(self.status_changed, download_id, status)
            if status == "failed" and snapshot.error_message:
                self._safe_emit(self.download_error, download_id, snapshot.error_message)
        else:
            self._safe_emit(self.status_changed, download_id, status)
        self._emit_stats()

    def refresh_all(self) -> Future[list[DownloadSnapshot]]:
        async def _op() -> list[DownloadSnapshot]:
            manager = self._manager
            if manager is None:
                return []
            snapshots = [
                self._build_snapshot(rec) for rec in manager.list_downloads()
            ]
            self._safe_emit(self.downloads_loaded, snapshots)
            self._emit_stats()
            return snapshots

        return self._submit(_op())

    def request_segments(self, download_id: str) -> Future[list[SegmentSnapshot]]:
        async def _op() -> list[SegmentSnapshot]:
            manager = self._manager
            if manager is None:
                return []
            segments = self._read_segments(download_id)
            record = manager.get_download(download_id)
            if record is not None:
                snapshot = self._build_snapshot(record, segments=segments)
                self._safe_emit(self.download_updated, snapshot)
            self._safe_emit(self.segments_updated, download_id, segments)
            return segments

        return self._submit(_op())

    def enqueue(
        self,
        url: str,
        *,
        filename: str | None = None,
        folder: str | None = None,
        category: str | None = None,
        priority: int = 0,
        speed_limit_bps: int | None = None,
        headers: dict[str, str] | None = None,
        auto_start: bool = True,
    ) -> Future[DownloadSnapshot]:
        async def _op() -> DownloadSnapshot:
            manager = self._manager
            if manager is None:
                raise RuntimeError("QueueManager is not initialized")

            clean_filename = filename.strip() if filename and filename.strip() else None
            clean_folder = folder.strip() if folder and folder.strip() else None
            original_dir = manager.download_dir
            using_custom_folder = False

            if clean_folder is not None:
                target_dir = Path(clean_folder)
                try:
                    using_custom_folder = (
                        target_dir.resolve() != original_dir.resolve()
                    )
                except OSError:
                    using_custom_folder = target_dir != original_dir
            else:
                target_dir = original_dir

            resolved_category = category
            if using_custom_folder and resolved_category is None:
                derived_name = (
                    clean_filename
                    if clean_filename is not None
                    else _extract_filename(httpx.Headers(), url)
                )
                resolved_category = manager.categorizer.categorize(derived_name)

            if using_custom_folder:
                target_dir.mkdir(parents=True, exist_ok=True)
            record = manager.enqueue(
                url.strip(),
                filename=clean_filename,
                category=resolved_category,
                priority=priority,
                speed_limit_bps=speed_limit_bps,
                headers=headers,
                save_dir=target_dir if using_custom_folder else None,
                auto_start=False,
            )

            snapshot = self._build_snapshot(record)
            self._safe_emit(self.download_added, snapshot)
            if auto_start:
                manager.dispatch()
            self._emit_stats()
            return snapshot

        return self._submit(_op())

    def probe_media(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
        bypass_cache: bool = False,
        min_height: int | None = None,
    ) -> Future[dict[str, Any]]:
        async def _op() -> dict[str, Any]:
            kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
            if bypass_cache:
                kwargs["bypass_cache"] = True
            if min_height is not None and min_height > 0:
                kwargs["min_height"] = int(min_height)
            return await asyncio.to_thread(
                media_engine.probe_media,
                url.strip(),
                **kwargs,
            )

        return self._submit(_op())

    def enqueue_media(
        self,
        url: str,
        format_selector: str,
        *,
        mode: str = "video",
        quality_label: str = "",
        title: str = "",
        folder: str | None = None,
        priority: int = 0,
        speed_limit_bps: int | None = None,
        headers: dict[str, str] | None = None,
        auto_start: bool = True,
    ) -> Future[DownloadSnapshot]:
        async def _op() -> DownloadSnapshot:
            manager = self._manager
            if manager is None:
                raise RuntimeError("QueueManager is not initialized")

            clean_folder = folder.strip() if folder and folder.strip() else None
            original_dir = manager.download_dir
            using_custom_folder = False

            if clean_folder is not None:
                target_dir = Path(clean_folder)
                try:
                    using_custom_folder = (
                        target_dir.resolve() != original_dir.resolve()
                    )
                except OSError:
                    using_custom_folder = target_dir != original_dir
            else:
                target_dir = original_dir

            if using_custom_folder:
                target_dir.mkdir(parents=True, exist_ok=True)

            record = manager.enqueue_media(
                url.strip(),
                format_selector,
                mode=mode,
                quality_label=quality_label,
                title=title,
                save_dir=target_dir if using_custom_folder else None,
                headers=headers,
                priority=priority,
                speed_limit_bps=speed_limit_bps,
                auto_start=False,
            )

            snapshot = self._build_snapshot(record)
            self._safe_emit(self.download_added, snapshot)
            if auto_start:
                manager.dispatch()
            self._emit_stats()
            return snapshot

        return self._submit(_op())

    def pause(self, download_id: str) -> Future[bool]:
        async def _op() -> bool:
            manager = self._manager
            if manager is None:
                return False
            return await manager.pause(download_id)

        return self._submit(_op())

    def pause_all(self) -> Future[list[str]]:
        async def _op() -> list[str]:
            manager = self._manager
            if manager is None:
                return []
            return await manager.pause_all()

        return self._submit(_op())

    def resume(self, download_id: str) -> Future[bool]:
        async def _op() -> bool:
            manager = self._manager
            if manager is None:
                return False
            return await manager.resume(download_id)

        return self._submit(_op())

    def resume_all(self) -> Future[list[str]]:
        async def _op() -> list[str]:
            manager = self._manager
            if manager is None:
                return []
            return await manager.resume_all()

        return self._submit(_op())

    def delete(
        self,
        download_id: str,
        *,
        delete_files: bool = True,
    ) -> Future[bool]:
        async def _op() -> bool:
            manager = self._manager
            if manager is None:
                return False
            deleted = await manager.delete(download_id, delete_files=delete_files)
            self._live_progress.pop(download_id, None)
            self._live_speeds.pop(download_id, None)
            self._last_progress_emit.pop(download_id, None)
            if deleted:
                self._safe_emit(self.download_removed, download_id)
                self._emit_stats()
            return deleted

        return self._submit(_op())

    def apply_settings(self, settings: AppSettings) -> Future[AppSettings]:
        async def _op() -> AppSettings:
            saved = self.settings_manager.save(settings)
            self.settings = saved
            manager = self._manager
            if manager is not None:
                new_dir = Path(saved.download_dir)
                new_dir.mkdir(parents=True, exist_ok=True)
                manager.download_dir = new_dir
                manager.engine.connections = saved.max_connections
                manager.set_global_speed_limit(saved.global_speed_limit_bps)
                manager.set_max_concurrent(saved.max_concurrent)
            self._sync_local_api(saved)
            self._safe_emit(self.settings_applied, saved)
            return saved

        return self._submit(_op())

    def shutdown(self, timeout: float = 10.0) -> None:
        with self._lock:
            if self._stopping and self._thread is None and self._api_server is None:
                return
            self._stopping = True
            api_server = self._api_server
            self._api_server = None
            loop = self._loop
            thread = self._thread
            manager = self._manager

        if api_server is not None:
            api_server.stop(timeout=timeout)

        if loop is not None and loop.is_running():
            if manager is not None:
                try:
                    fut = asyncio.run_coroutine_threadsafe(manager.aclose(), loop)
                    fut.result(timeout=timeout)
                except Exception:
                    pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass

        if thread is not None:
            thread.join(timeout=timeout)

        with self._lock:
            self._thread = None

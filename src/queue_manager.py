from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
from pathlib import Path
import time
from typing import Any

import httpx

from .categorizer import Categorizer, ConflictResolver
from .engine import (
    CHUNK_SIZE,
    DEFAULT_CHECKPOINT_INTERVAL,
    DEFAULT_CONNECTIONS,
    DEFAULT_MAX_RETRIES,
    DEFAULT_MIN_SPLIT_SIZE,
    DEFAULT_RETRY_BACKOFF,
    DownloadEngine,
    DownloadError,
    DownloadPaused,
    DownloadResult,
    ProgressInfo,
)
from .prober import _extract_filename
from .storage import DEFAULT_DB_PATH, DownloadRecord, StateStore
from .throttle import BandwidthLimiter

_NON_TERMINAL_STATUSES = frozenset({"queued", "downloading", "paused"})


def _normalize_speed_limit(speed_limit_bps: int | None) -> int | None:
    if speed_limit_bps is None:
        return None
    if speed_limit_bps < 0:
        raise ValueError("speed_limit_bps must be non-negative")
    return None if speed_limit_bps == 0 else int(speed_limit_bps)


class QueueManager:
    """Persistent SQLite-backed download queue with throttling and categorization."""

    def __init__(
        self,
        download_dir: str | Path,
        *,
        store: StateStore | None = None,
        db_path: str | Path | None = None,
        engine: DownloadEngine | None = None,
        max_concurrent: int = 4,
        global_speed_limit_bps: int | None = None,
        categorizer: Categorizer | None = None,
        conflict_resolver: ConflictResolver | None = None,
        connections: int = DEFAULT_CONNECTIONS,
        chunk_size: int = CHUNK_SIZE,
        timeout: float = 60.0,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_backoff_base: float = DEFAULT_RETRY_BACKOFF,
        min_split_size: int = DEFAULT_MIN_SPLIT_SIZE,
        checkpoint_interval: float = DEFAULT_CHECKPOINT_INTERVAL,
        enable_dynamic_splitting: bool = True,
        on_progress: Callable[[str, ProgressInfo], None] | None = None,
        on_status_change: Callable[[str, str], None] | None = None,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")

        self.download_dir = Path(download_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self._max_concurrent = max_concurrent

        if store is not None:
            self.store = store
            self._owns_store = False
        else:
            target_db = db_path if db_path is not None else DEFAULT_DB_PATH
            self.store = StateStore(target_db, checkpoint_interval=checkpoint_interval)
            self._owns_store = True

        norm_global = _normalize_speed_limit(global_speed_limit_bps)
        self.global_limiter = BandwidthLimiter(norm_global)

        if engine is not None:
            self.engine = engine
            if self.engine.store is None and self.engine.db_path is None:
                self.engine.store = self.store
        else:
            self.engine = DownloadEngine(
                connections=connections,
                chunk_size=chunk_size,
                timeout=timeout,
                store=self.store,
                max_retries=max_retries,
                retry_backoff_base=retry_backoff_base,
                min_split_size=min_split_size,
                checkpoint_interval=checkpoint_interval,
                enable_dynamic_splitting=enable_dynamic_splitting,
            )

        self.categorizer = categorizer or Categorizer(conflict_resolver=conflict_resolver)
        self.on_progress = on_progress
        self.on_status_change = on_status_change

        self._active_tasks: dict[str, asyncio.Task[DownloadResult | None]] = {}
        self._pause_events: dict[str, asyncio.Event] = {}
        self._cancel_ids: set[str] = set()
        self._download_limiters: dict[str, BandwidthLimiter] = {}
        self._results: dict[str, DownloadResult] = {}
        self._errors: dict[str, BaseException] = {}
        self._requested_filenames: dict[
            str, tuple[str, bool, bool, ConflictResolver | None, Path]
        ] = {}
        self._suppress_auto_dispatch = False
        self._closed = False

    def __enter__(self) -> QueueManager:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    async def __aenter__(self) -> QueueManager:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_store:
            self.store.close()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._suppress_auto_dispatch = True
        try:
            await self.pause_all()
        finally:
            self._suppress_auto_dispatch = False
            self.close()

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    def set_max_concurrent(self, value: int) -> None:
        if value < 1:
            raise ValueError("max_concurrent must be at least 1")
        previous = self._max_concurrent
        self._max_concurrent = value
        if value > previous and not self._closed and not self._suppress_auto_dispatch:
            self.dispatch()

    @property
    def active_count(self) -> int:
        return len(self._active_tasks)

    @property
    def active_ids(self) -> tuple[str, ...]:
        return tuple(self._active_tasks.keys())

    def _notify_status(self, download_id: str, status: str) -> None:
        if self.on_status_change is not None:
            self.on_status_change(download_id, status)

    def _collect_reserved_paths(self, *, exclude_id: str | None = None) -> list[str]:
        reserved: list[str] = []
        for rec in self.store.list_downloads():
            if exclude_id is not None and rec.id == exclude_id:
                continue
            if rec.status in _NON_TERMINAL_STATUSES:
                reserved.append(rec.dest_path)
        return reserved

    def _get_or_create_limiter(self, record: DownloadRecord) -> BandwidthLimiter:
        limiter = self._download_limiters.get(record.id)
        if limiter is None:
            limiter = BandwidthLimiter(record.speed_limit_bps)
            self._download_limiters[record.id] = limiter
        return limiter

    def enqueue(
        self,
        url: str,
        *,
        filename: str | None = None,
        category: str | None = None,
        priority: int = 0,
        speed_limit_bps: int | None = None,
        conflict_resolver: ConflictResolver | None = None,
        auto_start: bool = False,
        headers: dict[str, str] | None = None,
        save_dir: str | Path | None = None,
    ) -> DownloadRecord:
        normalized_limit = _normalize_speed_limit(speed_limit_bps)
        derived_name = filename if filename is not None else _extract_filename(httpx.Headers(), url)
        target_dir = Path(save_dir) if save_dir is not None else self.download_dir
        reserved = self._collect_reserved_paths()
        dest_path, resolved_category = self.categorizer.resolve_path(
            target_dir,
            derived_name,
            category=category,
            conflict_resolver=conflict_resolver,
            reserved_paths=reserved,
            create_dir=True,
        )
        part_path = dest_path.with_name(f"{dest_path.name}.part")

        record = self.store.create_download(
            url=url,
            dest_path=dest_path,
            temp_path=part_path,
            total_size=None,
            status="queued",
            priority=priority,
            category=resolved_category,
            speed_limit_bps=normalized_limit,
            headers=headers,
        )
        self._download_limiters[record.id] = BandwidthLimiter(normalized_limit)
        self._requested_filenames[record.id] = (
            derived_name,
            filename is not None,
            category is not None,
            conflict_resolver,
            target_dir,
        )
        self._notify_status(record.id, "queued")

        if auto_start:
            self.dispatch()
        return record

    def dispatch(self) -> list[str]:
        if self._closed or self._suppress_auto_dispatch:
            return []
        started: list[str] = []
        if len(self._active_tasks) >= self._max_concurrent:
            return started

        queued = self.store.list_queued_downloads()
        for record in queued:
            if len(self._active_tasks) >= self._max_concurrent:
                break
            if record.id in self._active_tasks:
                continue

            self.store.update_download(record.id, status="downloading")
            pause_event = asyncio.Event()
            self._pause_events[record.id] = pause_event
            self._get_or_create_limiter(record)
            self._errors.pop(record.id, None)

            task = asyncio.create_task(self._run_job(record.id))
            self._active_tasks[record.id] = task
            started.append(record.id)

        return started

    async def start(self) -> list[str]:
        return self.dispatch()

    async def _run_job(self, download_id: str) -> DownloadResult | None:
        pause_event = self._pause_events[download_id]
        limiter = self._download_limiters.get(download_id)
        if limiter is None:
            record = self.store.get_download(download_id)
            limiter = BandwidthLimiter(record.speed_limit_bps if record is not None else None)
            self._download_limiters[download_id] = limiter

        self._notify_status(download_id, "downloading")

        progress_cb: Callable[[ProgressInfo], None] | None = None
        if self.on_progress is not None:
            cb = self.on_progress

            def _forward_progress(info: ProgressInfo) -> None:
                cb(download_id, info)

            progress_cb = _forward_progress

        try:
            result = await self.engine.resume(
                download_id,
                on_progress=progress_cb,
                pause_event=pause_event,
                global_limiter=self.global_limiter,
                download_limiter=limiter,
            )

            if download_id in self._cancel_ids:
                result.output_path.unlink(missing_ok=True)
                return None

            meta = self._requested_filenames.get(download_id)
            if meta is not None:
                (
                    initial_name,
                    explicit_filename,
                    explicit_category,
                    conflict_resolver,
                    target_dir,
                ) = meta
                if (
                    not explicit_filename
                    and not explicit_category
                    and result.probe.filename
                    and result.probe.filename != initial_name
                ):
                    reserved = self._collect_reserved_paths(exclude_id=download_id)
                    new_dest, new_category = self.categorizer.resolve_path(
                        target_dir,
                        result.probe.filename,
                        conflict_resolver=conflict_resolver,
                        reserved_paths=reserved,
                        create_dir=True,
                    )
                    if new_dest != result.output_path and result.output_path.exists():
                        os.replace(result.output_path, new_dest)
                        new_part = new_dest.with_name(f"{new_dest.name}.part")
                        self.store.update_download(
                            download_id,
                            dest_path=new_dest,
                            temp_path=new_part,
                            category=new_category,
                        )
                        result.output_path = new_dest

            self._results[download_id] = result
            self._notify_status(download_id, "completed")
            return result
        except DownloadPaused:
            if download_id in self._cancel_ids:
                return None
            self._notify_status(download_id, "paused")
            return None
        except asyncio.CancelledError:
            if download_id not in self._cancel_ids:
                self._notify_status(download_id, "paused")
            return None
        except BaseException as exc:
            if download_id in self._cancel_ids:
                return None
            self._errors[download_id] = exc
            self._notify_status(download_id, "failed")
            return None
        finally:
            self._active_tasks.pop(download_id, None)
            self._pause_events.pop(download_id, None)
            self._cancel_ids.discard(download_id)
            if not self._closed and not self._suppress_auto_dispatch:
                self.dispatch()

    async def pause(self, download_id: str) -> bool:
        task = self._active_tasks.get(download_id)
        if task is not None:
            pause_event = self._pause_events.get(download_id)
            if pause_event is not None:
                pause_event.set()
            await asyncio.gather(task, return_exceptions=True)
            return True

        record = self.store.get_download(download_id)
        if record is None:
            return False
        if record.status == "queued":
            self.store.update_download(download_id, status="paused")
            self._notify_status(download_id, "paused")
            return True
        if record.status == "paused":
            return True
        return False

    async def pause_all(self) -> list[str]:
        paused_ids: list[str] = []
        self._suppress_auto_dispatch = True
        try:
            for record in self.store.list_queued_downloads():
                self.store.update_download(record.id, status="paused")
                self._notify_status(record.id, "paused")
                paused_ids.append(record.id)

            active_items = list(self._active_tasks.items())
            for download_id, _task in active_items:
                pause_event = self._pause_events.get(download_id)
                if pause_event is not None:
                    pause_event.set()
                paused_ids.append(download_id)

            if active_items:
                await asyncio.gather(
                    *(task for _download_id, task in active_items),
                    return_exceptions=True,
                )
        finally:
            self._suppress_auto_dispatch = False
        return paused_ids

    async def resume(self, download_id: str) -> bool:
        record = self.store.get_download(download_id)
        if record is None:
            raise DownloadError(f"Download not found: {download_id}")
        if record.status == "completed":
            return False
        if download_id in self._active_tasks:
            return True

        self.store.update_download(download_id, status="queued")
        self._notify_status(download_id, "queued")
        self.dispatch()
        return True

    async def resume_all(self) -> list[str]:
        paused = [
            rec for rec in self.store.list_downloads(status="paused")
        ]
        paused.sort(key=lambda rec: (-rec.priority, rec.created_at))
        resumed_ids: list[str] = []
        for record in paused:
            if record.id in self._active_tasks:
                continue
            self.store.update_download(record.id, status="queued")
            self._notify_status(record.id, "queued")
            resumed_ids.append(record.id)
        if resumed_ids:
            self.dispatch()
        return resumed_ids

    async def cancel(
        self,
        download_id: str,
        *,
        delete_files: bool = True,
        remove_record: bool = False,
    ) -> bool:
        record = self.store.get_download(download_id)
        if record is None and download_id not in self._active_tasks:
            return False

        task = self._active_tasks.get(download_id)
        if task is not None:
            self._cancel_ids.add(download_id)
            pause_event = self._pause_events.get(download_id)
            if pause_event is not None:
                pause_event.set()
            await asyncio.gather(task, return_exceptions=True)

        # Re-read after task unwinds in case paths were updated.
        latest = self.store.get_download(download_id) or record
        if delete_files and latest is not None:
            Path(latest.temp_path).unlink(missing_ok=True)
            if remove_record:
                Path(latest.dest_path).unlink(missing_ok=True)

        if remove_record:
            self.store.delete_download(download_id)
            self._download_limiters.pop(download_id, None)
            self._requested_filenames.pop(download_id, None)
            self._results.pop(download_id, None)
            self._errors.pop(download_id, None)
        else:
            if self.store.get_download(download_id) is not None:
                self.store.update_download(download_id, status="cancelled")
                self._notify_status(download_id, "cancelled")

        if not self._closed and not self._suppress_auto_dispatch:
            self.dispatch()
        return True

    async def delete(
        self,
        download_id: str,
        *,
        delete_files: bool = True,
    ) -> bool:
        return await self.cancel(
            download_id,
            delete_files=delete_files,
            remove_record=True,
        )

    def reprioritize(self, download_id: str, priority: int) -> DownloadRecord:
        record = self.store.get_download(download_id)
        if record is None:
            raise DownloadError(f"Download not found: {download_id}")
        self.store.update_download(download_id, priority=priority)
        updated = self.store.get_download(download_id)
        assert updated is not None
        return updated

    def set_global_speed_limit(self, speed_limit_bps: int | None) -> None:
        self.global_limiter.set_limit(_normalize_speed_limit(speed_limit_bps))

    def set_download_speed_limit(
        self,
        download_id: str,
        speed_limit_bps: int | None,
    ) -> None:
        record = self.store.get_download(download_id)
        if record is None:
            raise DownloadError(f"Download not found: {download_id}")
        normalized = _normalize_speed_limit(speed_limit_bps)
        self.store.update_download(download_id, speed_limit_bps=normalized)
        limiter = self._download_limiters.get(download_id)
        if limiter is None:
            self._download_limiters[download_id] = BandwidthLimiter(normalized)
        else:
            limiter.set_limit(normalized)

    def recover_incomplete(self) -> list[str]:
        recovered: list[str] = []
        for record in self.store.list_downloads(status="downloading"):
            if record.id in self._active_tasks:
                continue
            self.store.update_download(record.id, status="queued")
            self._notify_status(record.id, "queued")
            recovered.append(record.id)
        return recovered

    async def wait_all(self, *, timeout: float | None = None) -> dict[str, DownloadResult]:
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        while True:
            self.dispatch()
            tasks = list(self._active_tasks.values())
            if not tasks:
                break
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for queued downloads to finish")
                done, pending = await asyncio.wait(tasks, timeout=remaining)
                if pending and not done:
                    raise TimeoutError("Timed out waiting for queued downloads to finish")
            else:
                await asyncio.gather(*tasks, return_exceptions=True)
        return dict(self._results)

    async def wait_for(
        self,
        download_id: str,
        *,
        timeout: float | None = None,
    ) -> DownloadResult | None:
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        while True:
            if download_id in self._results:
                return self._results[download_id]
            task = self._active_tasks.get(download_id)
            if task is None:
                record = self.store.get_download(download_id)
                if record is None or record.status != "queued":
                    return None
                self.dispatch()
                task = self._active_tasks.get(download_id)
                if task is None:
                    return None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out waiting for download {download_id}")
                await asyncio.wait({task}, timeout=remaining)
            else:
                await asyncio.gather(task, return_exceptions=True)

    def get_download(self, download_id: str) -> DownloadRecord | None:
        return self.store.get_download(download_id)

    def list_downloads(self, *, status: str | None = None) -> list[DownloadRecord]:
        return self.store.list_downloads(status=status)

    def get_result(self, download_id: str) -> DownloadResult | None:
        return self._results.get(download_id)

    def get_error(self, download_id: str) -> BaseException | None:
        return self._errors.get(download_id)

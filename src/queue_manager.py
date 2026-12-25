from __future__ import annotations

import asyncio
from collections.abc import Callable
import inspect
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any

import httpx

from .categorizer import (
    Categorizer,
    ConflictResolver,
    is_generic_filename,
    resolve_duplicate_path,
    sanitize_filename,
)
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
from .media_engine import (
    MediaCancelled,
    download_media,
    merge_media_streams,
    resolve_ffmpeg_path,
    resolve_media_streams,
    sanitize_media_filename,
)
from .prober import ProbeResult, _extract_filename
from .storage import DEFAULT_DB_PATH, DownloadRecord, StateStore, serialize_media_options
from .throttle import BandwidthLimiter

_ORIG_DOWNLOAD_MEDIA = download_media
_ORIG_RESOLVE_MEDIA_STREAMS = resolve_media_streams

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
        self._media_cancel_events: dict[str, threading.Event] = {}
        self._media_progress: dict[str, dict[str, Any]] = {}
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

    def enqueue_media(
        self,
        url: str,
        format_selector: str,
        mode: str = "video",
        quality_label: str = "",
        title: str = "",
        save_dir: str | Path | None = None,
        headers: dict[str, str] | None = None,
        *,
        priority: int = 0,
        speed_limit_bps: int | None = None,
        auto_start: bool = False,
    ) -> DownloadRecord:
        if not isinstance(url, str) or not url.strip():
            raise ValueError("url must be a non-empty string")
        cleaned_selector = str(format_selector or "").strip()
        if not cleaned_selector:
            raise ValueError("format_selector must be a non-empty string")
        normalized_mode = (mode or "video").strip().lower()
        if normalized_mode not in {"video", "audio"}:
            raise ValueError("mode must be 'video' or 'audio'")

        normalized_limit = _normalize_speed_limit(speed_limit_bps)
        resolved_category = "Music" if normalized_mode == "audio" else "Video"
        ext = (
            "mp3"
            if normalized_mode == "audio" and resolve_ffmpeg_path() is not None
            else ("m4a" if normalized_mode == "audio" else "mp4")
        )
        safe_stem = sanitize_media_filename(title or "media")
        placeholder = f"{safe_stem}.{ext}"
        target_dir = Path(save_dir) if save_dir is not None else self.download_dir
        reserved = self._collect_reserved_paths()
        dest_path, resolved_category = self.categorizer.resolve_path(
            target_dir,
            placeholder,
            category=resolved_category,
            reserved_paths=reserved,
            create_dir=True,
        )
        part_path = dest_path.with_name(f"{dest_path.name}.part")
        media_options = {
            "is_media": True,
            "format_selector": cleaned_selector,
            "mode": normalized_mode,
            "quality_label": str(quality_label or "").strip(),
            "title": str(title or "").strip(),
            "dest_dir": str(dest_path.parent),
        }

        record = self.store.create_download(
            url=url.strip(),
            dest_path=dest_path,
            temp_path=part_path,
            total_size=None,
            status="queued",
            priority=priority,
            category=resolved_category,
            speed_limit_bps=normalized_limit,
            headers=headers,
            media_options=media_options,
        )
        self._download_limiters[record.id] = BandwidthLimiter(normalized_limit)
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
            if record.is_media:
                self._media_cancel_events[record.id] = threading.Event()
            self._get_or_create_limiter(record)
            self._errors.pop(record.id, None)

            task = asyncio.create_task(self._run_job(record.id))
            self._active_tasks[record.id] = task
            started.append(record.id)

        return started

    async def start(self) -> list[str]:
        return self.dispatch()

    async def _run_job(self, download_id: str) -> DownloadResult | None:
        record = self.store.get_download(download_id)
        if record is not None and record.is_media:
            return await self._run_media_job(record)

        pause_event = self._pause_events[download_id]
        limiter = self._download_limiters.get(download_id)
        if limiter is None:
            limiter = BandwidthLimiter(record.speed_limit_bps if record is not None else None)
            self._download_limiters[download_id] = limiter

        self._notify_status(download_id, "downloading")

        progress_cb: Callable[[ProgressInfo], None] | None = None
        if self.on_progress is not None:
            cb = self.on_progress

            def _forward_progress(info: ProgressInfo) -> None:
                cb(download_id, info)

            progress_cb = _forward_progress

        filename_resolved = False

        def _on_filename_resolved(server_filename: str) -> tuple[Path, Path] | None:
            nonlocal filename_resolved
            sanitized = sanitize_filename(server_filename)
            if not sanitized:
                return None
            cur_rec = self.store.get_download(download_id)
            if cur_rec is None:
                return None
            meta_info = self._requested_filenames.get(download_id)
            if meta_info is not None:
                (
                    _initial_name,
                    explicit_filename,
                    explicit_category,
                    conflict_resolver,
                    target_dir,
                ) = meta_info
            else:
                explicit_filename = False
                explicit_category = False
                conflict_resolver = None
                target_dir = self.download_dir
            cur_name = Path(cur_rec.dest_path).name
            if explicit_filename and not is_generic_filename(cur_name, sanitized):
                return None
            if not is_generic_filename(cur_name, sanitized):
                return None
            reserved = self._collect_reserved_paths(exclude_id=download_id)
            new_dest, new_category = self.categorizer.resolve_path(
                target_dir,
                sanitized,
                category=cur_rec.category if explicit_category else None,
                conflict_resolver=conflict_resolver,
                reserved_paths=reserved,
                create_dir=True,
            )
            new_part = new_dest.with_name(f"{new_dest.name}.part")
            if new_dest == Path(cur_rec.dest_path) and new_category == cur_rec.category:
                return None
            self.store.update_download(
                download_id,
                dest_path=new_dest,
                temp_path=new_part,
                category=new_category,
            )
            self._notify_status(download_id, "downloading")
            filename_resolved = True
            return new_dest, new_part

        try:
            result = await self.engine.resume(
                download_id,
                on_progress=progress_cb,
                pause_event=pause_event,
                global_limiter=self.global_limiter,
                download_limiter=limiter,
                on_filename_resolved=_on_filename_resolved,
            )

            if download_id in self._cancel_ids:
                result.output_path.unlink(missing_ok=True)
                return None

            meta = self._requested_filenames.get(download_id)
            if not filename_resolved and meta is not None:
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
            self._media_cancel_events.pop(download_id, None)
            self._cancel_ids.discard(download_id)
            if not self._closed and not self._suppress_auto_dispatch:
                self.dispatch()

    def _save_media_options(
        self,
        download_id: str,
        opts: dict[str, Any],
        *,
        total_size: int | None = None,
        status: str | None = None,
        dest_path: Path | None = None,
        temp_path: Path | None = None,
    ) -> None:
        fields: dict[str, Any] = {"media_options_json": serialize_media_options(opts)}
        if total_size is not None:
            fields["total_size"] = total_size
        if status is not None:
            fields["status"] = status
        if dest_path is not None:
            fields["dest_path"] = dest_path
        if temp_path is not None:
            fields["temp_path"] = temp_path
        self.store.update_download(download_id, **fields)

    def _cleanup_media_temp_files(
        self,
        download_id: str,
        record: DownloadRecord | None,
    ) -> None:
        opts = (record.media_options or {}) if record is not None else {}
        dest_dirs: set[Path] = set()
        if record is not None:
            dest_dirs.add(Path(record.dest_path).parent)
        raw_dest_dir = opts.get("dest_dir")
        if raw_dest_dir:
            dest_dirs.add(Path(str(raw_dest_dir)))

        for key in ("video_temp_path", "audio_temp_path"):
            raw = opts.get(key)
            if raw:
                p = Path(str(raw))
                dest_dirs.add(p.parent)
                p.unlink(missing_ok=True)
                p.with_name(f"{p.name}.part").unlink(missing_ok=True)

        prefix = f".db_tmp_{download_id}_"
        fallback_stem = str(opts.get("fallback_stem") or "").strip()
        for directory in dest_dirs:
            if not directory.is_dir():
                continue
            try:
                for entry in directory.iterdir():
                    if not entry.is_file():
                        continue
                    name = entry.name
                    if name.startswith(prefix):
                        entry.unlink(missing_ok=True)
                    elif fallback_stem and name.startswith(fallback_stem) and (
                        name.endswith(".part") or ".part-" in name or name.endswith(".ytdl")
                    ):
                        entry.unlink(missing_ok=True)
            except OSError:
                pass

    async def _run_media_job(self, record: DownloadRecord) -> DownloadResult | None:
        download_id = record.id
        opts: dict[str, Any] = dict(record.media_options or {})
        opts["is_media"] = True
        format_selector = str(opts.get("format_selector") or "best")
        mode = str(opts.get("mode") or "video").strip().lower()
        title = str(opts.get("title") or "").strip() or None
        dest_dir = Path(opts.get("dest_dir") or Path(record.dest_path).parent)
        dest_dir.mkdir(parents=True, exist_ok=True)
        pause_event = self._pause_events[download_id]
        cancel_event = self._media_cancel_events.setdefault(download_id, threading.Event())
        limiter = self._download_limiters.get(download_id)
        if limiter is None:
            limiter = BandwidthLimiter(record.speed_limit_bps)
            self._download_limiters[download_id] = limiter
        loop = asyncio.get_running_loop()
        started_at = time.monotonic()

        self._notify_status(download_id, "downloading")

        def _update_media_snapshot(
            downloaded: int,
            total: int | None,
            speed: float,
            eta: float | None,
            status_text: str,
            *,
            threadsafe: bool = False,
        ) -> None:
            elapsed = max(time.monotonic() - started_at, 0.0)
            percent = (
                min(100.0, (downloaded / total) * 100.0)
                if total and total > 0
                else None
            )
            self._media_progress[download_id] = {
                "downloaded_bytes": downloaded,
                "total_bytes": total,
                "speed_bps": speed,
                "eta_sec": eta,
                "status_text": status_text,
                "percent": percent,
            }
            if self.on_progress is not None:
                info = ProgressInfo(
                    downloaded_bytes=downloaded,
                    total_bytes=total,
                    elapsed_seconds=elapsed,
                    speed_bps=speed,
                    percent=percent,
                )
                if threadsafe:
                    try:
                        loop.call_soon_threadsafe(self.on_progress, download_id, info)
                    except RuntimeError:
                        pass
                else:
                    self.on_progress(download_id, info)

        def _on_fallback_progress(
            downloaded: int,
            total: int | None,
            speed: float,
            eta: float | None,
            status_text: str,
        ) -> None:
            opts["downloaded_bytes"] = downloaded
            _update_media_snapshot(downloaded, total, speed, eta, status_text, threadsafe=True)

        def _mark_paused() -> None:
            opts["stage"] = "paused"
            snap = self._media_progress.get(download_id)
            if snap is not None:
                snap["speed_bps"] = 0.0
                snap["status_text"] = "Paused"
            self._save_media_options(download_id, opts, status="paused")
            self._notify_status(download_id, "paused")

        def _resolve_target_output_path(resolved_title: str | None, ext_hint: str | None = None) -> Path:
            current_dest = Path(record.dest_path)
            stem = current_dest.stem
            if (
                not title
                and resolved_title
                and resolved_title.strip()
                and resolved_title.strip().lower() != "untitled media"
                and (stem == "media" or stem.startswith("media "))
            ):
                safe_stem = sanitize_media_filename(resolved_title)
                target_ext = current_dest.suffix.lstrip(".") or (ext_hint or "mp4")
                if mode == "audio" and resolve_ffmpeg_path() is None and ext_hint:
                    target_ext = ext_hint
                candidate = resolve_duplicate_path(dest_dir / f"{safe_stem}.{target_ext}")
                return candidate
            if mode == "audio" and resolve_ffmpeg_path() is None and ext_hint:
                return current_dest.with_suffix(f".{ext_hint}")
            return current_dest

        try:
            saved_pinned_raw = opts.get("pinned_format_ids")
            saved_pinned = (
                [str(fid).strip() for fid in saved_pinned_raw if str(fid).strip()]
                if isinstance(saved_pinned_raw, list)
                else None
            )

            resolved: dict[str, Any] | None = None
            skip_resolve = (
                download_media is not _ORIG_DOWNLOAD_MEDIA
                and resolve_media_streams is _ORIG_RESOLVE_MEDIA_STREAMS
            )
            if not skip_resolve:
                opts["stage"] = "resolving"
                self._save_media_options(download_id, opts)
                try:
                    resolved = await asyncio.to_thread(
                        resolve_media_streams,
                        record.url,
                        format_selector,
                        mode=mode,
                        headers=record.headers,
                        pinned_format_ids=saved_pinned or None,
                    )
                except Exception:
                    resolved = None

            if download_id in self._cancel_ids:
                return None
            if pause_event.is_set() or cancel_event.is_set():
                _mark_paused()
                return None

            direct_failed = False
            if resolved and resolved.get("is_direct") and resolved.get("streams"):
                streams = list(resolved["streams"])
                resolved_title = str(resolved.get("title") or "").strip() or None
                resolved_ids = [
                    str(s.get("format_id") or "").strip()
                    for s in streams
                    if str(s.get("format_id") or "").strip()
                ]

                if saved_pinned and resolved_ids and resolved_ids != saved_pinned:
                    # Format IDs changed after refresh; reset prior partial stream state.
                    self.store.replace_segments(download_id, [])
                    for k in (
                        "video_done",
                        "audio_done",
                        "video_total_bytes",
                        "audio_total_bytes",
                        "video_temp_path",
                        "audio_temp_path",
                        "active_stream_role",
                    ):
                        opts.pop(k, None)

                opts["pinned_format_ids"] = resolved_ids

                stream_plan: list[tuple[str, dict[str, Any], int]] = []
                if mode == "audio":
                    audio_stream = next(
                        (s for s in streams if s.get("role") == "audio"),
                        streams[0],
                    )
                    ext = str(audio_stream.get("ext") or "m4a").strip().lower() or "m4a"
                    saved_audio_path = opts.get("audio_temp_path")
                    a_temp = (
                        Path(str(saved_audio_path))
                        if saved_audio_path and str(saved_audio_path).endswith(f".{ext}")
                        else dest_dir / f".db_tmp_{download_id}_audio.{ext}"
                    )
                    opts["audio_temp_path"] = str(a_temp)
                    opts["video_temp_path"] = None
                    opts["video_done"] = True
                    opts["video_total_bytes"] = 0
                    opts.setdefault("audio_done", False)
                    if opts.get("audio_total_bytes") is None and audio_stream.get("filesize"):
                        opts["audio_total_bytes"] = int(audio_stream["filesize"])
                    stream_plan.append(
                        ("audio", audio_stream, min(self.engine.connections, 8))
                    )
                elif len(streams) >= 2:
                    video_stream = next(
                        (s for s in streams if s.get("role") == "video"),
                        streams[0],
                    )
                    audio_stream = next(
                        (s for s in streams if s.get("role") == "audio" and s is not video_stream),
                        streams[1],
                    )
                    v_ext = str(video_stream.get("ext") or "mp4").strip().lower() or "mp4"
                    a_ext = str(audio_stream.get("ext") or "m4a").strip().lower() or "m4a"
                    saved_v = opts.get("video_temp_path")
                    saved_a = opts.get("audio_temp_path")
                    v_temp = (
                        Path(str(saved_v))
                        if saved_v and str(saved_v).endswith(f".{v_ext}")
                        else dest_dir / f".db_tmp_{download_id}_video.{v_ext}"
                    )
                    a_temp = (
                        Path(str(saved_a))
                        if saved_a and str(saved_a).endswith(f".{a_ext}")
                        else dest_dir / f".db_tmp_{download_id}_audio.{a_ext}"
                    )
                    opts["video_temp_path"] = str(v_temp)
                    opts["audio_temp_path"] = str(a_temp)
                    opts.setdefault("video_done", False)
                    opts.setdefault("audio_done", False)
                    if opts.get("video_total_bytes") is None and video_stream.get("filesize"):
                        opts["video_total_bytes"] = int(video_stream["filesize"])
                    if opts.get("audio_total_bytes") is None and audio_stream.get("filesize"):
                        opts["audio_total_bytes"] = int(audio_stream["filesize"])
                    stream_plan.append(
                        ("video", video_stream, min(self.engine.connections, 16))
                    )
                    stream_plan.append(
                        ("audio", audio_stream, min(self.engine.connections, 8))
                    )
                else:
                    single_stream = streams[0]
                    v_ext = str(single_stream.get("ext") or "mp4").strip().lower() or "mp4"
                    saved_v = opts.get("video_temp_path")
                    v_temp = (
                        Path(str(saved_v))
                        if saved_v and str(saved_v).endswith(f".{v_ext}")
                        else dest_dir / f".db_tmp_{download_id}_video.{v_ext}"
                    )
                    opts["video_temp_path"] = str(v_temp)
                    opts["audio_temp_path"] = None
                    opts.setdefault("video_done", False)
                    opts["audio_done"] = True
                    opts["audio_total_bytes"] = 0
                    if opts.get("video_total_bytes") is None and single_stream.get("filesize"):
                        opts["video_total_bytes"] = int(single_stream["filesize"])
                    stream_plan.append(
                        ("video", single_stream, min(self.engine.connections, 16))
                    )

                # Reconcile done flags with temp files on disk.
                for role, _stream, _conns in stream_plan:
                    done_key = f"{role}_done"
                    path_key = f"{role}_temp_path"
                    p_str = opts.get(path_key)
                    if opts.get(done_key) and (not p_str or not Path(str(p_str)).exists()):
                        opts[done_key] = False

                def _combined_total() -> int | None:
                    totals: list[int] = []
                    for r, _s, _c in stream_plan:
                        val = opts.get(f"{r}_total_bytes")
                        if val is None or int(val) <= 0:
                            return None
                        totals.append(int(val))
                    return sum(totals) if totals else None

                self._save_media_options(
                    download_id,
                    opts,
                    total_size=_combined_total(),
                )

                for role, stream, stream_conns in stream_plan:
                    done_key = f"{role}_done"
                    path_key = f"{role}_temp_path"
                    total_key = f"{role}_total_bytes"
                    temp_path = Path(str(opts[path_key]))
                    part_path = temp_path.with_name(f"{temp_path.name}.part")

                    if opts.get(done_key) and temp_path.exists():
                        continue

                    if download_id in self._cancel_ids:
                        return None
                    if pause_event.is_set() or cancel_event.is_set():
                        _mark_paused()
                        return None

                    if opts.get("active_stream_role") not in (None, role):
                        self.store.replace_segments(download_id, [])

                    opts["active_stream_role"] = role
                    opts["stage"] = "downloading"
                    self._save_media_options(
                        download_id,
                        opts,
                        total_size=_combined_total(),
                    )

                    prefix_bytes = 0
                    for other_role, _os, _oc in stream_plan:
                        if other_role == role:
                            continue
                        other_done = opts.get(f"{other_role}_done")
                        other_path = opts.get(f"{other_role}_temp_path")
                        if other_done and other_path and Path(str(other_path)).exists():
                            prefix_bytes += Path(str(other_path)).stat().st_size

                    def _make_stream_progress_cb(
                        cur_role: str = role,
                        cur_total_key: str = total_key,
                        cur_prefix: int = prefix_bytes,
                    ) -> Callable[[ProgressInfo], None]:
                        def _cb(info: ProgressInfo) -> None:
                            if info.total_bytes is not None and info.total_bytes > 0:
                                opts[cur_total_key] = info.total_bytes
                            combined_dl = cur_prefix + info.downloaded_bytes
                            combined_tot = _combined_total()
                            if combined_tot is None and info.total_bytes is not None:
                                combined_tot = cur_prefix + info.total_bytes
                            eta = (
                                (combined_tot - combined_dl) / info.speed_bps
                                if combined_tot is not None
                                and info.speed_bps > 0
                                and combined_tot >= combined_dl
                                else None
                            )
                            opts["downloaded_bytes"] = combined_dl
                            label = "Downloading audio" if cur_role == "audio" else "Downloading video"
                            _update_media_snapshot(
                                combined_dl,
                                combined_tot,
                                info.speed_bps,
                                eta,
                                label,
                                threadsafe=False,
                            )

                        return _cb

                    expected_size = opts.get(total_key)
                    if expected_size is not None:
                        expected_size = int(expected_size)

                    try:
                        stream_result = await self.engine.resume(
                            download_id,
                            on_progress=_make_stream_progress_cb(),
                            pause_event=pause_event,
                            global_limiter=self.global_limiter,
                            download_limiter=limiter,
                            headers=stream.get("http_headers") or None,
                            url_override=str(stream["url"]),
                            dest_path_override=temp_path,
                            part_path_override=part_path,
                            connections_override=stream_conns,
                            allow_url_refresh=True,
                            expected_total_size=expected_size,
                            manage_download_status=False,
                        )
                    except DownloadPaused as paused_exc:
                        if download_id in self._cancel_ids:
                            return None
                        if paused_exc.total_bytes is not None and paused_exc.total_bytes > 0:
                            opts[total_key] = paused_exc.total_bytes
                        combined_dl = prefix_bytes + paused_exc.downloaded_bytes
                        opts["downloaded_bytes"] = combined_dl
                        opts["stage"] = "paused"
                        self._save_media_options(
                            download_id,
                            opts,
                            total_size=_combined_total(),
                            status="paused",
                        )
                        snap = self._media_progress.get(download_id)
                        if snap is not None:
                            snap["downloaded_bytes"] = combined_dl
                            snap["speed_bps"] = 0.0
                            snap["status_text"] = "Paused"
                        self._notify_status(download_id, "paused")
                        return None
                    except asyncio.CancelledError:
                        if download_id not in self._cancel_ids:
                            _mark_paused()
                        return None
                    except (httpx.HTTPError, DownloadError, OSError):
                        if download_id in self._cancel_ids:
                            return None
                        if pause_event.is_set() or cancel_event.is_set():
                            _mark_paused()
                            return None
                        direct_failed = True
                        break

                    if download_id in self._cancel_ids:
                        return None

                    opts[done_key] = True
                    opts[total_key] = stream_result.total_bytes
                    opts["downloaded_bytes"] = prefix_bytes + stream_result.total_bytes
                    self.store.replace_segments(download_id, [])
                    self._save_media_options(
                        download_id,
                        opts,
                        total_size=_combined_total(),
                    )

                if not direct_failed:
                    if download_id in self._cancel_ids:
                        return None
                    if pause_event.is_set() or cancel_event.is_set():
                        _mark_paused()
                        return None

                    opts["stage"] = "merging"
                    opts["active_stream_role"] = None
                    self._save_media_options(download_id, opts)
                    _update_media_snapshot(
                        int(opts.get("downloaded_bytes") or 0),
                        _combined_total(),
                        0.0,
                        None,
                        "Merging / Converting",
                        threadsafe=False,
                    )

                    v_temp_raw = opts.get("video_temp_path")
                    a_temp_raw = opts.get("audio_temp_path")
                    v_arg = Path(str(v_temp_raw)) if v_temp_raw and Path(str(v_temp_raw)).exists() else None
                    a_arg = Path(str(a_temp_raw)) if a_temp_raw and Path(str(a_temp_raw)).exists() else None
                    ext_hint = None
                    if mode == "audio" and a_arg is not None:
                        ext_hint = a_arg.suffix.lstrip(".") or None
                    elif mode == "video" and len(streams) == 1:
                        ext_hint = str(streams[0].get("ext") or "mp4").strip().lower() or None

                    target_output = _resolve_target_output_path(resolved_title, ext_hint=ext_hint)
                    final_path = await asyncio.to_thread(
                        merge_media_streams,
                        v_arg,
                        a_arg,
                        target_output,
                        mode=mode,
                    )

                    if download_id in self._cancel_ids:
                        final_path.unlink(missing_ok=True)
                        return None

                    self._cleanup_media_temp_files(download_id, self.store.get_download(download_id) or record)
                    self.store.replace_segments(download_id, [])
                    file_size = final_path.stat().st_size if final_path.exists() else 0
                    elapsed = max(time.monotonic() - started_at, 0.0)
                    opts["stage"] = "completed"
                    opts["downloaded_bytes"] = file_size
                    self._save_media_options(
                        download_id,
                        opts,
                        dest_path=final_path,
                        temp_path=final_path.with_name(f"{final_path.name}.part"),
                        total_size=file_size,
                        status="completed",
                    )
                    _update_media_snapshot(file_size, file_size, 0.0, 0.0, "Completed", threadsafe=False)
                    result = DownloadResult(
                        output_path=final_path,
                        total_bytes=file_size,
                        elapsed_seconds=elapsed,
                        connections_used=min(self.engine.connections, 16 if mode == "video" else 8),
                        segmented=True,
                        probe=ProbeResult(
                            url=record.url,
                            total_size=file_size,
                            filename=final_path.name,
                            accepts_ranges=True,
                        ),
                        download_id=download_id,
                        status="completed",
                    )
                    self._results[download_id] = result
                    self._notify_status(download_id, "completed")
                    return result

            # Safe fallback via yt-dlp with deterministic resume_stem.
            if direct_failed:
                self.store.replace_segments(download_id, [])
                opts["active_stream_role"] = None

            fallback_stem = (
                str(opts.get("fallback_stem") or "").strip()
                or f".db_tmp_{download_id}_fallback"
            )
            opts["fallback_stem"] = fallback_stem
            opts["stage"] = "fallback"
            self._save_media_options(download_id, opts)

            dl_kwargs: dict[str, Any] = {
                "mode": mode,
                "title": title,
                "headers": record.headers,
                "progress_cb": _on_fallback_progress,
                "cancel_event": cancel_event,
            }
            try:
                sig = inspect.signature(download_media)
                supports_resume_stem = "resume_stem" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                supports_resume_stem = False
            if supports_resume_stem:
                dl_kwargs["resume_stem"] = fallback_stem

            final_path = await asyncio.to_thread(
                download_media,
                record.url,
                dest_dir,
                format_selector,
                **dl_kwargs,
            )

            if download_id in self._cancel_ids:
                final_path.unlink(missing_ok=True)
                return None

            if final_path.exists() and final_path.name.startswith(f".db_tmp_{download_id}_"):
                ext_hint = final_path.suffix.lstrip(".") or None
                resolved_title_fb = str((resolved or {}).get("title") or "").strip() or None
                desired = _resolve_target_output_path(resolved_title_fb, ext_hint=ext_hint)
                if final_path.suffix:
                    desired = desired.with_suffix(final_path.suffix)
                desired = resolve_duplicate_path(desired)
                desired.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.replace(final_path, desired)
                except OSError:
                    shutil.move(str(final_path), str(desired))
                final_path = desired

            self._cleanup_media_temp_files(download_id, self.store.get_download(download_id) or record)
            self.store.replace_segments(download_id, [])
            file_size = final_path.stat().st_size if final_path.exists() else 0
            elapsed = max(time.monotonic() - started_at, 0.0)
            opts["stage"] = "completed"
            opts["downloaded_bytes"] = file_size
            self._save_media_options(
                download_id,
                opts,
                dest_path=final_path,
                temp_path=final_path.with_name(f"{final_path.name}.part"),
                total_size=file_size,
                status="completed",
            )
            result = DownloadResult(
                output_path=final_path,
                total_bytes=file_size,
                elapsed_seconds=elapsed,
                connections_used=1,
                segmented=False,
                probe=ProbeResult(
                    url=record.url,
                    total_size=file_size,
                    filename=final_path.name,
                    accepts_ranges=False,
                ),
                download_id=download_id,
                status="completed",
            )
            self._results[download_id] = result
            self._notify_status(download_id, "completed")
            return result
        except MediaCancelled:
            if download_id in self._cancel_ids:
                return None
            _mark_paused()
            return None
        except asyncio.CancelledError:
            cancel_event.set()
            pause_event.set()
            if download_id not in self._cancel_ids:
                _mark_paused()
            return None
        except BaseException as exc:
            if download_id in self._cancel_ids:
                return None
            self._errors[download_id] = exc
            opts["stage"] = "failed"
            self._save_media_options(download_id, opts, status="failed")
            self._notify_status(download_id, "failed")
            return None
        finally:
            self._active_tasks.pop(download_id, None)
            self._pause_events.pop(download_id, None)
            self._media_cancel_events.pop(download_id, None)
            self._cancel_ids.discard(download_id)
            if not self._closed and not self._suppress_auto_dispatch:
                self.dispatch()

    async def pause(self, download_id: str) -> bool:
        task = self._active_tasks.get(download_id)
        if task is not None:
            pause_event = self._pause_events.get(download_id)
            if pause_event is not None:
                pause_event.set()
            media_cancel = self._media_cancel_events.get(download_id)
            if media_cancel is not None:
                media_cancel.set()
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
                media_cancel = self._media_cancel_events.get(download_id)
                if media_cancel is not None:
                    media_cancel.set()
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
            media_cancel = self._media_cancel_events.get(download_id)
            if media_cancel is not None:
                media_cancel.set()
            await asyncio.gather(task, return_exceptions=True)

        # Re-read after task unwinds in case paths were updated.
        latest = self.store.get_download(download_id) or record
        if delete_files and latest is not None:
            Path(latest.temp_path).unlink(missing_ok=True)
            if latest.is_media:
                self._cleanup_media_temp_files(download_id, latest)
            if remove_record:
                Path(latest.dest_path).unlink(missing_ok=True)

        if remove_record:
            self.store.delete_download(download_id)
            self._download_limiters.pop(download_id, None)
            self._requested_filenames.pop(download_id, None)
            self._media_progress.pop(download_id, None)
            self._results.pop(download_id, None)
            self._errors.pop(download_id, None)
        else:
            if self.store.get_download(download_id) is not None:
                if latest is not None and latest.is_media:
                    self.store.replace_segments(download_id, [])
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

    def get_media_progress(self, download_id: str) -> dict[str, Any] | None:
        snap = self._media_progress.get(download_id)
        return dict(snap) if snap is not None else None

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import time

import httpx

from .categorizer import (
    is_generic_filename,
    parse_content_disposition_filename,
    resolve_duplicate_path,
)
from .prober import ProbeResult, _parse_content_length, probe_url
from .storage import DownloadRecord, StateStore, serialize_headers
from .throttle import BandwidthLimiter, acquire_limiters

DEFAULT_CONNECTIONS = 16
CHUNK_SIZE = 262_144
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BACKOFF = 0.5
DEFAULT_MIN_SPLIT_SIZE = 262_144
DEFAULT_CHECKPOINT_INTERVAL = 0.5
DEFAULT_READ_TIMEOUT = 15.0
_PROGRESS_INTERVAL = 0.1
_SPEED_WINDOW_SECONDS = 2.0


class DownloadError(Exception):
    """Raised when a download fails protocol or integrity checks."""


class DownloadPaused(Exception):
    """Raised when a download is paused cleanly with state flushed."""

    def __init__(
        self,
        *,
        download_id: str | None = None,
        downloaded_bytes: int = 0,
        total_bytes: int | None = None,
        temp_path: Path | None = None,
        message: str | None = None,
    ) -> None:
        self.download_id = download_id
        self.downloaded_bytes = downloaded_bytes
        self.total_bytes = total_bytes
        self.temp_path = temp_path
        if message is None:
            if download_id is not None:
                message = f"Download paused (id={download_id}, downloaded={downloaded_bytes} bytes)"
            else:
                message = f"Download paused (downloaded={downloaded_bytes} bytes)"
        super().__init__(message)


class _FallbackToSingleStream(Exception):
    """Internal signal to fall back to a single HTTP 200 stream."""


class _RetryableSegmentError(Exception):
    """Internal wrapper for transient segment failures eligible for retry."""

    def __init__(self, cause: Exception) -> None:
        self.cause = cause
        super().__init__(str(cause))


@dataclass(slots=True)
class ProgressInfo:
    downloaded_bytes: int
    total_bytes: int | None
    elapsed_seconds: float
    speed_bps: float
    percent: float | None


@dataclass(slots=True)
class DownloadResult:
    output_path: Path
    total_bytes: int
    elapsed_seconds: float
    connections_used: int
    segmented: bool
    probe: ProbeResult
    download_id: str | None = None
    status: str = "completed"
    splits_performed: int = 0
    restarted: bool = False


@dataclass(slots=True)
class _LiveSegment:
    segment_id: int
    start_byte: int
    end_byte: int
    current_offset: int
    status: str

    @property
    def remaining(self) -> int:
        return max(0, self.end_byte - self.current_offset + 1)


def _safe_replace(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))


def _clean_request_headers(headers: Mapping[str, str] | None) -> dict[str, str] | None:
    if not headers:
        return None
    cleaned: dict[str, str] = {}
    for raw_key, raw_val in headers.items():
        key = str(raw_key).strip()
        if not key or key.lower() == "range":
            continue
        cleaned[key] = str(raw_val)
    return cleaned or None


def _remote_file_changed(
    record: DownloadRecord,
    probe: ProbeResult,
    *,
    allow_url_refresh: bool = False,
    expected_total_size: int | None = None,
) -> bool:
    if allow_url_refresh:
        size_to_match = (
            expected_total_size if expected_total_size is not None else record.total_size
        )
        if size_to_match is not None and probe.total_size != size_to_match:
            return True
        return False
    if record.total_size is not None and probe.total_size != record.total_size:
        return True
    if (record.etag is not None or probe.etag is not None) and record.etag != probe.etag:
        return True
    if (
        record.last_modified is not None or probe.last_modified is not None
    ) and record.last_modified != probe.last_modified:
        return True
    return False


class DownloadEngine:
    def __init__(
        self,
        *,
        connections: int = DEFAULT_CONNECTIONS,
        chunk_size: int = CHUNK_SIZE,
        timeout: float = DEFAULT_READ_TIMEOUT,
        store: StateStore | None = None,
        db_path: str | Path | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_backoff_base: float = DEFAULT_RETRY_BACKOFF,
        min_split_size: int = DEFAULT_MIN_SPLIT_SIZE,
        checkpoint_interval: float = DEFAULT_CHECKPOINT_INTERVAL,
        enable_dynamic_splitting: bool = True,
        global_limiter: BandwidthLimiter | None = None,
    ) -> None:
        if connections < 1:
            raise ValueError("connections must be at least 1")
        if chunk_size < 1:
            raise ValueError("chunk_size must be at least 1")
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        if retry_backoff_base < 0:
            raise ValueError("retry_backoff_base must be non-negative")
        if min_split_size < 1:
            raise ValueError("min_split_size must be at least 1")
        if checkpoint_interval < 0:
            raise ValueError("checkpoint_interval must be non-negative")
        self.connections = connections
        self.chunk_size = chunk_size
        self.timeout = timeout
        self.store = store
        self.db_path = db_path
        self.max_retries = max_retries
        self.retry_backoff_base = retry_backoff_base
        self.min_split_size = min_split_size
        self.checkpoint_interval = checkpoint_interval
        self.enable_dynamic_splitting = enable_dynamic_splitting
        self.global_limiter = global_limiter

    def _effective_chunk_size(
        self,
        global_limiter: BandwidthLimiter | None,
        download_limiter: BandwidthLimiter | None,
    ) -> int:
        rates = [
            lim.rate_bps
            for lim in (global_limiter, download_limiter)
            if lim is not None and lim.rate_bps is not None
        ]
        if not rates:
            return self.chunk_size
        return min(self.chunk_size, max(4096, int(min(rates) * 0.1)))

    @contextmanager
    def _acquire_store(self) -> Iterator[StateStore | None]:
        if self.store is not None:
            yield self.store
            return
        if self.db_path is not None:
            owned = StateStore(
                self.db_path,
                checkpoint_interval=self.checkpoint_interval,
            )
            try:
                yield owned
            finally:
                owned.close()
            return
        yield None

    @staticmethod
    def _resolve_destination(output_path: str | Path | None, filename: str) -> Path:
        if output_path is None:
            return Path.cwd() / filename
        raw = str(output_path)
        candidate = Path(output_path)
        if candidate.exists() and candidate.is_dir():
            return candidate / filename
        if raw.endswith(("/", "\\")):
            return candidate / filename
        return candidate

    @staticmethod
    def _compute_ranges(total_size: int, connections: int) -> list[tuple[int, int]]:
        num_segments = min(connections, total_size)
        base, remainder = divmod(total_size, num_segments)
        ranges: list[tuple[int, int]] = []
        offset = 0
        for index in range(num_segments):
            length = base + (1 if index < remainder else 0)
            ranges.append((offset, offset + length - 1))
            offset += length
        return ranges

    def _build_client(
        self,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.AsyncClient:
        limits = httpx.Limits(
            max_connections=max(self.connections * 2 + 8, 64),
            max_keepalive_connections=max(self.connections, 32),
        )
        timeout = httpx.Timeout(
            connect=10.0,
            read=self.timeout,
            write=15.0,
            pool=30.0,
        )
        return httpx.AsyncClient(
            http2=False,
            follow_redirects=True,
            limits=limits,
            timeout=timeout,
            headers=_clean_request_headers(headers),
        )

    @staticmethod
    def _make_emitter(
        on_progress: Callable[[ProgressInfo], None] | None,
        start_time: float,
        *,
        initial_bytes: int = 0,
        window_seconds: float = _SPEED_WINDOW_SECONDS,
    ) -> Callable[[int, int | None, bool], None]:
        last_emit = 0.0
        samples: deque[tuple[float, int]] = deque([(start_time, initial_bytes)])

        def emit(current: int, total: int | None, force: bool = False) -> None:
            nonlocal last_emit
            if on_progress is None:
                return
            now = time.monotonic()
            if not force and (now - last_emit) < _PROGRESS_INTERVAL:
                return
            last_emit = now
            samples.append((now, current))
            cutoff = now - window_seconds
            while len(samples) > 2 and samples[1][0] <= cutoff:
                samples.popleft()
            elapsed = max(now - start_time, 1e-9)
            window_elapsed = now - samples[0][0]
            if window_elapsed > 1e-9:
                speed_bps = max(0.0, (current - samples[0][1]) / window_elapsed)
            else:
                speed_bps = max(0.0, (current - initial_bytes) / elapsed)
            percent = (current / total * 100.0) if (total and total > 0) else None
            on_progress(
                ProgressInfo(
                    downloaded_bytes=current,
                    total_bytes=total,
                    elapsed_seconds=elapsed,
                    speed_bps=speed_bps,
                    percent=percent,
                )
            )

        return emit

    async def _sleep_or_pause(
        self,
        delay: float,
        pause_event: asyncio.Event | None,
    ) -> bool:
        if delay <= 0:
            return pause_event is not None and pause_event.is_set()
        if pause_event is None:
            await asyncio.sleep(delay)
            return False
        if pause_event.is_set():
            return True
        try:
            await asyncio.wait_for(pause_event.wait(), timeout=delay)
            return True
        except TimeoutError:
            return False

    async def _download_live_segment(
        self,
        client: httpx.AsyncClient,
        url: str,
        part_path: Path,
        seg: _LiveSegment,
        on_bytes: Callable[[int], None],
        *,
        store: StateStore | None = None,
        download_id: str | None = None,
        pause_event: asyncio.Event | None = None,
        global_limiter: BandwidthLimiter | None = None,
        download_limiter: BandwidthLimiter | None = None,
        flush_inline: bool = True,
        headers: Mapping[str, str] | None = None,
        probe: ProbeResult | None = None,
    ) -> None:
        read_chunk_size = self._effective_chunk_size(global_limiter, download_limiter)
        extra_headers = _clean_request_headers(headers)
        for attempt in range(self.max_retries + 1):
            if pause_event is not None and pause_event.is_set():
                return
            if seg.current_offset > seg.end_byte:
                seg.status = "completed"
                return

            req_start = seg.current_offset
            req_end = seg.end_byte
            req_headers = dict(extra_headers) if extra_headers is not None else {}
            req_headers["Range"] = f"bytes={req_start}-{req_end}"

            try:
                async with client.stream(
                    "GET",
                    url,
                    headers=req_headers,
                    follow_redirects=True,
                ) as resp:
                    if resp.status_code == 200:
                        raise _FallbackToSingleStream()
                    if 500 <= resp.status_code < 600:
                        try:
                            resp.raise_for_status()
                        except httpx.HTTPStatusError as exc:
                            raise _RetryableSegmentError(exc) from exc
                    if resp.status_code != 206:
                        resp.raise_for_status()
                        raise DownloadError(
                            f"Expected HTTP 206 for range {req_start}-{req_end}, got {resp.status_code}"
                        )

                    if probe is not None and not probe.content_disposition_filename:
                        cd_name = parse_content_disposition_filename(
                            resp.headers.get("content-disposition")
                        )
                        if cd_name:
                            probe.content_disposition_filename = cd_name
                            if is_generic_filename(probe.filename, cd_name):
                                probe.filename = cd_name

                    with open(part_path, "r+b", buffering=max(read_chunk_size, CHUNK_SIZE)) as handle:
                        handle.seek(seg.current_offset)
                        file_pos = seg.current_offset
                        async for chunk in resp.aiter_bytes(read_chunk_size):
                            if pause_event is not None and pause_event.is_set():
                                handle.flush()
                                return
                            if not chunk:
                                continue
                            if seg.current_offset + len(chunk) - 1 > req_end:
                                raise DownloadError(
                                    f"Range {req_start}-{req_end} exceeded expected length "
                                    f"({req_end - req_start + 1} bytes)"
                                )

                            allowed = seg.end_byte - seg.current_offset + 1
                            if allowed <= 0:
                                handle.flush()
                                break
                            to_write = chunk[:allowed] if len(chunk) > allowed else chunk

                            # Synchronous update block with no awaits so dynamic splitting cannot race.
                            if file_pos != seg.current_offset:
                                handle.seek(seg.current_offset)
                                file_pos = seg.current_offset
                            handle.write(to_write)
                            file_pos += len(to_write)
                            seg.current_offset += len(to_write)
                            on_bytes(len(to_write))
                            if store is not None:
                                store.queue_checkpoint(
                                    seg.segment_id,
                                    seg.current_offset,
                                    "downloading",
                                )
                                if flush_inline:
                                    store.flush_checkpoints(
                                        download_id=download_id,
                                        force=False,
                                    )

                            if global_limiter is not None or download_limiter is not None:
                                await acquire_limiters(
                                    len(to_write),
                                    global_limiter,
                                    download_limiter,
                                    pause_event=pause_event,
                                )

                            if seg.current_offset > seg.end_byte:
                                handle.flush()
                                break
                            if pause_event is not None and pause_event.is_set():
                                handle.flush()
                                return
                        handle.flush()

                if pause_event is not None and pause_event.is_set():
                    return
                if seg.current_offset > seg.end_byte:
                    seg.status = "completed"
                    if store is not None:
                        store.queue_checkpoint(
                            seg.segment_id,
                            seg.current_offset,
                            "completed",
                        )
                        store.flush_checkpoints(download_id=download_id, force=True)
                    return

                expected = seg.end_byte - req_start + 1
                got = seg.current_offset - req_start
                raise _RetryableSegmentError(
                    DownloadError(
                        f"Incomplete range {req_start}-{seg.end_byte}: got {got} of {expected} bytes"
                    )
                )
            except (httpx.TransportError, httpx.StreamError, _RetryableSegmentError) as exc:
                if pause_event is not None and pause_event.is_set():
                    return
                if attempt >= self.max_retries:
                    if isinstance(exc, _RetryableSegmentError):
                        raise exc.cause from exc
                    raise
                delay = self.retry_backoff_base * (2 ** attempt)
                paused = await self._sleep_or_pause(delay, pause_event)
                if paused:
                    return
            except asyncio.CancelledError:
                if pause_event is not None and pause_event.is_set():
                    return
                raise

    async def _download_segment(
        self,
        client: httpx.AsyncClient,
        url: str,
        part_path: Path,
        start: int,
        end: int,
        on_bytes: Callable[[int], None],
    ) -> None:
        seg = _LiveSegment(
            segment_id=0,
            start_byte=start,
            end_byte=end,
            current_offset=start,
            status="downloading",
        )
        await self._download_live_segment(
            client,
            url,
            part_path,
            seg,
            on_bytes,
        )

    async def _download_single_stream(
        self,
        client: httpx.AsyncClient,
        probe: ProbeResult,
        part_path: Path,
        emit_progress: Callable[[int, int | None, bool], None],
        *,
        pause_event: asyncio.Event | None = None,
        global_limiter: BandwidthLimiter | None = None,
        download_limiter: BandwidthLimiter | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, bool]:
        downloaded = 0
        paused = False
        read_chunk_size = self._effective_chunk_size(global_limiter, download_limiter)
        req_headers = _clean_request_headers(headers)

        async def _stream_body() -> None:
            nonlocal downloaded, paused
            async with client.stream(
                "GET",
                probe.url,
                headers=req_headers,
                follow_redirects=True,
            ) as resp:
                resp.raise_for_status()
                cd_name = parse_content_disposition_filename(
                    resp.headers.get("content-disposition")
                )
                if cd_name:
                    probe.content_disposition_filename = cd_name
                    if is_generic_filename(probe.filename, cd_name):
                        probe.filename = cd_name
                total_bytes = (
                    probe.total_size
                    if probe.total_size is not None
                    else _parse_content_length(resp.headers.get("content-length"))
                )
                with open(part_path, "wb", buffering=max(read_chunk_size, CHUNK_SIZE)) as handle:
                    async for chunk in resp.aiter_bytes(read_chunk_size):
                        if pause_event is not None and pause_event.is_set():
                            paused = True
                            handle.flush()
                            return
                        if not chunk:
                            continue
                        handle.write(chunk)
                        downloaded += len(chunk)
                        emit_progress(downloaded, total_bytes, False)
                        if global_limiter is not None or download_limiter is not None:
                            await acquire_limiters(
                                len(chunk),
                                global_limiter,
                                download_limiter,
                                pause_event=pause_event,
                            )
                            if pause_event is not None and pause_event.is_set():
                                paused = True
                                handle.flush()
                                return
                    handle.flush()

        if pause_event is None:
            await _stream_body()
            return downloaded, paused

        if pause_event.is_set():
            return 0, True

        stream_task = asyncio.create_task(_stream_body())

        async def _watch_pause() -> None:
            await pause_event.wait()
            if not stream_task.done():
                stream_task.cancel()

        watcher = asyncio.create_task(_watch_pause())
        try:
            await stream_task
        except asyncio.CancelledError:
            if pause_event.is_set():
                return downloaded, True
            raise
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

        return downloaded, paused or pause_event.is_set()

    def _flush_all_segments(
        self,
        store: StateStore,
        download_id: str,
        all_segments: list[_LiveSegment],
        *,
        unfinished_status: str,
    ) -> None:
        updates = [
            (
                seg.segment_id,
                seg.current_offset,
                "completed" if seg.current_offset > seg.end_byte else unfinished_status,
            )
            for seg in all_segments
        ]
        # Clear any stale queued entries before committing authoritative snapshot.
        store.flush_checkpoints(download_id=download_id, force=True)
        store.checkpoint_segments(updates, download_id=download_id)

    async def _run_segmented_download(
        self,
        *,
        client: httpx.AsyncClient,
        probe: ProbeResult,
        dest_path: Path,
        part_path: Path,
        all_segments: list[_LiveSegment],
        initial_downloaded: int,
        store: StateStore | None,
        download_id: str | None,
        on_progress: Callable[[ProgressInfo], None] | None,
        pause_event: asyncio.Event | None,
        restarted: bool,
        global_limiter: BandwidthLimiter | None = None,
        download_limiter: BandwidthLimiter | None = None,
        max_connections: int | None = None,
        manage_download_status: bool = True,
        on_filename_resolved: Callable[[str], tuple[Path, Path] | None] | None = None,
    ) -> tuple[DownloadResult | None, bool]:
        assert probe.total_size is not None
        downloaded = initial_downloaded
        start_time = time.monotonic()
        emit = self._make_emitter(
            on_progress,
            start_time,
            initial_bytes=initial_downloaded,
        )
        splits_performed = 0
        next_synthetic_id = max((seg.segment_id for seg in all_segments), default=0) + 1

        pending_queue: deque[_LiveSegment] = deque(
            seg for seg in all_segments if seg.current_offset <= seg.end_byte
        )
        for seg in all_segments:
            if seg.current_offset > seg.end_byte:
                seg.status = "completed"

        def on_segment_bytes(count: int) -> None:
            nonlocal downloaded
            downloaded += count
            emit(downloaded, probe.total_size, False)

        def _try_split_active_segment() -> _LiveSegment | None:
            nonlocal splits_performed, next_synthetic_id
            candidate: _LiveSegment | None = None
            max_remaining = 0
            for seg in all_segments:
                if seg.status != "downloading":
                    continue
                rem = seg.remaining
                if rem > max_remaining:
                    max_remaining = rem
                    candidate = seg

            if candidate is None or max_remaining <= self.min_split_size or max_remaining < 2:
                return None

            half = max_remaining // 2
            new_end = candidate.current_offset + half - 1
            split_start = new_end + 1
            split_end = candidate.end_byte

            # Shrink candidate synchronously before any await so no overlapping write occurs.
            candidate.end_byte = new_end

            if store is not None and download_id is not None:
                new_rec = store.split_segment(
                    download_id=download_id,
                    segment_id=candidate.segment_id,
                    new_end_byte=new_end,
                    current_offset=candidate.current_offset,
                    split_start=split_start,
                    split_end=split_end,
                    new_status="downloading",
                )
                new_id = new_rec.id
            else:
                new_id = next_synthetic_id
                next_synthetic_id += 1

            new_seg = _LiveSegment(
                segment_id=new_id,
                start_byte=split_start,
                end_byte=split_end,
                current_offset=split_start,
                status="downloading",
            )
            all_segments.append(new_seg)
            splits_performed += 1
            return new_seg

        if not pending_queue:
            if all(seg.current_offset == seg.end_byte + 1 for seg in all_segments):
                if (
                    manage_download_status
                    and probe.content_disposition_filename
                    and is_generic_filename(dest_path.name, probe.content_disposition_filename)
                ):
                    if on_filename_resolved is not None:
                        resolved = on_filename_resolved(probe.content_disposition_filename)
                        if resolved is not None:
                            dest_path, _new_part = resolved
                    else:
                        new_dest = resolve_duplicate_path(
                            dest_path.with_name(probe.content_disposition_filename)
                        )
                        if new_dest != dest_path:
                            dest_path = new_dest
                            if store is not None and download_id is not None:
                                store.update_download(
                                    download_id,
                                    dest_path=dest_path,
                                    temp_path=dest_path.with_name(f"{dest_path.name}.part"),
                                )
                _safe_replace(part_path, dest_path)
                if store is not None and download_id is not None:
                    self._flush_all_segments(
                        store,
                        download_id,
                        all_segments,
                        unfinished_status="completed",
                    )
                    if manage_download_status:
                        store.update_download(download_id, status="completed")
                elapsed = max(time.monotonic() - start_time, 1e-9)
                emit(probe.total_size, probe.total_size, True)
                return (
                    DownloadResult(
                        output_path=dest_path,
                        total_bytes=probe.total_size,
                        elapsed_seconds=elapsed,
                        connections_used=0,
                        segmented=True,
                        probe=probe,
                        download_id=download_id,
                        status="completed",
                        splits_performed=0,
                        restarted=restarted,
                    ),
                    False,
                )
            raise DownloadError("Saved segment state is inconsistent with total file size")

        effective_connections = (
            max(1, int(max_connections)) if max_connections is not None else self.connections
        )
        num_workers = min(effective_connections, len(pending_queue))
        effective_interval = (
            min(
                self.checkpoint_interval,
                getattr(store, "checkpoint_interval", self.checkpoint_interval),
            )
            if store is not None
            else 0.0
        )
        use_periodic_flusher = (
            store is not None
            and download_id is not None
            and effective_interval > 0
        )

        async def _worker() -> None:
            while True:
                if pause_event is not None and pause_event.is_set():
                    break
                if pending_queue:
                    seg = pending_queue.popleft()
                    seg.status = "downloading"
                elif self.enable_dynamic_splitting:
                    seg = _try_split_active_segment()
                    if seg is None:
                        break
                else:
                    break
                await self._download_live_segment(
                    client,
                    probe.url,
                    part_path,
                    seg,
                    on_segment_bytes,
                    store=store,
                    download_id=download_id,
                    pause_event=pause_event,
                    global_limiter=global_limiter,
                    download_limiter=download_limiter,
                    flush_inline=not use_periodic_flusher,
                    probe=probe,
                )
                if pause_event is not None and pause_event.is_set():
                    break

        checkpoint_flusher: asyncio.Task[None] | None = None
        if use_periodic_flusher:
            assert store is not None and download_id is not None

            async def _flush_loop() -> None:
                try:
                    while True:
                        await asyncio.sleep(effective_interval)
                        store.flush_checkpoints(download_id=download_id, force=True)
                except asyncio.CancelledError:
                    return

            checkpoint_flusher = asyncio.create_task(_flush_loop())

        worker_tasks = [asyncio.create_task(_worker()) for _ in range(num_workers)]
        pause_watcher: asyncio.Task[None] | None = None
        if pause_event is not None:
            async def _watch_pause() -> None:
                await pause_event.wait()
                for task in worker_tasks:
                    if not task.done():
                        task.cancel()

            pause_watcher = asyncio.create_task(_watch_pause())

        fallback = False
        fatal_error: BaseException | None = None
        try:
            pending_tasks: set[asyncio.Task[None]] = set(worker_tasks)
            while pending_tasks:
                done, pending_tasks = await asyncio.wait(
                    pending_tasks,
                    return_when=asyncio.FIRST_EXCEPTION,
                )
                for task in done:
                    if task.cancelled():
                        continue
                    exc = task.exception()
                    if exc is None:
                        continue
                    if isinstance(exc, _FallbackToSingleStream):
                        fallback = True
                    else:
                        fatal_error = exc
                    for other in pending_tasks:
                        other.cancel()
                    if pending_tasks:
                        await asyncio.gather(*pending_tasks, return_exceptions=True)
                    pending_tasks = set()
                    break
        except BaseException as exc:
            for task in worker_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*worker_tasks, return_exceptions=True)
            fatal_error = exc
        finally:
            if checkpoint_flusher is not None:
                checkpoint_flusher.cancel()
                await asyncio.gather(checkpoint_flusher, return_exceptions=True)
            if pause_watcher is not None:
                pause_watcher.cancel()
                await asyncio.gather(pause_watcher, return_exceptions=True)

        if fallback:
            return None, True

        if pause_event is not None and pause_event.is_set():
            if store is not None and download_id is not None:
                self._flush_all_segments(
                    store,
                    download_id,
                    all_segments,
                    unfinished_status="paused",
                )
                if manage_download_status:
                    store.update_download(download_id, status="paused")
            raise DownloadPaused(
                download_id=download_id,
                downloaded_bytes=downloaded,
                total_bytes=probe.total_size,
                temp_path=part_path,
            )

        if fatal_error is not None:
            if store is not None and download_id is not None:
                self._flush_all_segments(
                    store,
                    download_id,
                    all_segments,
                    unfinished_status="failed",
                )
                if manage_download_status:
                    store.update_download(download_id, status="failed")
            else:
                part_path.unlink(missing_ok=True)
            raise fatal_error

        incomplete = [seg for seg in all_segments if seg.current_offset != seg.end_byte + 1]
        if incomplete:
            if store is not None and download_id is not None:
                self._flush_all_segments(
                    store,
                    download_id,
                    all_segments,
                    unfinished_status="failed",
                )
                if manage_download_status:
                    store.update_download(download_id, status="failed")
            else:
                part_path.unlink(missing_ok=True)
            raise DownloadError(f"{len(incomplete)} segment(s) finished with unexpected byte count")

        if (
            manage_download_status
            and probe.content_disposition_filename
            and is_generic_filename(dest_path.name, probe.content_disposition_filename)
        ):
            if on_filename_resolved is not None:
                resolved = on_filename_resolved(probe.content_disposition_filename)
                if resolved is not None:
                    dest_path, _new_part = resolved
            else:
                new_dest = resolve_duplicate_path(
                    dest_path.with_name(probe.content_disposition_filename)
                )
                if new_dest != dest_path:
                    dest_path = new_dest
                    if store is not None and download_id is not None:
                        store.update_download(
                            download_id,
                            dest_path=dest_path,
                            temp_path=dest_path.with_name(f"{dest_path.name}.part"),
                        )

        _safe_replace(part_path, dest_path)
        if store is not None and download_id is not None:
            self._flush_all_segments(
                store,
                download_id,
                all_segments,
                unfinished_status="completed",
            )
            if manage_download_status:
                store.update_download(download_id, status="completed")

        elapsed = max(time.monotonic() - start_time, 1e-9)
        emit(probe.total_size, probe.total_size, True)
        return (
            DownloadResult(
                output_path=dest_path,
                total_bytes=probe.total_size,
                elapsed_seconds=elapsed,
                connections_used=num_workers,
                segmented=True,
                probe=probe,
                download_id=download_id,
                status="completed",
                splits_performed=splits_performed,
                restarted=restarted,
            ),
            False,
        )

    async def _run_single_stream(
        self,
        *,
        client: httpx.AsyncClient,
        probe: ProbeResult,
        dest_path: Path,
        part_path: Path,
        store: StateStore | None,
        download_id: str | None,
        on_progress: Callable[[ProgressInfo], None] | None,
        pause_event: asyncio.Event | None,
        restarted: bool,
        global_limiter: BandwidthLimiter | None = None,
        download_limiter: BandwidthLimiter | None = None,
        manage_download_status: bool = True,
        on_filename_resolved: Callable[[str], tuple[Path, Path] | None] | None = None,
    ) -> DownloadResult:
        start_time = time.monotonic()
        emit = self._make_emitter(on_progress, start_time)
        try:
            total_written, paused = await self._download_single_stream(
                client,
                probe,
                part_path,
                emit,
                pause_event=pause_event,
                global_limiter=global_limiter,
                download_limiter=download_limiter,
            )
        except BaseException:
            if store is not None and download_id is not None:
                if manage_download_status:
                    store.update_download(download_id, status="failed")
            else:
                part_path.unlink(missing_ok=True)
            raise

        if paused:
            if store is not None and download_id is not None and manage_download_status:
                store.update_download(download_id, status="paused")
            raise DownloadPaused(
                download_id=download_id,
                downloaded_bytes=total_written,
                total_bytes=probe.total_size,
                temp_path=part_path,
            )

        if (
            manage_download_status
            and probe.content_disposition_filename
            and is_generic_filename(dest_path.name, probe.content_disposition_filename)
        ):
            if on_filename_resolved is not None:
                resolved = on_filename_resolved(probe.content_disposition_filename)
                if resolved is not None:
                    dest_path, _new_part = resolved
            else:
                new_dest = resolve_duplicate_path(
                    dest_path.with_name(probe.content_disposition_filename)
                )
                if new_dest != dest_path:
                    dest_path = new_dest
                    if store is not None and download_id is not None:
                        store.update_download(
                            download_id,
                            dest_path=dest_path,
                            temp_path=dest_path.with_name(f"{dest_path.name}.part"),
                        )

        _safe_replace(part_path, dest_path)
        if store is not None and download_id is not None and manage_download_status:
            store.update_download(download_id, status="completed")

        elapsed = max(time.monotonic() - start_time, 1e-9)
        emit(total_written, total_written, True)
        return DownloadResult(
            output_path=dest_path,
            total_bytes=total_written,
            elapsed_seconds=elapsed,
            connections_used=1,
            segmented=False,
            probe=probe,
            download_id=download_id,
            status="completed",
            splits_performed=0,
            restarted=restarted,
        )

    async def download(
        self,
        url: str,
        output_path: str | Path | None = None,
        *,
        on_progress: Callable[[ProgressInfo], None] | None = None,
        pause_event: asyncio.Event | None = None,
        global_limiter: BandwidthLimiter | None = None,
        download_limiter: BandwidthLimiter | None = None,
        headers: dict[str, str] | None = None,
    ) -> DownloadResult:
        eff_global = global_limiter if global_limiter is not None else self.global_limiter
        clean_headers = _clean_request_headers(headers)
        with self._acquire_store() as store:
            async with self._build_client(headers=clean_headers) as client:
                probe = await probe_url(url, client=client, headers=clean_headers)
                dest_path = self._resolve_destination(output_path, probe.filename)
                if (
                    probe.content_disposition_filename
                    and is_generic_filename(dest_path.name, probe.content_disposition_filename)
                ):
                    dest_path = resolve_duplicate_path(
                        dest_path.with_name(probe.content_disposition_filename)
                    )
                part_path = dest_path.with_name(f"{dest_path.name}.part")
                dest_path.parent.mkdir(parents=True, exist_ok=True)

                download_id: str | None = None
                if store is not None:
                    record = store.create_download(
                        url=url,
                        dest_path=dest_path,
                        temp_path=part_path,
                        total_size=probe.total_size,
                        etag=probe.etag,
                        last_modified=probe.last_modified,
                        status="downloading",
                        headers_json=serialize_headers(clean_headers),
                    )
                    download_id = record.id

                use_segmented = (
                    probe.accepts_ranges
                    and probe.total_size is not None
                    and probe.total_size > 0
                )

                if use_segmented:
                    assert probe.total_size is not None
                    with open(part_path, "wb") as handle:
                        handle.truncate(probe.total_size)

                    ranges = self._compute_ranges(probe.total_size, self.connections)
                    if store is not None and download_id is not None:
                        saved = store.create_segments(
                            download_id,
                            ranges,
                            status="pending",
                        )
                        all_segments = [
                            _LiveSegment(
                                segment_id=seg.id,
                                start_byte=seg.start_byte,
                                end_byte=seg.end_byte,
                                current_offset=seg.current_offset,
                                status=seg.status,
                            )
                            for seg in saved
                        ]
                    else:
                        all_segments = [
                            _LiveSegment(
                                segment_id=idx + 1,
                                start_byte=start,
                                end_byte=end,
                                current_offset=start,
                                status="pending",
                            )
                            for idx, (start, end) in enumerate(ranges)
                        ]

                    result, fallback = await self._run_segmented_download(
                        client=client,
                        probe=probe,
                        dest_path=dest_path,
                        part_path=part_path,
                        all_segments=all_segments,
                        initial_downloaded=0,
                        store=store,
                        download_id=download_id,
                        on_progress=on_progress,
                        pause_event=pause_event,
                        restarted=False,
                        global_limiter=eff_global,
                        download_limiter=download_limiter,
                    )
                    if not fallback and result is not None:
                        return result

                    if store is not None and download_id is not None:
                        store.replace_segments(download_id, [])

                return await self._run_single_stream(
                    client=client,
                    probe=probe,
                    dest_path=dest_path,
                    part_path=part_path,
                    store=store,
                    download_id=download_id,
                    on_progress=on_progress,
                    pause_event=pause_event,
                    restarted=False,
                    global_limiter=eff_global,
                    download_limiter=download_limiter,
                )

    async def resume(
        self,
        download_id: str,
        *,
        on_progress: Callable[[ProgressInfo], None] | None = None,
        pause_event: asyncio.Event | None = None,
        global_limiter: BandwidthLimiter | None = None,
        download_limiter: BandwidthLimiter | None = None,
        headers: dict[str, str] | None = None,
        url_override: str | None = None,
        dest_path_override: str | Path | None = None,
        part_path_override: str | Path | None = None,
        connections_override: int | None = None,
        allow_url_refresh: bool = False,
        expected_total_size: int | None = None,
        manage_download_status: bool = True,
        on_filename_resolved: Callable[[str], tuple[Path, Path] | None] | None = None,
    ) -> DownloadResult:
        eff_global = global_limiter if global_limiter is not None else self.global_limiter
        with self._acquire_store() as store:
            if store is None:
                raise DownloadError("State store or db_path is required to resume downloads")

            record = store.get_download(download_id)
            if record is None:
                raise DownloadError(f"Download not found: {download_id}")

            if headers is not None:
                effective_headers = _clean_request_headers(headers)
                if manage_download_status:
                    store.update_download(
                        download_id,
                        headers_json=serialize_headers(effective_headers),
                    )
            else:
                effective_headers = _clean_request_headers(record.headers)

            effective_url = url_override if url_override is not None else record.url
            dest_path = (
                Path(dest_path_override)
                if dest_path_override is not None
                else Path(record.dest_path)
            )
            part_path = (
                Path(part_path_override)
                if part_path_override is not None
                else Path(record.temp_path)
            )
            effective_connections = (
                max(1, int(connections_override))
                if connections_override is not None
                else self.connections
            )
            dest_path.parent.mkdir(parents=True, exist_ok=True)

            if manage_download_status and record.status == "completed" and dest_path.exists():
                size = dest_path.stat().st_size
                return DownloadResult(
                    output_path=dest_path,
                    total_bytes=size,
                    elapsed_seconds=0.0,
                    connections_used=0,
                    segmented=False,
                    probe=ProbeResult(
                        url=effective_url,
                        total_size=record.total_size,
                        filename=dest_path.name,
                        accepts_ranges=False,
                        etag=record.etag,
                        last_modified=record.last_modified,
                    ),
                    download_id=download_id,
                    status="completed",
                    splits_performed=0,
                    restarted=False,
                )

            async with self._build_client(headers=effective_headers) as client:
                probe = await probe_url(effective_url, client=client, headers=effective_headers)
                if manage_download_status and on_filename_resolved is not None:
                    candidate = probe.content_disposition_filename or probe.filename
                    if candidate and is_generic_filename(dest_path.name, candidate):
                        resolved = on_filename_resolved(candidate)
                        if resolved is not None:
                            new_dest, new_part = resolved
                            if part_path != new_part and part_path.exists() and not new_part.exists():
                                _safe_replace(part_path, new_part)
                            dest_path = new_dest
                            part_path = new_part
                            dest_path.parent.mkdir(parents=True, exist_ok=True)
                saved_segments = store.get_segments(download_id)

                if allow_url_refresh and not manage_download_status:
                    remote_changed = (
                        expected_total_size is not None
                        and probe.total_size != expected_total_size
                    )
                    if (
                        not remote_changed
                        and saved_segments
                        and probe.total_size is not None
                        and (max(seg.end_byte for seg in saved_segments) + 1 != probe.total_size)
                    ):
                        remote_changed = True
                else:
                    remote_changed = _remote_file_changed(
                        record,
                        probe,
                        allow_url_refresh=allow_url_refresh,
                        expected_total_size=expected_total_size,
                    )

                can_resume_segmented = (
                    not remote_changed
                    and probe.accepts_ranges
                    and probe.total_size is not None
                    and probe.total_size > 0
                    and part_path.exists()
                    and part_path.stat().st_size == probe.total_size
                    and bool(saved_segments)
                    and (max(seg.end_byte for seg in saved_segments) + 1 == probe.total_size)
                )

                if can_resume_segmented:
                    assert probe.total_size is not None
                    if manage_download_status:
                        if allow_url_refresh:
                            store.update_download(
                                download_id,
                                status="downloading",
                                etag=probe.etag,
                                last_modified=probe.last_modified,
                            )
                        else:
                            store.update_download(download_id, status="downloading")
                    all_segments = [
                        _LiveSegment(
                            segment_id=seg.id,
                            start_byte=seg.start_byte,
                            end_byte=seg.end_byte,
                            current_offset=seg.current_offset,
                            status=seg.status,
                        )
                        for seg in saved_segments
                    ]
                    already_downloaded = sum(
                        max(0, min(seg.current_offset, seg.end_byte + 1) - seg.start_byte)
                        for seg in all_segments
                    )
                    result, fallback = await self._run_segmented_download(
                        client=client,
                        probe=probe,
                        dest_path=dest_path,
                        part_path=part_path,
                        all_segments=all_segments,
                        initial_downloaded=already_downloaded,
                        store=store,
                        download_id=download_id,
                        on_progress=on_progress,
                        pause_event=pause_event,
                        restarted=False,
                        global_limiter=eff_global,
                        download_limiter=download_limiter,
                        max_connections=effective_connections,
                        manage_download_status=manage_download_status,
                        on_filename_resolved=on_filename_resolved,
                    )
                    if not fallback and result is not None:
                        return result

                    store.replace_segments(download_id, [])
                    return await self._run_single_stream(
                        client=client,
                        probe=probe,
                        dest_path=dest_path,
                        part_path=part_path,
                        store=store,
                        download_id=download_id,
                        on_progress=on_progress,
                        pause_event=pause_event,
                        restarted=True,
                        global_limiter=eff_global,
                        download_limiter=download_limiter,
                        manage_download_status=manage_download_status,
                        on_filename_resolved=on_filename_resolved,
                    )

                # Remote file changed, .part missing/corrupt, or non-range server: restart cleanly.
                is_restart = record.status != "queued"
                if manage_download_status:
                    store.update_download(
                        download_id,
                        total_size=probe.total_size,
                        etag=probe.etag,
                        last_modified=probe.last_modified,
                        status="downloading",
                    )

                use_segmented = (
                    probe.accepts_ranges
                    and probe.total_size is not None
                    and probe.total_size > 0
                )

                if use_segmented:
                    assert probe.total_size is not None
                    with open(part_path, "wb") as handle:
                        handle.truncate(probe.total_size)

                    ranges = self._compute_ranges(probe.total_size, effective_connections)
                    saved = store.replace_segments(
                        download_id,
                        ranges,
                        status="pending",
                    )
                    all_segments = [
                        _LiveSegment(
                            segment_id=seg.id,
                            start_byte=seg.start_byte,
                            end_byte=seg.end_byte,
                            current_offset=seg.current_offset,
                            status=seg.status,
                        )
                        for seg in saved
                    ]
                    result, fallback = await self._run_segmented_download(
                        client=client,
                        probe=probe,
                        dest_path=dest_path,
                        part_path=part_path,
                        all_segments=all_segments,
                        initial_downloaded=0,
                        store=store,
                        download_id=download_id,
                        on_progress=on_progress,
                        pause_event=pause_event,
                        restarted=is_restart,
                        global_limiter=eff_global,
                        download_limiter=download_limiter,
                        max_connections=effective_connections,
                        manage_download_status=manage_download_status,
                        on_filename_resolved=on_filename_resolved,
                    )
                    if not fallback and result is not None:
                        return result

                    store.replace_segments(download_id, [])
                else:
                    store.replace_segments(download_id, [])

                return await self._run_single_stream(
                    client=client,
                    probe=probe,
                    dest_path=dest_path,
                    part_path=part_path,
                    store=store,
                    download_id=download_id,
                    on_progress=on_progress,
                    pause_event=pause_event,
                    restarted=is_restart,
                    global_limiter=eff_global,
                    download_limiter=download_limiter,
                    manage_download_status=manage_download_status,
                    on_filename_resolved=on_filename_resolved,
                )

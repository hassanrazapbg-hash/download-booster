from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import signal
import sys
from typing import Any

import httpx

from .engine import (
    DEFAULT_CONNECTIONS,
    DownloadEngine,
    DownloadError,
    DownloadPaused,
    DownloadResult,
    ProgressInfo,
)
from .storage import DEFAULT_DB_PATH

_MIB = 1024 * 1024


def _format_progress(info: ProgressInfo) -> str:
    pct = f"{info.percent:5.1f}%" if info.percent is not None else " --.-%"
    downloaded_mb = info.downloaded_bytes / _MIB
    speed_mb = info.speed_bps / _MIB
    if info.total_bytes is not None:
        total_mb = info.total_bytes / _MIB
        return f"\r{pct} | {downloaded_mb:7.2f} / {total_mb:.2f} MB | {speed_mb:6.2f} MB/s"
    return f"\r{pct} | {downloaded_mb:7.2f} MB | {speed_mb:6.2f} MB/s"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Segmented async HTTP downloader")
    parser.add_argument("url", nargs="?", default=None, help="URL to download")
    parser.add_argument("--out", "-o", default=None, help="Output file or directory path")
    parser.add_argument(
        "--connections",
        "-c",
        type=int,
        default=DEFAULT_CONNECTIONS,
        help=f"Number of parallel connections (default: {DEFAULT_CONNECTIONS})",
    )
    parser.add_argument(
        "--resume",
        default=None,
        metavar="DOWNLOAD_ID",
        help="Resume a paused or interrupted download by ID",
    )
    parser.add_argument(
        "--db",
        default=None,
        metavar="PATH",
        help=f"Path to SQLite state database (default: {DEFAULT_DB_PATH})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.connections < 1:
        print("Error: --connections must be at least 1", file=sys.stderr)
        return 2

    if bool(args.url) == bool(args.resume):
        print("Error: provide either a URL or --resume DOWNLOAD_ID", file=sys.stderr)
        return 2

    db_path = Path(args.db) if args.db else DEFAULT_DB_PATH
    engine = DownloadEngine(connections=args.connections, db_path=db_path)
    last_len = 0

    def on_progress(info: ProgressInfo) -> None:
        nonlocal last_len
        line = _format_progress(info)
        pad = " " * max(0, last_len - len(line))
        sys.stdout.write(line + pad)
        sys.stdout.flush()
        last_len = len(line)

    async def _run() -> DownloadResult:
        pause_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        interrupted = False
        prev_handler: Any = None
        installed = False

        def _handle_sigint(signum: int, frame: Any) -> None:
            nonlocal interrupted
            if interrupted:
                raise KeyboardInterrupt
            interrupted = True
            loop.call_soon_threadsafe(pause_event.set)

        try:
            prev_handler = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _handle_sigint)
            installed = True
        except ValueError:
            # Not running in the main thread; fall back to default KeyboardInterrupt handling.
            installed = False

        try:
            if args.resume:
                return await engine.resume(
                    args.resume,
                    on_progress=on_progress,
                    pause_event=pause_event,
                )
            return await engine.download(
                args.url,
                output_path=args.out,
                on_progress=on_progress,
                pause_event=pause_event,
            )
        finally:
            if installed:
                signal.signal(signal.SIGINT, prev_handler)

    try:
        result = asyncio.run(_run())
    except DownloadPaused as exc:
        if last_len:
            sys.stdout.write("\n")
        if exc.download_id:
            hint = f"--resume {exc.download_id}"
            if args.db:
                hint += f" --db {args.db}"
            print(
                f"Download paused (id: {exc.download_id}). Resume with {hint}",
                file=sys.stderr,
            )
        else:
            print("Download paused.", file=sys.stderr)
        return 130
    except KeyboardInterrupt:
        if last_len:
            sys.stdout.write("\n")
        print("Download cancelled.", file=sys.stderr)
        return 130
    except (httpx.HTTPError, DownloadError, OSError) as exc:
        if last_len:
            sys.stdout.write("\n")
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if last_len:
        sys.stdout.write("\n")

    size_mb = result.total_bytes / _MIB
    avg_speed_mb = (result.total_bytes / max(result.elapsed_seconds, 1e-9)) / _MIB
    mode = f"{result.connections_used} connections" if result.segmented else "single stream"
    print(
        f"Completed: {result.output_path} "
        f"({size_mb:.2f} MB in {result.elapsed_seconds:.2f}s, {avg_speed_mb:.2f} MB/s, {mode})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

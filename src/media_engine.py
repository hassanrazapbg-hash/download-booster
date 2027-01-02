from __future__ import annotations

from collections.abc import Callable
import copy
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse

from .categorizer import resolve_duplicate_path

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f]")
_FORBIDDEN_CHARS_RE = re.compile(r'[<>:"/\\|?*]')
_WHITESPACE_RE = re.compile(r"\s+")
_RESOLUTION_RE = re.compile(r"(?<!\d)(\d{3,4})\s*[xX×]\s*(\d{3,4})(?!\d)")
_HEIGHT_TOKEN_RE = re.compile(
    r"(?<!\d)(4320|2160|1440|1080|720|540|480|360|240|144)p(?:\d{2,3})?(?!\w)",
    re.IGNORECASE,
)
_TIER_WORD_RE = re.compile(
    r"(?:^|[^a-z0-9])(8k|4k|uhd|2k|qhd|fhd)(?:[^a-z0-9]|$)",
    re.IGNORECASE,
)
_TIER_WORD_TO_HEIGHT = {
    "8k": 4320,
    "4k": 2160,
    "uhd": 2160,
    "2k": 1440,
    "qhd": 1440,
    "fhd": 1080,
}
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_YOUTUBE_HOSTS = frozenset({"youtube.com", "youtu.be", "youtube-nocookie.com"})
_YOUTUBE_SAFE_HEADERS = frozenset({"user-agent", "referer", "accept-language"})
_NON_MEDIA_EXTS = frozenset(
    {"mhtml", "vtt", "srt", "ttml", "srv1", "srv2", "srv3", "json3", "jpg", "jpeg", "png", "webp"}
)
_DIRECT_PROTOCOLS = frozenset({"http", "https"})
_COMMON_WINDOWS_NODE = Path(r"C:\Program Files\nodejs\node.exe")
_PROBE_CACHE_TTL_SECONDS = 120.0
_PROBE_CACHE_MAX_ENTRIES = 64
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[str, bool, int], tuple[float, dict[str, Any]]] = {}
_PROBE_INFLIGHT: dict[tuple[str, bool, int], _InFlightProbe] = {}
_WARM_LOCK = threading.Lock()
_WARMED = False


class _InFlightProbe:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: dict[str, Any] | None = None
        self.error: BaseException | None = None


def warm_media_engine() -> None:
    """Pre-import yt_dlp on a background thread to eliminate cold-start probe delay."""
    global _WARMED
    with _WARM_LOCK:
        if _WARMED:
            return
        _WARMED = True
    try:
        import yt_dlp  # noqa: F401
    except Exception:
        pass


def clear_probe_cache() -> None:
    """Clear the in-memory probe_media result cache."""
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()


def resolve_js_runtimes() -> dict[str, dict[str, str]]:
    """Detect available JavaScript runtimes in priority order for yt-dlp EJS."""
    runtime_specs: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
        ("deno", ("deno.exe", "deno"), ("deno",)),
        ("node", ("node.exe", "node"), ("node",)),
        ("quickjs", ("qjs.exe", "qjs", "quickjs.exe", "quickjs"), ("qjs", "quickjs")),
    )

    bundle_dirs: list[Path] = []
    if getattr(sys, "frozen", False):
        bundle_dirs.append(Path(sys.executable).resolve().parent)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundle_dirs.append(Path(meipass))

    runtimes: dict[str, dict[str, str]] = {}
    for key, bundle_names, which_names in runtime_specs:
        found: str | None = None
        for bdir in bundle_dirs:
            for name in bundle_names:
                candidate = bdir / name
                if candidate.is_file():
                    found = str(candidate)
                    break
            if found:
                break

        if not found:
            for name in which_names:
                resolved = shutil.which(name)
                if resolved:
                    found = resolved
                    break

        if not found and key == "node" and _COMMON_WINDOWS_NODE.is_file():
            found = str(_COMMON_WINDOWS_NODE)

        if found:
            runtimes[key] = {"path": found}

    return runtimes


def _is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in _YOUTUBE_HOSTS or any(host.endswith(f".{h}") for h in _YOUTUBE_HOSTS)


def _sanitize_headers_for_url(
    url: str,
    headers: dict[str, str] | None,
) -> dict[str, str]:
    if not headers:
        return {}
    if _is_youtube_url(url):
        return {
            k: v
            for k, v in headers.items()
            if k.lower() in _YOUTUBE_SAFE_HEADERS and v
        }
    return dict(headers)


def _is_playable_format(fmt: dict[str, Any]) -> bool:
    if fmt.get("has_drm"):
        return False
    if str(fmt.get("ext") or "").lower() in _NON_MEDIA_EXTS:
        return False
    if str(fmt.get("protocol") or "").lower() == "mhtml":
        return False
    if "storyboard" in str(fmt.get("format_note") or "").lower():
        return False
    if str(fmt.get("format_id") or "").lower().startswith("sb"):
        return False
    if str(fmt.get("vcodec") or "").lower().startswith("images"):
        return False
    if fmt.get("vcodec") == "none" and fmt.get("acodec") == "none":
        return False
    return True


def _with_format_fallback(selector: str, mode: str) -> str:
    parts = [part.strip() for part in str(selector or "").split("/") if part.strip()]
    if not parts:
        return "bestaudio/best" if mode == "audio" else "bestvideo+bestaudio/best"
    if parts[-1] != "best":
        parts.append("best")
    return "/".join(parts)


class MediaError(Exception):
    """Raised when probing or downloading media fails."""


class MediaCancelled(MediaError):
    """Raised when a media download is cancelled cooperatively."""


def resolve_ffmpeg_path() -> str | None:
    """Resolve an ffmpeg executable from bundle, PATH, or imageio-ffmpeg."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend((exe_dir / "ffmpeg.exe", exe_dir / "ffmpeg"))

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        meipass_dir = Path(meipass)
        candidates.extend((meipass_dir / "ffmpeg.exe", meipass_dir / "ffmpeg"))

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return str(exe)
    except Exception:
        pass

    return None


def sanitize_media_filename(title: str, default: str = "media") -> str:
    """Sanitize a media title into a safe Windows filename stem."""
    cleaned = _CONTROL_CHARS_RE.sub("", str(title or ""))
    cleaned = _FORBIDDEN_CHARS_RE.sub("_", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip().rstrip(". ")

    if not cleaned:
        return default

    stem_head = cleaned.split(".", 1)[0].upper()
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES or stem_head in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_"

    cleaned = cleaned[:160].rstrip(". ")
    return cleaned or default


def _validate_http_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url must be a non-empty HTTP/HTTPS URL")
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("url must use http:// or https:// scheme")
    return cleaned


def _format_size(fmt: dict[str, Any]) -> int | None:
    raw = fmt.get("filesize")
    if raw is None:
        raw = fmt.get("filesize_approx")
    if raw is None:
        return None
    try:
        size = int(raw)
    except (TypeError, ValueError):
        return None
    return size if size > 0 else None


def _height_label(height: int) -> str:
    if height == 4320:
        return "4320p (8K)"
    if height == 2160:
        return "2160p (4K)"
    return f"{height}p"


def _quality_label(height: int, width: int = 0) -> str:
    if width > 0 and height > width and width >= 144:
        return _height_label(width)
    if width > 0 and width >= height:
        if height == 4320 or (width >= 7680 and height >= 3000):
            return "4320p (8K)" if height == 4320 else f"{height}p (8K)"
        if height == 2160 or (width >= 3840 and height >= 1440):
            return "2160p (4K)" if height == 2160 else f"{height}p (4K)"
        if height == 1440 or (width >= 2560 and 1000 <= height < 1440):
            return "1440p" if height == 1440 else f"{height}p (2K)"
    return _height_label(height)


def _infer_format_dimensions(fmt: dict[str, Any]) -> tuple[int, int, bool]:
    """Return ``(width, height, height_was_explicit)`` for a yt-dlp format dict."""
    try:
        width = int(fmt.get("width") or 0)
    except (TypeError, ValueError):
        width = 0
    try:
        height = int(fmt.get("height") or 0)
    except (TypeError, ValueError):
        height = 0

    explicit_height = height > 0

    if height <= 0 or width <= 0:
        res_str = str(fmt.get("resolution") or "")
        match = _RESOLUTION_RE.search(res_str)
        if match:
            res_w, res_h = int(match.group(1)), int(match.group(2))
            if width <= 0:
                width = res_w
            if height <= 0:
                height = res_h

    if height <= 0:
        for field in ("format_note", "format_id", "format"):
            text = str(fmt.get(field) or "")
            if not text:
                continue
            token_match = _HEIGHT_TOKEN_RE.search(text)
            if token_match:
                height = int(token_match.group(1))
                break
            word_match = _TIER_WORD_RE.search(text)
            if word_match:
                height = _TIER_WORD_TO_HEIGHT[word_match.group(1).lower()]
                break

    return width, height, explicit_height


def _effective_quality_height(width: int, height: int) -> int:
    if width > 0 and height > width and width >= 144:
        return width
    return height


def _max_probed_video_height(result: dict[str, Any]) -> int:
    best = 0
    for fmt in result.get("formats") or ():
        if not isinstance(fmt, dict) or fmt.get("mode") != "video":
            continue
        raw_h = fmt.get("height")
        try:
            h = int(raw_h) if raw_h is not None else 0
        except (TypeError, ValueError):
            h = 0
        if h > best:
            best = h
    return best


def _is_youtube_fast_result_complete(
    fast_info: dict[str, Any],
    fast_result: dict[str, Any],
    min_height: int | None,
) -> bool:
    if fast_info.get("is_live"):
        return False
    max_height = _max_probed_video_height(fast_result)
    if max_height <= 0:
        return False
    if min_height is not None and min_height > 0 and max_height < min_height:
        return False
    raw_formats = [
        f
        for f in (fast_info.get("formats") or [])
        if isinstance(f, dict) and _is_playable_format(f)
    ]
    has_adaptive_video = any(
        f.get("vcodec") != "none" and f.get("acodec") in (None, "none")
        for f in raw_formats
    )
    if not has_adaptive_video and max_height <= 360:
        return False
    return True


def _pick_best_format_id(
    candidates: list[dict[str, Any]],
    has_ffmpeg: bool,
) -> tuple[str, bool]:
    """Choose the highest-quality format_id among candidates missing explicit height."""
    pool = candidates
    if not has_ffmpeg:
        progressive = [f for f in candidates if f.get("acodec") not in (None, "none")]
        if progressive:
            pool = progressive

    def _rank(fmt: dict[str, Any]) -> tuple[int, float, int]:
        has_audio = 1 if fmt.get("acodec") not in (None, "none") else 0
        try:
            tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0.0)
        except (TypeError, ValueError):
            tbr = 0.0
        size = _format_size(fmt) or 0
        return (has_audio if not has_ffmpeg else 0, tbr, size)

    chosen = max(pool, key=_rank)
    fmt_id = str(chosen.get("format_id") or "").strip()
    is_video_only = chosen.get("acodec") in (None, "none")
    return fmt_id, is_video_only


def _build_probe_result(
    info: dict[str, Any],
    cleaned_url: str,
    has_ffmpeg: bool,
) -> tuple[dict[str, Any], bool]:
    """Normalize yt-dlp info dict into deduplicated quality options.

    Returns ``(result_dict, has_concrete_video_heights)``.
    """
    if info.get("entries") and not info.get("formats"):
        first_entry = next(
            (entry for entry in info["entries"] if isinstance(entry, dict)),
            None,
        )
        if first_entry is None:
            raise MediaError("No playable media entries found")
        info = first_entry

    all_formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]
    raw_formats = [f for f in all_formats if _is_playable_format(f)]
    if all_formats and not raw_formats and any(f.get("has_drm") for f in all_formats):
        raise MediaError("This video is DRM-protected and cannot be downloaded.")

    best_audio_size: int | None = None
    for fmt in raw_formats:
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        if vcodec == "none" and acodec not in (None, "none"):
            size = _format_size(fmt)
            if size is not None and (best_audio_size is None or size > best_audio_size):
                best_audio_size = size

    grouped: dict[int, list[tuple[dict[str, Any], int, int, bool]]] = {}
    for fmt in raw_formats:
        if fmt.get("vcodec") == "none":
            continue
        width, raw_height, explicit_height = _infer_format_dimensions(fmt)
        if raw_height <= 0:
            continue
        grouped.setdefault(raw_height, []).append((fmt, width, raw_height, explicit_height))

    video_only_heights = {
        h
        for h, entries in grouped.items()
        if any(e[0].get("acodec") in (None, "none") for e in entries)
    }

    options: list[dict[str, Any]] = []
    for raw_height in sorted(grouped.keys(), reverse=True):
        entries = grouped[raw_height]
        candidates = [e[0] for e in entries]
        max_width = max((e[1] for e in entries), default=0)
        has_explicit_height = any(e[3] for e in entries)

        if not has_ffmpeg:
            progressive = [
                f for f in candidates if f.get("acodec") not in (None, "none")
            ]
            if progressive:
                candidates = progressive

        est_size: int | None = None
        for fmt in candidates:
            size = _format_size(fmt)
            if size is None:
                continue
            if (
                has_ffmpeg
                and fmt.get("acodec") in (None, "none")
                and best_audio_size is not None
            ):
                size += best_audio_size
            if est_size is None or size > est_size:
                est_size = size

        has_video_only_here = any(
            f.get("acodec") in (None, "none") for f in candidates
        )
        lower_has_video_only = any(h < raw_height for h in video_only_heights)

        if not has_explicit_height:
            fmt_id, is_video_only = _pick_best_format_id(candidates, has_ffmpeg)
            if fmt_id:
                if has_ffmpeg and is_video_only:
                    selector = f"{fmt_id}+bestaudio/{fmt_id}/bestvideo+bestaudio/best"
                else:
                    selector = f"{fmt_id}/best"
            else:
                selector = "bestvideo+bestaudio/best" if has_ffmpeg else "best"
        elif has_ffmpeg:
            if not has_video_only_here and lower_has_video_only:
                selector = (
                    f"best[height={raw_height}]/"
                    f"bestvideo[height<={raw_height}]+bestaudio/best[height<={raw_height}]"
                )
            else:
                selector = f"bestvideo[height<={raw_height}]+bestaudio/best[height<={raw_height}]"
        else:
            selector = f"best[height<={raw_height}]/best"

        display_height = _effective_quality_height(max_width, raw_height)
        options.append(
            {
                "format_selector": selector,
                "mode": "video",
                "ext": "mp4",
                "height": display_height,
                "filesize_approx": est_size,
                "label": _quality_label(raw_height, max_width),
            }
        )

    has_concrete_heights = bool(options)
    if not options:
        raw_fallback_size = info.get("filesize")
        if raw_fallback_size is None:
            raw_fallback_size = info.get("filesize_approx")
        fallback_size = int(raw_fallback_size) if raw_fallback_size else None
        options.append(
            {
                "format_selector": "bestvideo+bestaudio/best" if has_ffmpeg else "best",
                "mode": "video",
                "ext": "mp4",
                "height": None,
                "filesize_approx": fallback_size,
                "label": "Best Video",
            }
        )

    options.append(
        {
            "format_selector": "bestaudio/best",
            "mode": "audio",
            "ext": "mp3" if has_ffmpeg else "m4a",
            "height": None,
            "filesize_approx": best_audio_size,
            "label": "Audio Only (MP3)" if has_ffmpeg else "Audio Only (M4A)",
        }
    )

    result = {
        "title": str(info.get("title") or "Untitled Media").strip(),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "uploader": info.get("uploader") or info.get("channel"),
        "webpage_url": info.get("webpage_url") or cleaned_url,
        "ffmpeg_available": has_ffmpeg,
        "formats": options,
    }
    return result, has_concrete_heights


def _is_drm_error_message(msg: str) -> bool:
    low = msg.lower()
    return "drm protected" in low or "this video is drm" in low


def _prune_probe_cache(now: float) -> None:
    expired = [k for k, (ts, _val) in _PROBE_CACHE.items() if now - ts >= _PROBE_CACHE_TTL_SECONDS]
    for k in expired:
        _PROBE_CACHE.pop(k, None)
    while len(_PROBE_CACHE) > _PROBE_CACHE_MAX_ENTRIES:
        oldest_key = min(_PROBE_CACHE.items(), key=lambda item: item[1][0])[0]
        _PROBE_CACHE.pop(oldest_key, None)


def probe_media(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
    *,
    bypass_cache: bool = False,
    min_height: int | None = None,
) -> dict[str, Any]:
    """Probe a media URL with yt-dlp and return deduplicated quality options."""
    cleaned_url = _validate_http_url(url)
    has_ffmpeg = resolve_ffmpeg_path() is not None
    is_youtube = _is_youtube_url(cleaned_url)
    expected_min_height = (
        int(min_height)
        if isinstance(min_height, (int, float)) and not isinstance(min_height, bool) and min_height > 0
        else None
    )

    import yt_dlp

    ydl_cls = yt_dlp.YoutubeDL
    # Only cache when using real yt_dlp.YoutubeDL (keeps monkeypatched tests deterministic).
    use_cache = not bypass_cache and isinstance(ydl_cls, type) and ydl_cls.__module__.startswith("yt_dlp")
    cache_key = (cleaned_url, has_ffmpeg, id(ydl_cls))
    inflight: _InFlightProbe | None = None
    is_leader = False

    if use_cache:
        now = time.monotonic()
        with _PROBE_CACHE_LOCK:
            _prune_probe_cache(now)
            cached = _PROBE_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < _PROBE_CACHE_TTL_SECONDS:
                cached_max_h = _max_probed_video_height(cached[1])
                if expected_min_height is None or cached_max_h >= expected_min_height:
                    return copy.deepcopy(cached[1])
            existing_inflight = _PROBE_INFLIGHT.get(cache_key)
            if existing_inflight is not None:
                inflight = existing_inflight
            else:
                inflight = _InFlightProbe()
                _PROBE_INFLIGHT[cache_key] = inflight
                is_leader = True

        if not is_leader and inflight is not None:
            wait_secs = max(5.0, float(timeout) + 5.0)
            if inflight.event.wait(timeout=wait_secs):
                if inflight.error is not None:
                    raise inflight.error
                if inflight.result is not None:
                    res_max_h = _max_probed_video_height(inflight.result)
                    if expected_min_height is None or res_max_h >= expected_min_height:
                        return copy.deepcopy(inflight.result)

    effective_socket_timeout = max(3.0, min(float(timeout), 12.0))
    base_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": effective_socket_timeout,
        "retries": 1,
        "extractor_retries": 1,
        "fragment_retries": 0,
        "skip_download": True,
        "ignore_no_formats_error": True,
        "format": None,
    }
    if is_youtube:
        base_opts["js_runtimes"] = resolve_js_runtimes()
        base_opts["remote_components"] = ["ejs:github"]

    safe_headers = _sanitize_headers_for_url(cleaned_url, headers)
    if safe_headers:
        base_opts["http_headers"] = safe_headers

    def _run_extract(extra_opts: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = dict(base_opts)
        if extra_opts:
            opts.update(extra_opts)
        try:
            with ydl_cls(opts) as ydl:
                extracted = ydl.extract_info(cleaned_url, download=False)
        except MediaError:
            raise
        except Exception as exc:
            msg = str(exc)
            if _is_drm_error_message(msg):
                raise MediaError("This video is DRM-protected and cannot be downloaded.") from exc
            raise MediaError(msg) from exc
        if not isinstance(extracted, dict):
            raise MediaError("Failed to extract media info")
        return extracted

    try:
        result: dict[str, Any] | None = None
        if is_youtube:
            fast_result_candidate: dict[str, Any] | None = None
            fast_error: MediaError | None = None

            if not bypass_cache:
                # Fast path: skip JS challenge solving & HLS/DASH manifest downloads during probe
                # when adaptive formats are returned cleanly; otherwise fall back to full extract.
                fast_opts = {
                    "extractor_args": {
                        "youtube": {
                            "player_skip": ["js"],
                            "skip": ["hls", "dash", "translated_subs"],
                        }
                    }
                }
                try:
                    fast_info = _run_extract(fast_opts)
                    fast_result, has_heights = _build_probe_result(
                        fast_info, cleaned_url, has_ffmpeg
                    )
                    if has_heights:
                        fast_result_candidate = fast_result
                        if _is_youtube_fast_result_complete(
                            fast_info, fast_result, expected_min_height
                        ):
                            result = fast_result
                except MediaError as exc:
                    if "drm-protected" in str(exc).lower():
                        raise
                    fast_error = exc

            if result is None:
                try:
                    full_info = _run_extract(
                        {"extractor_args": {"youtube": {"skip": ["translated_subs"]}}}
                    )
                    full_result, _ = _build_probe_result(full_info, cleaned_url, has_ffmpeg)
                    if fast_result_candidate is not None and _max_probed_video_height(
                        fast_result_candidate
                    ) > _max_probed_video_height(full_result):
                        result = fast_result_candidate
                    else:
                        result = full_result
                except MediaError:
                    if fast_result_candidate is not None:
                        result = fast_result_candidate
                    elif fast_error is not None:
                        raise
                    else:
                        raise
        else:
            info = _run_extract()
            result, _ = _build_probe_result(info, cleaned_url, has_ffmpeg)

        if isinstance(ydl_cls, type) and ydl_cls.__module__.startswith("yt_dlp"):
            now = time.monotonic()
            with _PROBE_CACHE_LOCK:
                _PROBE_CACHE[cache_key] = (now, copy.deepcopy(result))
                _prune_probe_cache(now)
                if is_leader and inflight is not None:
                    inflight.result = copy.deepcopy(result)
                    _PROBE_INFLIGHT.pop(cache_key, None)
                    inflight.event.set()
        return result
    except BaseException as exc:
        if use_cache and is_leader and inflight is not None:
            with _PROBE_CACHE_LOCK:
                inflight.error = exc
                _PROBE_INFLIGHT.pop(cache_key, None)
                inflight.event.set()
        raise


def _cleanup_partial_files(dest_dir: Path, stem: str) -> None:
    try:
        for entry in dest_dir.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if name.startswith(stem) and (
                name.endswith(".part") or ".part-" in name or name.endswith(".ytdl")
            ):
                entry.unlink(missing_ok=True)
    except OSError:
        pass


def _run_ffmpeg(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        **kwargs,
    )


def _move_file(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() == dst.resolve():
        return dst
    try:
        os.replace(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))
    return dst


def resolve_media_streams(
    url: str,
    format_selector: str,
    mode: str = "video",
    headers: dict[str, str] | None = None,
    pinned_format_ids: list[str] | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Resolve media URL into direct HTTP(S) stream descriptor(s) when possible."""
    cleaned_url = _validate_http_url(url)
    normalized_mode = (mode or "video").strip().lower()
    if normalized_mode not in {"video", "audio"}:
        raise ValueError("mode must be 'video' or 'audio'")

    selector = str(format_selector or "").strip()
    if not selector:
        raise ValueError("format_selector must be a non-empty string")

    base_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": timeout,
        "skip_download": True,
        "js_runtimes": resolve_js_runtimes(),
        "remote_components": ["ejs:github"],
    }
    safe_headers = _sanitize_headers_for_url(cleaned_url, headers)
    if safe_headers:
        base_opts["http_headers"] = safe_headers

    clean_pinned = [
        str(fid).strip()
        for fid in (pinned_format_ids or [])
        if str(fid).strip()
    ]
    fallback_selector = _with_format_fallback(selector, normalized_mode)

    try:
        import yt_dlp
    except Exception as exc:
        raise MediaError(str(exc)) from exc

    def _extract(fmt_selector: str) -> dict[str, Any]:
        opts = dict(base_opts)
        opts["format"] = fmt_selector
        with yt_dlp.YoutubeDL(opts) as ydl:
            extracted = ydl.extract_info(cleaned_url, download=False)
        if not isinstance(extracted, dict):
            raise MediaError("Failed to extract media info")
        if (
            extracted.get("entries")
            and not extracted.get("requested_formats")
            and not extracted.get("url")
        ):
            first_entry = next(
                (entry for entry in extracted["entries"] if isinstance(entry, dict)),
                None,
            )
            if first_entry is None:
                raise MediaError("No playable media entries found")
            extracted = first_entry
        return extracted

    def _extract_raw_streams(extracted: dict[str, Any]) -> list[dict[str, Any]]:
        req_formats = [
            f for f in (extracted.get("requested_formats") or []) if isinstance(f, dict)
        ]
        return req_formats if req_formats else [extracted]

    info: dict[str, Any] | None = None
    if clean_pinned:
        pinned_selector = "+".join(clean_pinned)
        try:
            candidate = _extract(pinned_selector)
            cand_streams = _extract_raw_streams(candidate)
            if cand_streams and any(str(s.get("url") or "").strip() for s in cand_streams):
                info = candidate
        except Exception:
            info = None

    if info is None:
        try:
            info = _extract(fallback_selector)
        except MediaError:
            raise
        except Exception as exc:
            raise MediaError(str(exc)) from exc

    raw_streams = _extract_raw_streams(info)
    streams: list[dict[str, Any]] = []
    direct_flags: list[bool] = []
    info_headers = info.get("http_headers") if isinstance(info.get("http_headers"), dict) else {}

    for index, stream in enumerate(raw_streams):
        stream_url = str(stream.get("url") or "").strip()
        parsed = urlparse(stream_url)
        has_http_url = parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)
        protocol = str(stream.get("protocol") or "").strip().lower()
        stream_direct = (
            has_http_url
            and protocol in _DIRECT_PROTOCOLS
            and not stream.get("fragments")
        )
        direct_flags.append(stream_direct)

        vcodec = str(stream.get("vcodec") or "none")
        acodec = str(stream.get("acodec") or "none")
        if len(raw_streams) >= 2:
            if vcodec not in ("", "none") and acodec in ("", "none"):
                role = "video"
            elif vcodec in ("", "none") and acodec not in ("", "none"):
                role = "audio"
            else:
                role = "video" if index == 0 else "audio"
        else:
            if normalized_mode == "audio" or (
                vcodec in ("", "none") and acodec not in ("", "none")
            ):
                role = "audio"
            elif vcodec not in ("", "none") and acodec in ("", "none"):
                role = "video"
            else:
                role = "media"

        merged_headers: dict[str, str] = {}
        for source in (safe_headers, info_headers, stream.get("http_headers")):
            if isinstance(source, dict):
                for key, value in source.items():
                    if key is not None and value is not None:
                        merged_headers[str(key)] = str(value)

        ext = (
            str(stream.get("ext") or ("m4a" if role == "audio" else "mp4"))
            .strip()
            .lower()
            or "mp4"
        )
        streams.append(
            {
                "role": role,
                "format_id": str(stream.get("format_id") or "").strip(),
                "url": stream_url,
                "ext": ext,
                "filesize": _format_size(stream),
                "http_headers": merged_headers,
                "vcodec": vcodec,
                "acodec": acodec,
            }
        )

    is_direct = bool(streams) and all(direct_flags)
    return {
        "title": str(info.get("title") or "Untitled Media").strip(),
        "is_direct": is_direct,
        "streams": streams,
    }


def merge_media_streams(
    video_path: Path | None,
    audio_path: Path | None,
    output_path: Path,
    mode: str = "video",
    ffmpeg_path: str | None = None,
) -> Path:
    """Mux/remux/convert downloaded media streams into output_path."""
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    v_path = Path(video_path) if video_path is not None else None
    a_path = Path(audio_path) if audio_path is not None else None
    normalized_mode = (mode or "video").strip().lower()
    if normalized_mode not in {"video", "audio"}:
        raise ValueError("mode must be 'video' or 'audio'")

    ffmpeg = ffmpeg_path or resolve_ffmpeg_path()

    if normalized_mode == "video" and v_path is not None and a_path is not None:
        if not ffmpeg:
            raise MediaError("ffmpeg is required to merge video and audio streams")
        copy_cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(v_path),
            "-i",
            str(a_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        proc = _run_ffmpeg(copy_cmd)
        if proc.returncode != 0:
            aac_cmd = [
                ffmpeg,
                "-y",
                "-i",
                str(v_path),
                "-i",
                str(a_path),
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
            proc = _run_ffmpeg(aac_cmd)
            if proc.returncode != 0:
                stderr_text = proc.stderr.decode(errors="replace").strip()
                raise MediaError(f"ffmpeg merge failed: {stderr_text or proc.returncode}")
        return out_path

    if normalized_mode == "video":
        src = v_path or a_path
        if src is None:
            raise MediaError("No input stream provided for merge")
        if src.suffix.lower() == ".mp4" and out_path.suffix.lower() == ".mp4":
            return _move_file(src, out_path)
        if ffmpeg:
            copy_cmd = [
                ffmpeg,
                "-y",
                "-i",
                str(src),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
            proc = _run_ffmpeg(copy_cmd)
            if proc.returncode != 0:
                aac_cmd = [
                    ffmpeg,
                    "-y",
                    "-i",
                    str(src),
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-movflags",
                    "+faststart",
                    str(out_path),
                ]
                proc = _run_ffmpeg(aac_cmd)
                if proc.returncode != 0:
                    stderr_text = proc.stderr.decode(errors="replace").strip()
                    raise MediaError(f"ffmpeg remux failed: {stderr_text or proc.returncode}")
            return out_path
        fallback_out = out_path.with_suffix(src.suffix) if src.suffix else out_path
        return _move_file(src, fallback_out)

    # normalized_mode == "audio"
    src = a_path or v_path
    if src is None:
        raise MediaError("No audio stream provided")
    if ffmpeg:
        mp3_cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(src),
            "-vn",
            "-codec:a",
            "libmp3lame",
            "-qscale:a",
            "2",
            str(out_path),
        ]
        proc = _run_ffmpeg(mp3_cmd)
        if proc.returncode != 0:
            stderr_text = proc.stderr.decode(errors="replace").strip()
            raise MediaError(f"ffmpeg audio conversion failed: {stderr_text or proc.returncode}")
        return out_path
    return _move_file(src, out_path)


def download_media(
    url: str,
    dest_dir: str | Path,
    format_selector: str,
    mode: str = "video",
    title: str | None = None,
    headers: dict[str, str] | None = None,
    progress_cb: Callable[[int, int | None, float, float | None, str], None] | None = None,
    cancel_event: threading.Event | None = None,
    resume_stem: str | None = None,
) -> Path:
    """Download video or audio media via yt-dlp + optional ffmpeg."""
    cleaned_url = _validate_http_url(url)
    normalized_mode = (mode or "video").strip().lower()
    if normalized_mode not in {"video", "audio"}:
        raise ValueError("mode must be 'video' or 'audio'")

    selector = str(format_selector or "").strip()
    if not selector:
        raise ValueError("format_selector must be a non-empty string")

    if cancel_event is not None and cancel_event.is_set():
        raise MediaCancelled("Media download cancelled")

    target_dir = Path(dest_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    ffmpeg_path = resolve_ffmpeg_path()
    target_ext = (
        "mp3"
        if normalized_mode == "audio" and ffmpeg_path
        else ("m4a" if normalized_mode == "audio" else "mp4")
    )

    clean_resume_stem = str(resume_stem or "").strip()
    planned_path: Path | None = None
    if clean_resume_stem:
        planned_path = target_dir / f"{clean_resume_stem}.{target_ext}"
        outtmpl = str(target_dir / clean_resume_stem) + ".%(ext)s"
    elif title and str(title).strip():
        safe_stem = sanitize_media_filename(title)
        planned_path = resolve_duplicate_path(target_dir / f"{safe_stem}.{target_ext}")
        outtmpl = str(planned_path.with_suffix("")) + ".%(ext)s"
    else:
        outtmpl = str(target_dir / "%(title).160B.%(ext)s")

    captured_filepath: list[Path] = []

    def _progress_hook(d: dict[str, Any]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise MediaCancelled("Media download cancelled")

        downloaded = int(d.get("downloaded_bytes") or 0)
        raw_total = d.get("total_bytes")
        if raw_total is None:
            raw_total = d.get("total_bytes_estimate")
        total = int(raw_total) if raw_total is not None else None
        speed = float(d.get("speed") or 0.0)
        raw_eta = d.get("eta")
        eta = float(raw_eta) if raw_eta is not None else None

        raw_status = str(d.get("status") or "")
        if raw_status == "downloading":
            status_text = "Downloading"
        elif raw_status == "finished":
            status_text = "Processing"
        elif raw_status == "error":
            status_text = "Error"
        else:
            status_text = raw_status or "Downloading"

        if progress_cb is not None:
            progress_cb(downloaded, total, speed, eta, status_text)

    def _postprocessor_hook(d: dict[str, Any]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise MediaCancelled("Media download cancelled")

        info_dict = d.get("info_dict") or {}
        if isinstance(info_dict, dict):
            fp = info_dict.get("filepath")
            if fp:
                captured_filepath.append(Path(fp))

        if d.get("status") == "started" and progress_cb is not None:
            progress_cb(0, None, 0.0, None, "Merging / Converting")

    effective_selector = _with_format_fallback(selector, normalized_mode)

    ydl_opts: dict[str, Any] = {
        "format": effective_selector,
        "outtmpl": outtmpl,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "continuedl": True,
        "nopart": False,
        "overwrites": False,
        "concurrent_fragment_downloads": 8,
        "windowsfilenames": True,
        "js_runtimes": resolve_js_runtimes(),
        "remote_components": ["ejs:github"],
        "progress_hooks": [_progress_hook],
        "postprocessor_hooks": [_postprocessor_hook],
    }
    safe_headers = _sanitize_headers_for_url(cleaned_url, headers)
    if safe_headers:
        ydl_opts["http_headers"] = safe_headers
    if ffmpeg_path:
        ydl_opts["ffmpeg_location"] = ffmpeg_path
        if normalized_mode == "video":
            ydl_opts["merge_output_format"] = "mp4"
        else:
            ydl_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]

    try:
        import yt_dlp

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(cleaned_url, download=True)
            prepared_name: str | None = None
            if isinstance(info, dict):
                try:
                    prepared_name = ydl.prepare_filename(info)
                except Exception:
                    prepared_name = None
    except MediaCancelled:
        if planned_path is not None and not clean_resume_stem:
            _cleanup_partial_files(target_dir, planned_path.stem)
        raise
    except Exception as exc:
        raise MediaError(str(exc)) from exc

    final_path = _resolve_final_path(
        info=info if isinstance(info, dict) else {},
        captured_filepath=captured_filepath,
        planned_path=planned_path,
        prepared_name=prepared_name,
        mode=normalized_mode,
        ffmpeg_path=ffmpeg_path,
    )

    if cancel_event is not None and cancel_event.is_set():
        if not clean_resume_stem:
            if final_path is not None:
                final_path.unlink(missing_ok=True)
            if planned_path is not None:
                _cleanup_partial_files(target_dir, planned_path.stem)
        raise MediaCancelled("Media download cancelled")

    if final_path is None:
        raise MediaError("Could not determine downloaded media file path")

    if progress_cb is not None and final_path.exists():
        size = final_path.stat().st_size
        progress_cb(size, size, 0.0, 0.0, "Completed")

    return final_path


def _resolve_final_path(
    *,
    info: dict[str, Any],
    captured_filepath: list[Path],
    planned_path: Path | None,
    prepared_name: str | None,
    mode: str,
    ffmpeg_path: str | None,
) -> Path | None:
    # 1. Last postprocessor-reported filepath if it exists.
    for candidate in reversed(captured_filepath):
        if candidate.exists():
            return candidate

    # 2. First entry in requested_downloads.
    req_downloads = info.get("requested_downloads")
    if isinstance(req_downloads, list) and req_downloads:
        first = req_downloads[0]
        if isinstance(first, dict):
            existing_candidate: Path | None = None
            first_candidate: Path | None = None
            for key in ("filepath", "filename"):
                raw = first.get(key)
                if raw:
                    p = Path(raw)
                    if first_candidate is None:
                        first_candidate = p
                    if p.exists():
                        existing_candidate = p
                        break
            if existing_candidate is not None:
                return existing_candidate
            if first_candidate is not None:
                return first_candidate

    # 3. Direct info filepath/_filename.
    for key in ("filepath", "_filename"):
        raw = info.get(key)
        if raw:
            p = Path(raw)
            if p.exists():
                return p
            return p

    # 4. Planned path (exact or with extracted ext).
    if planned_path is not None:
        if planned_path.exists():
            return planned_path
        ext = info.get("ext")
        if ext:
            alt = planned_path.with_suffix(f".{ext}")
            if alt.exists():
                return alt

    # 5. ydl.prepare_filename(info) (preferring merged/extracted suffix).
    if prepared_name:
        prepared = Path(prepared_name)
        if ffmpeg_path:
            target_suffix = ".mp3" if mode == "audio" else ".mp4"
            converted = prepared.with_suffix(target_suffix)
            if converted.exists():
                return converted
        if prepared.exists():
            return prepared
        return prepared

    # 6. Fallback to planned path if known.
    return planned_path

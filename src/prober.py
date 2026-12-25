from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from urllib.parse import unquote, urlsplit

import httpx

_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(?:\d+-\d+|\*)/(\d+|\*)$", re.IGNORECASE)
_FILENAME_STAR_RE = re.compile(
    r'(?:^|;)\s*filename\*\s*=\s*(?:"([^"]*)"|([^;\s]+))',
    re.IGNORECASE,
)
_FILENAME_RE = re.compile(
    r'(?:^|;)\s*filename\s*=\s*(?:"((?:\\.|[^"\\])*)"|([^;\s]+))',
    re.IGNORECASE,
)
_HEAD_FALLBACK_STATUSES = {403, 405, 501}


@dataclass(slots=True)
class ProbeResult:
    url: str
    total_size: int | None
    filename: str
    accepts_ranges: bool
    etag: str | None = None
    last_modified: str | None = None


def _sanitize_filename(raw: str) -> str | None:
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return None
    name = cleaned.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name in {".", ".."}:
        return None
    return name


def _extract_filename(headers: httpx.Headers, final_url: str) -> str:
    disposition = headers.get("content-disposition")
    if disposition:
        star_match = _FILENAME_STAR_RE.search(disposition)
        if star_match:
            raw_star = (star_match.group(1) or star_match.group(2) or "").strip()
            parts = raw_star.split("'", 2)
            if len(parts) == 3:
                charset, _lang, encoded_value = parts
                decoded = unquote(encoded_value, encoding=charset or "utf-8", errors="replace")
            else:
                decoded = unquote(raw_star)
            sanitized = _sanitize_filename(decoded)
            if sanitized:
                return sanitized

        plain_match = _FILENAME_RE.search(disposition)
        if plain_match:
            if plain_match.group(1) is not None:
                raw_name = re.sub(r'\\(.)', r'\1', plain_match.group(1))
            else:
                raw_name = plain_match.group(2) or ""
            sanitized = _sanitize_filename(raw_name)
            if sanitized:
                return sanitized

    path = urlsplit(final_url).path
    for segment in reversed(path.split("/")):
        if segment:
            sanitized = _sanitize_filename(unquote(segment))
            if sanitized:
                return sanitized

    return "download.bin"


def _parse_content_length(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value.strip())
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _parse_content_range_total(value: str | None) -> int | None:
    if value is None:
        return None
    match = _CONTENT_RANGE_RE.match(value.strip())
    if not match:
        return None
    total = match.group(1)
    return int(total) if total.isdigit() else None


def _header_accepts_bytes(value: str | None) -> bool:
    if value is None:
        return False
    return "bytes" in {token.strip().lower() for token in value.split(",")}


def _merge_headers(
    base: Mapping[str, str] | None,
    extra: Mapping[str, str] | None = None,
    *,
    drop_range: bool = False,
) -> dict[str, str] | None:
    merged: dict[str, str] = {}
    key_map: dict[str, str] = {}

    if base:
        for raw_key, raw_val in base.items():
            key = str(raw_key).strip()
            if not key:
                continue
            lower = key.lower()
            if drop_range and lower == "range":
                continue
            prev = key_map.get(lower)
            if prev is not None and prev != key:
                merged.pop(prev, None)
            merged[key] = str(raw_val)
            key_map[lower] = key

    if extra:
        for raw_key, raw_val in extra.items():
            key = str(raw_key).strip()
            if not key:
                continue
            lower = key.lower()
            prev = key_map.get(lower)
            if prev is not None and prev != key:
                merged.pop(prev, None)
            merged[key] = str(raw_val)
            key_map[lower] = key

    return merged or None


async def _probe_with_client(
    client: httpx.AsyncClient,
    url: str,
    headers: Mapping[str, str] | None = None,
) -> ProbeResult:
    base_headers = _merge_headers(headers, drop_range=True)
    resp = await client.head(url, headers=base_headers, follow_redirects=True)
    if resp.status_code in _HEAD_FALLBACK_STATUSES:
        async with client.stream(
            "GET",
            url,
            headers=_merge_headers(base_headers, {"Range": "bytes=0-0"}),
            follow_redirects=True,
        ) as get_resp:
            if get_resp.status_code == 206:
                accepts_ranges = True
                total_size = _parse_content_range_total(
                    get_resp.headers.get("content-range")
                )
            elif get_resp.status_code == 200:
                accepts_ranges = False
                total_size = _parse_content_length(
                    get_resp.headers.get("content-length")
                )
            elif get_resp.status_code == 416:
                total_size = _parse_content_range_total(
                    get_resp.headers.get("content-range")
                )
                if total_size == 0:
                    accepts_ranges = False
                else:
                    get_resp.raise_for_status()
            else:
                get_resp.raise_for_status()

            final_url = str(get_resp.url)
            return ProbeResult(
                url=final_url,
                total_size=total_size,
                filename=_extract_filename(get_resp.headers, final_url),
                accepts_ranges=accepts_ranges,
                etag=get_resp.headers.get("etag"),
                last_modified=get_resp.headers.get("last-modified"),
            )

    resp.raise_for_status()
    final_url = str(resp.url)
    return ProbeResult(
        url=final_url,
        total_size=_parse_content_length(resp.headers.get("content-length")),
        filename=_extract_filename(resp.headers, final_url),
        accepts_ranges=_header_accepts_bytes(resp.headers.get("accept-ranges")),
        etag=resp.headers.get("etag"),
        last_modified=resp.headers.get("last-modified"),
    )


async def probe_url(
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = 30.0,
    headers: Mapping[str, str] | None = None,
) -> ProbeResult:
    if client is not None:
        return await _probe_with_client(client, url, headers=headers)

    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as owned:
        return await _probe_with_client(owned, url, headers=headers)

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import ctypes
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

import httpx

from .version import APP_VERSION, GITHUB_REPO

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_TIMEOUT = 6.0
DOWNLOAD_TIMEOUT = 30.0
UPDATE_TEMP_DIR_NAME = "DownloadBoosterUpdate"
INSTALLER_ASSET_PATTERN = re.compile(r"^DownloadBooster-Setup-.*\.exe$", re.IGNORECASE)
CHECKSUMS_ASSET_NAME = "SHA256SUMS.txt"

_SEMVER_RE = re.compile(
    r"^(?P<major>\d+)(?:\.(?P<minor>\d+))?(?:\.(?P<patch>\d+))?"
    r"(?:-(?P<prerelease>[0-9A-Za-z.-]+))?"
    r"(?:\+[0-9A-Za-z.-]+)?$"
)
_SHA256_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")


class UpdateVerificationError(RuntimeError):
    """Raised when a downloaded update fails checksum retrieval or verification."""


@dataclass(frozen=True, slots=True)
class UpdateInfo:
    """Metadata describing an available GitHub release update."""

    version: str
    release_notes: str
    installer_url: str
    installer_name: str
    checksums_url: str | None = None
    html_url: str = ""


def parse_version(
    version_str: str,
) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    """Parse a semantic version string (with optional leading 'v') into a sortable tuple."""
    if not isinstance(version_str, str):
        raise ValueError(f"Version must be a string, got {type(version_str).__name__}")
    cleaned = version_str.strip()
    if cleaned.startswith(("v", "V")):
        cleaned = cleaned[1:]
    match = _SEMVER_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError(f"Invalid semantic version: {version_str!r}")

    major = int(match.group("major"))
    minor = int(match.group("minor") or 0)
    patch = int(match.group("patch") or 0)
    prerelease = match.group("prerelease")

    if not prerelease:
        return (major, minor, patch, 1, ())

    parsed_pre: list[tuple[int, int | str]] = []
    for ident in prerelease.split("."):
        if not ident:
            raise ValueError(f"Invalid prerelease identifier in version: {version_str!r}")
        if ident.isdigit():
            parsed_pre.append((0, int(ident)))
        else:
            parsed_pre.append((1, ident))
    return (major, minor, patch, 0, tuple(parsed_pre))


def normalize_version(version_str: str) -> str:
    """Validate and strip any leading 'v'/'V' prefix from a version string."""
    parse_version(version_str)
    cleaned = version_str.strip()
    if cleaned.startswith(("v", "V")):
        cleaned = cleaned[1:]
    return cleaned


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    """Return True if ``latest`` represents a strictly newer semantic version than ``current``."""
    try:
        return parse_version(latest) > parse_version(current)
    except ValueError:
        return False


def parse_release_payload(
    payload: Mapping[str, Any],
    current_version: str = APP_VERSION,
) -> UpdateInfo | None:
    """Extract an UpdateInfo from a GitHub Releases API JSON payload if newer."""
    if not isinstance(payload, Mapping):
        return None
    if payload.get("draft") or payload.get("prerelease"):
        return None

    tag_name = str(payload.get("tag_name") or "").strip()
    if not is_newer_version(tag_name, current_version):
        return None

    assets = payload.get("assets")
    if not isinstance(assets, list):
        return None

    installer_url: str | None = None
    installer_name: str | None = None
    checksums_url: str | None = None

    for asset in assets:
        if not isinstance(asset, Mapping):
            continue
        name = str(asset.get("name") or "").strip()
        download_url = str(asset.get("browser_download_url") or "").strip()
        if not name or not download_url:
            continue
        if installer_url is None and INSTALLER_ASSET_PATTERN.match(name):
            installer_url = download_url
            installer_name = name
        elif checksums_url is None and name.lower() == CHECKSUMS_ASSET_NAME.lower():
            checksums_url = download_url

    if not installer_url or not installer_name:
        return None

    return UpdateInfo(
        version=normalize_version(tag_name),
        release_notes=str(payload.get("body") or "").strip(),
        installer_url=installer_url,
        installer_name=installer_name,
        checksums_url=checksums_url,
        html_url=str(payload.get("html_url") or "").strip(),
    )


def check_for_updates(
    repo: str = GITHUB_REPO,
    current_version: str = APP_VERSION,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    api_base: str = GITHUB_API_BASE,
    client: httpx.Client | None = None,
) -> UpdateInfo | None:
    """Check GitHub Releases for a newer version; return None gracefully on any failure."""
    url = f"{api_base.rstrip('/')}/repos/{repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"DownloadBooster/{current_version}",
    }

    owns_client = client is None
    http_client = client if client is not None else httpx.Client(
        timeout=timeout,
        follow_redirects=True,
    )
    try:
        response = http_client.get(
            url,
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
        )
        if response.status_code != 200:
            return None
        payload = response.json()
        return parse_release_payload(payload, current_version=current_version)
    except (httpx.HTTPError, OSError, ValueError, TypeError):
        return None
    finally:
        if owns_client:
            http_client.close()


def compute_sha256(file_path: str | Path, chunk_size: int = 65536) -> str:
    """Compute the lowercase hexadecimal SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with Path(file_path).open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def parse_sha256sums(text: str, filename: str) -> str | None:
    """Find the SHA-256 digest matching ``filename`` in SHA256SUMS.txt content."""
    target_name = Path(filename).name.lower()
    for line in text.splitlines():
        match = _SHA256_LINE_RE.match(line)
        if match is None:
            continue
        digest_hex, entry_name = match.group(1), match.group(2).strip()
        if Path(entry_name).name.lower() == target_name:
            return digest_hex.lower()
    return None


def download_and_verify_update(
    update_info: UpdateInfo,
    *,
    dest_dir: str | Path | None = None,
    progress_callback: Callable[[int, int | None], None] | None = None,
    status_callback: Callable[[str], None] | None = None,
    expected_sha256: str | None = None,
    require_checksum: bool = True,
    timeout: float = DOWNLOAD_TIMEOUT,
    client: httpx.Client | None = None,
) -> Path:
    """Download an update installer and verify its SHA-256 checksum when available."""
    target_dir = (
        Path(dest_dir)
        if dest_dir is not None
        else Path(tempfile.gettempdir()) / UPDATE_TEMP_DIR_NAME
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(update_info.installer_name).name or "DownloadBooster-Setup.exe"
    target_path = target_dir / safe_name

    owns_client = client is None
    http_client = client if client is not None else httpx.Client(
        timeout=timeout,
        follow_redirects=True,
    )
    try:
        if status_callback is not None:
            status_callback(f"Downloading {safe_name}...")

        downloaded = 0
        try:
            with http_client.stream(
                "GET",
                update_info.installer_url,
                timeout=timeout,
                follow_redirects=True,
            ) as response:
                response.raise_for_status()
                raw_len = response.headers.get("content-length")
                total_bytes: int | None = None
                if raw_len is not None:
                    try:
                        parsed_len = int(raw_len)
                        if parsed_len > 0:
                            total_bytes = parsed_len
                    except ValueError:
                        total_bytes = None

                with target_path.open("wb") as handle:
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        downloaded += len(chunk)
                        if progress_callback is not None:
                            progress_callback(downloaded, total_bytes)
        except BaseException:
            target_path.unlink(missing_ok=True)
            raise

        checksum_to_verify = expected_sha256.strip().lower() if expected_sha256 else None
        if checksum_to_verify is not None or update_info.checksums_url:
            if status_callback is not None:
                status_callback("Verifying SHA-256 checksum...")
            if checksum_to_verify is None:
                assert update_info.checksums_url is not None
                try:
                    sums_response = http_client.get(
                        update_info.checksums_url,
                        timeout=timeout,
                        follow_redirects=True,
                    )
                    sums_response.raise_for_status()
                except (httpx.HTTPError, OSError) as exc:
                    target_path.unlink(missing_ok=True)
                    raise UpdateVerificationError(
                        f"Failed to download {CHECKSUMS_ASSET_NAME}: {exc}"
                    ) from exc

                checksum_to_verify = parse_sha256sums(sums_response.text, target_path.name)
                if checksum_to_verify is None:
                    target_path.unlink(missing_ok=True)
                    raise UpdateVerificationError(
                        f"Checksum entry for {target_path.name} not found in {CHECKSUMS_ASSET_NAME}."
                    )

            actual_sha256 = compute_sha256(target_path)
            if actual_sha256 != checksum_to_verify:
                target_path.unlink(missing_ok=True)
                raise UpdateVerificationError(
                    f"SHA-256 mismatch for {target_path.name}: "
                    f"expected {checksum_to_verify}, got {actual_sha256}."
                )
        elif require_checksum:
            target_path.unlink(missing_ok=True)
            raise UpdateVerificationError(
                f"No SHA-256 checksum available for {target_path.name}."
            )

        return target_path
    finally:
        if owns_client:
            http_client.close()


def build_silent_install_command(
    installer_path: str | Path,
    installer_type: str = "inno",
) -> list[str]:
    """Build the command-line arguments for a silent installer upgrade."""
    path_str = str(Path(installer_path))
    kind = installer_type.strip().lower()
    if kind in {"inno", "innosetup", "inno_setup"}:
        return [
            path_str,
            "/SILENT",
            "/CLOSEAPPLICATIONS",
        ]
    if kind == "nsis":
        return [path_str, "/S"]
    raise ValueError(f"Unsupported installer type: {installer_type!r}")


def launch_installer(
    installer_path: str | Path,
    installer_type: str = "inno",
    *,
    shell_execute: Callable[[Any, str, str, str, str, int], int] | None = None,
    platform: str | None = None,
) -> subprocess.Popen[Any] | int:
    """Launch the downloaded installer as a detached process so the app can exit."""
    path = Path(installer_path)
    if not path.is_file():
        raise FileNotFoundError(f"Installer file not found: {path}")

    cmd = build_silent_install_command(path, installer_type=installer_type)
    target_platform = sys.platform if platform is None else platform
    if target_platform == "win32":
        params = subprocess.list2cmdline(cmd[1:])
        exec_fn = (
            shell_execute
            if shell_execute is not None
            else ctypes.windll.shell32.ShellExecuteW
        )
        result = int(exec_fn(None, "runas", str(path), params, str(path.parent), 1))
        if result <= 32:
            if result in (5, 1223):
                raise RuntimeError(
                    f"UAC elevation was cancelled or access was denied (ShellExecuteW code {result})."
                )
            raise RuntimeError(
                f"Failed to launch elevated installer (ShellExecuteW code {result})."
            )
        return result

    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

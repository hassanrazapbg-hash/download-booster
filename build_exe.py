from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

from src.updater import compute_sha256
from src.version import APP_VERSION
from src.windows_integration import create_app_shortcuts

PROJECT_ROOT = Path(__file__).resolve().parent
APP_NAME = "DownloadBooster"
ENTRYPOINT = PROJECT_ROOT / "launcher.pyw"
ICON_PATH = PROJECT_ROOT / "assets" / "icon.ico"
EXTENSION_SRC = PROJECT_ROOT / "extension"
DIST_ROOT = PROJECT_ROOT / "dist"
DIST_DIR = DIST_ROOT / APP_NAME
EXE_PATH = DIST_DIR / f"{APP_NAME}.exe"
ISS_SCRIPT = PROJECT_ROOT / "installer" / "download_booster.iss"
SHA256SUMS_PATH = DIST_ROOT / "SHA256SUMS.txt"
EXTENSION_ZIP_FILES: tuple[str, ...] = (
    "manifest.json",
    "background.js",
    "content.js",
    "content.css",
    "popup.html",
    "popup.js",
    "icons/icon16.png",
    "icons/icon32.png",
    "icons/icon48.png",
    "icons/icon128.png",
)


def bundle_ffmpeg(dest_dir: Path = DIST_DIR) -> Path:
    """Copy portable ffmpeg.exe from imageio-ffmpeg alongside DownloadBooster.exe."""
    import imageio_ffmpeg

    src_ffmpeg = Path(imageio_ffmpeg.get_ffmpeg_exe())
    if not src_ffmpeg.is_file():
        raise FileNotFoundError(f"Portable ffmpeg binary not found: {src_ffmpeg}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dst_ffmpeg = dest_dir / "ffmpeg.exe"
    shutil.copy2(src_ffmpeg, dst_ffmpeg)
    print(f"Copied portable ffmpeg -> {dst_ffmpeg} ({dst_ffmpeg.stat().st_size} bytes)")
    return dst_ffmpeg


def build_exe(*, create_shortcuts: bool = False) -> Path:
    if not ICON_PATH.is_file():
        raise FileNotFoundError(
            f"Missing icon asset: {ICON_PATH}. Run scripts/generate_icons.py first."
        )
    if not ENTRYPOINT.is_file():
        raise FileNotFoundError(f"Missing entrypoint script: {ENTRYPOINT}")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onedir",
        "--windowed",
        "--noconfirm",
        "--name",
        APP_NAME,
        "--icon",
        str(ICON_PATH),
        "--add-data",
        f"{ICON_PATH}{os.pathsep}assets",
        "--collect-submodules",
        "yt_dlp",
        *(
            ["--collect-all", "yt_dlp_ejs"]
            if importlib.util.find_spec("yt_dlp_ejs") is not None
            else []
        ),
        "--exclude-module",
        "imageio_ffmpeg",
        "--paths",
        str(PROJECT_ROOT),
        str(ENTRYPOINT),
    ]
    subprocess.run(cmd, cwd=PROJECT_ROOT, check=True)

    if not EXE_PATH.is_file():
        raise FileNotFoundError(f"Expected executable not found after build: {EXE_PATH}")

    bundle_ffmpeg(DIST_DIR)

    if EXTENSION_SRC.is_dir():
        extension_dst = DIST_DIR / "extension"
        if extension_dst.exists():
            shutil.rmtree(extension_dst)
        shutil.copytree(EXTENSION_SRC, extension_dst)
        print(f"Copied extension/ -> {extension_dst}")

    if create_shortcuts:
        bundled_icon = DIST_DIR / "_internal" / "assets" / "icon.ico"
        if not bundled_icon.is_file():
            bundled_icon = DIST_DIR / "assets" / "icon.ico"
        shortcut_icon = bundled_icon if bundled_icon.is_file() else EXE_PATH
        created = create_app_shortcuts(EXE_PATH, icon_path=shortcut_icon)
        for kind, path in created.items():
            print(f"Created {kind} shortcut: {path}")

    size_bytes = EXE_PATH.stat().st_size
    print(f"Built {EXE_PATH} ({size_bytes} bytes)")
    return EXE_PATH


def find_iscc() -> Path | None:
    """Locate Inno Setup compiler (ISCC.exe) on PATH or standard install locations."""
    on_path = shutil.which("ISCC.exe") or shutil.which("iscc")
    if on_path:
        return Path(on_path)

    patterns = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup*" / "ISCC.exe",
        Path(r"C:\Program Files (x86)") / "Inno Setup*" / "ISCC.exe",
        Path(r"C:\Program Files") / "Inno Setup*" / "ISCC.exe",
    ]
    for pattern in patterns:
        parent = pattern.parent
        # Expand wildcard in parent directory name
        if "*" in str(parent):
            root = parent.parent
            if root.is_dir():
                for candidate in sorted(root.glob(f"{parent.name}/{pattern.name}"), reverse=True):
                    if candidate.is_file():
                        return candidate
        elif pattern.is_file():
            return pattern
    return None


def build_extension_zip(version: str = APP_VERSION) -> Path:
    """Create a clean Chrome Web Store zip with manifest.json at the archive root."""
    if not EXTENSION_SRC.is_dir():
        raise FileNotFoundError(f"Missing extension directory: {EXTENSION_SRC}")

    DIST_ROOT.mkdir(parents=True, exist_ok=True)
    zip_path = DIST_ROOT / f"{APP_NAME}-Extension-v{version}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path in EXTENSION_ZIP_FILES:
            src_file = EXTENSION_SRC / rel_path
            if not src_file.is_file():
                raise FileNotFoundError(f"Missing extension asset: {src_file}")
            zf.write(src_file, arcname=rel_path)

    print(f"Built extension package {zip_path} ({zip_path.stat().st_size} bytes)")
    return zip_path


def write_sha256sums(files: list[Path], output_path: Path = SHA256SUMS_PATH) -> Path:
    """Write standard SHA256SUMS.txt entries for the given files."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{compute_sha256(path)}  {path.name}" for path in files]
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output_path


def build_installer(version: str = APP_VERSION) -> tuple[Path, Path]:
    """Compile the Windows setup installer with Inno Setup and generate SHA256SUMS.txt."""
    if not ISS_SCRIPT.is_file():
        raise FileNotFoundError(f"Missing Inno Setup script: {ISS_SCRIPT}")
    if not EXE_PATH.is_file():
        raise FileNotFoundError(
            f"Missing built executable: {EXE_PATH}. Run build_exe.py first."
        )

    iscc = find_iscc()
    if iscc is None:
        raise FileNotFoundError(
            "Inno Setup compiler (ISCC.exe) not found. Install Inno Setup 6 to build the installer."
        )

    cmd = [str(iscc), f"/DAppVersion={version}", str(ISS_SCRIPT)]
    subprocess.run(cmd, cwd=PROJECT_ROOT, check=True)

    installer_path = DIST_ROOT / f"{APP_NAME}-Setup-v{version}.exe"
    if not installer_path.is_file():
        raise FileNotFoundError(
            f"Expected installer not found after Inno Setup build: {installer_path}"
        )

    sums_path = write_sha256sums([installer_path], SHA256SUMS_PATH)
    size_bytes = installer_path.stat().st_size
    sums_line = sums_path.read_text(encoding="utf-8").strip()
    print(f"Built installer {installer_path} ({size_bytes} bytes)")
    print(f"Generated {sums_path}: {sums_line}")
    return installer_path, sums_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build standalone DownloadBooster.exe")
    parser.add_argument(
        "--shortcuts",
        action="store_true",
        default=False,
        help="Create Desktop and Start Menu shortcuts pointing to the built EXE.",
    )
    parser.add_argument(
        "--installer",
        action="store_true",
        default=False,
        help="Compile the Inno Setup Windows installer and generate dist/SHA256SUMS.txt.",
    )
    args = parser.parse_args(argv)
    build_exe(create_shortcuts=args.shortcuts)
    build_extension_zip(APP_VERSION)
    if args.installer:
        build_installer(APP_VERSION)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

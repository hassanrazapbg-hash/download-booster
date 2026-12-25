# Download Booster

A fast, open-source multi-connection download manager for Windows built with Python, PySide6, and HTTPX, featuring browser capture for Chrome and Edge, crash-safe pause/resume, and SHA-256 verified auto-updates.

- **Current Version:** `1.1.0`
- **Repository:** https://github.com/hassanrazapbg-hash/download-booster

## Overview & Key Features

- **Multi-Connection Segmented Engine:** Accelerates downloads with 16 parallel connections per file by default (configurable up to 32) and supports up to 4 concurrent downloads.
- **Dynamic Segment Splitting:** Automatically splits remaining ranges of slower segments to keep active connections busy until completion.
- **SQLite Pause/Resume & Crash Recovery:** Persists download state and segment progress in SQLite so interrupted downloads resume reliably after pauses or unexpected shutdowns.
- **Bandwidth Throttling:** Control download speed limits to preserve network bandwidth for other apps.
- **Auto-Categorization:** Automatically sorts completed downloads into organized folders by file type/extension.
- **Windows System Tray & Optional Auto-Start:** Runs cleanly in the background from the system tray with an option to launch automatically on Windows startup.
- **Chrome & Edge MV3 Browser Capture:** Includes a Manifest V3 browser extension that intercepts downloads and forwards authenticated cookies and request headers directly to Download Booster.
- **Built-In SHA-256 Verified Auto-Updates:** Checks GitHub Releases for updates, verifies the installer checksum against `SHA256SUMS.txt`, and performs safe upgrades.

## Quick Install (Windows — Recommended)

1. Download `DownloadBooster-Setup-v1.1.0.exe` (and optionally `SHA256SUMS.txt`) from [GitHub Releases](https://github.com/hassanrazapbg-hash/download-booster/releases).
2. *(Optional)* Verify the installer checksum in PowerShell before running:
   ```powershell
   Get-FileHash DownloadBooster-Setup-v1.1.0.exe -Algorithm SHA256
   ```
   Confirm the returned hash matches the entry for `DownloadBooster-Setup-v1.1.0.exe` in `SHA256SUMS.txt`.
3. Run `DownloadBooster-Setup-v1.1.0.exe` and accept the Windows UAC prompt to install Download Booster (with bundled `yt-dlp` and portable `ffmpeg.exe`) to `Program Files\Download Booster`.
4. Launch **Download Booster** from the Start Menu or Desktop shortcut.

## Browser Extension Setup (Chrome & Edge)

1. Locate the bundled `extension/` folder inside your Download Booster installation directory (or in the root of this repository if running from source).
2. Open Chrome and navigate to `chrome://extensions`, or open Edge and navigate to `edge://extensions`.
3. Enable **Developer mode** (top-right toggle in Chrome; left sidebar toggle in Edge).
4. Click **Load unpacked** and select the `extension/` folder.
5. Open **Download Booster**, go to **Settings -> Browser Integration**, and copy the **Auth Token**.
6. Click the **Download Booster** extension icon in your browser toolbar, paste the **Auth Token** into the extension popup, and click **Test Connection** to verify the link.

## Video & YouTube Quality Downloader

- **Floating Browser Button (Unpacked / GitHub Extension Users):** When using the unpacked extension (from `extension/` or `DownloadBooster-Extension-v1.1.0.zip`), a floating **"Download this video"** button appears on supported video pages (such as YouTube and HTML5 `<video>` sites) to send the video straight to Download Booster's quality picker.
- **Desktop Quality Picker (`Add URL -> Fetch Video Qualities`):** In the desktop app, open **Add URL**, paste any YouTube or web video URL, and click **Fetch Video Qualities** to pick the resolution or audio format (`1080p`, `720p`, `MP3 Audio`, etc.). Portable `ffmpeg.exe` and `yt-dlp` are bundled directly in the Windows installer for automatic video+audio merging and MP3 conversion.

## Auto-Updates

- **Startup Checks:** Download Booster automatically checks [GitHub Releases](https://github.com/hassanrazapbg-hash/download-booster/releases) (`hassanrazapbg-hash/download-booster`) for newer versions on startup.
- **Manual Checks:** You can check for updates at any time from **Settings** or from the **System Tray** menu.
- **Verified Silent Upgrades:** When an update is accepted, Download Booster downloads the new Setup EXE and `SHA256SUMS.txt`, verifies the SHA-256 hash before executing anything, and runs a silent Inno Setup upgrade.

## CLI Usage & Running from Source (Developers)

### Prerequisites

- Python **3.11+** (with the Windows `py` launcher)
- Dependencies listed in `requirements.txt`: `httpx`, `PySide6`, `pytest`, `pytest-asyncio`
- *(Optional, for building the installer)* [Inno Setup 6](https://jrsoftware.org/isinfo.php)

### Setup

```powershell
git clone https://github.com/hassanrazapbg-hash/download-booster.git
cd download-booster
py -m pip install -r requirements.txt
```

### Launch the Desktop App

```powershell
py -m src.app
```

### CLI Usage

```powershell
py -m src.cli <url>
```

### Running Tests

```bash
QT_QPA_PLATFORM=offscreen py -m pytest -v
```

In Windows PowerShell:

```powershell
$env:QT_QPA_PLATFORM="offscreen"; py -m pytest -v
```

### Building the EXE & Windows Installer

With Inno Setup 6 installed:

```powershell
py build_exe.py --installer
```

## Publishing Future Releases

1. Bump `APP_VERSION` in `src/version.py`.
2. Run `py build_exe.py --installer` to build the Setup EXE and generate `SHA256SUMS.txt`.
3. Publish a new GitHub Release tagged `v<APP_VERSION>` attaching the Setup EXE and `SHA256SUMS.txt`.

## License

This project is licensed under the MIT License — see the [LICENSE](LICENSE) file for details.

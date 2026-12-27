from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import urlparse

from PySide6.QtCore import QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPolygonF
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStyle,
    QStyleOptionSpinBox,
    QVBoxLayout,
    QWidget,
)

from .. import media_engine
from ..settings import AppSettings, generate_bridge_token
from ..updater import UpdateInfo, download_and_verify_update
from ..version import APP_NAME, APP_VERSION
from .bridge import AsyncDownloadBridge, DownloadSnapshot, SegmentSnapshot


def open_downloaded_file(dest_path: str | Path) -> bool:
    """Open a completed download with the OS default application."""
    path = Path(dest_path)
    if not path.exists():
        return False
    norm = os.path.normpath(str(path))
    if sys.platform == "win32":
        os.startfile(norm)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", norm])
    else:
        subprocess.Popen(["xdg-open", norm])
    return True


def open_containing_folder(dest_path: str | Path) -> bool:
    """Reveal a downloaded file in the OS file manager, falling back to its parent folder."""
    path = Path(dest_path)
    parent = path.parent
    if sys.platform == "win32":
        if path.exists():
            subprocess.Popen(f'explorer /select,"{os.path.normpath(str(path))}"')
            return True
        if parent.exists():
            os.startfile(os.path.normpath(str(parent)))  # type: ignore[attr-defined]
            return True
        return False
    if sys.platform == "darwin":
        if path.exists():
            subprocess.Popen(["open", "-R", str(path)])
            return True
        if parent.exists():
            subprocess.Popen(["open", str(parent)])
            return True
        return False
    if parent.exists():
        subprocess.Popen(["xdg-open", str(parent)])
        return True
    return False


def format_bytes(num_bytes: int | None) -> str:
    if num_bytes is None or num_bytes < 0:
        return "—"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def format_speed(speed_bps: float) -> str:
    if speed_bps <= 0:
        return "—"
    return f"{format_bytes(int(speed_bps))}/s"


def format_eta(eta_seconds: float | None) -> str:
    if eta_seconds is None or eta_seconds < 0:
        return "—"
    total = int(round(eta_seconds))
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"
    if minutes > 0:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def format_timestamp(iso_ts: str) -> str:
    if not iso_ts:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_ts)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso_ts


class _CrispSpinBox(QSpinBox):
    """QSpinBox that paints crisp vector up/down triangles on Windows light theme."""

    def paintEvent(self, event: Any) -> None:
        super().paintEvent(event)
        opt = QStyleOptionSpinBox()
        self.initStyleOption(opt)
        style = self.style()
        up_rect = style.subControlRect(
            QStyle.ComplexControl.CC_SpinBox,
            opt,
            QStyle.SubControl.SC_SpinBoxUp,
            self,
        )
        down_rect = style.subControlRect(
            QStyle.ComplexControl.CC_SpinBox,
            opt,
            QStyle.SubControl.SC_SpinBoxDown,
            self,
        )

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)

        up_enabled = self.isEnabled() and self.value() < self.maximum()
        down_enabled = self.isEnabled() and self.value() > self.minimum()

        if up_rect.isValid():
            painter.setBrush(QColor("#334155") if up_enabled else QColor("#94A3B8"))
            cx = up_rect.center().x() + 0.5
            cy = up_rect.center().y() + 0.5
            painter.drawPolygon(
                QPolygonF([
                    QPointF(cx, cy - 2.5),
                    QPointF(cx + 3.5, cy + 2.0),
                    QPointF(cx - 3.5, cy + 2.0),
                ])
            )

        if down_rect.isValid():
            painter.setBrush(QColor("#334155") if down_enabled else QColor("#94A3B8"))
            cx = down_rect.center().x() + 0.5
            cy = down_rect.center().y() + 0.5
            painter.drawPolygon(
                QPolygonF([
                    QPointF(cx - 3.5, cy - 2.0),
                    QPointF(cx + 3.5, cy - 2.0),
                    QPointF(cx, cy + 2.5),
                ])
            )
        painter.end()


class AddUrlDialog(QDialog):
    """Dialog for adding a new download URL to the queue."""

    _media_probe_succeeded = Signal(str, dict)
    _media_probe_failed = Signal(str, str)

    def __init__(
        self,
        default_dir: str,
        parent: QWidget | None = None,
        *,
        probe_media_fn: Callable[[str], Any] | None = None,
    ) -> None:
        super().__init__(parent)
        self._probe_media_fn = probe_media_fn
        self._probed_url: str | None = None
        self._probed_title: str = ""

        self.setWindowTitle("Add Download URL")
        self.setMinimumWidth(520)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(10)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setSpacing(8)

        url_row = QHBoxLayout()
        url_row.setContentsMargins(0, 0, 0, 0)
        url_row.setSpacing(6)
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://example.com/file.zip or video URL")
        self.url_edit.setClearButtonEnabled(True)
        self.fetch_qualities_button = QPushButton("Fetch Video Qualities")
        self.fetch_qualities_button.clicked.connect(self._on_fetch_qualities)
        url_row.addWidget(self.url_edit, 1)
        url_row.addWidget(self.fetch_qualities_button)
        form.addRow("URL:", url_row)

        self.media_status_label = QLabel("")
        self.media_status_label.setWordWrap(True)
        self.media_status_label.setStyleSheet("color: #475569; font-size: 11px;")
        self.media_status_label.hide()
        form.addRow("", self.media_status_label)

        self.quality_label_widget = QLabel("Video Quality:")
        self.quality_combo = QComboBox()
        self.quality_label_widget.hide()
        self.quality_combo.hide()
        form.addRow(self.quality_label_widget, self.quality_combo)

        self.filename_edit = QLineEdit()
        self.filename_edit.setPlaceholderText("Optional (auto-detected from URL/headers)")
        form.addRow("Filename:", self.filename_edit)

        folder_row = QHBoxLayout()
        folder_row.setContentsMargins(0, 0, 0, 0)
        folder_row.setSpacing(6)
        self.folder_edit = QLineEdit(default_dir)
        self.folder_edit.setCursorPosition(0)
        self.folder_edit.setToolTip(default_dir)
        self.folder_edit.textChanged.connect(self.folder_edit.setToolTip)
        self.browse_button = QPushButton("Browse...")
        self.browse_button.clicked.connect(self._choose_folder)
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(self.browse_button)
        form.addRow("Save Folder:", folder_row)

        self.priority_combo = QComboBox()
        self.priority_combo.addItem("Low", -1)
        self.priority_combo.addItem("Normal", 0)
        self.priority_combo.addItem("High", 1)
        self.priority_combo.addItem("Urgent", 2)
        self.priority_combo.setCurrentIndex(1)
        form.addRow("Priority:", self.priority_combo)

        self.start_now_checkbox = QCheckBox("Start download immediately")
        self.start_now_checkbox.setChecked(True)
        form.addRow("", self.start_now_checkbox)

        layout.addLayout(form)

        self.error_label = QLabel("")
        self.error_label.setStyleSheet("color: #B91C1C; font-weight: 500;")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("Add Download")
            ok_btn.setProperty("accent", True)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._media_probe_succeeded.connect(self._on_media_probe_succeeded)
        self._media_probe_failed.connect(self._on_media_probe_failed)
        self.url_edit.textChanged.connect(self._on_url_changed)
        self.url_edit.setFocus()

    def _is_valid_http_url(self, url: str) -> bool:
        parsed = urlparse(url)
        return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)

    def _on_url_changed(self, text: str) -> None:
        cleaned = text.strip()
        if self._probed_url is not None and cleaned != self._probed_url:
            self._probed_url = None
            self._probed_title = ""
            self.quality_combo.clear()
            self.quality_label_widget.hide()
            self.quality_combo.hide()
            self.media_status_label.clear()
            self.media_status_label.hide()

    def _on_fetch_qualities(self) -> None:
        url = self.url_edit.text().strip()
        if not self._is_valid_http_url(url):
            self.error_label.setText("Enter a valid http:// or https:// download URL.")
            self.error_label.show()
            self.url_edit.setFocus()
            return

        self.error_label.hide()
        self.fetch_qualities_button.setEnabled(False)
        self.fetch_qualities_button.setText("Fetching...")
        self.media_status_label.setStyleSheet("color: #475569; font-size: 11px;")
        self.media_status_label.setText("Fetching video qualities...")
        self.media_status_label.show()

        def _worker() -> None:
            try:
                if self._probe_media_fn is not None:
                    res = self._probe_media_fn(url)
                    if hasattr(res, "result") and callable(res.result):
                        res = res.result(timeout=40.0)
                else:
                    res = media_engine.probe_media(url)
                if not isinstance(res, dict):
                    raise RuntimeError("Invalid media probe response.")
                self._media_probe_succeeded.emit(url, res)
            except TimeoutError:
                self._media_probe_failed.emit(
                    url, "Timed out while fetching video qualities."
                )
            except Exception as exc:
                self._media_probe_failed.emit(url, str(exc) or "Failed to fetch qualities.")

        threading.Thread(target=_worker, daemon=True).start()

    def populate_media_formats(self, result: dict[str, Any]) -> int:
        self.quality_combo.clear()
        title = str(result.get("title") or "").strip()
        self._probed_title = title
        formats = result.get("formats") or []
        added = 0
        for fmt in formats:
            if not isinstance(fmt, dict):
                continue
            selector = str(fmt.get("format_selector") or "").strip()
            if not selector:
                continue
            mode = str(fmt.get("mode") or "video").strip().lower()
            label = str(fmt.get("label") or ("Audio Only (MP3)" if mode == "audio" else "Best Video")).strip()
            size_val = fmt.get("filesize_approx")
            if isinstance(size_val, (int, float)) and size_val > 0:
                display = f"{label} (~{format_bytes(int(size_val))})"
            else:
                display = label
            item_data = {
                "format_selector": selector,
                "mode": mode,
                "quality_label": label,
                "title": title,
                "ext": str(fmt.get("ext") or ""),
                "filesize_approx": size_val,
            }
            self.quality_combo.addItem(display, item_data)
            added += 1
        return added

    def _on_media_probe_succeeded(self, url: str, result: dict[str, Any]) -> None:
        self.fetch_qualities_button.setEnabled(True)
        self.fetch_qualities_button.setText("Fetch Video Qualities")
        if url != self.url_edit.text().strip():
            return

        count = self.populate_media_formats(result)
        if count > 0:
            self._probed_url = url
            self.quality_label_widget.show()
            self.quality_combo.show()
            title = self._probed_title or "Media detected"
            self.media_status_label.setStyleSheet("color: #15803D; font-size: 11px; font-weight: 500;")
            self.media_status_label.setText(
                f"{title} ({count} quality option{'s' if count != 1 else ''})"
            )
            self.media_status_label.show()
        else:
            self._probed_url = None
            self.quality_label_widget.hide()
            self.quality_combo.hide()
            self.media_status_label.setStyleSheet("color: #B91C1C; font-size: 11px; font-weight: 500;")
            self.media_status_label.setText("No downloadable video qualities found.")
            self.media_status_label.show()

    def _on_media_probe_failed(self, url: str, message: str) -> None:
        self.fetch_qualities_button.setEnabled(True)
        self.fetch_qualities_button.setText("Fetch Video Qualities")
        if url != self.url_edit.text().strip():
            return
        self._probed_url = None
        self.quality_label_widget.hide()
        self.quality_combo.hide()
        self.media_status_label.setStyleSheet("color: #B91C1C; font-size: 11px; font-weight: 500;")
        self.media_status_label.setText(message)
        self.media_status_label.show()

    def _choose_folder(self) -> None:
        current = self.folder_edit.text().strip()
        selected = QFileDialog.getExistingDirectory(self, "Select Save Folder", current)
        if selected:
            self.folder_edit.setText(selected)
            self.folder_edit.setCursorPosition(0)

    def _validate_and_accept(self) -> None:
        url = self.url_edit.text().strip()
        if not self._is_valid_http_url(url):
            self.error_label.setText("Enter a valid http:// or https:// download URL.")
            self.error_label.show()
            self.url_edit.setFocus()
            return
        self.error_label.hide()
        self.accept()

    def get_values(self) -> dict[str, Any]:
        filename = self.filename_edit.text().strip() or None
        folder = self.folder_edit.text().strip() or None
        values: dict[str, Any] = {
            "url": self.url_edit.text().strip(),
            "filename": filename,
            "folder": folder,
            "priority": int(self.priority_combo.currentData()),
            "start_now": self.start_now_checkbox.isChecked(),
        }
        if not self.quality_combo.isHidden():
            data = self.quality_combo.currentData()
            if isinstance(data, dict) and data.get("format_selector"):
                chosen_title = Path(filename).stem if filename else str(data.get("title") or "")
                values["media"] = {
                    "format_selector": str(data["format_selector"]),
                    "mode": str(data.get("mode") or "video"),
                    "quality_label": str(data.get("quality_label") or ""),
                    "title": chosen_title,
                }
        return values


class _SegmentRowWidget(QWidget):
    """Compact widget displaying a single segment's range, bar, and status."""

    def __init__(self, index: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(8)

        self.title_label = QLabel(f"#{index}")
        self.title_label.setStyleSheet("color: #334155; font-weight: 600;")
        self.title_label.setMinimumWidth(
            max(36, QFontMetrics(self.title_label.font()).horizontalAdvance("#99") + 8)
        )

        self.range_label = QLabel("")
        self.range_label.setStyleSheet("color: #64748B; font-size: 11px;")
        self.range_label.setMinimumWidth(
            max(
                160,
                QFontMetrics(self.range_label.font()).horizontalAdvance(
                    "999.9 GB – 999.9 GB"
                )
                + 12,
            )
        )

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(14)

        self.status_label = QLabel("")
        self.status_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.status_label.setStyleSheet("color: #334155; font-size: 11px;")
        self.status_label.setMinimumWidth(
            max(
                132,
                QFontMetrics(self.status_label.font()).horizontalAdvance(
                    "100.0%  Downloading"
                )
                + 12,
            )
        )

        layout.addWidget(self.title_label)
        layout.addWidget(self.range_label)
        layout.addWidget(self.progress_bar, 1)
        layout.addWidget(self.status_label)

    def update_segment(self, index: int, segment: SegmentSnapshot) -> None:
        self.title_label.setText(f"#{index}")
        self.range_label.setText(
            f"{format_bytes(segment.start_byte)} – {format_bytes(segment.end_byte)}"
        )
        self.progress_bar.setValue(int(round(segment.percent * 10)))
        self.status_label.setText(f"{segment.percent:5.1f}%  {segment.status.capitalize()}")


def _parse_media_options(raw_json: str | None) -> dict[str, Any] | None:
    if not raw_json or not isinstance(raw_json, str):
        return None
    try:
        data = json.loads(raw_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not data.get("is_media"):
        return None
    return data


def _describe_media_stage(
    opts: dict[str, Any],
    snapshot_status: str,
    segment_count: int = 0,
) -> tuple[str, str]:
    stage = str(opts.get("stage") or snapshot_status or "").strip().lower()
    mode = str(opts.get("mode") or "video").strip().lower()
    role = str(opts.get("active_stream_role") or ("audio" if mode == "audio" else "video")).strip().lower()

    if stage == "resolving":
        return "Resolving streams...", "Resolving media stream URLs..."
    if stage == "downloading":
        conns = segment_count if segment_count > 0 else (8 if role == "audio" else 16)
        noun = "connection" if conns == 1 else "connections"
        return f"Downloading {role} ({conns} {noun})", f"Downloading {role} stream..."
    if stage == "merging":
        return "Merging with FFmpeg...", "Merging streams with FFmpeg..."
    if stage == "fallback":
        return (
            "Downloading stream (HLS/m3u8 fallback)...",
            "Downloading via HLS/m3u8 fallback (no byte-range segments).",
        )
    if stage == "paused":
        return "Paused", "Media download paused."
    if stage == "completed":
        return "Completed", "Media download completed."
    if stage == "failed":
        return "Failed", "Media download failed."
    label = snapshot_status.capitalize() if snapshot_status else "Queued"
    return label, "Waiting to start media download..."


class DetailsDialog(QDialog):
    """Live download inspector with overall and per-segment progress bars."""

    def __init__(
        self,
        bridge: AsyncDownloadBridge,
        snapshot: DownloadSnapshot,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self.download_id = snapshot.id
        self._snapshot = snapshot
        self._segment_widgets: list[_SegmentRowWidget] = []
        self._current_segments: list[SegmentSnapshot] = []
        self._signals_connected = False

        self.setWindowTitle(f"Download Details — {snapshot.filename}")
        self.setMinimumSize(600, 420)
        self.resize(640, 460)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(10)

        info_box = QGroupBox("Summary")
        self.info_form = QFormLayout(info_box)
        self.info_form.setLabelAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.info_form.setSpacing(5)

        self.filename_label = QLabel()
        self.filename_label.setStyleSheet("font-weight: 600; color: #0F172A;")
        self.filename_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.url_label = QLabel()
        self.url_label.setWordWrap(True)
        self.url_label.setStyleSheet("color: #334155;")
        self.url_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.dest_label = QLabel()
        self.dest_label.setWordWrap(True)
        self.dest_label.setStyleSheet("color: #334155;")
        self.dest_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        self.status_label = QLabel()
        self.size_label = QLabel()
        self.speed_label = QLabel()
        self.eta_label = QLabel()

        metrics_row = QHBoxLayout()
        metrics_row.setContentsMargins(0, 0, 0, 0)
        metrics_row.setSpacing(16)
        metrics_row.addWidget(self.status_label)
        metrics_row.addWidget(self.size_label)
        metrics_row.addWidget(self.speed_label)
        metrics_row.addWidget(self.eta_label)
        metrics_row.addStretch(1)

        self.info_form.addRow("File:", self.filename_label)
        self.info_form.addRow("URL:", self.url_label)
        self.info_form.addRow("Save To:", self.dest_label)
        self.info_form.addRow("Metrics:", metrics_row)

        self.media_label = QLabel("")
        self.media_label.setWordWrap(True)
        self.media_label.setStyleSheet("color: #1D4ED8; font-weight: 500;")
        self.media_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.info_form.addRow("Media:", self.media_label)
        self.info_form.setRowVisible(self.media_label, False)

        self.overall_progress = QProgressBar()
        self.overall_progress.setRange(0, 1000)
        self.overall_progress.setFixedHeight(20)
        self.info_form.addRow("Progress:", self.overall_progress)

        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #B91C1C; font-weight: 500;")
        self.info_form.addRow("Error:", self.error_label)
        self.info_form.setRowVisible(self.error_label, False)

        layout.addWidget(info_box)

        segments_box = QGroupBox("Segments")
        segments_outer = QVBoxLayout(segments_box)
        segments_outer.setContentsMargins(8, 8, 8, 8)

        self.empty_segments_label = QLabel("No segment data recorded yet.")
        self.empty_segments_label.setStyleSheet("color: #64748B;")
        segments_outer.addWidget(self.empty_segments_label)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QScrollArea.Shape.NoFrame)
        self.segments_container = QWidget()
        self.segments_layout = QVBoxLayout(self.segments_container)
        self.segments_layout.setContentsMargins(0, 0, 0, 0)
        self.segments_layout.setSpacing(4)
        self.segments_layout.addStretch(1)
        self.scroll_area.setWidget(self.segments_container)
        segments_outer.addWidget(self.scroll_area, 1)

        layout.addWidget(segments_box, 1)

        footer = QHBoxLayout()
        self.toggle_button = QPushButton("Pause")
        self.toggle_button.setMinimumWidth(96)
        self.toggle_button.clicked.connect(self._on_toggle_clicked)
        self.open_file_button = QPushButton("Open File")
        self.open_file_button.clicked.connect(self._on_open_file_clicked)
        self.open_folder_button = QPushButton("Open Folder")
        self.open_folder_button.clicked.connect(self._on_open_folder_clicked)
        self.copy_url_button = QPushButton("Copy URL")
        self.copy_url_button.clicked.connect(self._on_copy_url_clicked)
        self.close_button = QPushButton("Close")
        self.close_button.setMinimumWidth(84)
        self.close_button.clicked.connect(self.close)
        footer.addWidget(self.toggle_button)
        footer.addWidget(self.open_file_button)
        footer.addWidget(self.open_folder_button)
        footer.addWidget(self.copy_url_button)
        footer.addStretch(1)
        footer.addWidget(self.close_button)
        layout.addLayout(footer)

        self.apply_snapshot(snapshot)
        self._connect_signals()
        if self.bridge.is_running:
            self.bridge.request_segments(self.download_id)

    def _connect_signals(self) -> None:
        if self._signals_connected:
            return
        self.bridge.download_progress.connect(self._on_progress)
        self.bridge.download_updated.connect(self._on_updated)
        self.bridge.segments_updated.connect(self._on_segments)
        self.bridge.download_removed.connect(self._on_removed)
        self._signals_connected = True

    def _disconnect_signals(self) -> None:
        if not self._signals_connected:
            return
        for sig, slot in (
            (self.bridge.download_progress, self._on_progress),
            (self.bridge.download_updated, self._on_updated),
            (self.bridge.segments_updated, self._on_segments),
            (self.bridge.download_removed, self._on_removed),
        ):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._signals_connected = False

    def _update_media_display(self) -> None:
        opts = _parse_media_options(getattr(self._snapshot, "media_options_json", None))
        if opts is None:
            self.info_form.setRowVisible(self.media_label, False)
            self.empty_segments_label.setText("No segment data recorded yet.")
            return
        quality = str(opts.get("quality_label") or "").strip()
        mode = str(opts.get("mode") or "video").strip().lower()
        mode_label = "Audio" if mode == "audio" else "Video"
        stage_text, empty_text = _describe_media_stage(
            opts,
            self._snapshot.status,
            len(self._current_segments),
        )
        parts = [p for p in (quality, mode_label, stage_text) if p]
        self.media_label.setText(" • ".join(parts))
        self.info_form.setRowVisible(self.media_label, True)
        self.empty_segments_label.setText(empty_text)

    def apply_snapshot(self, snapshot: DownloadSnapshot) -> None:
        self._snapshot = snapshot
        self.setWindowTitle(f"Download Details — {snapshot.filename}")
        self.filename_label.setText(snapshot.filename)
        self.url_label.setText(snapshot.url)
        self.dest_label.setText(snapshot.dest_path)

        status_text = snapshot.status.capitalize()
        status_color = {
            "completed": "#15803D",
            "failed": "#B91C1C",
            "paused": "#B45309",
            "downloading": "#1D6FD8",
        }.get(snapshot.status, "#334155")
        self.status_label.setText(f"Status: {status_text}")
        self.status_label.setStyleSheet(f"color: {status_color}; font-weight: 600;")

        downloaded = format_bytes(snapshot.downloaded_bytes)
        total = format_bytes(snapshot.total_size)
        self.size_label.setText(f"Size: {downloaded} / {total}")
        self.speed_label.setText(f"Speed: {format_speed(snapshot.speed_bps)}")
        self.eta_label.setText(f"ETA: {format_eta(snapshot.eta_seconds)}")

        pct = snapshot.percent
        if pct is None:
            self.overall_progress.setRange(0, 0)
            self.overall_progress.setFormat("Downloading...")
        else:
            self.overall_progress.setRange(0, 1000)
            self.overall_progress.setValue(int(round(max(0.0, min(100.0, pct)) * 10)))
            self.overall_progress.setFormat(f"{pct:.1f}%")

        has_error = bool(snapshot.error_message)
        if has_error:
            self.error_label.setText(snapshot.error_message)
        self.info_form.setRowVisible(self.error_label, has_error)

        is_completed = snapshot.status == "completed"
        self.open_file_button.setEnabled(is_completed)
        self.open_folder_button.setEnabled(is_completed)

        if snapshot.status in {"downloading", "queued"}:
            self.toggle_button.setText("Pause")
            self.toggle_button.setEnabled(True)
        elif snapshot.status in {"paused", "failed"}:
            self.toggle_button.setText("Resume")
            self.toggle_button.setEnabled(True)
        else:
            self.toggle_button.setText("Completed")
            self.toggle_button.setEnabled(False)

        self._update_media_display()

    def apply_segments(self, segments: list[SegmentSnapshot]) -> None:
        self._current_segments = list(segments)
        self._update_media_display()
        if not segments:
            self.empty_segments_label.show()
            for widget in self._segment_widgets:
                widget.hide()
            return

        self.empty_segments_label.hide()
        while len(self._segment_widgets) < len(segments):
            row = _SegmentRowWidget(len(self._segment_widgets) + 1)
            self.segments_layout.insertWidget(len(self._segment_widgets), row)
            self._segment_widgets.append(row)

        for idx, segment in enumerate(segments):
            widget = self._segment_widgets[idx]
            widget.update_segment(idx + 1, segment)
            widget.show()

        for idx in range(len(segments), len(self._segment_widgets)):
            self._segment_widgets[idx].hide()

    def _on_progress(self, download_id: str, snapshot: DownloadSnapshot) -> None:
        if download_id == self.download_id:
            self.apply_snapshot(snapshot)

    def _on_updated(self, snapshot: DownloadSnapshot) -> None:
        if snapshot.id == self.download_id:
            self.apply_snapshot(snapshot)

    def _on_segments(self, download_id: str, segments: list[SegmentSnapshot]) -> None:
        if download_id == self.download_id:
            self.apply_segments(segments)

    def _on_removed(self, download_id: str) -> None:
        if download_id == self.download_id:
            self.close()

    def _on_toggle_clicked(self) -> None:
        if not self.bridge.is_running:
            return
        if self._snapshot.status in {"downloading", "queued"}:
            self.bridge.pause(self.download_id)
        elif self._snapshot.status in {"paused", "failed"}:
            self.bridge.resume(self.download_id)

    def _on_open_file_clicked(self) -> None:
        if self._snapshot.status != "completed":
            return
        if not open_downloaded_file(self._snapshot.dest_path):
            self.error_label.setText(f"File not found: {self._snapshot.dest_path}")
            self.info_form.setRowVisible(self.error_label, True)

    def _on_open_folder_clicked(self) -> None:
        if self._snapshot.status != "completed":
            return
        if not open_containing_folder(self._snapshot.dest_path):
            self.error_label.setText(
                f"Folder not found: {Path(self._snapshot.dest_path).parent}"
            )
            self.info_form.setRowVisible(self.error_label, True)

    def _on_copy_url_clicked(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._snapshot.url)
        self.copy_url_button.setText("Copied!")
        QTimer.singleShot(1500, self._reset_copy_url_button)

    def _reset_copy_url_button(self) -> None:
        try:
            self.copy_url_button.setText("Copy URL")
        except RuntimeError:
            pass

    def closeEvent(self, event: Any) -> None:
        self._disconnect_signals()
        super().closeEvent(event)


DownloadDetailsDialog = DetailsDialog


class UpdateDialog(QDialog):
    """Dialog showing an available update, release notes, and live download progress."""

    _download_progress = Signal(int, object)
    _download_status = Signal(str)
    _download_finished = Signal(str)
    _download_failed = Signal(str)

    def __init__(
        self,
        update_info: UpdateInfo,
        *,
        current_version: str = APP_VERSION,
        downloader: Callable[..., Path] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.update_info = update_info
        self.current_version = current_version.strip().lstrip("vV")
        self._downloader = downloader or download_and_verify_update
        self._downloading = False
        self.skipped_version = False
        self.downloaded_installer_path: Path | None = None

        self.setWindowTitle(f"Update Available — {APP_NAME}")
        self.setMinimumSize(500, 360)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(10)

        header = QLabel(f"A new version of {APP_NAME} is available!")
        header.setStyleSheet("font-size: 11pt; font-weight: 700; color: #0F172A;")
        layout.addWidget(header)

        version_row = QLabel(
            f"Current version: v{self.current_version}  →  New version: v{update_info.version}"
        )
        version_row.setStyleSheet("color: #1D6FD8; font-weight: 600;")
        layout.addWidget(version_row)

        notes_label = QLabel("Release Notes:")
        notes_label.setStyleSheet("font-weight: 600; color: #334155;")
        layout.addWidget(notes_label)

        self.release_notes_edit = QPlainTextEdit()
        self.release_notes_edit.setReadOnly(True)
        self.release_notes_edit.setPlainText(
            update_info.release_notes or "No release notes provided."
        )
        self.release_notes_edit.setMinimumHeight(150)
        layout.addWidget(self.release_notes_edit, 1)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(18)
        self.progress_bar.hide()
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #334155; font-size: 8.5pt;")
        self.status_label.hide()
        layout.addWidget(self.status_label)

        buttons_row = QHBoxLayout()
        buttons_row.setSpacing(8)
        self.skip_button = QPushButton("Skip This Version")
        self.skip_button.clicked.connect(self._on_skip_clicked)
        self.later_button = QPushButton("Later")
        self.later_button.clicked.connect(self.reject)
        self.install_button = QPushButton("Download && Install")
        self.install_button.setProperty("accent", True)
        self.install_button.setDefault(True)
        self.install_button.clicked.connect(self._on_install_clicked)

        buttons_row.addWidget(self.skip_button)
        buttons_row.addStretch(1)
        buttons_row.addWidget(self.later_button)
        buttons_row.addWidget(self.install_button)
        layout.addLayout(buttons_row)

        self._download_progress.connect(self._on_download_progress)
        self._download_status.connect(self._on_download_status)
        self._download_finished.connect(self._on_download_finished)
        self._download_failed.connect(self._on_download_failed)

    def _set_busy(self, busy: bool) -> None:
        self._downloading = busy
        self.install_button.setEnabled(not busy)
        self.skip_button.setEnabled(not busy)
        self.later_button.setEnabled(not busy)

    def _on_skip_clicked(self) -> None:
        if self._downloading:
            return
        self.skipped_version = True
        self.reject()

    def _on_install_clicked(self) -> None:
        if self._downloading:
            return
        self._set_busy(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.show()
        self.status_label.setStyleSheet("color: #334155; font-size: 8.5pt;")
        self.status_label.setText(f"Downloading {self.update_info.installer_name}...")
        self.status_label.show()

        def _worker() -> None:
            try:
                path = self._downloader(
                    self.update_info,
                    progress_callback=lambda done, total: self._safe_emit(
                        self._download_progress, done, total
                    ),
                    status_callback=lambda msg: self._safe_emit(
                        self._download_status, msg
                    ),
                )
            except Exception as exc:
                self._safe_emit(self._download_failed, str(exc))
                return
            self._safe_emit(self._download_finished, str(path))

        threading.Thread(
            target=_worker,
            name="download-booster-update-download",
            daemon=True,
        ).start()

    @staticmethod
    def _safe_emit(signal: Signal, *args: Any) -> None:
        try:
            signal.emit(*args)
        except RuntimeError:
            pass

    def _on_download_progress(self, downloaded: int, total: object) -> None:
        if isinstance(total, int) and total > 0:
            self.progress_bar.setRange(0, 100)
            percent = int(min(100, round((downloaded / total) * 100)))
            self.progress_bar.setValue(percent)
            self.status_label.setText(
                f"Downloading {self.update_info.installer_name}... "
                f"{format_bytes(downloaded)} / {format_bytes(total)}"
            )
        else:
            self.progress_bar.setRange(0, 0)
            self.status_label.setText(
                f"Downloading {self.update_info.installer_name}... "
                f"{format_bytes(downloaded)}"
            )

    def _on_download_status(self, message: str) -> None:
        self.status_label.setStyleSheet("color: #334155; font-size: 8.5pt;")
        self.status_label.setText(message)
        if "verifying" in message.lower():
            self.progress_bar.setRange(0, 0)

    def _on_download_finished(self, installer_path: str) -> None:
        self._set_busy(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.status_label.setStyleSheet("color: #15803D; font-size: 8.5pt;")
        self.status_label.setText("Verified! Launching installer...")
        self.downloaded_installer_path = Path(installer_path)
        self.accept()

    def _on_download_failed(self, error_message: str) -> None:
        self._set_busy(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.status_label.setStyleSheet("color: #B91C1C; font-weight: 500; font-size: 8.5pt;")
        self.status_label.setText(f"Update failed: {error_message}")


class SettingsDialog(QDialog):
    """Application settings dialog persisted via SettingsManager."""

    check_updates_requested = Signal()

    def __init__(
        self,
        settings: AppSettings,
        parent: QWidget | None = None,
        *,
        on_check_updates: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(560)
        self.setModal(True)
        self._db_path = settings.db_path
        self._skipped_update_version = settings.skipped_update_version
        self._on_check_updates_cb = on_check_updates

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setSpacing(10)

        folder_row = QHBoxLayout()
        folder_row.setContentsMargins(0, 0, 0, 0)
        folder_row.setSpacing(6)
        self.download_dir_edit = QLineEdit(settings.download_dir)
        self.download_dir_edit.setCursorPosition(0)
        self.download_dir_edit.setToolTip(settings.download_dir)
        self.download_dir_edit.textChanged.connect(self.download_dir_edit.setToolTip)
        self.browse_button = QPushButton("Browse...")
        self.browse_button.clicked.connect(self._choose_folder)
        folder_row.addWidget(self.download_dir_edit, 1)
        folder_row.addWidget(self.browse_button)
        form.addRow("Default Save Folder:", folder_row)

        self.max_connections_spin = _CrispSpinBox()
        self.max_connections_spin.setRange(1, 32)
        self.max_connections_spin.setValue(settings.max_connections)
        form.addRow("Max Connections / File:", self.max_connections_spin)

        self.max_concurrent_spin = _CrispSpinBox()
        self.max_concurrent_spin.setRange(1, 10)
        self.max_concurrent_spin.setValue(settings.max_concurrent)
        form.addRow("Max Concurrent Downloads:", self.max_concurrent_spin)

        self.speed_limit_spin = _CrispSpinBox()
        self.speed_limit_spin.setRange(0, 1_000_000)
        self.speed_limit_spin.setSingleStep(128)
        self.speed_limit_spin.setSpecialValueText("Unlimited (0)")
        self.speed_limit_spin.setSuffix(" KB/s")
        self.speed_limit_spin.setValue(settings.global_speed_limit_kbps)
        form.addRow("Global Speed Limit:", self.speed_limit_spin)

        layout.addLayout(form)

        bridge_box = QGroupBox("Browser Integration")
        self.bridge_form = QFormLayout(bridge_box)
        self.bridge_form.setLabelAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.bridge_form.setSpacing(8)

        self.bridge_enabled_checkbox = QCheckBox(
            "Enable localhost browser extension bridge"
        )
        self.bridge_enabled_checkbox.setChecked(settings.bridge_enabled)
        self.bridge_form.addRow("Bridge:", self.bridge_enabled_checkbox)

        self.bridge_port_spin = _CrispSpinBox()
        self.bridge_port_spin.setRange(1, 65535)
        self.bridge_port_spin.setValue(settings.bridge_port)
        self.bridge_form.addRow("Port:", self.bridge_port_spin)

        token_row = QHBoxLayout()
        token_row.setContentsMargins(0, 0, 0, 0)
        token_row.setSpacing(6)
        self.bridge_token_edit = QLineEdit(settings.bridge_token)
        self.bridge_token_edit.setReadOnly(True)
        self.bridge_token_edit.setCursorPosition(0)
        self.bridge_token_edit.setToolTip(settings.bridge_token)
        self.bridge_token_edit.textChanged.connect(self.bridge_token_edit.setToolTip)
        self.copy_token_button = QPushButton("Copy Token")
        self.copy_token_button.clicked.connect(self._copy_bridge_token)
        self.regenerate_token_button = QPushButton("Regenerate")
        self.regenerate_token_button.clicked.connect(self._regenerate_bridge_token)
        token_row.addWidget(self.bridge_token_edit, 1)
        token_row.addWidget(self.copy_token_button)
        token_row.addWidget(self.regenerate_token_button)
        self.bridge_form.addRow("Auth Token:", token_row)

        self.token_feedback_label = QLabel("")
        self.token_feedback_label.setStyleSheet("color: #15803D; font-size: 11px;")
        self.token_feedback_label.setWordWrap(True)
        self.bridge_form.addRow("", self.token_feedback_label)
        self.bridge_form.setRowVisible(self.token_feedback_label, False)

        layout.addWidget(bridge_box)

        self.windows_box = QGroupBox("Windows && System Tray")
        windows_layout = QVBoxLayout(self.windows_box)
        windows_layout.setContentsMargins(10, 8, 10, 8)
        windows_layout.setSpacing(6)

        self.start_with_windows_checkbox = QCheckBox(
            "Start Download Booster with Windows"
        )
        self.start_with_windows_checkbox.setChecked(settings.start_with_windows)
        windows_layout.addWidget(self.start_with_windows_checkbox)

        self.start_minimized_checkbox = QCheckBox(
            "Start minimized in system tray"
        )
        self.start_minimized_checkbox.setChecked(settings.start_minimized)
        windows_layout.addWidget(self.start_minimized_checkbox)

        self.minimize_to_tray_checkbox = QCheckBox(
            "Minimize to system tray on close"
        )
        self.minimize_to_tray_checkbox.setChecked(settings.minimize_to_tray)
        windows_layout.addWidget(self.minimize_to_tray_checkbox)

        layout.addWidget(self.windows_box)

        self.updates_box = QGroupBox("Updates")
        updates_layout = QVBoxLayout(self.updates_box)
        updates_layout.setContentsMargins(10, 8, 10, 8)
        updates_layout.setSpacing(8)

        self.auto_check_updates_checkbox = QCheckBox(
            "Automatically check for updates on startup"
        )
        self.auto_check_updates_checkbox.setChecked(settings.auto_check_updates)
        updates_layout.addWidget(self.auto_check_updates_checkbox)

        version_row = QHBoxLayout()
        version_row.setContentsMargins(0, 0, 0, 0)
        version_row.setSpacing(8)
        self.version_label = QLabel(f"Current version: v{APP_VERSION}")
        self.version_label.setStyleSheet("color: #475569; font-weight: 500;")
        self.check_updates_button = QPushButton("Check for Updates")
        self.check_updates_button.clicked.connect(self._on_check_updates_clicked)
        version_row.addWidget(self.version_label)
        version_row.addStretch(1)
        version_row.addWidget(self.check_updates_button)
        updates_layout.addLayout(version_row)

        layout.addWidget(self.updates_box)

        self.bridge_enabled_checkbox.toggled.connect(self._sync_bridge_controls)
        self._sync_bridge_controls(settings.bridge_enabled)

        self.start_with_windows_checkbox.toggled.connect(self._sync_windows_controls)
        self._sync_windows_controls(settings.start_with_windows)

        self.error_label = QLabel("")
        self.error_label.setStyleSheet("color: #B91C1C; font-weight: 500;")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        save_btn = buttons.button(QDialogButtonBox.StandardButton.Save)
        if save_btn is not None:
            save_btn.setProperty("accent", True)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_check_updates_clicked(self) -> None:
        self.check_updates_requested.emit()
        if self._on_check_updates_cb is not None:
            self._on_check_updates_cb()

    def _sync_bridge_controls(self, enabled: bool) -> None:
        self.bridge_port_spin.setEnabled(enabled)
        self.bridge_token_edit.setEnabled(enabled)
        self.copy_token_button.setEnabled(enabled)
        self.regenerate_token_button.setEnabled(enabled)

    def _sync_windows_controls(self, enabled: bool) -> None:
        self.start_minimized_checkbox.setEnabled(enabled)

    def _validate_and_accept(self) -> None:
        if not self.download_dir_edit.text().strip():
            self.error_label.setText("Default Save Folder cannot be empty.")
            self.error_label.show()
            self.download_dir_edit.setFocus()
            return
        self.error_label.hide()
        self.accept()

    def _copy_bridge_token(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.bridge_token_edit.text().strip())
        self.copy_token_button.setText("Copied!")
        QTimer.singleShot(1500, self._reset_copy_token_button)

    def _reset_copy_token_button(self) -> None:
        try:
            self.copy_token_button.setText("Copy Token")
        except RuntimeError:
            pass

    def _regenerate_bridge_token(self) -> None:
        answer = QMessageBox.question(
            self,
            "Regenerate Auth Token",
            "Regenerating the auth token will disconnect the browser extension "
            "until you save Settings and paste the new token into the extension popup.\n\n"
            "Generate a new token?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.bridge_token_edit.setText(generate_bridge_token())
        self.bridge_token_edit.setCursorPosition(0)
        self.token_feedback_label.setText(
            "New token generated — save Settings and copy it into the browser extension."
        )
        self.bridge_form.setRowVisible(self.token_feedback_label, True)

    def _choose_folder(self) -> None:
        current = self.download_dir_edit.text().strip()
        selected = QFileDialog.getExistingDirectory(
            self,
            "Select Default Download Folder",
            current,
        )
        if selected:
            self.download_dir_edit.setText(selected)
            self.download_dir_edit.setCursorPosition(0)

    def get_settings(self) -> AppSettings:
        return AppSettings(
            download_dir=self.download_dir_edit.text().strip(),
            max_connections=self.max_connections_spin.value(),
            max_concurrent=self.max_concurrent_spin.value(),
            global_speed_limit_kbps=self.speed_limit_spin.value(),
            db_path=self._db_path,
            bridge_enabled=self.bridge_enabled_checkbox.isChecked(),
            bridge_port=self.bridge_port_spin.value(),
            bridge_token=self.bridge_token_edit.text().strip(),
            start_with_windows=self.start_with_windows_checkbox.isChecked(),
            start_minimized=self.start_minimized_checkbox.isChecked(),
            minimize_to_tray=self.minimize_to_tray_checkbox.isChecked(),
            auto_check_updates=self.auto_check_updates_checkbox.isChecked(),
            skipped_update_version=self._skipped_update_version,
        )

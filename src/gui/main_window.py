from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
import sys
import threading
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QPoint,
    QRect,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QIcon,
    QKeySequence,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
    QPolygon,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QSystemTrayIcon,
    QTableView,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from ..categorizer import CATEGORIES
from ..media_engine import warm_media_engine
from ..settings import AppSettings, SettingsManager
from ..updater import UpdateInfo, check_for_updates, launch_installer
from ..version import APP_VERSION
from ..windows_integration import set_auto_start
from .bridge import AsyncDownloadBridge, DownloadSnapshot, SegmentSnapshot
from .dialogs import (
    AddUrlDialog,
    DetailsDialog,
    SettingsDialog,
    UpdateDialog,
    format_bytes,
    format_eta,
    format_speed,
    format_timestamp,
    open_containing_folder,
    open_downloaded_file,
)

COLUMNS: tuple[str, ...] = (
    "Filename",
    "Size",
    "Status",
    "Progress %",
    "Speed",
    "ETA",
    "Category",
    "Date Added",
)

STATUS_FILTERS: tuple[tuple[str, str | None], ...] = (
    ("All", None),
    ("Downloading", "downloading"),
    ("Queued", "queued"),
    ("Paused", "paused"),
    ("Completed", "completed"),
    ("Failed", "failed"),
)

_SNAPSHOT_ROLE = Qt.ItemDataRole.UserRole + 1
_PERCENT_ROLE = Qt.ItemDataRole.UserRole + 2
_STATUS_ROLE = Qt.ItemDataRole.UserRole + 3
_CATEGORY_ROLE = Qt.ItemDataRole.UserRole + 4

APP_STYLESHEET = """
QWidget {
    background-color: #FFFFFF;
    color: #1A202C;
    font-family: "Segoe UI", "Arial", sans-serif;
    font-size: 9pt;
}
QMainWindow {
    background-color: #FFFFFF;
}
QToolBar {
    background-color: #F4F6F9;
    border: none;
    border-bottom: 1px solid #DCE1E8;
    padding: 4px 6px;
    spacing: 4px;
}
QToolBar QToolButton {
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 3px;
    color: #1A202C;
    padding: 4px 9px;
    font-weight: 500;
}
QToolBar QToolButton:hover {
    background-color: #E6ECF5;
    border-color: #C8D3E1;
}
QToolBar QToolButton:pressed {
    background-color: #D8E3F2;
    border-color: #B4C5DC;
}
QToolBar QToolButton:disabled {
    color: #94A3B8;
}
QFrame#sidebar {
    background-color: #F4F6F9;
    border-right: 1px solid #DCE1E8;
}
QFrame#sidebar QLabel#sectionHeader {
    background-color: transparent;
    color: #4A5568;
    font-size: 7.5pt;
    font-weight: 700;
    padding: 10px 10px 4px 10px;
}
QFrame#sidebar QListWidget {
    background-color: transparent;
    border: none;
    outline: none;
    padding: 0px 4px;
}
QFrame#sidebar QListWidget::item {
    padding: 5px 10px;
    border-radius: 3px;
    color: #1A202C;
    margin: 1px 0px;
}
QFrame#sidebar QListWidget::item:hover {
    background-color: #E6ECF5;
}
QFrame#sidebar QListWidget::item:selected {
    background-color: #1D6FD8;
    color: #FFFFFF;
    font-weight: 600;
}
QTableView {
    background-color: #FFFFFF;
    alternate-background-color: #F8FAFC;
    border: none;
    gridline-color: #E8EDF3;
    selection-background-color: #EBF3FD;
    selection-color: #0F172A;
    outline: none;
}
QTableView::item {
    padding: 2px 6px;
}
QTableView::item:selected {
    background-color: #EBF3FD;
    color: #0F172A;
}
QHeaderView::section {
    background-color: #F4F6F9;
    color: #334155;
    border: none;
    border-bottom: 1px solid #DCE1E8;
    border-right: 1px solid #E5E9F0;
    padding: 5px 8px;
    font-weight: 600;
    font-size: 8.5pt;
}
QStatusBar {
    background-color: #F4F6F9;
    border-top: 1px solid #DCE1E8;
    color: #334155;
    font-size: 8.5pt;
}
QStatusBar::item {
    border: none;
}
QLineEdit, QComboBox, QSpinBox {
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 3px;
    padding: 4px 6px;
    color: #1A202C;
}
QSpinBox {
    padding-right: 22px;
}
QSpinBox::up-button {
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 20px;
    background-color: #F8FAFC;
    border-left: 1px solid #CBD5E1;
    border-bottom: 1px solid #E2E8F0;
    border-top-right-radius: 3px;
}
QSpinBox::down-button {
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 20px;
    background-color: #F8FAFC;
    border-left: 1px solid #CBD5E1;
    border-bottom-right-radius: 3px;
}
QSpinBox::up-button:hover, QSpinBox::down-button:hover {
    background-color: #E6ECF5;
}
QSpinBox::up-button:pressed, QSpinBox::down-button:pressed {
    background-color: #D8E3F2;
}
QSpinBox::up-arrow, QSpinBox::down-arrow {
    image: none;
    width: 0px;
    height: 0px;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {
    border-color: #1D6FD8;
}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled {
    background-color: #F1F5F9;
    color: #94A3B8;
    border-color: #E2E8F0;
}
QSpinBox::up-button:disabled, QSpinBox::down-button:disabled {
    background-color: #F1F5F9;
    border-color: #E2E8F0;
}
QCheckBox:disabled {
    color: #94A3B8;
}
QPushButton {
    background-color: #F8FAFC;
    border: 1px solid #CBD5E1;
    border-radius: 3px;
    padding: 5px 12px;
    color: #1A202C;
    font-weight: 500;
}
QPushButton:hover {
    background-color: #EEF2F7;
    border-color: #94A3B8;
}
QPushButton:pressed {
    background-color: #E2E8F0;
}
QPushButton:disabled {
    color: #94A3B8;
    background-color: #F8FAFC;
    border-color: #E2E8F0;
}
QPushButton[accent="true"] {
    background-color: #1D6FD8;
    border-color: #175CB5;
    color: #FFFFFF;
    font-weight: 600;
}
QPushButton[accent="true"]:hover {
    background-color: #1862C0;
}
QGroupBox {
    border: 1px solid #DCE1E8;
    border-radius: 4px;
    margin-top: 8px;
    padding-top: 10px;
    font-weight: 600;
    color: #1E293B;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0px 4px;
}
QProgressBar {
    background-color: #E9EEF5;
    border: 1px solid #CBD5E1;
    border-radius: 2px;
    text-align: center;
    color: #0F172A;
    font-size: 8pt;
}
QProgressBar::chunk {
    background-color: #1D6FD8;
    border-radius: 1px;
}
QMenu {
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    padding: 3px;
}
QMenu::item {
    padding: 5px 20px 5px 10px;
    border-radius: 2px;
}
QMenu::item:selected {
    background-color: #EBF3FD;
    color: #0F172A;
}
"""


def _build_light_palette() -> QPalette:
    palette = QPalette()
    white = QColor("#FFFFFF")
    surface = QColor("#F4F6F9")
    text = QColor("#1A202C")
    muted = QColor("#64748B")
    accent = QColor("#1D6FD8")
    highlight = QColor("#EBF3FD")

    palette.setColor(QPalette.ColorRole.Window, white)
    palette.setColor(QPalette.ColorRole.WindowText, text)
    palette.setColor(QPalette.ColorRole.Base, white)
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#F8FAFC"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, white)
    palette.setColor(QPalette.ColorRole.ToolTipText, text)
    palette.setColor(QPalette.ColorRole.Text, text)
    palette.setColor(QPalette.ColorRole.Button, surface)
    palette.setColor(QPalette.ColorRole.ButtonText, text)
    palette.setColor(QPalette.ColorRole.BrightText, white)
    palette.setColor(QPalette.ColorRole.Link, accent)
    palette.setColor(QPalette.ColorRole.Highlight, highlight)
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#0F172A"))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, muted)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, muted)
    return palette


class DownloadTableModel(QAbstractTableModel):
    """Compact table model backed by DownloadSnapshot items."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[DownloadSnapshot] = []
        self._row_by_id: dict[str, int] = {}

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(COLUMNS)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            if 0 <= section < len(COLUMNS):
                return COLUMNS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        snap = self._items[index.row()]
        col = index.column()

        if role == _SNAPSHOT_ROLE:
            return snap
        if role == _PERCENT_ROLE:
            return snap.percent
        if role == _STATUS_ROLE:
            return snap.status
        if role == _CATEGORY_ROLE:
            return snap.category

        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return snap.filename
            if col == 1:
                return format_bytes(snap.total_size)
            if col == 2:
                return snap.status.capitalize()
            if col == 3:
                return "—" if snap.percent is None else f"{snap.percent:.1f}%"
            if col == 4:
                return format_speed(snap.speed_bps)
            if col == 5:
                return format_eta(snap.eta_seconds)
            if col == 6:
                return snap.category
            if col == 7:
                return format_timestamp(snap.created_at)

        if role == Qt.ItemDataRole.TextAlignmentRole:
            if col in {1, 4, 5}:
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if col in {2, 3}:
                return int(Qt.AlignmentFlag.AlignCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        if role == Qt.ItemDataRole.ForegroundRole and col == 2:
            color_hex = {
                "completed": "#15803D",
                "failed": "#B91C1C",
                "paused": "#B45309",
                "downloading": "#1D6FD8",
                "queued": "#475569",
            }.get(snap.status, "#334155")
            return QColor(color_hex)

        if role == Qt.ItemDataRole.ToolTipRole:
            if col == 0:
                return f"{snap.filename}\n{snap.dest_path}"
            if col == 2 and snap.error_message:
                return snap.error_message
        return None

    def set_downloads(self, snapshots: list[DownloadSnapshot]) -> None:
        self.beginResetModel()
        self._items = list(snapshots)
        self._row_by_id = {snap.id: i for i, snap in enumerate(self._items)}
        self.endResetModel()

    def upsert_download(self, snapshot: DownloadSnapshot) -> None:
        row = self._row_by_id.get(snapshot.id)
        if row is not None:
            self._items[row] = snapshot
            left = self.index(row, 0)
            right = self.index(row, len(COLUMNS) - 1)
            self.dataChanged.emit(left, right)
            return

        self.beginInsertRows(QModelIndex(), 0, 0)
        self._items.insert(0, snapshot)
        self._row_by_id = {snap.id: i for i, snap in enumerate(self._items)}
        self.endInsertRows()

    def remove_download(self, download_id: str) -> None:
        row = self._row_by_id.get(download_id)
        if row is None:
            return
        self.beginRemoveRows(QModelIndex(), row, row)
        del self._items[row]
        self._row_by_id = {snap.id: i for i, snap in enumerate(self._items)}
        self.endRemoveRows()

    def snapshot_at(self, row: int) -> DownloadSnapshot | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def snapshot_by_id(self, download_id: str) -> DownloadSnapshot | None:
        row = self._row_by_id.get(download_id)
        return self._items[row] if row is not None else None

    def row_of_id(self, download_id: str) -> int | None:
        return self._row_by_id.get(download_id)

    def active_count(self) -> int:
        return sum(1 for snap in self._items if snap.status == "downloading")

    def has_pausable_downloads(self) -> bool:
        return any(snap.status in {"downloading", "queued"} for snap in self._items)

    def total_active_speed_bps(self) -> float:
        return sum(
            max(0.0, float(snap.speed_bps))
            for snap in self._items
            if snap.status == "downloading"
        )


class DownloadFilterProxyModel(QSortFilterProxyModel):
    """Filters downloads by exact sidebar status or category."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._status_filter: str | None = None
        self._category_filter: str | None = None

    @property
    def status_filter(self) -> str | None:
        return self._status_filter

    @property
    def category_filter(self) -> str | None:
        return self._category_filter

    def set_filter(
        self,
        *,
        status: str | None = None,
        category: str | None = None,
    ) -> None:
        norm_status = status.lower() if status else None
        norm_category = category.lower() if category else None
        if self._status_filter == norm_status and self._category_filter == norm_category:
            return
        self.beginFilterChange()
        self._status_filter = norm_status
        self._category_filter = norm_category
        self.endFilterChange(QSortFilterProxyModel.Direction.Rows)

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        model = self.sourceModel()
        if model is None:
            return True
        idx = model.index(source_row, 0, source_parent)
        if self._status_filter is not None:
            row_status = str(model.data(idx, _STATUS_ROLE) or "").lower()
            if row_status != self._status_filter:
                return False
        if self._category_filter is not None:
            row_category = str(model.data(idx, _CATEGORY_ROLE) or "").lower()
            if row_category != self._category_filter:
                return False
        return True


class ProgressBarDelegate(QStyledItemDelegate):
    """Paints a crisp, compact light-theme progress bar inside column 3."""

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        painter.save()
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(option.rect, option.palette.highlight())
        elif option.features & QStyleOptionViewItem.ViewItemFeature.Alternate:
            painter.fillRect(option.rect, QColor("#F8FAFC"))
        else:
            painter.fillRect(option.rect, QColor("#FFFFFF"))

        percent = index.data(_PERCENT_ROLE)
        status = str(index.data(_STATUS_ROLE) or "")

        margin_x = 6
        margin_y = 6
        bar_rect = QRect(
            option.rect.x() + margin_x,
            option.rect.y() + margin_y,
            max(16, option.rect.width() - margin_x * 2),
            max(10, option.rect.height() - margin_y * 2),
        )

        # Track
        painter.setPen(QPen(QColor("#CBD5E1"), 1))
        painter.setBrush(QColor("#E9EEF5"))
        painter.drawRect(bar_rect)

        # Fill
        fill_color = {
            "completed": QColor("#22A055"),
            "failed": QColor("#DC2626"),
            "paused": QColor("#D97706"),
        }.get(status, QColor("#1D6FD8"))

        if percent is not None:
            clamped = max(0.0, min(100.0, float(percent)))
            fill_w = int(round((bar_rect.width() - 2) * (clamped / 100.0)))
            if fill_w > 0:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(fill_color)
                painter.drawRect(
                    bar_rect.x() + 1,
                    bar_rect.y() + 1,
                    fill_w,
                    max(1, bar_rect.height() - 1),
                )
            label = f"{clamped:.1f}%"
            text_color = QColor("#FFFFFF") if clamped >= 55.0 else QColor("#0F172A")
        else:
            label = "—"
            text_color = QColor("#334155")

        painter.setPen(text_color)
        painter.drawText(bar_rect, Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()


def resolve_app_icon_path() -> Path | None:
    """Locate assets/icon.ico in both source and frozen PyInstaller layouts."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "assets" / "icon.ico")
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "assets" / "icon.ico")
        candidates.append(exe_dir / "_internal" / "assets" / "icon.ico")
    candidates.append(Path(__file__).resolve().parent.parent.parent / "assets" / "icon.ico")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def load_app_icon(icon_path: Path | None = None) -> QIcon:
    """Load assets/icon.ico if available, otherwise fall back to the programmatic icon."""
    path = icon_path if icon_path is not None else resolve_app_icon_path()
    if path is not None and path.is_file():
        icon = QIcon(str(path))
        if not icon.isNull():
            return icon
    return _build_app_icon()


def _build_app_icon() -> QIcon:
    """Create a crisp programmatic Download Booster icon when no icon asset exists."""
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#1D6FD8"))
    painter.drawRoundedRect(1, 1, 30, 30, 7, 7)

    # White download arrow
    painter.setBrush(QColor("#FFFFFF"))
    painter.drawRoundedRect(13, 7, 6, 10, 2, 2)
    arrow_head = QPolygon([QPoint(9, 15), QPoint(23, 15), QPoint(16, 22)])
    painter.drawPolygon(arrow_head)
    # Tray base bar
    painter.drawRoundedRect(8, 23, 16, 3, 1, 1)
    painter.end()
    return QIcon(pixmap)


class MainWindow(QMainWindow):
    """Main light-themed PySide6 desktop window for Download Booster."""

    _update_check_completed = Signal(object, bool)

    def __init__(
        self,
        settings_manager: SettingsManager | None = None,
        *,
        bridge: AsyncDownloadBridge | None = None,
        manager_kwargs: dict[str, Any] | None = None,
        auto_start_sync: Callable[[bool, bool], Any] | None = None,
        update_checker: Callable[[], UpdateInfo | None] | None = None,
        enable_startup_update_check: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings_manager = settings_manager or SettingsManager()
        self.bridge = bridge or AsyncDownloadBridge(
            self.settings_manager,
            parent=self,
            manager_kwargs=manager_kwargs,
        )
        self._owns_bridge = bridge is None
        self._open_details: dict[str, DetailsDialog] = {}
        self._is_shutting_down = False
        self._quit_requested = False
        self._tray_notice_shown = False
        self._last_notification_download_id: str | None = None
        self._completed_notified_ids: set[str] = set()
        self._auto_start_sync = auto_start_sync or set_auto_start
        self._update_checker = update_checker
        self._update_check_in_progress = False
        self._app_icon = load_app_icon()

        self.setWindowTitle("Download Booster")
        self.setWindowIcon(self._app_icon)
        self.resize(1040, 620)
        self.setMinimumSize(820, 460)
        self.setPalette(_build_light_palette())
        self.setStyleSheet(APP_STYLESHEET)

        self._build_toolbar()
        self._build_central_ui()
        self._build_status_bar()
        self._build_tray_icon()
        self._connect_bridge()
        self._update_check_completed.connect(self._on_update_check_completed)

        if not self.bridge.is_running:
            self.bridge.start()
        self.bridge.refresh_all()
        self._update_item_count()
        self._update_action_states()

        self._startup_update_timer = QTimer(self)
        self._startup_update_timer.setSingleShot(True)
        self._startup_update_timer.timeout.connect(self._on_startup_update_timer)
        if enable_startup_update_check:
            self._startup_update_timer.start(2000)

        if QApplication.platformName() != "offscreen":
            QTimer.singleShot(800, self._schedule_media_warmup)

    def _schedule_media_warmup(self) -> None:
        if self._is_shutting_down:
            return
        threading.Thread(
            target=warm_media_engine,
            name="download-booster-media-warmup",
            daemon=True,
        ).start()

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Main Toolbar")
        toolbar.setMovable(False)
        toolbar.setIconSize(QSize(16, 16))
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, toolbar)
        style = self.style()

        self.add_url_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_FileDialogNewFolder),
            "Add URL",
            self,
        )
        self.add_url_action.setShortcut(QKeySequence("Ctrl+N"))
        self.add_url_action.setToolTip("Add a new download URL (Ctrl+N)")
        self.add_url_action.triggered.connect(self._on_add_url)
        toolbar.addAction(self.add_url_action)

        toolbar.addSeparator()

        self.resume_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_MediaPlay),
            "Resume",
            self,
        )
        self.resume_action.setToolTip("Resume selected download")
        self.resume_action.triggered.connect(self._on_resume)
        toolbar.addAction(self.resume_action)

        self.pause_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_MediaPause),
            "Pause",
            self,
        )
        self.pause_action.setToolTip("Pause selected download")
        self.pause_action.triggered.connect(self._on_pause)
        toolbar.addAction(self.pause_action)

        self.pause_all_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_MediaStop),
            "Pause All",
            self,
        )
        self.pause_all_action.setToolTip("Pause all active and queued downloads")
        self.pause_all_action.triggered.connect(self._on_pause_all)
        toolbar.addAction(self.pause_all_action)

        self.delete_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_TrashIcon),
            "Delete",
            self,
        )
        self.delete_action.setShortcut(QKeySequence.StandardKey.Delete)
        self.delete_action.setToolTip("Remove selected download (Delete)")
        self.delete_action.triggered.connect(self._on_delete)
        toolbar.addAction(self.delete_action)

        toolbar.addSeparator()

        self.open_file_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_FileIcon),
            "Open File",
            self,
        )
        self.open_file_action.setToolTip("Open completed file")
        self.open_file_action.triggered.connect(self._on_open_file)
        toolbar.addAction(self.open_file_action)

        self.open_folder_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_DirOpenIcon),
            "Open Folder",
            self,
        )
        self.open_folder_action.setToolTip("Reveal completed file in folder")
        self.open_folder_action.triggered.connect(self._on_open_folder)
        toolbar.addAction(self.open_folder_action)

        toolbar.addSeparator()

        self.details_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_FileDialogInfoView),
            "Details",
            self,
        )
        self.details_action.setShortcut(QKeySequence("Ctrl+I"))
        self.details_action.setToolTip("Show download details and segments (Ctrl+I)")
        self.details_action.triggered.connect(self._on_details)
        toolbar.addAction(self.details_action)

        self.settings_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_FileDialogDetailedView),
            "Settings",
            self,
        )
        self.settings_action.setShortcut(QKeySequence("Ctrl+,"))
        self.settings_action.setToolTip("Open application settings (Ctrl+,)")
        self.settings_action.triggered.connect(self._on_settings)
        toolbar.addAction(self.settings_action)

    def _build_central_ui(self) -> None:
        container = QWidget()
        root_layout = QHBoxLayout(container)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # Left sidebar
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(195)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(4, 4, 4, 8)
        sidebar_layout.setSpacing(2)

        status_header = QLabel("STATUS")
        status_header.setObjectName("sectionHeader")
        sidebar_layout.addWidget(status_header)

        self.status_filter_list = QListWidget()
        self.status_filter_list.setMaximumHeight(200)
        for label, value in STATUS_FILTERS:
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, value)
            self.status_filter_list.addItem(item)
        self.status_filter_list.setCurrentRow(0)
        self.status_filter_list.itemClicked.connect(self._on_status_filter_clicked)
        sidebar_layout.addWidget(self.status_filter_list)

        category_header = QLabel("CATEGORIES")
        category_header.setObjectName("sectionHeader")
        sidebar_layout.addWidget(category_header)

        self.category_filter_list = QListWidget()
        for category in CATEGORIES:
            item = QListWidgetItem(category)
            item.setData(Qt.ItemDataRole.UserRole, category)
            self.category_filter_list.addItem(item)
        self.category_filter_list.itemClicked.connect(self._on_category_filter_clicked)
        sidebar_layout.addWidget(self.category_filter_list)

        sidebar_layout.addStretch(1)
        root_layout.addWidget(sidebar)

        # Main table
        self.table_model = DownloadTableModel(self)
        self.proxy_model = DownloadFilterProxyModel(self)
        self.proxy_model.setSourceModel(self.table_model)

        self.table_view = QTableView()
        self.table_view.setModel(self.proxy_model)
        self.table_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table_view.setAlternatingRowColors(True)
        self.table_view.setShowGrid(True)
        self.table_view.setWordWrap(False)
        self.table_view.verticalHeader().setVisible(False)
        self.table_view.verticalHeader().setDefaultSectionSize(28)
        self.table_view.setItemDelegateForColumn(3, ProgressBarDelegate(self.table_view))
        self.table_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table_view.customContextMenuRequested.connect(self._on_context_menu)
        self.table_view.doubleClicked.connect(self._on_row_double_clicked)

        header = self.table_view.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(7, QHeaderView.ResizeMode.Interactive)

        self.table_view.setColumnWidth(1, 86)
        self.table_view.setColumnWidth(2, 92)
        self.table_view.setColumnWidth(3, 125)
        self.table_view.setColumnWidth(4, 96)
        self.table_view.setColumnWidth(5, 80)
        self.table_view.setColumnWidth(6, 98)
        self.table_view.setColumnWidth(7, 126)

        selection_model = self.table_view.selectionModel()
        if selection_model is not None:
            selection_model.selectionChanged.connect(self._update_action_states)

        empty_layout = QVBoxLayout(self.table_view.viewport())
        empty_layout.setContentsMargins(16, 16, 16, 16)
        self.empty_state_label = QLabel("No downloads yet — click Add URL (Ctrl+N) to start.")
        self.empty_state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state_label.setStyleSheet(
            "background-color: transparent; color: #64748B; font-size: 10pt;"
        )
        self.empty_state_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        empty_layout.addWidget(self.empty_state_label)

        root_layout.addWidget(self.table_view, 1)
        self.setCentralWidget(container)

    def _build_status_bar(self) -> None:
        bar = self.statusBar()
        self.active_count_label = QLabel("Active: 0")
        self.total_speed_label = QLabel("Total Speed: —")
        self.item_count_label = QLabel("Showing 0 of 0")

        self.active_count_label.setContentsMargins(6, 0, 12, 0)
        self.total_speed_label.setContentsMargins(0, 0, 12, 0)
        self.item_count_label.setContentsMargins(0, 0, 8, 0)

        bar.addWidget(self.active_count_label)
        bar.addWidget(self.total_speed_label)
        bar.addPermanentWidget(self.item_count_label)

    def _build_tray_icon(self) -> None:
        self.tray_icon = QSystemTrayIcon(self._app_icon, self)
        self.tray_icon.setToolTip("Download Booster")

        self.tray_menu = QMenu(self)
        self.tray_open_action = self.tray_menu.addAction("Open Download Booster")
        self.tray_open_action.triggered.connect(self.restore_from_tray)
        self.tray_pause_all_action = self.tray_menu.addAction("Pause All")
        self.tray_pause_all_action.triggered.connect(self._on_pause_all)
        self.tray_check_updates_action = self.tray_menu.addAction("Check for Updates")
        self.tray_check_updates_action.triggered.connect(
            lambda: self.check_for_updates(manual=True)
        )
        self.tray_menu.addSeparator()
        self.tray_exit_action = self.tray_menu.addAction("Exit")
        self.tray_exit_action.triggered.connect(self.quit_application)

        self.tray_icon.setContextMenu(self.tray_menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.messageClicked.connect(self._on_tray_message_clicked)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray_icon.show()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in {
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        }:
            self.restore_from_tray()

    def _on_tray_message_clicked(self) -> None:
        self.restore_from_tray()
        download_id = self._last_notification_download_id
        if not download_id:
            return
        row = self.table_model.row_of_id(download_id)
        if row is None:
            return
        source_idx = self.table_model.index(row, 0)
        proxy_idx = self.proxy_model.mapFromSource(source_idx)
        if not proxy_idx.isValid():
            self.select_status_filter("All")
            proxy_idx = self.proxy_model.mapFromSource(source_idx)
        if proxy_idx.isValid():
            self.table_view.selectRow(proxy_idx.row())
            self.table_view.scrollTo(proxy_idx)

    def _show_tray_notification(
        self,
        title: str,
        message: str,
        *,
        download_id: str | None = None,
        duration_ms: int = 5000,
    ) -> bool:
        if (
            self._is_shutting_down
            or not hasattr(self, "tray_icon")
            or self.tray_icon is None
            or not QSystemTrayIcon.isSystemTrayAvailable()
            or not self.tray_icon.isVisible()
        ):
            return False
        self._last_notification_download_id = download_id
        self.tray_icon.showMessage(
            title,
            message,
            QSystemTrayIcon.MessageIcon.Information,
            duration_ms,
        )
        return True

    def _bring_window_to_front_win32(self) -> None:
        if sys.platform != "win32" or QApplication.platformName() == "offscreen":
            return
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = int(self.winId())
            if not hwnd:
                return
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.BringWindowToTop.argtypes = [wintypes.HWND]
            user32.BringWindowToTop.restype = wintypes.BOOL
            user32.GetForegroundWindow.argtypes = []
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(wintypes.DWORD),
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.AttachThreadInput.argtypes = [
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.BOOL,
            ]
            user32.AttachThreadInput.restype = wintypes.BOOL
            kernel32.GetCurrentThreadId.argtypes = []
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD

            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            else:
                user32.ShowWindow(hwnd, 5)  # SW_SHOW
            if user32.SetForegroundWindow(hwnd):
                return
            fg_hwnd = user32.GetForegroundWindow()
            if not fg_hwnd or fg_hwnd == hwnd:
                return
            fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None)
            cur_tid = kernel32.GetCurrentThreadId()
            if fg_tid and cur_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
                try:
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
                finally:
                    if attached:
                        user32.AttachThreadInput(fg_tid, cur_tid, False)
        except Exception:
            pass

    def restore_from_tray(self) -> None:
        if self.isMinimized():
            self.showNormal()
        else:
            state = self.windowState() & ~Qt.WindowState.WindowMinimized
            self.setWindowState(state | Qt.WindowState.WindowActive)
            self.show()
        self.raise_()
        self.activateWindow()
        self._bring_window_to_front_win32()

    def _connect_bridge(self) -> None:
        self.bridge.downloads_loaded.connect(self._on_downloads_loaded)
        self.bridge.download_added.connect(self._on_download_added)
        self.bridge.download_updated.connect(self._on_download_upserted)
        self.bridge.download_progress.connect(self._on_download_progress)
        self.bridge.status_changed.connect(self._on_status_changed)
        self.bridge.download_removed.connect(self._on_download_removed)
        self.bridge.download_error.connect(self._on_download_error)
        self.bridge.stats_updated.connect(self._on_stats_updated)
        if hasattr(self.bridge, "show_window_requested"):
            self.bridge.show_window_requested.connect(self.restore_from_tray)

    def _update_item_count(self) -> None:
        visible = self.proxy_model.rowCount()
        total = self.table_model.rowCount()
        self.item_count_label.setText(f"Showing {visible} of {total}")
        if hasattr(self, "empty_state_label"):
            if visible == 0:
                if total == 0:
                    self.empty_state_label.setText(
                        "No downloads yet — click Add URL (Ctrl+N) to start."
                    )
                else:
                    self.empty_state_label.setText("No downloads match the current filter.")
                self.empty_state_label.show()
            else:
                self.empty_state_label.hide()

    def _selected_snapshot(self) -> DownloadSnapshot | None:
        selection = self.table_view.selectionModel()
        if selection is None:
            return None
        rows = selection.selectedRows()
        if not rows:
            return None
        source_index = self.proxy_model.mapToSource(rows[0])
        return self.table_model.snapshot_at(source_index.row())

    def _update_action_states(self) -> None:
        snap = self._selected_snapshot()
        has_sel = snap is not None
        is_completed = has_sel and snap.status == "completed"
        self.delete_action.setEnabled(has_sel)
        self.details_action.setEnabled(has_sel)
        self.open_file_action.setEnabled(is_completed)
        self.open_folder_action.setEnabled(is_completed)
        self.resume_action.setEnabled(
            has_sel and snap.status in {"paused", "failed", "queued"}
        )
        self.pause_action.setEnabled(
            has_sel and snap.status in {"downloading", "queued"}
        )
        has_pausable = self.table_model.has_pausable_downloads()
        self.pause_all_action.setEnabled(has_pausable)
        if hasattr(self, "tray_pause_all_action"):
            self.tray_pause_all_action.setEnabled(has_pausable)

    def select_status_filter(self, label: str) -> None:
        for i in range(self.status_filter_list.count()):
            item = self.status_filter_list.item(i)
            if item is not None and item.text().lower() == label.lower():
                self.status_filter_list.setCurrentItem(item)
                self._on_status_filter_clicked(item)
                return

    def select_category_filter(self, category: str) -> None:
        for i in range(self.category_filter_list.count()):
            item = self.category_filter_list.item(i)
            if item is not None and item.text().lower() == category.lower():
                self.category_filter_list.setCurrentItem(item)
                self._on_category_filter_clicked(item)
                return

    def _on_status_filter_clicked(self, item: QListWidgetItem) -> None:
        self.category_filter_list.clearSelection()
        status_value = item.data(Qt.ItemDataRole.UserRole)
        self.proxy_model.set_filter(status=status_value, category=None)
        self._update_item_count()
        self._update_action_states()

    def _on_category_filter_clicked(self, item: QListWidgetItem) -> None:
        self.status_filter_list.clearSelection()
        category_value = item.data(Qt.ItemDataRole.UserRole)
        self.proxy_model.set_filter(status=None, category=category_value)
        self._update_item_count()
        self._update_action_states()

    def _refresh_status_stats(
        self,
        *,
        bridge_active: int | None = None,
        total_speed_bps: float | None = None,
    ) -> None:
        model_active = self.table_model.active_count()
        active = (
            min(max(0, bridge_active), model_active)
            if bridge_active is not None
            else model_active
        )
        self.active_count_label.setText(f"Active: {active}")
        if active == 0:
            self.total_speed_label.setText("Total Speed: —")
        elif total_speed_bps is not None:
            self.total_speed_label.setText(
                f"Total Speed: {format_speed(max(0.0, total_speed_bps))}"
            )
        else:
            self.total_speed_label.setText(
                f"Total Speed: {format_speed(self.table_model.total_active_speed_bps())}"
            )

    def _on_downloads_loaded(self, snapshots: list[DownloadSnapshot]) -> None:
        self.table_model.set_downloads(snapshots)
        self._update_item_count()
        self._update_action_states()
        self._refresh_status_stats()

    def _on_download_added(self, snapshot: DownloadSnapshot) -> None:
        self._completed_notified_ids.discard(snapshot.id)
        self._on_download_upserted(snapshot)
        if not self.isVisible() or self.isMinimized() or not self.isActiveWindow():
            self._show_tray_notification(
                "Download Booster",
                f"Download Started: {snapshot.filename}",
                download_id=snapshot.id,
                duration_ms=3000,
            )

    def _on_status_changed(self, download_id: str, status: str) -> None:
        if status != "completed":
            self._completed_notified_ids.discard(download_id)
            return
        if download_id in self._completed_notified_ids:
            return
        self._completed_notified_ids.add(download_id)
        snap = self.table_model.snapshot_by_id(download_id)
        name = snap.filename if snap is not None else download_id
        self.statusBar().showMessage(f"Download complete: {name}", 5000)
        self._show_tray_notification(
            "Download Complete",
            f"{name} has finished downloading.",
            download_id=download_id,
            duration_ms=5000,
        )

    def _on_download_upserted(self, snapshot: DownloadSnapshot) -> None:
        self.table_model.upsert_download(snapshot)
        self._update_item_count()
        self._update_action_states()
        self._refresh_status_stats()

    def _on_download_progress(self, _download_id: str, snapshot: DownloadSnapshot) -> None:
        self.table_model.upsert_download(snapshot)
        self._update_action_states()
        self._refresh_status_stats()

    def _on_download_removed(self, download_id: str) -> None:
        self._completed_notified_ids.discard(download_id)
        if self._last_notification_download_id == download_id:
            self._last_notification_download_id = None
        self.table_model.remove_download(download_id)
        dialog = self._open_details.pop(download_id, None)
        if dialog is not None:
            dialog.close()
        self._update_item_count()
        self._update_action_states()
        self._refresh_status_stats()

    def _on_download_error(self, download_id: str, message: str) -> None:
        snap = self.table_model.snapshot_by_id(download_id)
        name = snap.filename if snap is not None else download_id
        self.statusBar().showMessage(f"Error downloading {name}: {message}", 6000)

    def _on_stats_updated(self, active_count: int, total_speed_bps: float) -> None:
        self._refresh_status_stats(
            bridge_active=active_count,
            total_speed_bps=total_speed_bps,
        )

    def _on_add_url(self) -> None:
        dialog = AddUrlDialog(
            self.bridge.settings.download_dir,
            self,
            probe_media_fn=self.bridge.probe_media,
        )
        if dialog.exec() != AddUrlDialog.DialogCode.Accepted:
            return
        values = dialog.get_values()
        media = values.get("media")
        if isinstance(media, dict) and media.get("format_selector"):
            self.bridge.enqueue_media(
                values["url"],
                media["format_selector"],
                mode=media.get("mode", "video"),
                quality_label=media.get("quality_label", ""),
                title=media.get("title", ""),
                folder=values["folder"],
                priority=values["priority"],
                auto_start=values["start_now"],
            )
            return
        self.bridge.enqueue(
            values["url"],
            filename=values["filename"],
            folder=values["folder"],
            priority=values["priority"],
            auto_start=values["start_now"],
        )

    def _on_resume(self) -> None:
        snap = self._selected_snapshot()
        if snap is not None:
            self.bridge.resume(snap.id)

    def _on_pause(self) -> None:
        snap = self._selected_snapshot()
        if snap is not None:
            self.bridge.pause(snap.id)

    def _on_pause_all(self) -> None:
        self.bridge.pause_all()

    def _on_delete(self) -> None:
        snap = self._selected_snapshot()
        if snap is None:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Delete Download")
        box.setText(f"Remove '{snap.filename}' from the download list?")
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        delete_files_cb = QCheckBox("Also delete file(s) from disk")
        delete_files_cb.setChecked(False)
        box.setCheckBox(delete_files_cb)
        if box.exec() == QMessageBox.StandardButton.Yes:
            self.bridge.delete(snap.id, delete_files=delete_files_cb.isChecked())

    def open_details_for(self, download_id: str) -> DetailsDialog | None:
        snap = self.table_model.snapshot_by_id(download_id)
        if snap is None:
            return None
        existing = self._open_details.get(download_id)
        if existing is not None:
            existing.apply_snapshot(snap)
            existing.show()
            existing.raise_()
            existing.activateWindow()
            return existing
        dialog = DetailsDialog(self.bridge, snap, self)
        dialog.finished.connect(lambda _r, did=download_id: self._open_details.pop(did, None))
        self._open_details[download_id] = dialog
        dialog.show()
        return dialog

    def _on_open_file(self) -> None:
        snap = self._selected_snapshot()
        if snap is None or snap.status != "completed":
            return
        if not open_downloaded_file(snap.dest_path):
            self.statusBar().showMessage(f"File not found: {snap.dest_path}", 5000)

    def _on_open_folder(self) -> None:
        snap = self._selected_snapshot()
        if snap is None or snap.status != "completed":
            return
        if not open_containing_folder(snap.dest_path):
            self.statusBar().showMessage(
                f"Folder not found: {Path(snap.dest_path).parent}", 5000
            )

    def _on_copy_url(self, url: str) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(url)
            self.statusBar().showMessage("URL copied to clipboard.", 3000)

    def _on_row_double_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        source_index = self.proxy_model.mapToSource(index)
        snap = self.table_model.snapshot_at(source_index.row())
        if snap is None:
            return
        if snap.status == "completed":
            if not open_downloaded_file(snap.dest_path):
                self.statusBar().showMessage(f"File not found: {snap.dest_path}", 5000)
        else:
            self.open_details_for(snap.id)

    def _on_details(self) -> None:
        snap = self._selected_snapshot()
        if snap is not None:
            self.open_details_for(snap.id)

    def apply_settings(self, updated: AppSettings) -> None:
        self.bridge.apply_settings(updated)
        try:
            self._auto_start_sync(updated.start_with_windows, updated.start_minimized)
        except OSError as exc:
            self.statusBar().showMessage(
                f"Failed to update Windows startup setting: {exc}", 5000
            )
            return
        self.statusBar().showMessage("Settings saved.", 3000)

    def _on_startup_update_timer(self) -> None:
        if self._is_shutting_down or not self.bridge.settings.auto_check_updates:
            return
        if (
            QApplication.platformName() == "offscreen"
            and self._update_checker is None
        ):
            return
        self.check_for_updates(manual=False)

    def check_for_updates(self, *, manual: bool = False) -> None:
        if self._is_shutting_down or self._update_check_in_progress:
            return
        self._update_check_in_progress = True
        if manual:
            self.statusBar().showMessage("Checking for updates...", 4000)

        checker = self._update_checker or check_for_updates

        def _worker() -> None:
            info: UpdateInfo | None = None
            try:
                info = checker()
            except Exception:
                info = None
            try:
                self._update_check_completed.emit(info, manual)
            except RuntimeError:
                pass

        threading.Thread(
            target=_worker,
            name="download-booster-update-check",
            daemon=True,
        ).start()

    def _on_update_check_completed(self, info: object, manual: bool) -> None:
        self._update_check_in_progress = False
        if self._is_shutting_down:
            return

        if info is None:
            if manual:
                self.statusBar().showMessage(
                    f"You are up to date (v{APP_VERSION}).", 4000
                )
                QMessageBox.information(
                    self,
                    "Check for Updates",
                    f"You are up to date (v{APP_VERSION}).",
                )
            return

        if not isinstance(info, UpdateInfo):
            return

        if not manual:
            skipped = self.bridge.settings.skipped_update_version.strip().lstrip("vV")
            latest = info.version.strip().lstrip("vV")
            if skipped and skipped == latest:
                return

        dialog = UpdateDialog(info, current_version=APP_VERSION, parent=self)
        result = dialog.exec()
        if (
            result == UpdateDialog.DialogCode.Accepted
            and dialog.downloaded_installer_path is not None
        ):
            try:
                launch_installer(dialog.downloaded_installer_path, installer_type="inno")
            except (OSError, RuntimeError) as exc:
                QMessageBox.warning(
                    self,
                    "Update Error",
                    f"Failed to launch installer:\n{exc}",
                )
                return
            self.quit_application()
        elif dialog.skipped_version:
            self.apply_settings(
                replace(self.bridge.settings, skipped_update_version=info.version)
            )

    def _on_settings(self) -> None:
        dialog = SettingsDialog(self.bridge.settings, self)
        dialog.check_updates_requested.connect(
            lambda: self.check_for_updates(manual=True)
        )
        if dialog.exec() != SettingsDialog.DialogCode.Accepted:
            return
        self.apply_settings(dialog.get_settings())

    def _on_context_menu(self, pos: Any) -> None:
        index = self.table_view.indexAt(pos)
        if not index.isValid():
            return
        self.table_view.selectRow(index.row())
        snap = self._selected_snapshot()
        if snap is None:
            return

        is_completed = snap.status == "completed"
        menu = QMenu(self)
        open_file_act = menu.addAction("Open File")
        open_file_act.setEnabled(is_completed)
        open_folder_act = menu.addAction("Open Folder")
        open_folder_act.setEnabled(is_completed)
        copy_url_act = menu.addAction("Copy URL")
        menu.addSeparator()
        resume_act = menu.addAction("Resume")
        resume_act.setEnabled(snap.status in {"paused", "failed", "queued"})
        pause_act = menu.addAction("Pause")
        pause_act.setEnabled(snap.status in {"downloading", "queued"})
        menu.addSeparator()
        details_act = menu.addAction("Details")
        delete_act = menu.addAction("Delete")

        chosen = menu.exec(self.table_view.viewport().mapToGlobal(pos))
        if chosen == open_file_act:
            self._on_open_file()
        elif chosen == open_folder_act:
            self._on_open_folder()
        elif chosen == copy_url_act:
            self._on_copy_url(snap.url)
        elif chosen == resume_act:
            self.bridge.resume(snap.id)
        elif chosen == pause_act:
            self.bridge.pause(snap.id)
        elif chosen == details_act:
            self.open_details_for(snap.id)
        elif chosen == delete_act:
            self._on_delete()

    def shutdown(self) -> None:
        if self._is_shutting_down:
            return
        self._is_shutting_down = True
        if hasattr(self, "_startup_update_timer") and self._startup_update_timer is not None:
            self._startup_update_timer.stop()
        if hasattr(self, "tray_icon") and self.tray_icon is not None:
            self.tray_icon.hide()
        for dialog in list(self._open_details.values()):
            dialog.close()
        self._open_details.clear()
        if self._owns_bridge:
            self.bridge.shutdown()

    def quit_application(self) -> None:
        self._quit_requested = True
        self.shutdown()
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _can_minimize_to_tray(self) -> bool:
        if not hasattr(self, "tray_icon") or self.tray_icon is None:
            return False
        if QApplication.platformName() == "offscreen":
            return True
        return QSystemTrayIcon.isSystemTrayAvailable() and self.tray_icon.isVisible()

    def closeEvent(self, event: Any) -> None:
        if (
            not self._quit_requested
            and not self._is_shutting_down
            and self.isVisible()
            and bool(self.bridge.settings.minimize_to_tray)
            and self._can_minimize_to_tray()
        ):
            event.ignore()
            self.hide()
            if not self._tray_notice_shown:
                if self._show_tray_notification(
                    "Download Booster",
                    "Minimized to system tray. Downloads continue in the background.",
                    download_id=None,
                    duration_ms=3000,
                ):
                    self._tray_notice_shown = True
            return
        self.shutdown()
        super().closeEvent(event)
        app = QApplication.instance()
        if app is not None and not app.quitOnLastWindowClosed():
            app.quit()

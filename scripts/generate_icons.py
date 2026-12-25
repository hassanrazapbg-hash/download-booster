from __future__ import annotations

from pathlib import Path
import struct
import sys

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QLinearGradient, QPainter, QPolygonF

PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_ICO_PATH = PROJECT_ROOT / "assets" / "icon.ico"
EXTENSION_ICONS_DIR = PROJECT_ROOT / "extension" / "icons"
ICO_SIZES: tuple[int, ...] = (16, 32, 48, 256)
EXTENSION_PNG_SIZES: tuple[int, ...] = (16, 32, 48, 128)


def render_icon_image(size: int) -> QImage:
    """Render a crisp blue-and-white download-arrow icon at the given square size."""
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)

    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    scale = size / 256.0
    painter.scale(scale, scale)
    painter.setPen(Qt.PenStyle.NoPen)

    # Rounded blue badge with subtle vertical gradient.
    gradient = QLinearGradient(0.0, 8.0, 0.0, 248.0)
    gradient.setColorAt(0.0, QColor("#257AF0"))
    gradient.setColorAt(1.0, QColor("#155BC0"))
    painter.setBrush(gradient)
    painter.drawRoundedRect(QRectF(8.0, 8.0, 240.0, 240.0), 54.0, 54.0)

    # Crisp white download arrow and base tray bar.
    painter.setBrush(QColor("#FFFFFF"))
    painter.drawRoundedRect(QRectF(104.0, 52.0, 48.0, 82.0), 14.0, 14.0)
    arrow_head = QPolygonF(
        [
            QPointF(68.0, 118.0),
            QPointF(188.0, 118.0),
            QPointF(128.0, 178.0),
        ]
    )
    painter.drawPolygon(arrow_head)
    painter.drawRoundedRect(QRectF(62.0, 190.0, 132.0, 24.0), 12.0, 12.0)

    painter.end()
    return image


def _image_to_png_bytes(image: QImage) -> bytes:
    byte_array = QByteArray()
    buffer = QBuffer(byte_array)
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
        raise RuntimeError("Failed to open QBuffer for PNG encoding.")
    try:
        if not image.save(buffer, "PNG"):
            raise RuntimeError("Failed to encode icon image as PNG.")
    finally:
        buffer.close()
    return bytes(byte_array)


def write_ico(path: Path, sizes: tuple[int, ...] = ICO_SIZES) -> None:
    """Write a multi-resolution Windows ICO file containing PNG-encoded frames."""
    entries: list[tuple[int, bytes]] = [
        (size, _image_to_png_bytes(render_icon_image(size))) for size in sizes
    ]

    path.parent.mkdir(parents=True, exist_ok=True)
    header = struct.pack("<HHH", 0, 1, len(entries))
    directory = bytearray()
    payload = bytearray()
    offset = 6 + 16 * len(entries)

    for size, png_bytes in entries:
        dim = 0 if size == 256 else size
        directory.extend(
            struct.pack(
                "<BBBBHHII",
                dim,
                dim,
                0,
                0,
                1,
                32,
                len(png_bytes),
                offset,
            )
        )
        payload.extend(png_bytes)
        offset += len(png_bytes)

    path.write_bytes(header + bytes(directory) + bytes(payload))


def write_png(path: Path, size: int) -> None:
    """Write a square PNG icon file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_image_to_png_bytes(render_icon_image(size)))


def main() -> int:
    _app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])

    write_ico(APP_ICO_PATH, ICO_SIZES)
    print(f"Generated {APP_ICO_PATH} ({APP_ICO_PATH.stat().st_size} bytes)")

    for size in EXTENSION_PNG_SIZES:
        out_path = EXTENSION_ICONS_DIR / f"icon{size}.png"
        write_png(out_path, size)
        print(f"Generated {out_path} ({out_path.stat().st_size} bytes)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

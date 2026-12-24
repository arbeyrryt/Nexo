"""Textos libres y stickers encima del video. Se dibujan una sola vez con Qt: la misma imagen se ve en la vista
previa y se pega en el render."""
from __future__ import annotations

import shutil
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPen

from .config import data_dir

COLORS = [("#FFFFFF", "Blanco"), ("#FFE600", "Amarillo"), ("#FF4D6D", "Rojo"), ("#FF8FC7", "Rosa"),
          ("#5CE1E6", "Celeste"), ("#7CF29C", "Verde")]
EMOJIS = ["😂", "🤣", "💀", "🔥", "😱", "🤯", "👀", "🤡", "😭", "😎", "❤️", "💯", "✅", "❌", "❓", "❗", "⬆️", "⬇️",
          "⬅️", "➡️"]


def stickers_dir() -> Path:
    d = data_dir() / "stickers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def keep_image(path: str) -> str:
    """Guarda una copia de tu imagen: así el clip no se rompe si mueves el archivo original."""
    src = Path(path)
    out = stickers_dir() / src.name
    n = 2
    while out.exists() and out.read_bytes() != src.read_bytes():
        out = stickers_dir() / f"{src.stem} ({n}){src.suffix}"
        n += 1
    if not out.exists():
        shutil.copy(src, out)
    return str(out)


def draw(item: dict, cw: int, ch: int) -> tuple[QImage, int, int] | None:
    """El texto/emoji/imagen ya dibujado para un lienzo de cw×ch → (imagen, x, y de su esquina). `x`,`y` del
    elemento = su centro y `s` = tamaño, todo en fracciones del lienzo."""
    size = max(0.01, float(item.get("s") or 0.08))
    if item.get("type") == "image":
        img = QImage(item.get("path", ""))
        if img.isNull():
            return None
        out = img.scaledToWidth(max(4, int(size * cw)), Qt.SmoothTransformation).convertToFormat(QImage.Format_ARGB32)
    elif item.get("type") == "emoji":
        font = QFont("Segoe UI Emoji")
        font.setPixelSize(max(8, int(size * cw)))
        fm = QFontMetricsF(font)
        text = item.get("text") or "🔥"
        w, h = int(max(fm.horizontalAdvance(text), font.pixelSize()) * 1.3), int(fm.height() * 1.2)
        out = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        out.fill(0)
        p = QPainter(out)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        p.setFont(font)
        p.setPen(QColor("#FFD43B"))
        p.drawText(QRectF(0, 0, w, h), Qt.AlignCenter, text)
        p.end()
    else:
        text = (item.get("text") or "").strip()
        if not text:
            return None
        font = QFont("Arial Black")
        font.setPixelSize(max(8, int(size * cw)))
        fm = QFontMetricsF(font)
        lines, cur = [], ""
        for word in text.split():
            if cur and fm.horizontalAdvance(f"{cur} {word}") > cw * 0.92:
                lines.append(cur)
                cur = word
            else:
                cur = f"{cur} {word}".strip()
        lines.append(cur)
        edge = max(3.0, font.pixelSize() * 0.11)
        w = int(max(fm.horizontalAdvance(x) for x in lines) + edge * 4)
        h = int(fm.height() * len(lines) + edge * 4)
        out = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        out.fill(0)
        p = QPainter(out)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        for n, line in enumerate(lines):
            path = QPainterPath()
            path.addText(QPointF((w - fm.horizontalAdvance(line)) / 2, edge * 2 + n * fm.height() + fm.ascent()),
                         font, line)
            p.strokePath(path, QPen(QColor("#000000"), edge * 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.fillPath(path, QColor(item.get("color") or "#FFFFFF"))
        p.end()
    x = int(round(float(item.get("x", 0.5)) * cw - out.width() / 2))
    y = int(round(float(item.get("y", 0.3)) * ch - out.height() / 2))
    return out, x, y

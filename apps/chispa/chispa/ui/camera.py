"""Ajustar a mano el recuadro de tu cámara y la parte del juego (formato cámara arriba + juego abajo)."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import QDialog, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from ..render import CAM_H, GAME_H, W
from .common import label

HANDLE = 14


class Boxes(QWidget):
    changed = Signal()

    def __init__(self, frame: QImage, width: int, height: int, cam: tuple, game: tuple):
        super().__init__()
        self.frame, self.sw, self.sh = frame, width, height       # tamaño del video original
        self.rects = {"game": QRectF(*game), "cam": QRectF(*cam)}
        self.ratio = {"cam": W / CAM_H, "game": W / GAME_H}
        self._drag = None
        self.setMinimumSize(880, 500)
        self.setMouseTracking(True)

    def fractions(self, key: str) -> list:
        r = self.rects[key]
        return [round(r.x() / self.sw, 5), round(r.y() / self.sh, 5), round(r.width() / self.sw, 5),
                round(r.height() / self.sh, 5)]

    def _view(self) -> tuple[float, float, float]:
        k = min(self.width() / self.sw, self.height() / self.sh)
        return k, (self.width() - self.sw * k) / 2, (self.height() - self.sh * k) / 2

    def _screen(self, r: QRectF) -> QRectF:
        k, ox, oy = self._view()
        return QRectF(ox + r.x() * k, oy + r.y() * k, r.width() * k, r.height() * k)

    def _place(self, key: str, x: float, y: float, w: float) -> None:
        ratio = self.ratio[key]
        w = max(80.0, min(w, self.sw, self.sh * ratio))
        h = w / ratio
        self.rects[key] = QRectF(min(max(0.0, x), self.sw - w), min(max(0.0, y), self.sh - h), w, h)
        self.changed.emit()
        self.update()

    def _hit(self, pos: QPointF):
        for key in ("cam", "game"):               # la cámara va por encima
            s = self._screen(self.rects[key])
            if QRectF(s.right() - HANDLE, s.bottom() - HANDLE, HANDLE * 2, HANDLE * 2).contains(pos):
                return key, "size"
        for key in ("cam", "game"):
            if self._screen(self.rects[key]).contains(pos):
                return key, "move"
        return None

    def mousePressEvent(self, e):
        hit = self._hit(e.position())
        if hit:
            self._drag = (*hit, e.position(), QRectF(self.rects[hit[0]]))

    def mouseMoveEvent(self, e):
        if not self._drag:
            hit = self._hit(e.position())
            self.setCursor(Qt.ArrowCursor if not hit else Qt.SizeFDiagCursor if hit[1] == "size" else Qt.SizeAllCursor)
            return
        key, mode, start, r = self._drag
        k = self._view()[0]
        dx, dy = (e.position().x() - start.x()) / k, (e.position().y() - start.y()) / k
        if mode == "move":
            self._place(key, r.x() + dx, r.y() + dy, r.width())
        else:
            self._place(key, r.x(), r.y(), r.width() + max(dx, dy * self.ratio[key]))

    def mouseReleaseEvent(self, _e):
        self._drag = None

    def wheelEvent(self, e):
        hit = self._hit(e.position())
        if not hit:
            return
        key = hit[0]
        r, f = self.rects[key], 1.06 ** (e.angleDelta().y() / 120)
        w = r.width() * f
        self._place(key, r.center().x() - w / 2, r.center().y() - w / self.ratio[key] / 2, w)
        e.accept()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHints(QPainter.SmoothPixmapTransform | QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor("#17141F"))
        k, ox, oy = self._view()
        p.drawImage(QRectF(ox, oy, self.sw * k, self.sh * k), self.frame)
        for key, color, name in (("game", "#5CE1E6", "Juego (abajo)"), ("cam", "#FFD60A", "Tu cámara (arriba)")):
            s = self._screen(self.rects[key])
            p.setPen(QPen(QColor(color), 3))
            p.setBrush(Qt.NoBrush)
            p.drawRect(s)
            p.fillRect(QRectF(s.right() - HANDLE / 2, s.bottom() - HANDLE / 2, HANDLE, HANDLE), QColor(color))
            tag = QRectF(s.x() + 2, s.y() + 2, 128, 20)
            p.fillRect(tag, QColor(0, 0, 0, 170))
            p.setPen(QColor(color))
            p.drawText(tag, Qt.AlignCenter, name)


class CameraDialog(QDialog):
    AUTO = 2

    def __init__(self, frame: QImage, width: int, height: int, cam: tuple, game: tuple, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Ajustar cámara y juego")
        self.setStyleSheet("QDialog { background:#FBF8F4; }")
        lay = QVBoxLayout(self)
        lay.addWidget(label("Arrastra cada recuadro para moverlo. Cambia su tamaño desde la esquina de abajo a la "
                            "derecha o con la rueda del ratón.", "sub", True))
        self.boxes = Boxes(frame, width, height, cam, game)
        lay.addWidget(self.boxes, 1)
        row = QHBoxLayout()
        auto = QPushButton("⟲ Volver a automático"); auto.clicked.connect(lambda: self.done(self.AUTO))
        cancel = QPushButton("Cancelar"); cancel.clicked.connect(self.reject)
        ok = QPushButton("✔ Listo"); ok.setObjectName("primary"); ok.clicked.connect(self.accept)
        row.addWidget(auto); row.addStretch(1); row.addWidget(cancel); row.addWidget(ok)
        lay.addLayout(row)
        self.resize(980, 660)

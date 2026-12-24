"""Línea de tiempo estilo CapCut: línea amarilla que sigue al ratón, cabezal, cortes, gancho, velocidad, sonido,
subtítulos, efectos y textos. Ctrl + rueda = zoom; rueda = moverse."""
from __future__ import annotations

import numpy as np
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QWidget

PAD = 14
RULER, VIDEO_Y, VIDEO_H = 26, 34, 66
WAVE_Y, WAVE_H, SUB_Y, FX_Y, OV_Y = 104, 34, 144, 168, 192
ROW_H = 20
EDGE = 7
FX_LOOK = {"sfx": ("♪", "#9BE8B8"), "zoom": ("🔍", "#FFE679"), "beep": ("🤐", "#FFB08A")}


class Timeline(QWidget):
    skim = Signal(float)            # el ratón pasa por el segundo t del clip
    unskim = Signal()
    seek = Signal(float)            # clic / arrastre: mover el cabezal
    picked = Signal()               # cambió lo que está elegido (trozo, efecto o texto)
    trim_start = Signal()
    trim = Signal(int, str, float)  # trozo, "l"/"r", segundos movidos desde que se empezó a arrastrar
    trim_end = Signal()
    fx_drag_start = Signal(str, int, float)   # tipo, índice, segundo del clip donde está
    fx_drag = Signal(float)                   # segundo del clip adonde lo llevas
    fx_drag_end = Signal()
    ov_drag_start = Signal(int)
    ov_time = Signal(int, float, float)       # texto/sticker: desde y hasta (segundos del clip)
    ov_drag_end = Signal()
    word_edit = Signal(str, QRect)            # doble clic en una palabra
    context = Signal(float, QPoint)           # clic derecho
    scrolled = Signal()

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(218)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.ClickFocus)
        self.items: list[dict] = []
        self.total = 0.0
        self.pps = 0.0              # píxeles por segundo (0 = ajustar al ancho)
        self.off = 0.0              # segundos ocultos a la izquierda
        self.t = 0.0
        self.hover: float | None = None
        self.sel = -1               # trozo elegido
        self.sel_fx = None          # (tipo, índice, segundo) del efecto elegido
        self.sel_ov = -1            # texto/sticker elegido
        self.thumbs: list[QPixmap] = []
        self.peaks = np.zeros(1)
        self.w0 = 0.0
        self.words: list = []
        self.fx: list = []          # [(tipo, índice, segundo, duración, nombre)]
        self.overlays: list = []    # [(desde, hasta, nombre)]
        self.cover: float | None = None
        self._drag = None

    # ---------------- datos
    def set_media(self, data: dict) -> None:
        self.thumbs = []
        for b in data["thumbs"]:
            pm = QPixmap()
            pm.loadFromData(b)
            self.thumbs.append(pm)
        self.peaks, self.w0 = data["peaks"], data["w0"]
        self.pps, self.off = 0.0, 0.0
        self.clear_selection()

    def set_items(self, items: list[dict], words: list, fx: list, overlays: list, cover: float | None) -> None:
        self.items, self.words, self.fx, self.overlays, self.cover = items, words, fx, overlays, cover
        self.total = sum(it["dur"] for it in items)
        if self.sel >= len(items):
            self.sel = -1
        if self.sel_ov >= len(overlays):
            self.sel_ov = -1
        self._clamp()
        self.update()

    def clear_selection(self) -> None:
        self.sel, self.sel_fx, self.sel_ov = -1, None, -1
        self.update()

    def set_time(self, t: float, follow: bool = False) -> None:
        self.t = t
        if follow and self.pps and (self.x_of(t) > self.width() - 60 or self.x_of(t) < PAD):
            self.off = max(0.0, t - 60 / self.scale())
            self._clamp()
            self.scrolled.emit()
        self.update()

    # ---------------- zoom y desplazamiento
    def fit(self) -> float:
        return (self.width() - 2 * PAD) / max(0.5, self.total)

    def scale(self) -> float:
        return self.pps or self.fit()

    def visible_seconds(self) -> float:
        return (self.width() - 2 * PAD) / self.scale()

    def x_of(self, t: float) -> float:
        return PAD + (t - self.off) * self.scale()

    def t_of(self, x: float) -> float:
        return min(max(0.0, self.off + (x - PAD) / self.scale()), self.total)

    def _clamp(self) -> None:
        if self.pps and self.pps <= self.fit():
            self.pps = 0.0
        self.off = min(max(0.0, self.off), max(0.0, self.total - self.visible_seconds())) if self.pps else 0.0

    def zoom(self, factor: float, x: float | None = None) -> None:
        x = self.x_of(self.t) if x is None else x
        t = self.off + (x - PAD) / self.scale()
        self.pps = min(600.0, max(self.fit(), self.scale() * factor))
        self.off = t - (x - PAD) / self.scale()
        self._clamp()
        self.scrolled.emit()
        self.update()

    def scroll_to(self, seconds: float) -> None:
        self.off = seconds
        self._clamp()
        self.update()

    def wheelEvent(self, e):
        d = e.angleDelta().y() or e.angleDelta().x()
        if e.modifiers() & Qt.ControlModifier:
            self.zoom(1.25 ** (d / 120), e.position().x())
        elif self.pps:
            self.off -= d / 120 * self.visible_seconds() * 0.12
            self._clamp()
            self.scrolled.emit()
            self.update()
        e.accept()

    def resizeEvent(self, _e):
        self._clamp()
        self.scrolled.emit()

    # ---------------- qué hay debajo del ratón
    def _span(self, it: dict) -> tuple[float, float]:
        return self.x_of(it["off"]), self.x_of(it["off"] + it["dur"])

    def _edge_at(self, x: float, y: float):
        if not VIDEO_Y <= y <= WAVE_Y + WAVE_H:
            return None
        best = None
        for i, it in enumerate(self.items):
            a, b = self._span(it)
            for side, edge in (("l", a), ("r", b)):
                d = x - edge
                inside = d >= 0 if side == "l" else d <= 0
                if abs(d) <= EDGE and (best is None or (inside and not best[2])):
                    best = (i, side, inside)
        return best[:2] if best else None

    def _item_at(self, x: float) -> int:
        for i, it in enumerate(self.items):
            a, b = self._span(it)
            if a <= x <= b:
                return i
        return -1

    def _fx_at(self, x: float, y: float):
        if not FX_Y <= y <= FX_Y + ROW_H:
            return None
        near = [(abs(x - self.x_of(t)), k, i, t) for k, i, t, d, _ in self.fx
                if self.x_of(t) - 8 <= x <= self.x_of(t + d) + 8]
        return min(near)[1:] if near else None

    def _ov_at(self, x: float, y: float):
        if not OV_Y <= y <= OV_Y + ROW_H:
            return None
        for i in range(len(self.overlays) - 1, -1, -1):
            a, b, _ = self.overlays[i]
            xa, xb = self.x_of(a), self.x_of(b)
            if xa - 3 <= x <= xb + 3:
                return i, "l" if x <= xa + 6 else "r" if x >= xb - 6 else "m"
        return None

    def _word_at(self, x: float, y: float):
        if not SUB_Y <= y <= SUB_Y + ROW_H:
            return None
        for w in self.words:
            a, b = self.x_of(w.start), self.x_of(w.end)
            if a <= x <= max(a + 8.0, b):
                return w
        return None

    def word_rect(self, key: str) -> QRect | None:
        for w in self.words:
            if w.key == key:
                return QRect(int(self.x_of(w.start)), SUB_Y - 3, int(self.x_of(w.end) - self.x_of(w.start)), 26)
        return None

    # ---------------- ratón
    def mouseMoveEvent(self, e):
        x, y = e.position().x(), e.position().y()
        d = self._drag
        if d:
            kind = d["kind"]
            if kind == "seek":
                self.hover = self.t_of(x)
                self.seek.emit(self.hover)
            elif kind == "trim":
                self.trim.emit(d["i"], d["side"], (x - d["x0"]) / d["pps"])
            elif d.get("moving") or abs(x - d["x0"]) > 4:
                if not d.get("moving"):
                    d["moving"] = True
                    if kind == "fx":
                        self.fx_drag_start.emit(d["fx"], d["i"], d["t"])
                    else:
                        self.ov_drag_start.emit(d["i"])
                if kind == "fx":
                    self.hover = self.t_of(x)
                    self.fx_drag.emit(self.hover)
                else:
                    delta = (x - d["x0"]) / self.scale()
                    a, b = d["a"], d["b"]
                    if d["side"] == "l":
                        a = min(max(0.0, a + delta), b - 0.3)
                    elif d["side"] == "r":
                        b = max(min(self.total, b + delta), a + 0.3)
                    else:
                        length = b - a
                        a = min(max(0.0, a + delta), max(0.0, self.total - length))
                        b = a + length
                    self.ov_time.emit(d["i"], round(a, 3), round(b, 3))
            self.update()
            return
        self.hover = self.t_of(x)
        ov = self._ov_at(x, y)
        if self._edge_at(x, y) or (ov and ov[1] != "m"):
            self.setCursor(Qt.SizeHorCursor)
        elif ov or self._fx_at(x, y):
            self.setCursor(Qt.OpenHandCursor)
        elif self._word_at(x, y):
            self.setCursor(Qt.IBeamCursor)
        else:
            self.setCursor(Qt.ArrowCursor)
        self.skim.emit(self.hover)
        self.update()

    def mousePressEvent(self, e):
        x, y = e.position().x(), e.position().y()
        if e.button() == Qt.RightButton:
            self.hover = self.t_of(x)
            if VIDEO_Y <= y <= WAVE_Y + WAVE_H:
                self.clear_selection()
                self.sel = self._item_at(x)
                self.picked.emit()
            self.context.emit(self.hover, e.globalPosition().toPoint())
            return
        if e.button() != Qt.LeftButton:
            return
        fx, ov, edge = self._fx_at(x, y), self._ov_at(x, y), self._edge_at(x, y)
        if fx:
            self.sel, self.sel_ov, self.sel_fx = -1, -1, fx
            self.picked.emit()
            self._drag = {"kind": "fx", "fx": fx[0], "i": fx[1], "t": fx[2], "x0": x}
            self.seek.emit(fx[2])
        elif ov:
            i, side = ov
            a, b, _ = self.overlays[i]
            self.sel, self.sel_fx, self.sel_ov = -1, None, i
            self.picked.emit()
            self._drag = {"kind": "ov", "i": i, "side": side, "a": a, "b": b, "x0": x}
            if not a <= self.t <= b:
                self.seek.emit(a)
        elif edge:
            self.clear_selection()
            self.sel = edge[0]
            self.picked.emit()
            self.pps = self.scale()      # que el zoom no cambie mientras estiras
            self._drag = {"kind": "trim", "i": edge[0], "side": edge[1], "x0": x, "pps": self.pps}
            self.trim_start.emit()
        else:
            if y > RULER:
                self.clear_selection()
                if y <= WAVE_Y + WAVE_H:
                    self.sel = self._item_at(x)
                self.picked.emit()
            self._drag = {"kind": "seek"}
            self.seek.emit(self.t_of(x))
        self.update()

    def mouseDoubleClickEvent(self, e):
        w = self._word_at(e.position().x(), e.position().y())
        if w is not None:
            self._drag = None
            self.seek.emit(w.start)
            self.word_edit.emit(w.key, self.word_rect(w.key))
        else:
            self.mousePressEvent(e)

    def mouseReleaseEvent(self, _e):
        d, self._drag = self._drag, None
        if d and d["kind"] == "trim":
            self.trim_end.emit()
        elif d and d.get("moving"):
            (self.fx_drag_end if d["kind"] == "fx" else self.ov_drag_end).emit()
        self.update()

    def leaveEvent(self, _e):
        if not self._drag:
            self.hover = None
            self.unskim.emit()
            self.update()

    # ---------------- dibujo
    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        W = self.width()
        p.fillRect(self.rect(), QColor("#1E1A26"))
        if not self.items:
            return
        small = QFont("Segoe UI"); small.setPixelSize(11)
        p.setFont(small)
        scale = self.scale()
        # regla
        step = next((s for s in (0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120) if s * scale >= 70), 300)
        k = int(self.off / step)
        while k * step <= min(self.total, self.off + self.visible_seconds() + step):
            s = k * step
            x = self.x_of(s)
            p.setPen(QColor("#6E6780"))
            p.drawLine(QPointF(x, 16), QPointF(x, RULER))
            txt = f"{int(s) // 60}:{s % 60:04.1f}" if step < 1 else f"{int(s) // 60}:{int(s) % 60:02d}"
            p.setPen(QColor("#A59DB8"))
            p.drawText(QPointF(x + 3, 14), txt)
            k += 1
        last_main_end = None
        for i, it in enumerate(self.items):
            a, b = self._span(it)
            if b < 0 or a > W:
                last_main_end = it["e"] if it["kind"] == "main" else last_main_end
                continue
            hook = it["kind"] == "hook"
            sp = it["sp"]
            box = QRectF(a + 1, VIDEO_Y, max(1.0, b - a - 2), VIDEO_H)
            p.fillRect(box, QColor("#6B5320" if hook else "#3D3452"))
            # fotogramas
            p.save()
            p.setClipRect(box)
            if self.thumbs:
                tw = max(20.0, self.thumbs[0].width() * VIDEO_H / self.thumbs[0].height())
                x = a + max(0, int((0 - a) / tw)) * tw
                while x < min(b, W):
                    src = it["s"] + (x + tw / 2 - a) / scale * sp
                    pm = self.thumbs[min(len(self.thumbs) - 1, max(0, int(src - self.w0)))]
                    p.drawPixmap(QRectF(x, VIDEO_Y, tw, VIDEO_H), pm, QRectF(pm.rect()))
                    x += tw
            # sonido
            p.restore()
            p.fillRect(QRectF(a + 1, WAVE_Y, max(1.0, b - a - 2), WAVE_H), QColor("#24303F"))
            p.setPen(QColor("#6FC7E8"))
            x = max(a + 1, 0.0)
            while x < min(b - 1, W):
                i0 = int((it["s"] + (x - a) / scale * sp - self.w0) * 50)
                i1 = max(i0 + 1, int((it["s"] + (x + 2 - a) / scale * sp - self.w0) * 50))
                part = self.peaks[max(0, i0):max(0, i1)]
                h = (float(part.max()) if len(part) else 0.0) * (WAVE_H - 4)
                p.drawLine(QPointF(x, WAVE_Y + WAVE_H - 2), QPointF(x, WAVE_Y + WAVE_H - 2 - h))
                x += 2
            if hook:
                p.fillRect(QRectF(a + 3, VIDEO_Y + 3, min(96.0, b - a - 6), 16), QColor(30, 26, 38, 210))
                p.setPen(QColor("#FFE679"))
                p.drawText(QRectF(a + 7, VIDEO_Y + 3, min(92.0, b - a - 10), 16), Qt.AlignVCenter, "🎣 Gancho")
            if sp != 1.0:
                badge = QRectF(a + 3, VIDEO_Y + VIDEO_H - 19, min(46.0, b - a - 6), 16)
                p.fillRect(badge, QColor(30, 26, 38, 225))
                p.setPen(QColor("#7CF29C"))
                p.drawText(badge, Qt.AlignCenter, f"{sp:g}×")
            if i == self.sel:
                p.setPen(QPen(QColor("#FFFFFF"), 2))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(QRectF(a + 1, VIDEO_Y - 1, b - a - 2, WAVE_Y + WAVE_H - VIDEO_Y + 2), 4, 4)
                for x in (a + 1, b - 6):
                    p.fillRect(QRectF(x, VIDEO_Y - 1, 5, WAVE_Y + WAVE_H - VIDEO_Y + 2), QColor("#FFFFFF"))
            # marca de corte: lo que se quitó entre este trozo y el anterior
            if not hook:
                if last_main_end is not None:
                    gone = it["s"] - last_main_end
                    p.setPen(QPen(QColor("#FF6B8B"), 2))
                    p.drawLine(QPointF(a, VIDEO_Y - 4), QPointF(a, WAVE_Y + WAVE_H))
                    if gone >= 0.05 and b - a > 34:
                        p.drawText(QPointF(a + 4, VIDEO_Y - 1), f"✂ -{gone:.1f}s")
                last_main_end = it["e"]
        # subtítulos (doble clic para corregir)
        p.setFont(small)
        for w in self.words:
            a, b = self.x_of(w.start), self.x_of(w.end)
            if b < 0 or a > W:
                continue
            gone = not w.text.strip()
            box = QRectF(a, SUB_Y, max(8.0 if gone else 2.0, b - a - 1), ROW_H)
            p.fillRect(box, QColor("#2C2838" if gone else "#4A3F6B"))
            if gone:
                p.setPen(QColor("#8D86A0"))
                p.drawText(box, Qt.AlignCenter, "·")
            elif box.width() > 16:
                p.setPen(QColor("#F1ECFA"))
                p.drawText(box.adjusted(2, 0, -1, 0), Qt.AlignVCenter,
                           p.fontMetrics().elidedText(w.text, Qt.ElideRight, int(box.width()) - 3))
        # efectos
        for kind, i, t, d, name in self.fx:
            x = self.x_of(t)
            if x < -40 or x > W:
                continue
            sym, color = FX_LOOK[kind]
            chosen = self.sel_fx is not None and self.sel_fx[:2] == (kind, i) and abs(self.sel_fx[2] - t) < 0.01
            if d:
                p.fillRect(QRectF(x, FX_Y + 2, max(3.0, d * scale), ROW_H - 4), QColor(255, 176, 138, 90))
            if chosen:
                p.setPen(QPen(QColor("#FFFFFF"), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(QRectF(x - 9, FX_Y, 19, ROW_H), 4, 4)
            p.setPen(QColor(color))
            p.drawText(QPointF(x - 5, FX_Y + 15), sym)
        # textos y stickers
        for i, (a, b, name) in enumerate(self.overlays):
            xa, xb = self.x_of(a), self.x_of(b)
            if xb < 0 or xa > W:
                continue
            box = QRectF(xa, OV_Y, max(6.0, xb - xa), ROW_H)
            p.fillRect(box, QColor("#2F6F5E"))
            p.setPen(QColor("#E8FFF6"))
            p.drawText(box.adjusted(8, 0, -6, 0), Qt.AlignVCenter,
                       p.fontMetrics().elidedText(name, Qt.ElideRight, max(0, int(box.width()) - 14)))
            if i == self.sel_ov:
                p.setPen(QPen(QColor("#FFFFFF"), 2))
                p.setBrush(Qt.NoBrush)
                p.drawRect(box)
        if self.cover is not None:
            p.setPen(QColor("#FFFFFF"))
            p.drawText(QPointF(self.x_of(self.cover) - 6, RULER + 7), "🖼")
        # cabezal (blanco) y línea del ratón (amarilla)
        x = self.x_of(self.t)
        p.setPen(QPen(QColor("#FFFFFF"), 2))
        p.drawLine(QPointF(x, 8), QPointF(x, self.height()))
        p.setBrush(QColor("#FFFFFF"))
        p.drawPolygon(QPolygonF([QPointF(x - 6, 2), QPointF(x + 6, 2), QPointF(x, 12)]))
        if self.hover is not None:
            x = self.x_of(self.hover)
            p.setPen(QPen(QColor("#FFD60A"), 2))
            p.drawLine(QPointF(x, 0), QPointF(x, self.height()))

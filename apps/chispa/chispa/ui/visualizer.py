"""Visualizador: enseña en directo lo que Chispa está haciendo (lo que escucha, lo que mira, lo que piensa la IA
y lo que monta), con una línea de tiempo del directo entero que se va llenando sola."""
from __future__ import annotations

import ctypes
import os
import time
from pathlib import Path

import numpy as np
from PySide6.QtCore import QPointF, QProcess, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QTextCursor
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QScrollArea, QToolTip, QVBoxLayout,
                               QWidget)

SPIN = "◐◓◑◒"
IMG_W, IMG_H = 360, 220
PINK, LILAC, MINT, YELLOW, PEACH, SKY = "#FFB8D1", "#C9B6FF", "#B8F0D8", "#FFE68A", "#FFC29E", "#A8D8FF"


def _fmt(t: float) -> str:
    t = int(t); return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def _mmss(t: float) -> str:
    t = int(t); return f"{t // 60}:{t % 60:02d}" if t < 3600 else _fmt(t)


def _down(a, n: int = 700) -> np.ndarray:
    a = np.asarray(a, dtype=np.float32)
    if len(a) <= n:
        return a
    k = len(a) // n
    return a[:k * n].reshape(n, k).max(axis=1)


def _note_color(note: float) -> QColor:
    if note >= 0.8:
        return QColor(PINK)
    if note >= 0.65:
        return QColor(YELLOW)
    if note >= 0.45:
        return QColor(SKY)
    return QColor("#5A5566")


# ---------------------------------------------------------------- línea de tiempo del directo
class Timeline(QWidget):
    """El directo entero de un vistazo: ondas del audio, acción, cuándo hablas, situaciones de la IA (por nota),
    clips elegidos y por dónde va Chispa trabajando."""

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(150)
        self.setMouseTracking(True)
        self.reset()
        self.pulse = 0.0

    def reset(self):
        self.dur = 0.0
        self.energy = np.zeros(0); self.action = np.zeros(0)
        self.speech: list[tuple[float, float]] = []
        self.sits: list[dict] = []
        self.clips: list[dict] = []
        self.cursor: float | None = None
        self.cursor_lbl = ""
        self.update()

    # x de un segundo
    def _x(self, t: float, r: QRectF) -> float:
        return r.left() + (t / self.dur) * r.width() if self.dur else r.left()

    def paintEvent(self, _):
        p = QPainter(self); p.setRenderHint(QPainter.Antialiasing)
        W, H = self.width(), self.height()
        r = QRectF(8, 18, W - 16, H - 40)
        p.setPen(Qt.NoPen); p.setBrush(QColor(255, 255, 255, 10)); p.drawRoundedRect(QRectF(0, 0, W, H), 12, 12)
        f = QFont("Segoe UI", 8); p.setFont(f)
        if not self.dur:
            p.setPen(QColor("#8E8699")); p.drawText(QRectF(0, 0, W, H), Qt.AlignCenter, "La línea de tiempo del directo aparecerá aquí")
            return
        mid = r.top() + r.height() * 0.42
        # ondas del audio (lo que se oye)
        if len(self.energy):
            n = len(self.energy); e = self.energy / (np.percentile(self.energy, 98) + 1e-6)
            bw = r.width() / n
            p.setBrush(QColor(LILAC)); c = QColor(LILAC); c.setAlpha(150); p.setBrush(c)
            for i, v in enumerate(np.clip(e, 0, 1)):
                h = max(1.0, v * r.height() * 0.34)
                p.drawRect(QRectF(r.left() + i * bw, mid - h, max(1.0, bw * 0.8), 2 * h))
        # acción (disparos/explosiones): naranja desde abajo
        if len(self.action):
            n = len(self.action); a = np.clip(self.action, 0, 1.5) / 1.5
            bw = r.width() / n
            c = QColor(PEACH); c.setAlpha(200); p.setBrush(c)
            base = r.top() + r.height() * 0.80
            for i, v in enumerate(a):
                if v > 0.08:
                    h = v * r.height() * 0.22
                    p.drawRect(QRectF(r.left() + i * bw, base - h, max(1.0, bw * 0.8), h))
        # cuándo hablas (raya fina verde menta arriba)
        c = QColor(MINT); c.setAlpha(210); p.setBrush(c)
        for a, b in self.speech:
            p.drawRect(QRectF(self._x(a, r), r.top(), max(1.0, self._x(b, r) - self._x(a, r)), 4))
        # situaciones de la IA (banda, color por nota)
        sy, sh = r.top() + r.height() * 0.84, r.height() * 0.16
        for s in self.sits:
            x0, x1 = self._x(s["start"], r), self._x(s["end"], r)
            c = _note_color(s["note"]); c.setAlpha(230 if s["note"] >= 0.65 else 140); p.setBrush(c)
            p.drawRoundedRect(QRectF(x0, sy, max(2.0, x1 - x0 - 1), sh), 3, 3)
            if x1 - x0 > 16:
                p.setPen(QColor("#2A2433")); p.drawText(QRectF(x0, sy, x1 - x0, sh), Qt.AlignCenter, f"{s['note'] * 10:.0f}")
                p.setPen(Qt.NoPen)
        # clips elegidos: corchetes numerados (rellenos cuando ya están montados)
        for c in self.clips:
            x0, x1 = self._x(c["start"], r), self._x(c["end"], r)
            col = QColor(MINT) if c.get("done") else QColor(PINK) if c.get("working") else QColor("#FFFFFF")
            fill = QColor(col); fill.setAlpha(60 if c.get("done") else 35)
            p.setBrush(fill); p.setPen(QPen(col, 2 if c.get("working") else 1.3))
            p.drawRoundedRect(QRectF(x0, r.top() + 6, max(3.0, x1 - x0), r.height() * 0.76), 4, 4)
            p.setPen(col); p.setFont(QFont("Segoe UI", 8, QFont.Bold))
            p.drawText(QPointF(x0 + 1, r.top() - 3), ("✓" if c.get("done") else "") + str(c["k"]))
            p.setFont(f); p.setPen(Qt.NoPen)
        # marcas de tiempo
        p.setPen(QColor("#8E8699"))
        step = next(s for s in (60, 120, 300, 600, 900, 1800, 3600, 7200) if self.dur / s <= 10)
        t = 0
        while t <= self.dur:
            x = self._x(t, r)
            p.drawLine(QPointF(x, r.bottom() + 2), QPointF(x, r.bottom() + 5))
            p.drawText(QPointF(x + 2, r.bottom() + 16), _mmss(t))
            t += step
        # por dónde va el trabajo
        if self.cursor is not None:
            x = self._x(min(self.cursor, self.dur), r)
            glow = 0.5 + 0.5 * np.sin(self.pulse)
            g = QColor(YELLOW); g.setAlpha(int(70 + 120 * glow))
            p.setPen(QPen(g, 6)); p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
            p.setPen(QPen(QColor(YELLOW), 1.5)); p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
            if self.cursor_lbl:
                p.setFont(QFont("Segoe UI", 8, QFont.Bold))
                tw = p.fontMetrics().horizontalAdvance(self.cursor_lbl) + 10
                bx = min(max(r.left(), x - tw / 2), r.right() - tw)
                p.setBrush(QColor(YELLOW)); p.setPen(Qt.NoPen)
                p.drawRoundedRect(QRectF(bx, 0, tw, 15), 7, 7)
                p.setPen(QColor("#2A2433")); p.drawText(QRectF(bx, 0, tw, 15), Qt.AlignCenter, self.cursor_lbl)
        p.end()

    def mouseMoveEvent(self, ev):
        if not self.dur:
            return
        r = QRectF(8, 18, self.width() - 16, self.height() - 40)
        t = (ev.position().x() - r.left()) / r.width() * self.dur
        tip = [f"⏱️ {_mmss(t)}"]
        for c in self.clips:
            if c["start"] <= t <= c["end"]:
                tip.append(f"🎬 Clip {c['k']}" + (f": «{c['title']}»" if c.get("title") else "")
                           + f" ({_mmss(c['start'])}–{_mmss(c['end'])})")
        for s in self.sits:
            if s["start"] <= t <= s["end"]:
                tip.append(f"🧠 {s['note'] * 10:.0f}/10 · {s.get('title', '')}")
        QToolTip.showText(ev.globalPosition().toPoint(), "\n".join(tip), self)


# ---------------------------------------------------------------- medidor de recursos
class _Meter(QWidget):
    def __init__(self, name: str, color: str):
        super().__init__()
        self.name, self.color, self.val, self.txt = name, color, 0.0, "–"
        self.setFixedSize(150, 30)

    def set(self, frac: float, txt: str):
        self.val, self.txt = max(0.0, min(1.0, frac)), txt
        self.update()

    def paintEvent(self, _):
        p = QPainter(self); p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QColor("#B9B1C6")); p.setFont(QFont("Segoe UI", 8))
        p.drawText(QRectF(0, 0, self.width(), 14), Qt.AlignLeft, self.name)
        p.drawText(QRectF(0, 0, self.width(), 14), Qt.AlignRight, self.txt)
        bar = QRectF(0, 18, self.width(), 8)
        p.setPen(Qt.NoPen); p.setBrush(QColor(255, 255, 255, 25)); p.drawRoundedRect(bar, 4, 4)
        g = QLinearGradient(0, 0, self.width(), 0); g.setColorAt(0, QColor(self.color)); g.setColorAt(1, QColor(PINK))
        p.setBrush(g); p.drawRoundedRect(QRectF(0, 18, max(4.0, self.width() * self.val), 8), 4, 4)
        p.end()


class _FT(ctypes.Structure):
    _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]


def _cpu_times():
    if os.name != "nt":
        return None
    i, k, u = _FT(), _FT(), _FT()
    ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(i), ctypes.byref(k), ctypes.byref(u))
    v = lambda x: (x.hi << 32) | x.lo  # noqa: E731
    return v(i), v(k) + v(u)


# ---------------------------------------------------------------- visualizador
class Visualizer(QFrame):
    """Todo se llama desde el hilo de la interfaz (las señales llegan por el relé de common.start_worker)."""

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        lay = QVBoxLayout(self); lay.setContentsMargins(16, 14, 16, 16); lay.setSpacing(10)
        top = QHBoxLayout(); top.setSpacing(10)
        self.head = QLabel("Esperando un vídeo…"); self.head.setObjectName("vizhead")
        top.addWidget(self.head, 1)
        self.m_cpu, self.m_gpu, self.m_vram = _Meter("Procesador", SKY), _Meter("Gráfica", LILAC), _Meter("VRAM", MINT)
        for m in (self.m_cpu, self.m_gpu, self.m_vram):
            top.addWidget(m)
        lay.addLayout(top)

        self.stats = QLabel(""); self.stats.setObjectName("sub"); self.stats.setTextFormat(Qt.RichText)
        lay.addWidget(self.stats)

        row = QHBoxLayout(); row.setSpacing(12)
        self.img = QLabel("✦"); self.img.setObjectName("vizimg"); self.img.setFixedSize(IMG_W, IMG_H)
        self.img.setAlignment(Qt.AlignCenter); self.img.setStyleSheet("font-size: 28pt;")
        col = QVBoxLayout(); col.setSpacing(6)
        col.addWidget(self.img)
        self.caption = QLabel(""); self.caption.setObjectName("sub"); self.caption.setFixedWidth(IMG_W)
        self.caption.setWordWrap(True)
        col.addWidget(self.caption); col.addStretch(1)
        row.addLayout(col)
        self.term = QPlainTextEdit(); self.term.setObjectName("term"); self.term.setReadOnly(True)
        self.term.setMaximumBlockCount(500); self.term.setMinimumHeight(IMG_H)
        self.term.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        row.addWidget(self.term, 1)
        lay.addLayout(row)

        self.timeline = Timeline()
        lay.addWidget(self.timeline)
        legend = QLabel(f"<span style='color:{LILAC}'>▮</span> audio &nbsp; <span style='color:{PEACH}'>▮</span> acción &nbsp; "
                        f"<span style='color:{MINT}'>▬</span> hablas &nbsp; <span style='color:{PINK}'>■</span> situación 8+ &nbsp; "
                        f"<span style='color:{YELLOW}'>■</span> 7 &nbsp; <span style='color:{SKY}'>■</span> 5-6 &nbsp; "
                        "▭ clips elegidos (✓ = listo) · pasa el ratón para ver detalles")
        legend.setObjectName("sub"); legend.setTextFormat(Qt.RichText)
        lay.addWidget(legend)

        self.gallery_box = QHBoxLayout(); self.gallery_box.setSpacing(8); self.gallery_box.addStretch(1)
        gw = QWidget(); gw.setLayout(self.gallery_box); gw.setObjectName("vizgal")
        gw.setStyleSheet("#vizgal { background: transparent; }")
        self.gallery = QScrollArea(); self.gallery.setWidget(gw); self.gallery.setWidgetResizable(True)
        self.gallery.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.gallery.viewport().setAutoFillBackground(False)
        self.gallery.setFixedHeight(112); self.gallery.setFrameShape(QFrame.NoFrame); self.gallery.hide()
        self.gallery.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded); self.gallery.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        lay.addWidget(self.gallery)

        self.queue: list[str] = []      # efecto «máquina de escribir»
        self.typing = ""
        self.stage = ""
        self.spin = 0
        self.timer = QTimer(self); self.timer.setInterval(30); self.timer.timeout.connect(self._tick)
        self.anim = QTimer(self); self.anim.setInterval(80); self.anim.timeout.connect(self._spin)
        self.res = QTimer(self); self.res.setInterval(1500); self.res.timeout.connect(self._resources)
        self._cpu_last = None
        self._smi: QProcess | None = None
        self._reset_counts()

    def _reset_counts(self):
        """Al empezar la tanda: todo a cero (también el total de la tanda)."""
        self.n_total = 0; self.n_videos = 0
        self.t0 = time.time()
        self._new_video()

    def _new_video(self):
        """Al empezar cada video de la cola: sus números empiezan de cero (el total de la tanda sigue)."""
        self.n_phr = 0; self.n_sit = 0; self.n_good = 0; self.n_seen = 0; self.n_clips = 0; self.n_done = 0
        self.t_vid = time.time()
        self._stats()

    # ------------------------------------------------------------ API
    def start(self):
        self.term.clear(); self.queue.clear(); self.typing = ""
        self.img.setPixmap(QPixmap()); self.img.setText("✦"); self.caption.setText("")
        self.timeline.reset(); self._reset_counts()
        while self.gallery_box.count() > 1:
            it = self.gallery_box.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self.gallery.hide()
        self.timer.start(); self.anim.start(); self.res.start(); self._resources()

    def stop(self, final: str = ""):
        self.anim.stop(); self.res.stop()
        self.timeline.cursor = None; self.timeline.update()
        self.head.setText(final or "Listo ✨")

    def set_stage(self, text: str):
        self.stage = text

    def peek(self, kind: str, data):
        if not self.isVisible():
            return
        try:
            tl = self.timeline
            if kind == "texto":
                self._line(str(data))
            elif kind == "fotograma":
                self._frame(data)
                self._cursor(data.get("t", 0), "mirando la imagen")
            elif kind == "momentos":
                self._line("⭐ Mejores momentos encontrados:")
                for m in data:
                    self._line(f"   ★{m['score']:3.0f}  [{_fmt(m['start'])}–{_fmt(m['end'])}] {m['text']}")
            elif kind == "linea":      # empieza un video nuevo: su línea de tiempo y sus números, limpios
                tl.reset(); tl.dur = float(data.get("dur", 0)); tl.update()
                self.n_videos += 1; self._new_video()
            elif kind == "habla":
                a, b = data
                tl.speech.append((a, b)); self.n_phr += 1
                self._cursor(b, "escuchando"); self._stats()
            elif kind == "habla_todo":
                tl.speech = list(data); self.n_phr = len(data); tl.update(); self._stats()
            elif kind == "senales":
                tl.energy = _down(data["energy"]); tl.action = _down(data["action"]); tl.update()
            elif kind == "vision":
                self._vision(data)
            elif kind == "ia_lee":
                self._cursor(float(data), "la IA lee")
            elif kind == "situacion":
                tl.sits.append(data); self.n_sit += 1; self.n_good += data["note"] >= 0.75
                self._cursor(data["end"], "la IA lee"); self._stats()
            elif kind == "elegidos":
                tl.clips = [dict(c) for c in data]; self.n_clips = len(data); tl.update(); self._stats()
            elif kind == "montando":
                for c in tl.clips:
                    if c["k"] == data["k"]:
                        c["working"] = True; c["title"] = data.get("title", "")
                self._cursor(data["start"], f"montando clip {data['k']}")
            elif kind == "clip":
                self._clip(data)
        except Exception:
            pass   # el visualizador nunca debe molestar al trabajo de verdad

    # ------------------------------------------------------------ interno
    def _cursor(self, t: float, lbl: str):
        self.timeline.cursor, self.timeline.cursor_lbl = float(t), lbl
        self.timeline.update()

    def _stats(self):
        def hm(s):
            s = int(s)
            return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"
        parts = [f"<b>Este video:</b> 🗣️ <b>{self.n_phr}</b> frases"]
        if self.n_seen:
            parts.append(f"👀 <b>{self.n_seen}</b> escenas vistas por la IA")
        if self.n_sit:
            parts.append(f"🧠 <b>{self.n_sit}</b> situaciones · <b>{self.n_good}</b> con 8+")
        if self.n_clips:
            parts.append(f"🎬 <b>{self.n_done}/{self.n_clips}</b> clips listos")
        parts.append(f"⏱️ {hm(time.time() - getattr(self, 't_vid', self.t0))}")
        txt = " &nbsp;·&nbsp; ".join(parts)
        if getattr(self, "n_videos", 0) > 1 or getattr(self, "n_total", 0) > self.n_done:
            txt += (f" &nbsp;&nbsp;|&nbsp;&nbsp; <b>Toda la tanda:</b> 🎬 <b>{self.n_total}</b> clips · "
                    f"⏱️ {hm(time.time() - self.t0)}")
        self.stats.setText(txt)

    def _line(self, s: str):
        if len(self.queue) > 200:          # si va muy atrasado, salta líneas viejas
            self.queue = self.queue[-60:]
        self.queue.append(s)

    def _tick(self):
        if not self.typing and self.queue:
            self.typing = self.queue.pop(0) + "\n"
        if not self.typing:
            return
        n = max(3, len(self.queue) * 4 + 2)   # cuanto más atraso, más rápido escribe
        chunk, self.typing = self.typing[:n], self.typing[n:]
        cur = self.term.textCursor(); cur.movePosition(QTextCursor.End)
        cur.insertText(chunk)
        self.term.setTextCursor(cur); self.term.ensureCursorVisible()

    def _spin(self):
        self.spin += 1
        self.head.setText(f"{SPIN[(self.spin // 2) % len(SPIN)]}  {self.stage}")
        self.timeline.pulse += 0.35
        if self.timeline.cursor is not None:
            self.timeline.update()
        if self.spin % 12 == 0:
            self._stats()

    def _resources(self):
        """Cuánto PC está usando (para ver la diferencia entre Máxima, Equilibrado y Ligero)."""
        try:
            now = _cpu_times()
            if now and self._cpu_last:
                di, dt = now[0] - self._cpu_last[0], now[1] - self._cpu_last[1]
                if dt > 0:
                    v = 1 - di / dt
                    self.m_cpu.set(v, f"{v * 100:.0f}%")
            self._cpu_last = now
        except Exception:
            pass
        if self._smi is not None and self._smi.state() != QProcess.NotRunning:
            return
        self._smi = QProcess(self)
        self._smi.finished.connect(self._smi_done)
        self._smi.start("nvidia-smi", ["--query-gpu=utilization.gpu,memory.used,memory.total",
                                       "--format=csv,noheader,nounits"])

    def _smi_done(self, *_):
        try:
            out = bytes(self._smi.readAllStandardOutput()).decode().strip().splitlines()[0].split(",")
            g, used, tot = float(out[0]), float(out[1]), float(out[2])
            self.m_gpu.set(g / 100, f"{g:.0f}%")
            self.m_vram.set(used / max(1.0, tot), f"{used / 1024:.1f}/{tot / 1024:.0f} GB")
        except Exception:
            self.m_gpu.set(0, "–"); self.m_vram.set(0, "–")

    def _show_img(self, pm: QPixmap):
        self.img.setPixmap(pm.scaled(IMG_W, IMG_H, Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def _frame(self, d: dict):
        img = np.ascontiguousarray(d["img"])
        h, w = img.shape[:2]
        qi = QImage(img.data, w, h, 3 * w, QImage.Format_RGB888).copy()
        pm = QPixmap.fromImage(qi).scaled(IMG_W, IMG_H, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        face = d.get("cara")
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        if face:
            cx, cy, fw = face
            bw = fw * pm.width(); bh = bw * 1.2
            p.setPen(QPen(QColor(PINK), 2))
            p.drawRoundedRect(QRectF(cx * pm.width() - bw / 2, cy * pm.height() - bh / 2, bw, bh), 6, 6)
        p.setPen(QColor("#FFF3C4")); p.setFont(QFont("Consolas", 9, QFont.Bold))
        p.drawText(8, 16, f"{_fmt(d.get('t', 0))}  ·  escena {d.get('escena', 0):.2f}")
        p.end()
        self.img.setPixmap(pm)
        self.caption.setText("Mirando el vídeo" + (" · 💗 cara encontrada" if face else ""))

    def _vision(self, d: dict):
        """Lo que la IA ve en pantalla en un rato sin hablar, con su descripción encima."""
        pm = QPixmap(); pm.loadFromData(d["jpg"])
        pm = pm.scaled(IMG_W, IMG_H, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        desc = d.get("desc") or "…"
        p = QPainter(pm); p.setRenderHint(QPainter.Antialiasing)
        band = QRectF(0, pm.height() - 46, pm.width(), 46)
        p.setPen(Qt.NoPen); p.setBrush(QColor(20, 16, 28, 190)); p.drawRect(band)
        p.setPen(QColor(YELLOW)); p.setFont(QFont("Segoe UI", 9, QFont.Bold))
        p.drawText(band.adjusted(8, 2, -8, -2), Qt.AlignVCenter | Qt.TextWordWrap, f"👀 {desc}")
        p.setPen(QColor("#FFF3C4")); p.setFont(QFont("Consolas", 9, QFont.Bold))
        p.drawText(8, 16, f"{_fmt(d.get('t', 0))}  ·  la IA está mirando")
        p.end()
        self.img.setPixmap(pm)
        self.caption.setText("🧠 La IA mira lo que pasa en pantalla cuando no hablas")
        self.n_seen += 1; self._stats()
        self._cursor(d.get("t", 0), "la IA mira")
        self._line(f"👀 [{_fmt(d.get('t', 0))}] {desc}")

    def _clip(self, meta: dict):
        thumb = meta.get("thumb")
        pm = QPixmap()
        if thumb and Path(thumb).exists():
            pm.loadFromData(Path(thumb).read_bytes())
            self._show_img(pm)
        self.caption.setText(f"✅ Clip listo: «{meta.get('title', '')}»")
        self._line(f"✅ Clip terminado: «{meta.get('title', '')}» ({meta['end'] - meta['start']:.0f}s)")
        self.n_done += 1; self.n_total += 1; self._stats()
        for c in self.timeline.clips:
            if abs(c["start"] - meta["start"]) < 0.6 or abs(c["end"] - meta["end"]) < 0.6:
                c["done"] = True; c["working"] = False; c["title"] = meta.get("title", "")
        self.timeline.update()
        # miniatura en la tira de clips listos
        card = QLabel(); card.setFixedSize(150, 100); card.setAlignment(Qt.AlignCenter)
        card.setToolTip(meta.get("title", ""))
        if not pm.isNull():
            t = pm.scaled(150, 84, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            canvas = QPixmap(150, 100); canvas.fill(Qt.transparent)
            p = QPainter(canvas); p.setRenderHint(QPainter.Antialiasing)
            path = QPainterPath(); path.addRoundedRect(QRectF(0, 0, 150, 84), 8, 8); p.setClipPath(path)
            p.drawPixmap(int((150 - t.width()) / 2), 0, t); p.setClipping(False)
            p.setPen(QColor("#EDE7F6")); p.setFont(QFont("Segoe UI", 7))
            p.drawText(QRectF(0, 85, 150, 15), Qt.AlignCenter, p.fontMetrics().elidedText(meta.get("title", ""), Qt.ElideRight, 146))
            p.end()
            card.setPixmap(canvas)
        else:
            card.setText("🎬")
        self.gallery_box.insertWidget(self.gallery_box.count() - 1, card)
        self.gallery.show()
        QTimer.singleShot(50, lambda: self.gallery.horizontalScrollBar().setValue(self.gallery.horizontalScrollBar().maximum()))

"""Editor de clips (el que sustituye a NovaCut): línea de tiempo estilo CapCut y formato, sin renderizar hasta que
tú quieras."""
from __future__ import annotations

import copy
import random
import time
from pathlib import Path

import numpy as np
from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QCursor, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractButton, QCheckBox, QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout,
                               QLineEdit, QMenu, QMessageBox, QPushButton, QScrollArea, QScrollBar, QSlider,
                               QVBoxLayout, QWidget)

from .. import edits, llm, overlays, render, review
from ..config import Settings, data_dir
from .camera import CameraDialog
from .common import LAYOUTS, LOGOS, SUB_STYLES, card, label, start_worker
from .player import ClipPlayer
from .timeline import Timeline

CANVASES = [("", "El de mi formato"), ("1080x1920", "9:16 vertical"), ("1080x1350", "4:5"), ("1080x1080", "1:1 cuadrado"),
            ("1920x1080", "16:9 horizontal")]
RATES = (0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0)
# todo lo que se puede deshacer
EDIT_KEYS = ("keep", "gancho", "open_hook", "speeds", "hook_speed", "fx_beep", "fx_zoom", "fx_sfx", "censor",
             "zoom_fx", "sound_fx", "overlays", "word_edits", "cover", "cam_box", "game_box", "layout_req", "hook_on",
             "narrator")
FX_FLAG = {"beep": "censor", "zoom": "zoom_fx", "sfx": "sound_fx"}
AUDIO = {".wav", ".mp3", ".ogg", ".m4a", ".flac"}


def fmt_tc(t: float) -> str:
    return f"{int(t) // 60}:{t % 60:04.1f}"


class WordEdit(QLineEdit):
    """La cajita para corregir una palabra encima de la línea de tiempo (Esc = dejarla como estaba)."""
    done_with = Signal(str, str)

    def __init__(self, key: str, text: str, parent):
        super().__init__(text, parent)
        self.key, self.closed = key, False
        self.setStyleSheet("background:#FFFFFF; color:#1E1A26; border:2px solid #FFD60A; border-radius:6px; padding:1px 4px;")
        self.editingFinished.connect(lambda: self.finish(True))

    def event(self, e):
        if e.type() == QEvent.ShortcutOverride and e.key() == Qt.Key_Escape:
            e.accept()
            return True
        return super().event(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.finish(False)
            e.accept()
            return
        super().keyPressEvent(e)

    def finish(self, keep: bool) -> None:
        if self.closed:
            return
        self.closed = True
        if keep:
            self.done_with.emit(self.key, self.text().strip())
        self.hide()
        self.deleteLater()


class ProEditor(QDialog):
    saved = Signal(dict)

    def __init__(self, meta: dict, settings: Settings, parent=None):
        super().__init__(parent)
        self.meta = copy.deepcopy(meta)
        self.original = copy.deepcopy(meta)
        self.draft = not meta.get("file")
        self.s = review.settings_for(meta, settings) if meta.get("cfg") else settings
        self.meta.setdefault("keep", [[meta["start"], meta["end"]]])
        self.data = None
        self.history: list = []
        self.redo_list: list = []
        self.title_history = [meta["title"]]
        self.dirty = False
        self.busy = False
        self._trim_base = None
        self._drag_fx = None
        self._last_push = ("", 0.0)
        self._syncing = False
        self.word_box: WordEdit | None = None
        self.setWindowTitle(f"Editor · {meta['title']}")
        self.setWindowFlags(Qt.Window | Qt.WindowMaximizeButtonHint | Qt.WindowCloseButtonHint)
        self.resize(1300, 900)
        self.setObjectName("page")
        self.setStyleSheet("QDialog { background:#FBF8F4; }"
                           "QSlider::groove:horizontal { height:6px; background:#D9C8EC; border-radius:3px; }"
                           "QSlider::handle:horizontal { width:16px; margin:-5px 0; border-radius:8px; background:#9B7FC8; }"
                           "QSlider::handle:horizontal:disabled { background:#C9C2D6; }")

        root = QVBoxLayout(self); root.setContentsMargins(14, 14, 14, 14); root.setSpacing(8)
        top = QHBoxLayout(); top.setSpacing(12)

        left = QVBoxLayout()
        self.player = ClipPlayer()
        self.player.editable = True
        self.player.set_message("Preparando el clip…")
        left.addWidget(self.player, 1)
        ctr = QHBoxLayout()
        self.play_btn = self._btn("▶", "soft", self.player.toggle, "Reproducir / pausa (Espacio). J más lento, L más rápido")
        self.time_lbl = label("", "sub")
        vol = QSlider(Qt.Horizontal); vol.setRange(0, 100); vol.setValue(90); vol.setFixedWidth(110)
        vol.valueChanged.connect(lambda v: self.player.audio.setVolume(v / 100)); vol.setFocusPolicy(Qt.NoFocus)
        ctr.addWidget(self.play_btn); ctr.addWidget(self.time_lbl, 1); ctr.addWidget(label("🔊")); ctr.addWidget(vol)
        left.addLayout(ctr)
        top.addLayout(left, 1)
        top.addWidget(self._panel())
        root.addLayout(top, 1)

        tools = QHBoxLayout(); tools.setSpacing(8)
        for b in (self._btn("✂️ Dividir (S)", "small", self.split, "Corta donde está la línea amarilla (o el cabezal)"),
                  self._btn("🗑 Eliminar (Supr)", "small", self.delete, "Quita lo elegido: trozo, efecto o texto"),
                  self._btn("↩ Deshacer (Ctrl+Z)", "small", self.undo, ""),
                  self._btn("↪ Rehacer (Ctrl+Y)", "small", self.redo, ""),
                  self._btn("⟲ Como estaba", "small", self.reset_cuts, "Vuelve a los cortes con los que abriste el clip")):
            tools.addWidget(b)
        tools.addStretch(1)
        tools.addWidget(label("Ctrl + rueda: zoom · doble clic en un subtítulo: corregirlo", "sub"))
        tools.addWidget(self._btn("−", "small", lambda: self.timeline.zoom(1 / 1.5), "Alejar"))
        tools.addWidget(self._btn("+", "small", lambda: self.timeline.zoom(1.5), "Acercar"))
        tools.addWidget(self._btn("Ajustar", "small", lambda: self.timeline.zoom(0.0001), "Ver todo el clip"))
        root.addLayout(tools)

        more = QHBoxLayout(); more.setSpacing(8)
        for b in (self._btn("🎣 Gancho (G)", "small", self.hook_here, "El gancho empieza donde está la línea amarilla"),
                  self._btn("🖼 Portada (P)", "small", self.cover_here, "La miniatura del clip: este momento"),
                  self._btn("🔊 Sonido (A)", "small", self.sound_menu, "Pon uno de tus sonidos donde está la línea"),
                  self._btn("🔍 Zoom (Z)", "small", self.add_zoom, "Golpe de zoom donde está la línea"),
                  self._btn("🤐 Pitido (B)", "small", self.add_beep, "Pitido donde está la línea"),
                  self._btn("🔤 Texto (T)", "small", self.add_text, "Texto libre encima del video"),
                  self._btn("😂 Sticker", "small", self.sticker_menu, "Emoji o imagen encima del video"),
                  self._btn("📷 Cámara y juego", "small", self.camera,
                            "Mueve el recuadro de tu cámara y la parte del juego que se ve")):
            more.addWidget(b)
        more.addStretch(1)
        more.addWidget(label("Velocidad del trozo", "sub"))
        self.speed_cb = QComboBox()
        for v in edits.SPEEDS:
            self.speed_cb.addItem(f"{v:g}×", v)
        self.speed_cb.setCurrentIndex(self.speed_cb.findData(1.0))
        self.speed_cb.activated.connect(lambda *_: self.set_speed(self.speed_cb.currentData()))
        self.speed_cb.setToolTip("Cámara lenta o rápida del trozo elegido (o del que está bajo el cabezal)")
        more.addWidget(self.speed_cb)
        root.addLayout(more)

        self.timeline = Timeline()
        root.addWidget(self.timeline)
        self.scroll = QScrollBar(Qt.Horizontal)
        self.scroll.valueChanged.connect(lambda v: self.timeline.scroll_to(v / 100))
        self.scroll.setStyleSheet("QScrollBar:horizontal{height:12px;background:#ECE4F3;border-radius:6px}"
                                  "QScrollBar::handle:horizontal{background:#9B7FC8;border-radius:6px;min-width:40px}"
                                  "QScrollBar::add-line,QScrollBar::sub-line{width:0}")
        root.addWidget(self.scroll)

        tl = self.timeline
        tl.scrolled.connect(self._sync_scroll)
        tl.skim.connect(self.player.peek)
        tl.unskim.connect(lambda: self.player.peek(None))
        tl.seek.connect(self.player.seek)
        tl.picked.connect(self._picked)
        tl.trim_start.connect(self._trim_start)
        tl.trim.connect(self._trim)
        tl.trim_end.connect(self._trim_done)
        tl.fx_drag_start.connect(self._fx_drag_start)
        tl.fx_drag.connect(self._fx_drag)
        tl.fx_drag_end.connect(lambda: setattr(self, "_drag_fx", None))
        tl.ov_drag_start.connect(lambda _i: self._push())
        tl.ov_time.connect(self._ov_time)
        tl.word_edit.connect(self._edit_word)
        tl.context.connect(self._context)
        self.player.moved.connect(self._moved)
        self.player.state.connect(lambda on: self.play_btn.setText("⏸" if on else "▶"))
        self.player.ov_pick.connect(self._ov_picked)
        self.player.ov_drag_start.connect(lambda: self._push_once("ov-preview"))
        self.player.ov_move.connect(self._ov_move)
        self.player.ov_scale.connect(self._ov_scale)

        for key, fn in (("Space", self.player.toggle), ("S", self.split), ("Delete", self.delete),
                        ("Backspace", self.delete), ("Ctrl+Z", self.undo), ("Ctrl+Y", self.redo),
                        ("Ctrl+Shift+Z", self.redo), ("Left", lambda: self._step(-1 / 30)),
                        ("Right", lambda: self._step(1 / 30)), ("Shift+Left", lambda: self._step(-1)),
                        ("Shift+Right", lambda: self._step(1)), ("Home", lambda: self.player.seek(0)),
                        ("End", lambda: self.player.seek(self.player.total)), ("G", self.hook_here),
                        ("P", self.cover_here), ("A", self.sound_menu), ("Z", self.add_zoom), ("B", self.add_beep),
                        ("T", self.add_text), ("J", lambda: self._rate(-1)), ("K", lambda: self._rate(0)),
                        ("L", lambda: self._rate(1))):
            QShortcut(QKeySequence(key), self, activated=fn)
        for w in (*self.findChildren(QAbstractButton), *self.findChildren(QComboBox), *self.findChildren(QSlider),
                  self.scroll):
            w.setFocusPolicy(Qt.NoFocus)          # así las teclas van a la línea de tiempo y no a un botón
        for b in self.findChildren(QPushButton):
            b.setAutoDefault(False)
        self.timeline.setFocus()
        self._load()

    def _btn(self, text: str, obj: str, fn, tip: str) -> QPushButton:
        b = QPushButton(text); b.setObjectName(obj); b.setToolTip(tip)
        b.clicked.connect(lambda _=False: fn())
        return b

    # ---------------- panel de la derecha
    def _panel(self) -> QWidget:
        m = self.meta
        box = QWidget(); box.setObjectName("page"); right = QVBoxLayout(box); right.setContentsMargins(0, 0, 6, 0); right.setSpacing(10)
        self.title_edit = QLineEdit(m["title"])
        self.title_edit.textChanged.connect(lambda t: self._set("title", t.strip() or m["title"]))
        self.title_edit.returnPressed.connect(lambda: self.timeline.setFocus())
        self.suggest_btn = self._btn("✨ Título recomendado", "soft", self._suggest,
                                     "La IA mira el video y te propone otro título")
        undo_t = self._btn("↩", "small", self._undo_title, "Volver al título anterior")
        trow = QHBoxLayout(); trow.addWidget(self.title_edit, 1); trow.addWidget(undo_t)
        self.ai_note = label("", "sub", True)
        right.addWidget(card(label("Título"), trow, self.suggest_btn, self.ai_note, margins=12, spacing=6))
        right.addWidget(self._selection_card())

        g = QGridLayout(); g.setVerticalSpacing(7)
        self.layout_cb = QComboBox()
        for k, t in [*LAYOUTS, ("lleno", "Llenar el lienzo (recorte centrado)")]:
            self.layout_cb.addItem(t, k)
        self.layout_cb.setCurrentIndex(max(0, self.layout_cb.findData(m.get("layout_req", "auto"))))
        self.canvas_cb = QComboBox()
        for k, t in CANVASES:
            self.canvas_cb.addItem(t, k)
        cur = "x".join(map(str, m["canvas"])) if m.get("canvas") else ""
        self.canvas_cb.setCurrentIndex(max(0, self.canvas_cb.findData(cur)))
        self.squeeze_sl = QSlider(Qt.Horizontal); self.squeeze_sl.setRange(0, 40)
        self.squeeze_sl.setValue(int(round(m.get("squeeze", self.s.squeeze) * 100)))
        self.pan_sl = QSlider(Qt.Horizontal); self.pan_sl.setRange(-100, 100)
        self.pan_sl.setValue(int(round((m.get("pan") or 0) * 100)))
        self.squeeze_lbl, self.pan_lbl = label(""), label("")
        self.subs_cb = QComboBox()
        for k, t in SUB_STYLES:
            self.subs_cb.addItem(t, k)
        self.subs_cb.setCurrentIndex(max(0, self.subs_cb.findData(m.get("sub_style", "mio"))))
        self.logo_cb = QComboBox()
        for k, t in LOGOS:
            self.logo_cb.addItem(t, k)
        self.logo_cb.setCurrentIndex(0 if m.get("logo", True) else 1)
        for row, (name, w) in enumerate((("Formato", self.layout_cb), ("Lienzo", self.canvas_cb),
                                         (self.squeeze_lbl, self.squeeze_sl), (self.pan_lbl, self.pan_sl),
                                         ("Subtítulos", self.subs_cb), ("Logo", self.logo_cb))):
            g.addWidget(label(name) if isinstance(name, str) else name, row, 0)
            g.addWidget(w, row, 1)
        g.setColumnStretch(1, 1)
        self.checks: dict[str, QCheckBox] = {}
        for key, text, tip in (("hook_on", "Título en pantalla al inicio", ""),
                               ("open_hook", "🎣 Empezar con gancho", "El trozo dorado de la línea de tiempo"),
                               ("censor", "🤐 Censurar groserías", "Los pitidos salen en la línea de efectos"),
                               ("zoom_fx", "🔍 Efectos de zoom", "Salen en la línea de efectos: muévelos o bórralos"),
                               ("sound_fx", "💥 Efectos de sonido", "Salen en la línea de efectos: muévelos o bórralos"),
                               ("narrator", "🎙️ Narrador", "Lo que dice tu narrador en este clip (se oye y sale en los "
                                "subtítulos del video final):\n" + "\n".join(f"«{x[3]}»" for x in m.get("narr_plan") or []))):
            if key == "narrator" and not m.get("narr_plan"):
                continue
            cb = QCheckBox(text); cb.setChecked(bool(m.get(key, key == "hook_on"))); cb.setToolTip(tip)
            cb.toggled.connect(lambda on, key=key: self._check(key, on))
            self.checks[key] = cb
        right.addWidget(card(label("Formato del video"), g, *self.checks.values(), margins=12, spacing=6))
        right.addStretch(1)

        bottom = QVBoxLayout(); bottom.setSpacing(6)
        self.status = label("", "sub", True)
        if self.draft:
            self.save_btn = self._btn("💾 Guardar cambios", "primary", self._save,
                                      "Se guardan; el video se hace cuando lo marques en verde y renderices")
        else:
            self.save_btn = self._btn("💾 Guardar y volver a renderizar", "primary", self._save, "")
        self.save_btn.setEnabled(False)

        self.layout_cb.currentIndexChanged.connect(lambda *_: self._layout_changed())
        self.canvas_cb.currentIndexChanged.connect(lambda *_: self._set(
            "canvas", [int(x) for x in self.canvas_cb.currentData().split("x")] if self.canvas_cb.currentData() else None))
        self.subs_cb.currentIndexChanged.connect(lambda *_: self._set("sub_style", self.subs_cb.currentData()))
        self.logo_cb.currentIndexChanged.connect(lambda *_: self._set("logo", self.logo_cb.currentData() != "no"))
        self.squeeze_sl.valueChanged.connect(lambda v: self._set("squeeze", v / 100))
        self.pan_sl.valueChanged.connect(lambda v: self._set("pan", v / 100))
        self._labels()
        for cb in box.findChildren(QComboBox):          # que un texto largo no ensanche el panel
            cb.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon); cb.setMinimumContentsLength(12)
        self.title_edit.setCursorPosition(0)
        sa = QScrollArea(); sa.setWidgetResizable(True); sa.setWidget(box)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.panel_scroll = sa
        side = QWidget(); side.setObjectName("page"); side.setFixedWidth(410)
        col = QVBoxLayout(side); col.setContentsMargins(0, 0, 0, 0); col.setSpacing(6)
        col.addWidget(sa, 1); col.addWidget(self.status); col.addWidget(self.save_btn)
        return side

    def _selection_card(self) -> QWidget:
        """Lo que se puede cambiar del texto, sticker o sonido elegido."""
        self.sel_title = label("")
        self.ov_text = QLineEdit()
        self.ov_text.textEdited.connect(lambda t: self._ov_set("text", t))
        self.ov_text.returnPressed.connect(lambda: self.timeline.setFocus())
        self.ov_color = QComboBox()
        for k, t in overlays.COLORS:
            self.ov_color.addItem(t, k)
        self.ov_color.activated.connect(lambda *_: self._ov_set("color", self.ov_color.currentData()))
        self.ov_size_lbl = label("Tamaño")
        self.ov_size = QSlider(Qt.Horizontal); self.ov_size.setRange(2, 90)
        self.ov_size.valueChanged.connect(lambda v: self._syncing or self._ov_set("s", v / 100))
        self.ov_full = QCheckBox("Todo el clip")
        self.ov_full.toggled.connect(lambda on: self._syncing or self._ov_set_full(on))
        self.vol_lbl = label("Volumen")
        self.vol_sl = QSlider(Qt.Horizontal); self.vol_sl.setRange(5, 120)
        self.vol_sl.valueChanged.connect(lambda v: self._syncing or self._set_volume(v / 100))
        self.sel_del = self._btn("🗑 Quitar (Supr)", "small", self.delete, "")
        self.sel_card = card(self.sel_title, self.ov_text, self.ov_color, self.ov_size_lbl, self.ov_size, self.ov_full,
                             self.vol_lbl, self.vol_sl, self.sel_del, margins=12, spacing=6)
        self.sel_card.hide()
        return self.sel_card

    def _labels(self) -> None:
        self.squeeze_lbl.setText(f"Estrechar {self.squeeze_sl.value()} %")
        self.pan_lbl.setText(f"Encuadre {self.pan_sl.value():+d}")
        full = bool(self.player.fmt) and self.player.fmt["lay"] == "lleno" if hasattr(self, "player") else True
        for w in (self.squeeze_sl, self.pan_sl):
            w.setEnabled(full)
            w.setToolTip("" if full else "Solo en los formatos que llenan el lienzo (Mi formato 4:5 o «Llenar el lienzo»)")

    # ---------------- carga
    def _load(self) -> None:
        meta, s = dict(self.meta), self.s

        def job(wk):
            return review.load_data(meta, s, log=wk.log.emit)

        th, wk = start_worker(self, job)
        wk.log.connect(lambda t: self.data is None and self.player.set_message(t.splitlines()[-1]))
        wk.result.connect(self._loaded)
        wk.finished.connect(lambda ok, msg: ok or self.player.set_message(f"⚠️ {msg}"))
        th.start()

    def _loaded(self, data: dict) -> None:
        self.data = data
        self.player.load(self.meta, self.s, data)
        self.timeline.set_media(data)
        self._refresh()
        self.timeline.setFocus()

    # ---------------- refrescar
    def _refresh(self) -> None:
        if not self.data:
            return
        self.player.set_meta(self.meta)
        items, total = self.player.items, self.player.total
        fx = []
        for kind in ("sfx", "zoom", "beep"):
            for t, d, i in self.player.fx[kind]:
                fx.append((kind, i, t, d, self.player.entries[kind][i].get("name", "")))
        ovs = []
        for o in self.meta.get("overlays") or []:
            a = float(o.get("a", 0.0))
            b = float(o.get("b", total))
            name = o.get("text") or Path(o.get("path", "")).stem or "sticker"
            ovs.append((a, min(b, total), f"{'🔤' if o.get('type') == 'text' else '✨'} {name}"))
        cover = self.meta.get("cover")
        at = None
        if cover:
            at = edits.clip_time(items, cover["t"], cover.get("where"))
            at = at if at is not None else edits.clip_time(items, cover["t"])
        self.timeline.set_items(items, self.player.words, fx, ovs, at)
        self._labels()
        self._show_speed()
        self._show_selection()
        self._moved(self.player.t)

    def _moved(self, t: float) -> None:
        self.timeline.set_time(t, follow=self.player.playing)
        rate = f"   {self.player.rate:g}×" if self.player.rate != 1.0 else ""
        self.time_lbl.setText(f"{fmt_tc(t)} / {fmt_tc(self.player.total)}{rate}")

    def _sync_scroll(self) -> None:
        tl = self.timeline
        vis = tl.visible_seconds()
        self.scroll.blockSignals(True)
        self.scroll.setRange(0, int(max(0.0, tl.total - vis) * 100) if tl.pps else 0)
        self.scroll.setPageStep(max(1, int(vis * 100)))
        self.scroll.setValue(int(tl.off * 100))
        self.scroll.blockSignals(False)

    def _touch(self) -> None:
        self.dirty = True
        self.meta["manual_keep"] = True          # se renderiza exactamente con los trozos que estás viendo
        self.save_btn.setEnabled(True)
        self.status.setText("Cambios sin guardar")

    def _changed(self) -> None:
        keep = self.meta["keep"]
        self.meta["start"], self.meta["end"] = keep[0][0], keep[-1][1]
        self._touch()
        self._refresh()

    def _set(self, key: str, value) -> None:
        self.meta[key] = value
        self._touch()
        self._labels()
        self._refresh()

    def _layout_changed(self) -> None:
        if self._syncing:
            return
        self._push()
        self.meta.pop("cam_box", None); self.meta.pop("game_box", None)   # eran para el formato anterior
        self._set("layout_req", self.layout_cb.currentData())
        self._ensure_faces()

    def _ensure_faces(self, then=None) -> bool:
        """Elegiste un formato con tu cámara y este directo se analizó sin buscar tu cara (no hacía falta): se busca
        ahora, una sola vez por directo, y la vista se actualiza sola. True = ya estaba."""
        d = self.data
        if not d or d.get("faces", True):
            return True
        try:
            need = review.needs_faces(self.meta, self.s, d.get("game_style"), d.get("active"))
        except Exception:  # noqa: BLE001
            need = True
        if not need:
            return True
        if getattr(self, "_faces_busy", False):
            return False
        self._faces_busy = True
        self.status.setText("Buscando tu cara en el directo para colocar la cámara… ⏳")
        src, dur, s = self.meta["source"], d["info"].duration, self.s

        def job(wk):
            return review.faces_vis(src, dur, s)

        def got(vis):
            if self.data is d:
                d["vis"], d["faces"] = vis, True
                self._refresh()
                if then is not None:
                    then()

        def fin(ok, msg):
            self._faces_busy = False
            self.status.setText(("Cambios sin guardar" if self.dirty else "") if ok else f"⚠️ {msg}")

        th, wk = start_worker(self, job)
        wk.result.connect(got)
        wk.finished.connect(fin)
        th.start()
        return False

    def _check(self, key: str, on: bool) -> None:
        if self._syncing:
            return
        self._push()
        if key == "open_hook" and on and not self.meta.get("gancho"):     # sin gancho todavía: el trozo central de 3 s
            a, b = self.meta["keep"][0][0], self.meta["keep"][-1][1]
            mid = self.meta.get("peak") or (a + b) / 2
            self.meta["gancho"] = [round(max(a, mid - 1.5), 2), round(min(b, mid + 1.5), 2)]
        self._set(key, on)

    def _set_box(self, key: str, on: bool) -> None:
        self._syncing = True
        self.checks[key].setChecked(on)
        self._syncing = False

    # ---------------- deshacer
    def _snapshot(self) -> dict:
        return {k: copy.deepcopy(self.meta[k]) for k in EDIT_KEYS if k in self.meta}

    def _restore(self, snap: dict) -> None:
        for k in EDIT_KEYS:
            self.meta.pop(k, None)
        self.meta.update(copy.deepcopy(snap))
        for k in ("censor", "zoom_fx", "sound_fx", "open_hook", "hook_on", "narrator"):
            if k in self.checks:
                self._set_box(k, bool(self.meta.get(k, k == "hook_on")))
        self._syncing = True
        self.layout_cb.setCurrentIndex(max(0, self.layout_cb.findData(self.meta.get("layout_req", "auto"))))
        self._syncing = False
        self.timeline.clear_selection()
        self.player.ov_sel = -1
        self._changed()

    def _push(self) -> None:
        self.history.append(self._snapshot())
        self.redo_list.clear()

    def _push_once(self, tag: str) -> None:
        """Una sola entrada de deshacer para una ráfaga (rueda del ratón, escribir, deslizador)."""
        now = time.monotonic()
        if self._last_push[0] != tag or now - self._last_push[1] > 1.2:
            self._push()
        self._last_push = (tag, now)

    def undo(self) -> None:
        if self.history:
            self.redo_list.append(self._snapshot())
            self._restore(self.history.pop())

    def redo(self) -> None:
        if self.redo_list:
            self.history.append(self._snapshot())
            self._restore(self.redo_list.pop())

    def reset_cuts(self) -> None:
        self._push()
        o = self.original
        snap = self._snapshot()
        snap["keep"] = o.get("keep") or [[o["start"], o["end"]]]
        for k in ("gancho", "speeds", "hook_speed"):
            snap.pop(k, None)
            if k in o:
                snap[k] = o[k]
        snap["open_hook"] = bool(o.get("open_hook"))
        self._restore(snap)

    # ---------------- dónde está la línea
    def _at_line(self) -> float:
        h = self.timeline.hover
        return h if h is not None else self.player.t

    def _source_at(self, t: float | None = None) -> tuple[dict, float, int]:
        """(trozo, segundo del video original, índice) en el segundo `t` del clip."""
        t = self._at_line() if t is None else t
        src, i = self.player.src_at(t)
        return self.player.items[i], round(src, 2), i

    def _step(self, d: float) -> None:
        self.player.pause()
        self.player.seek(self.player.t + d)

    def _rate(self, step: int) -> None:
        """J = más lento, K = pausa (y velocidad normal), L = más rápido."""
        if step == 0:
            self.player.set_rate(1.0)
            self.player.toggle()
        else:
            i = min(range(len(RATES)), key=lambda k: abs(RATES[k] - self.player.rate))
            self.player.set_rate(RATES[min(len(RATES) - 1, max(0, i + step))])
            if not self.player.playing:
                self.player.play()
        self._moved(self.player.t)

    # ---------------- cortes
    def split(self, t: float | None = None) -> None:
        if not self.player.items:
            return
        t = self._at_line() if t is None else t
        it, src, _ = self._source_at(t)
        if it["kind"] != "main":
            self.status.setText("El gancho no se divide: recórtalo arrastrando sus bordes.")
            return
        if src - it["s"] < 0.1 or it["e"] - src < 0.1:
            return
        self._push()
        self.meta["keep"][it["n"]:it["n"] + 1] = [[it["s"], src], [src, it["e"]]]
        self.timeline.clear_selection()
        self._changed()

    def delete(self) -> None:
        tl = self.timeline
        if tl.sel_fx is not None:
            self._delete_fx()
            return
        if 0 <= tl.sel_ov < len(self.meta.get("overlays") or []):
            self._push()
            del self.meta["overlays"][tl.sel_ov]
            tl.clear_selection()
            self.player.ov_sel = -1
            self._changed()
            return
        i = tl.sel
        if not 0 <= i < len(self.player.items):
            self.status.setText("Primero haz clic en lo que quieres quitar.")
            return
        it = self.player.items[i]
        if it["kind"] == "main" and len(self.meta["keep"]) <= 1:
            self.status.setText("Es el único trozo del clip: no se puede quitar.")
            return
        self._push()
        tl.clear_selection()
        if it["kind"] == "hook":
            self.meta["open_hook"], self.meta["gancho"] = False, None
            self._set_box("open_hook", False)
        else:
            del self.meta["keep"][it["n"]]
        self._fit_overlays()
        self._changed()

    def _fit_overlays(self) -> None:
        """Si el clip se acortó, los textos no pueden quedarse fuera."""
        total = sum(i["dur"] for i in edits.clip_pieces(self.meta))
        for o in self.meta.get("overlays") or []:
            if "b" in o and o["b"] > total:
                length = o["b"] - o["a"]
                o["b"] = round(total, 3)
                o["a"] = round(max(0.0, min(o["a"], total - min(length, total))), 3)

    def _trim_start(self) -> None:
        self.player.pause()
        self._push()
        self._trim_base = (self._snapshot(), [dict(x) for x in self.player.items])

    def _trim(self, i: int, side: str, delta: float) -> None:
        if not self._trim_base:
            return
        base, items = self._trim_base
        if not 0 <= i < len(items):
            return
        it = items[i]
        delta *= it["sp"]                      # segundos del clip → segundos del video
        w0, w1 = self.data["w0"], self.data["w1"]
        if it["kind"] == "main":
            keep = base["keep"]
            n = it["n"]
            s, e = keep[n]
            lo = keep[n - 1][1] if n else w0
            hi = keep[n + 1][0] if n + 1 < len(keep) else w1
            new = [list(k) for k in keep]
            if side == "l":
                new[n][0] = round(min(max(s + delta, lo), e - 0.2), 2)
            else:
                new[n][1] = round(max(min(e + delta, hi), s + 0.2), 2)
            self.meta["keep"] = new
            if it["sp"] != 1.0:                # la velocidad del trozo se estira con él
                self.meta["speeds"] = edits.set_speed(edits.set_speed(base.get("speeds"), s, e, 1.0),
                                                      new[n][0], new[n][1], it["sp"])
            edge = new[n][0] if side == "l" else new[n][1]
        else:
            s, e = base["gancho"]
            h = [s, e]
            if side == "l":
                h[0] = round(min(max(s + delta, w0), e - 0.5), 2)
            else:
                h[1] = round(max(min(e + delta, w1), s + 0.5), 2)
            self.meta["gancho"] = h
            edge = h[0] if side == "l" else h[1]
        self._changed()
        self.player.show_source(edge - (0.04 if side == "r" else 0))

    def _trim_done(self) -> None:
        if self._trim_base and self._snapshot() == self._trim_base[0]:
            self.history.pop()
        self._trim_base = None
        self._fit_overlays()
        self.player.seek(self.player.t)
        self._refresh()

    # ---------------- gancho, portada, velocidad
    def hook_here(self, t: float | None = None) -> None:
        if not self.player.items:
            return
        _, src, _ = self._source_at(t)
        keep = self.meta["keep"]
        k0, k1 = next(((a, b) for a, b in keep if a - 0.01 <= src <= b + 0.01), (keep[0][0], keep[-1][1]))
        old = self.meta.get("gancho") if self.meta.get("open_hook") else None
        length = old[1] - old[0] if old else 3.0
        h0 = round(max(k0, min(src, k1 - 1.0)), 2)
        h1 = round(min(keep[-1][1], h0 + length), 2)
        if h1 - h0 < 0.5:
            self.status.setText("Ahí no cabe un gancho: elige un momento un poco antes.")
            return
        self._push()
        self.meta["gancho"], self.meta["open_hook"] = [h0, h1], True
        self._set_box("open_hook", True)
        self.timeline.clear_selection()
        self._changed()
        self.player.seek(0)
        self.status.setText("Gancho puesto: es el trozo dorado del principio. Arrastra sus bordes para alargarlo.")

    def cover_here(self, t: float | None = None) -> None:
        if not self.player.items:
            return
        it, src, _ = self._source_at(t)
        self._push()
        self.meta["cover"] = {"t": src, "where": it["kind"]}
        self._changed()
        self.status.setText("Portada elegida 🖼 (al renderizar se guarda también como imagen junto al video).")

    def _speed_target(self) -> int:
        i = self.timeline.sel
        if 0 <= i < len(self.player.items):
            return i
        return self.player.src_at(self.player.t)[1]

    def _show_speed(self) -> None:
        if self.player.items:
            sp = self.player.items[self._speed_target()]["sp"]
            self.speed_cb.setCurrentIndex(max(0, self.speed_cb.findData(sp)))

    def set_speed(self, f: float, i: int | None = None) -> None:
        if not self.player.items:
            return
        i = self._speed_target() if i is None else i
        it = self.player.items[i]
        if abs(it["sp"] - f) < 0.001:
            return
        self._push()
        if it["kind"] == "hook":
            self.meta["hook_speed"] = f
        else:
            self.meta["speeds"] = edits.set_speed(self.meta.get("speeds"), it["s"], it["e"], f)
        self._fit_overlays()
        self._changed()

    # ---------------- efectos
    def _own_fx(self, kind: str) -> list:
        """La lista de efectos de este clip, ya como tuya para poder cambiarla."""
        flag = FX_FLAG[kind]
        if self.meta.get("fx_" + kind) is None:
            self.meta["fx_" + kind] = copy.deepcopy(self.player.fx_entries(kind)) if self.meta.get(flag) else []
        if not self.meta.get(flag):
            self.meta[flag] = True
            self._set_box(flag, True)
        return self.meta["fx_" + kind]

    def _add_fx(self, kind: str, entry: dict, t: float | None) -> None:
        it, src, _ = self._source_at(t)
        entry.update(t=round(max(it["s"], src - entry.get("d", 0.0) / 2), 3), where=it["kind"])
        self._push()
        self._own_fx(kind).append(entry)
        idx = len(self.meta["fx_" + kind]) - 1
        self.timeline.clear_selection()
        self._changed()
        for at, _d, i in self.player.fx[kind]:
            if i == idx:
                self.timeline.sel_fx = (kind, i, at)
        self._show_selection()
        self.timeline.update()

    def add_zoom(self, t: float | None = None) -> None:
        if self.player.items:       # con tu forma de zoom (la aprendida), si tu estilo la tiene
            self._add_fx("zoom", dict((self.data or {}).get("zoom_spec") or {}), t)

    def add_beep(self, t: float | None = None) -> None:
        if self.player.items:
            self._add_fx("beep", {"d": 0.3}, t)

    def add_sound(self, sound: dict, t: float | None = None) -> None:
        if not Path(sound["file"]).exists():
            self.status.setText("Ese sonido ya no está en el disco.")
            return
        if not sound.get("dur"):               # un archivo largo entero no tiene sentido como efecto
            try:
                from ..media import probe
                if probe(sound["file"]).duration > 10:
                    sound = {**sound, "dur": 10.0}
            except Exception:  # noqa: BLE001
                pass
        self._add_fx("sfx", dict(sound), t)
        self.player.play_sound(sound)

    def _sound_lists(self) -> list:
        """(grupo, [sonidos]) para el menú."""
        from ..effects import _builtin, sounds_dir

        def plain(p: Path, vol: float = 0.6) -> dict:
            return {"file": str(p), "name": p.stem, "vol": vol, "off": 0.0, "dur": 0.0}

        groups = []
        learned = []
        for s in (self.data or {}).get("sounds", {}).values():
            vol = float(np.clip(10 ** (s.get("gain", -6.0) / 20), 0.2, 1.2))
            learned.append({"file": s["file"], "name": s["name"], "vol": round(vol, 2), "off": s.get("off", 0.0),
                            "dur": s.get("dur", 0.0)})
        groups.append(("Los que aprendí de tus clips", sorted(learned, key=lambda x: x["name"].lower())))
        folder = Path(self.s.sound_library) if getattr(self.s, "sound_library", "") else None
        if folder and folder.is_dir():
            files = sorted((p for p in folder.rglob("*") if p.suffix.lower() in AUDIO), key=lambda p: p.name.lower())
            groups.append(("Mi carpeta de sonidos", [plain(p) for p in files[:150]]))
        own = [p for k in ("impacto", "inicio") for p in (sounds_dir() / k).iterdir() if p.suffix.lower() in AUDIO]
        groups.append(("De datos\\sonidos", [plain(p) for p in own]))
        groups.append(("De serie", [plain(p, 0.55) for ps in _builtin().values() for p in ps]))
        return [g for g in groups if g[1]]

    def _fill_sounds(self, menu: QMenu, t: float | None) -> None:
        for name, sounds in self._sound_lists():
            sub = menu.addMenu(name)
            sub.setStyleSheet("QMenu { menu-scrollable: 1; }")
            for s in sounds:
                sub.addAction(s["name"][:60], lambda s=s: self.add_sound(s, t))
        menu.addAction("Elegir un archivo…", lambda: self._pick_sound(t))

    def _pick_sound(self, t: float | None) -> None:
        f, _ = QFileDialog.getOpenFileName(self, "Elige un sonido", str(data_dir()),
                                           "Sonidos (*.wav *.mp3 *.ogg *.m4a *.flac)")
        if f:
            self.add_sound({"file": f, "name": Path(f).stem, "vol": 0.6, "off": 0.0, "dur": 0.0}, t)

    def sound_menu(self) -> None:
        if not self.player.items:
            return
        t = self._at_line()
        menu = QMenu(self)
        self._fill_sounds(menu, t)
        menu.exec(QCursor.pos())

    def _delete_fx(self) -> None:
        kind, idx, at = self.timeline.sel_fx
        self._push()
        entries = self._own_fx(kind)
        if idx < len(entries):
            e = entries[idx]
            here, _, _ = self._source_at(at)
            kinds = {it["kind"] for it in self.player.items for x in edits.place_fx([e], [it])}
            if not e.get("where") and len(kinds) > 1:      # sonaba en el gancho y en su sitio: quito solo este
                e["where"] = "main" if here["kind"] == "hook" else "hook"
            else:
                del entries[idx]
        self.timeline.clear_selection()
        self._changed()

    def _fx_drag_start(self, kind: str, idx: int, at: float) -> None:
        self.player.pause()
        self._push()
        entries = self._own_fx(kind)
        if idx >= len(entries):
            return
        e = entries[idx]
        here, _, _ = self._source_at(at)
        if not e.get("where"):                    # el otro (gancho/sitio) se queda donde estaba
            other = "main" if here["kind"] == "hook" else "hook"
            if any(it["kind"] == other and edits.place_fx([e], [it]) for it in self.player.items):
                entries.append({**e, "where": other})
        e["where"] = here["kind"]
        self._drag_fx = (kind, idx)

    def _fx_drag(self, t: float) -> None:
        if not self._drag_fx:
            return
        kind, idx = self._drag_fx
        entries = self.meta.get("fx_" + kind) or []
        if idx >= len(entries):
            return
        it, src, _ = self._source_at(t)
        entries[idx].update(t=src, where=it["kind"])
        self.timeline.sel_fx = (kind, idx, t)
        self._changed()

    def _set_volume(self, v: float) -> None:
        sel = self.timeline.sel_fx
        if not sel or sel[0] != "sfx":
            return
        self._push_once("vol")
        entries = self._own_fx("sfx")
        if sel[1] < len(entries):
            entries[sel[1]]["vol"] = round(v, 2)
            self._changed()

    # ---------------- textos y stickers
    def _add_overlay(self, item: dict, t: float | None) -> None:
        if not self.player.items:
            return
        total = self.player.total
        a = self._at_line() if t is None else t
        if total - a < 0.6:
            a = max(0.0, total - 3.0)
        item.update(x=0.5, y=0.3, a=round(a, 3), b=round(min(total, a + 3.0), 3))
        self._push()
        self.meta.setdefault("overlays", []).append(item)
        self.timeline.clear_selection()
        self.timeline.sel_ov = self.player.ov_sel = len(self.meta["overlays"]) - 1
        self.player.seek(a + 0.05)
        self._changed()

    def add_text(self, t: float | None = None) -> None:
        self._add_overlay({"type": "text", "text": "Texto", "color": "#FFFFFF", "s": 0.075}, t)
        self.ov_text.setFocus()
        self.ov_text.selectAll()

    def sticker_menu(self) -> None:
        t = self._at_line()
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { font-size:15pt; }")
        for em in overlays.EMOJIS:
            menu.addAction(em, lambda em=em: self._add_overlay({"type": "emoji", "text": em, "s": 0.18}, t))
        menu.addSeparator()
        menu.addAction("Mi imagen…", lambda: self._pick_image(t))
        menu.exec(QCursor.pos())

    def _pick_image(self, t: float | None) -> None:
        f, _ = QFileDialog.getOpenFileName(self, "Elige una imagen", "", "Imágenes (*.png *.jpg *.jpeg *.webp *.gif)")
        if f:
            self._add_overlay({"type": "image", "path": overlays.keep_image(f), "s": 0.3}, t)

    def _overlay(self) -> dict | None:
        i = self.timeline.sel_ov
        items = self.meta.get("overlays") or []
        return items[i] if 0 <= i < len(items) else None

    def _ov_set(self, key: str, value) -> None:
        o = self._overlay()
        if o is None or o.get(key) == value:
            return
        self._push_once("ov-" + key)
        o[key] = value
        self._touch()
        if key == "text":
            self._refresh_overlay_names()
        self.player.update()

    def _refresh_overlay_names(self) -> None:
        o, i = self._overlay(), self.timeline.sel_ov
        if o is not None and i < len(self.timeline.overlays):
            a, b, _ = self.timeline.overlays[i]
            self.timeline.overlays[i] = (a, b, f"🔤 {o.get('text', '')}")
            self.timeline.update()

    def _ov_set_full(self, on: bool) -> None:
        o = self._overlay()
        if o is None:
            return
        self._push()
        if on:
            o["a"] = 0.0
            o.pop("b", None)
        else:
            o["a"] = round(self.player.t, 3)
            o["b"] = round(min(self.player.total, self.player.t + 3.0), 3)
        self._changed()

    def _ov_time(self, i: int, a: float, b: float) -> None:
        items = self.meta.get("overlays") or []
        if 0 <= i < len(items):
            items[i]["a"], items[i]["b"] = a, b
            self._touch()
            self._refresh()

    def _ov_picked(self, i: int) -> None:
        if i < 0:
            if self.timeline.sel_ov >= 0:
                self.timeline.clear_selection()
                self._show_selection()
            return
        self.timeline.clear_selection()
        self.timeline.sel_ov = i
        self.timeline.update()
        self._show_selection()

    def _ov_move(self, i: int, x: float, y: float) -> None:
        items = self.meta.get("overlays") or []
        if 0 <= i < len(items):
            items[i]["x"], items[i]["y"] = x, y
            self._touch()
            self.player.update()

    def _ov_scale(self, i: int, f: float) -> None:
        items = self.meta.get("overlays") or []
        if 0 <= i < len(items):
            items[i]["s"] = round(min(0.9, max(0.02, items[i].get("s", 0.08) * f)), 4)
            self._touch()
            self._show_selection()
            self.player.update()

    # ---------------- elegido
    def _picked(self) -> None:
        self.player.ov_sel = self.timeline.sel_ov
        self.player.update()
        self._show_selection()
        self._show_speed()

    def _show_selection(self) -> None:
        o = self._overlay()
        sel = self.timeline.sel_fx
        entry = None
        if sel:
            entries = self.player.entries.get(sel[0]) or []
            entry = entries[sel[1]] if sel[1] < len(entries) else None
        self.sel_card.setVisible(o is not None or entry is not None)
        if o is None and entry is None:
            return
        self._syncing = True
        is_text = o is not None and o.get("type") == "text"
        is_sound = o is None and sel[0] == "sfx"
        self.sel_title.setText({"text": "Texto elegido", "emoji": "Sticker elegido", "image": "Imagen elegida"}[o["type"]]
                               if o is not None else {"sfx": f"Sonido: {entry.get('name', '')}"[:44],
                                                      "zoom": "Golpe de zoom", "beep": "Pitido"}[sel[0]])
        for w, on in ((self.ov_text, is_text), (self.ov_color, is_text), (self.ov_size_lbl, o is not None),
                      (self.ov_size, o is not None), (self.ov_full, o is not None), (self.vol_lbl, is_sound),
                      (self.vol_sl, is_sound)):
            w.setVisible(on)
        if o is not None:
            if is_text and self.ov_text.text() != o.get("text", ""):
                self.ov_text.setText(o.get("text", ""))
            if is_text:
                self.ov_color.setCurrentIndex(max(0, self.ov_color.findData(o.get("color", "#FFFFFF"))))
            self.ov_size.setValue(int(round(o.get("s", 0.08) * 100)))
            self.ov_full.setChecked("b" not in o)
        elif is_sound:
            self.vol_sl.setValue(int(round(float(entry.get("vol", 0.6)) * 100)))
        self._syncing = False
        self.panel_scroll.ensureWidgetVisible(self.sel_card, 0, 0)

    # ---------------- subtítulos
    def _edit_word(self, key: str, rect) -> None:
        if not self.data:
            return
        self.player.pause()
        current = next((w.text for w in self.player.words if w.key == key), "")
        if self.word_box is not None and not self.word_box.closed:
            self.word_box.finish(True)
        box = WordEdit(key, current.strip(), self.timeline)
        width = max(170, rect.width() + 30)
        box.setGeometry(min(max(0, rect.x()), self.timeline.width() - width), rect.y(), width, rect.height())
        box.done_with.connect(self._word_done)
        box.show(); box.setFocus(); box.selectAll()
        self.word_box = box

    def _word_done(self, key: str, text: str) -> None:
        original = next((w.text for w in self.data["words"] if f"{w.start:.2f}" == key), None)
        if original is None:
            return
        fixes = dict(self.meta.get("word_edits") or {})
        if text == fixes.get(key, original.strip()):
            return
        self._push()
        if text == original.strip():
            fixes.pop(key, None)
        else:
            fixes[key] = text
        self.meta["word_edits"] = fixes
        self._changed()
        self.timeline.setFocus()

    # ---------------- clic derecho
    def _context(self, t: float, pos) -> None:
        if not self.player.items:
            return
        self._show_selection()
        menu = QMenu(self)
        menu.addAction("✂️ Dividir aquí", lambda: self.split(t))
        menu.addAction("🎣 Gancho desde aquí", lambda: self.hook_here(t))
        menu.addAction("🖼 Portada aquí", lambda: self.cover_here(t))
        menu.addSeparator()
        self._fill_sounds(menu.addMenu("🔊 Sonido aquí"), t)
        menu.addAction("🔍 Zoom aquí", lambda: self.add_zoom(t))
        menu.addAction("🤐 Pitido aquí", lambda: self.add_beep(t))
        menu.addAction("🔤 Texto aquí", lambda: self.add_text(t))
        i = self.timeline.sel
        if 0 <= i < len(self.player.items):
            menu.addSeparator()
            sub = menu.addMenu("Velocidad de este trozo")
            for v in edits.SPEEDS:
                sub.addAction(f"{v:g}×", lambda v=v, i=i: self.set_speed(v, i))
            menu.addAction("🗑 Eliminar este trozo", self.delete)
        menu.exec(pos)

    # ---------------- cámara
    def camera(self) -> None:
        if not self.data or self.player.frame is None or not self.player.fmt:
            return
        self.player.pause()
        info = self.data["info"]
        if info.is_vertical:
            self.status.setText("Este video ya es vertical: no hay cámara que separar.")
            return
        if not self.data.get("faces", True) and not self._ensure_faces(self.camera):
            return
        vis = self.data["vis"]
        frame = self.player.frame.copy()
        cam, game = render.split_boxes(info, vis, self.meta["start"], self.meta["end"], self.meta["source"],
                                       self.meta.get("cam_box"), self.meta.get("game_box"))
        self._push()
        dlg = CameraDialog(frame, info.width, info.height, cam, game, self)

        def live():
            self.meta["cam_box"], self.meta["game_box"] = dlg.boxes.fractions("cam"), dlg.boxes.fractions("game")
            self._changed()

        dlg.boxes.changed.connect(live)
        live()                                   # se ve ya en formato cámara arriba + juego abajo
        r = dlg.exec()
        if r == QDialog.Accepted:
            self.status.setText("Cámara y juego ajustados ✔")
        elif r == CameraDialog.AUTO:
            self.meta.pop("cam_box", None); self.meta.pop("game_box", None)
            self._changed()
        else:
            self._restore(self.history.pop())

    # ---------------- títulos
    def _undo_title(self) -> None:
        if len(self.title_history) > 1:
            self.title_history.pop()
        self.title_edit.setText(self.title_history[-1])

    def _suggest(self) -> None:
        if self.busy:
            return
        self.busy = True
        self.suggest_btn.setText("✨ Pensando…")
        meta, s, avoid = dict(self.meta), self.s, list(self.title_history)

        def job(wk):
            from ..pipeline import _active_profile, _any_title_profile, llm_title
            from ..titles import make_title
            profile = _active_profile(s)
            if profile is None or not profile.title_examples:
                profile = _any_title_profile()
            if llm.is_available() and s.use_llm:
                return llm_title(meta["source"], meta["start"], meta["end"], meta.get("text", ""), profile, avoid,
                                 log=wk.log.emit, temperature=0.9)
            return make_title(meta.get("text", ""), profile, seed=random.randint(0, 9999), avoid=set())

        def got(title):
            if title:
                self.title_history.append(title)
                self.title_edit.setText(title)

        def fin(ok, msg):
            self.busy = False
            self.suggest_btn.setText("✨ Título recomendado")
            self.ai_note.setText("" if ok else f"⚠️ {msg}")

        th, wk = start_worker(self, job)
        wk.log.connect(lambda t: self.ai_note.setText(t.splitlines()[-1][:120] if t else ""))
        wk.result.connect(got)
        wk.finished.connect(fin)
        th.start()

    # ---------------- guardar
    def _save(self) -> None:
        if self.word_box is not None and not self.word_box.closed:
            self.word_box.finish(True)
        if not Path(self.meta["source"]).exists():
            QMessageBox.information(self, "Chispa", "El video original ya no está."); return
        self.player.pause()
        m = copy.deepcopy(self.meta)
        if self.draft:
            review.set_cover_thumb(m)
            review.update_clip(m)
            self.dirty = False
            self.original = copy.deepcopy(m)
            self.save_btn.setEnabled(False)
            self.status.setText("Guardado ✔")
            self.saved.emit(m)
            return
        s = self.s

        def job(wk):
            from ..pipeline import render_from_meta
            with review.primer_plano():       # lo que se prepara de fondo espera a que acabe tu render
                return render_from_meta(m, s, log=wk.log.emit)

        self.save_btn.setEnabled(False)
        self.status.setText("Renderizando… ⏳")
        self.busy = True
        th, wk = start_worker(self, job)
        wk.result.connect(lambda meta: (setattr(self, "dirty", False), self.saved.emit(meta), self.accept()))

        def fin(ok, msg):
            self.busy = False
            if not ok:
                self.save_btn.setEnabled(True)
                self.status.setText(f"⚠️ {msg}")
        wk.finished.connect(fin)
        th.start()

    def reject(self) -> None:
        if self.busy and not self.draft and self.status.text().startswith("Renderizando"):
            return          # no se cierra a mitad del render
        if self.dirty:
            r = QMessageBox.question(self, "Chispa", "¿Guardar los cambios de este clip?",
                                     QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
            if r == QMessageBox.Cancel:
                return
            if r == QMessageBox.Save:
                if not self.draft:
                    self._save()
                    return
                self._save()
        self.player.release()
        super().reject()

    def closeEvent(self, e) -> None:
        e.ignore()
        self.reject()

    def done(self, r: int) -> None:
        self.player.release()
        super().done(r)

"""Ventana «Revisar y editar»: todos los clips pendientes, por video, con su reproductor. Solo los marcados en verde
se renderizan y salen a su carpeta."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (QAbstractButton, QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QProgressBar,
                               QPushButton, QScrollArea, QVBoxLayout, QWidget)

from .. import calentar, historial, review
from .common import fmt_t, label, start_worker
from .editor_pro import RATES, ProEditor, fmt_tc
from .player import ClipPlayer, timeline_items

GREEN = ("QPushButton { background:#EEEAF2; border:2px solid #C9C2D6; border-radius:12px; padding:8px 14px; }"
         "QPushButton:checked { background:#3ECF7A; border:2px solid #1FA457; color:white; }")


class ReviewCard(QFrame):
    watch = Signal(str)
    edit = Signal(str)
    drop = Signal(str)
    checked = Signal(str, bool)

    def __init__(self, meta: dict):
        super().__init__()
        self.id = meta["id"]
        self.setObjectName("card")
        lay = QHBoxLayout(self); lay.setContentsMargins(10, 10, 10, 10); lay.setSpacing(10)
        thumb = QLabel(); thumb.setFixedSize(124, 70); thumb.setAlignment(Qt.AlignCenter)
        thumb.setStyleSheet("background:#1E1A26; border-radius:8px;")
        if meta.get("thumb") and Path(meta["thumb"]).exists():
            pm = QPixmap(); pm.loadFromData(Path(meta["thumb"]).read_bytes())
            thumb.setPixmap(pm.scaled(124, 70, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        lay.addWidget(thumb, 0, Qt.AlignTop)
        col = QVBoxLayout(); col.setSpacing(4)
        top = QHBoxLayout()
        t = label(meta["title"], "", True); t.setStyleSheet("font-weight:700;")
        top.addWidget(t, 1); top.addWidget(label(f"★ {meta['score']:.0f}", "score"), 0, Qt.AlignTop)
        col.addLayout(top)
        items = timeline_items(meta)
        dur = sum(i["dur"] for i in items)
        cuts = sum(1 for i in items if i["kind"] == "main") - 1
        info = f"⏱ {fmt_tc(dur)} · del minuto {fmt_t(meta['start'])}"
        if cuts > 0:
            info += f" · ✂ {cuts} cortes"
        if any(i["kind"] == "hook" for i in items):
            info += " · 🎣 gancho"
        col.addWidget(label(info, "sub"))
        row = QHBoxLayout(); row.setSpacing(6)
        self.check = QPushButton(); self.check.setCheckable(True); self.check.setStyleSheet(GREEN)
        self.check.setChecked(bool(meta.get("selected")))
        self.check.setToolTip("En verde = se renderiza y va a su carpeta")
        self.check.toggled.connect(lambda on: (self._text(), self.checked.emit(self.id, on)))
        self._text()
        row.addWidget(self.check)
        for text, obj, sig, tip in (("▶ Ver", "soft", self.watch, "Verlo aquí al lado, sin renderizar"),
                                    ("✏️ Editor", "small", self.edit, "Cortar, alargar y cambiar el formato"),
                                    ("🗑", "danger", self.drop, "Quitarlo de la lista (tu video original no se toca)")):
            b = QPushButton(text); b.setObjectName(obj); b.setToolTip(tip)
            b.clicked.connect(lambda _=False, sig=sig: sig.emit(self.id))
            row.addWidget(b)
        row.addStretch(1)
        col.addLayout(row)
        lay.addLayout(col, 1)

    def set_current(self, on: bool) -> None:
        """Marco morado en el clip que estás viendo."""
        self.setStyleSheet("QFrame#card { border:3px solid #9B7FC8; }" if on else "")

    def _text(self) -> None:
        self.check.setText("✔ Se renderiza" if self.check.isChecked() else "○ Renderizar")


class ReviewWindow(QDialog):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.metas: dict[str, dict] = {}
        self.cards: dict[str, ReviewCard] = {}
        self.current = ""
        self.cursor = ""          # el clip sobre el que actúa el teclado
        self.worker = None
        self.setWindowTitle("Revisar y editar · Chispa")
        self.setWindowFlags(Qt.Window | Qt.WindowMaximizeButtonHint | Qt.WindowMinimizeButtonHint
                            | Qt.WindowCloseButtonHint)
        self.resize(1220, 820)
        self.setStyleSheet("QDialog { background:#FBF8F4; }")
        root = QVBoxLayout(self); root.setContentsMargins(16, 16, 16, 16); root.setSpacing(10)
        root.addWidget(label("Revisar y editar", "h1"))
        root.addWidget(label("Marca en verde los que quieras. Solo esos se renderizan y van a su carpeta; los demás se "
                             "quedan aquí hasta que los quites.", "sub", True))
        root.addWidget(label("Teclado: ↑ ↓ cambiar de clip · Enter marcar en verde · Espacio pausa · J más lento · "
                             "L más rápido · K normal · E editor · Supr quitar", "sub", True))
        mid = QHBoxLayout(); mid.setSpacing(12)
        self.area = QScrollArea(); self.area.setWidgetResizable(True)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        mid.addWidget(self.area, 3)
        side = QVBoxLayout()
        self.player = ClipPlayer()
        side.addWidget(self.player, 1)
        ctr = QHBoxLayout()
        self.play_btn = QPushButton("▶"); self.play_btn.setObjectName("soft"); self.play_btn.clicked.connect(self.player.toggle)
        self.time_lbl = label("", "sub")
        ctr.addWidget(self.play_btn); ctr.addWidget(self.time_lbl, 1)
        side.addLayout(ctr)
        mid.addLayout(side, 2)
        root.addLayout(mid, 1)
        self.bar = QProgressBar(); self.bar.setRange(0, 1000); self.bar.hide()
        root.addWidget(self.bar)
        self.note = label("", "sub", True)
        root.addWidget(self.note)
        bottom = QHBoxLayout()
        all_b = QPushButton("Marcar todos"); all_b.clicked.connect(lambda: self._mark_all(True))
        none_b = QPushButton("Desmarcar todos"); none_b.clicked.connect(lambda: self._mark_all(False))
        self.cancel_btn = QPushButton("Cancelar render"); self.cancel_btn.hide()
        self.cancel_btn.clicked.connect(lambda: self.worker and self.worker.cancel.set())
        self.render_btn = QPushButton(); self.render_btn.setObjectName("primary"); self.render_btn.clicked.connect(self._render)
        bottom.addWidget(all_b); bottom.addWidget(none_b); bottom.addStretch(1)
        bottom.addWidget(self.cancel_btn); bottom.addWidget(self.render_btn)
        root.addLayout(bottom)
        for b in self.findChildren(QPushButton):
            b.setAutoDefault(False)
        for w in (*self.findChildren(QAbstractButton), self.area):
            w.setFocusPolicy(Qt.NoFocus)          # así las teclas no las atrapa un botón
        for key, fn in (("Down", lambda: self._go(1)), ("Right", lambda: self._go(1)), ("Up", lambda: self._go(-1)),
                        ("Left", lambda: self._go(-1)), ("Return", self._toggle_mark), ("Enter", self._toggle_mark),
                        ("Space", self._space), ("K", self._normal), ("J", lambda: self._rate(-1)),
                        ("L", lambda: self._rate(1)), ("E", lambda: self.open_editor(self.cursor)),
                        ("Delete", lambda: self._drop(self.cursor))):
            QShortcut(QKeySequence(key), self, activated=fn)
        self.player.moved.connect(self._moved)
        self.player.state.connect(lambda on: self.play_btn.setText("⏸" if on else "▶"))
        self.reload()

    def reload(self) -> None:
        pos = self.area.verticalScrollBar().value()
        box = QWidget(); box.setObjectName("page"); lay = QVBoxLayout(box); lay.setSpacing(8)
        self.metas, self.cards = {}, {}
        projects = review.load_projects()
        for p in projects:
            head = label(f"🎞️ {p['name']}   ·   {len(p['clips'])} clips", "", True)
            head.setStyleSheet("font-size:12.5pt; font-weight:800; color:#9B7FC8; padding-top:8px;")
            lay.addWidget(head)
            for m in p["clips"]:
                self.metas[m["id"]] = m
                c = ReviewCard(m)
                c.watch.connect(self.watch)
                c.edit.connect(self.open_editor)
                c.drop.connect(self._drop)
                c.checked.connect(self._checked)
                self.cards[m["id"]] = c
                lay.addWidget(c)
        if not projects:
            lay.addWidget(label("No hay clips por revisar. Crea clips con «Sin revisión» desactivada ✨", "sub", True))
        lay.addStretch(1)
        for b in box.findChildren(QPushButton):
            b.setFocusPolicy(Qt.NoFocus)
            b.setAutoDefault(False)
        self.area.setWidget(box)
        self.area.verticalScrollBar().setValue(pos)
        if self.cursor not in self.metas:
            self.cursor = next(iter(self.metas), "")
        self._highlight()
        if self.current not in self.metas:
            self.current = ""
            self.player.set_message("Pulsa «▶ Ver» en un clip")
        self._count()

    # ---------------- teclado
    def _highlight(self) -> None:
        for cid, c in self.cards.items():
            c.set_current(cid == self.cursor)

    def _go(self, step: int) -> None:
        ids = list(self.cards)
        if not ids or self.worker:
            return
        if self.current != self.cursor:            # primera flecha: ver el que está señalado
            self.watch(self.cursor or ids[0])
            return
        i = min(len(ids) - 1, max(0, ids.index(self.cursor) + step))
        if ids[i] != self.cursor:
            self.watch(ids[i])

    def _toggle_mark(self) -> None:
        c = self.cards.get(self.cursor)
        if c and not self.worker:
            c.check.setChecked(not c.check.isChecked())

    def _space(self) -> None:
        if self.current != self.cursor or not self.player.data:
            self.watch(self.cursor)
        else:
            self.player.toggle()

    def _normal(self) -> None:
        self.player.set_rate(1.0)
        self._space()
        self._moved(self.player.t)

    def _rate(self, step: int) -> None:
        i = min(range(len(RATES)), key=lambda k: abs(RATES[k] - self.player.rate))
        self.player.set_rate(RATES[min(len(RATES) - 1, max(0, i + step))])
        if self.player.data and not self.player.playing:
            self.player.play()
        self._moved(self.player.t)

    def _moved(self, t: float) -> None:
        rate = f"   {self.player.rate:g}×" if self.player.rate != 1.0 else ""
        self.time_lbl.setText(f"{fmt_tc(t)} / {fmt_tc(self.player.total)}{rate}")

    def _count(self) -> None:
        n = sum(1 for m in self.metas.values() if m.get("selected"))
        self.render_btn.setText(f"🎬 Renderizar los marcados ({n})")
        self.render_btn.setEnabled(n > 0 and self.worker is None)

    def _checked(self, clip_id: str, on: bool) -> None:
        m = self.metas.get(clip_id)
        if m:
            m["selected"] = on
            review.update_clip(m)
            self._count()

    def _mark_all(self, on: bool) -> None:
        for c in self.cards.values():
            c.check.setChecked(on)

    def _drop(self, clip_id: str) -> None:
        m = self.metas.get(clip_id)
        if not m or self.worker:
            return
        box = QMessageBox(QMessageBox.Question, "Chispa", f"¿Quitar «{m['title']}» de la lista?\n\nEl clip no se "
                          "renderizará. Tu video original no se toca.\n\nSi me dices que no te gustó, aprendo a elegir "
                          "mejor la próxima vez.", parent=self)
        bad = box.addButton("👎 No me gustó", QMessageBox.DestructiveRole)
        only = box.addButton("Solo quitarlo", QMessageBox.AcceptRole)
        box.addButton("Cancelar", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() not in (bad, only):
            return
        if box.clickedButton() is bad:
            review.learn(m, False)
        ids = list(self.cards)
        i = ids.index(clip_id)
        self.cursor = ids[i + 1] if i + 1 < len(ids) else ids[i - 1] if i else ""
        review.remove_clip(clip_id)
        historial.contar(clip_id, "rechazados")
        self.reload()

    def watch(self, clip_id: str) -> None:
        m = self.metas.get(clip_id)
        if not m:
            return
        self.cursor = clip_id
        self._highlight()
        self.area.ensureWidgetVisible(self.cards[clip_id], 0, 8)
        if clip_id == self.current and self.player.data:
            self.player.seek(0); self.player.play(); return
        self.current = clip_id
        self.player.set_message("Preparando el clip…")
        s = review.settings_for(m, self.owner.s)

        def job(wk):
            return review.load_data(m, s, log=wk.log.emit)

        def got(data):
            if self.current == clip_id and self.isVisible():
                self.player.load(self.metas.get(clip_id, m), s, data)
                self.player.play()

        def fin(ok, msg):
            if not ok and self.current == clip_id:
                self.player.set_message(f"⚠️ {msg}")

        th, wk = start_worker(self, job)
        wk.result.connect(got)
        wk.finished.connect(fin)
        th.start()
        try:      # los siguientes de la lista, preparados de fondo
            ids = list(self.metas)
            i = ids.index(clip_id)
            calentar.pedir([self.metas[x] for x in ids[i + 1:] + ids[:i]], self.owner.s, primero=True, limite=30)
        except Exception:  # noqa: BLE001
            pass

    def open_editor(self, clip_id: str) -> None:
        m = self.metas.get(clip_id)
        if not m or self.worker:
            return
        self.player.pause()
        self.cursor = clip_id
        self._highlight()
        dlg = ProEditor(m, self.owner.s, self)
        dlg.exec()
        self.current = ""
        self.reload()

    def _render(self) -> None:
        if self.worker:
            return
        if self.owner.running:
            QMessageBox.information(self, "Chispa", "Espera a que termine el trabajo en curso y vuelve a pulsar.")
            return
        metas = [m for m in self.metas.values() if m.get("selected")]
        if not metas:
            return
        self.owner._collect_settings()
        base = self.owner.s
        self.player.set_message("Renderizando…")
        self.current = ""

        def job(wk):
            return review.render_selected(metas, base, wk.progress.emit, wk.log.emit, wk.cancel, on_clip=wk.clip.emit)

        def done(res):
            good, bad = res
            self.note.setText(f"✅ {good} clips renderizados y en su carpeta (los ves en «Mis clips»)."
                              + (f" {bad} fallaron y siguen aquí." if bad else "")
                              + (" Apunté que esos momentos te gustaron." if good else ""))

        def fin(ok, msg):
            self.worker = None
            self.owner.running = False
            self.owner.go_btn.setEnabled(True)
            self.bar.hide(); self.cancel_btn.hide()
            if not ok:
                self.note.setText(f"⚠️ {msg}")
            self.reload()
            self.owner.refresh_pending()

        self.owner.running = True
        self.owner.go_btn.setEnabled(False)
        th, wk = start_worker(self, job)
        self.worker = wk
        wk.progress.connect(lambda p, t: (self.bar.setValue(int(p * 1000)), self.bar.setFormat(f"{p:.0%} · {t}")))
        wk.log.connect(lambda t: (self.note.setText(t.splitlines()[-1][:200] if t else ""),
                                  self.owner.log.appendPlainText(t)))
        wk.clip.connect(self.owner._add_result)
        wk.result.connect(done)
        wk.finished.connect(fin)
        self.bar.setValue(0); self.bar.show(); self.cancel_btn.show()
        self._count()
        th.start()

    def done(self, r: int) -> None:
        self.current = ""
        self.player.release()
        self.player.set_message("Pulsa «▶ Ver» en un clip")
        super().done(r)

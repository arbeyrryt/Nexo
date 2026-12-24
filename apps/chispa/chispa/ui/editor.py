"""Mini editor: revisar un clip, ajustar inicio/fin, cambiar el título (con botón de título recomendado por IA)
y volver a exportarlo."""
from __future__ import annotations

import json
import random
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QGridLayout, QHBoxLayout, QLineEdit,
                               QMessageBox, QPushButton, QSlider, QVBoxLayout)

from .. import llm
from ..config import Settings
from .common import LAYOUTS, LOGOS, SUB_STYLES, card, fmt_t, label, start_worker

MARGIN = 15.0  # segundos de contexto alrededor del clip en el reproductor


class ClipEditor(QDialog):
    saved = Signal(dict)

    def __init__(self, meta: dict, settings: Settings, parent=None):
        super().__init__(parent)
        self.meta = dict(meta)
        self.s = settings
        self.busy = False
        self.title_history: list[str] = [meta["title"]]
        self.has_source = Path(meta.get("source", "")).exists()
        self.setWindowTitle("Editar clip · Chispa")
        self.resize(1180, 760)
        self.setObjectName("page")

        root = QHBoxLayout(self); root.setContentsMargins(22, 22, 22, 22); root.setSpacing(18)

        # ---------- reproductor
        left = QVBoxLayout()
        self.video = QVideoWidget(); self.video.setMinimumSize(380, 600)
        self.video.setStyleSheet("background:#1E1A26; border-radius:16px;")
        self.player = QMediaPlayer(self); self.audio = QAudioOutput(self); self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        left.addWidget(self.video, 1)
        self.slider = QSlider(Qt.Horizontal); self.slider.sliderMoved.connect(self._seek)
        left.addWidget(self.slider)
        ctr = QHBoxLayout()
        self.play_btn = QPushButton("▶ Reproducir tramo"); self.play_btn.setObjectName("soft")
        self.play_btn.clicked.connect(self._toggle_play)
        self.loop_cb = QCheckBox("Repetir"); self.loop_cb.setChecked(True)
        self.time_lbl = label("", "sub")
        self.view_cb = QComboBox()
        if self.has_source:
            self.view_cb.addItem("Ver vídeo original (para recortar)", "src")
        self.view_cb.addItem("Ver clip exportado", "out")
        self.view_cb.currentIndexChanged.connect(self._load_media)
        ctr.addWidget(self.play_btn); ctr.addWidget(self.loop_cb); ctr.addWidget(self.time_lbl, 1); ctr.addWidget(self.view_cb)
        left.addLayout(ctr)
        root.addLayout(left, 5)

        # ---------- panel de edición
        right = QVBoxLayout(); right.setSpacing(12)
        right.addWidget(label("Editar clip", "h1"))

        self.title_edit = QLineEdit(meta["title"]); self.title_edit.setClearButtonEnabled(True)
        self.suggest_btn = QPushButton("✨ Título recomendado"); self.suggest_btn.setObjectName("primary")
        self.suggest_btn.setToolTip("La IA mira el vídeo y escucha lo que se dice para proponerte un título.\n"
                                    "Si no te gusta, vuelve a pulsar o bórralo.")
        self.suggest_btn.clicked.connect(self._suggest)
        self.undo_btn = QPushButton("↩"); self.undo_btn.setToolTip("Volver al título anterior")
        self.undo_btn.setFixedWidth(44); self.undo_btn.clicked.connect(self._undo_title)
        trow = QHBoxLayout(); trow.addWidget(self.title_edit, 1); trow.addWidget(self.undo_btn)
        self.ai_note = label("", "sub", True)
        right.addWidget(card(label("Título"), trow, self.suggest_btn, self.ai_note))

        g = QGridLayout(); g.setVerticalSpacing(8)
        self.start_sb = self._time_spin(meta["start"]); self.end_sb = self._time_spin(meta["end"])
        for row, (name, sb) in enumerate((("Inicio", self.start_sb), ("Fin", self.end_sb))):
            g.addWidget(label(name), row, 0); g.addWidget(sb, row, 1)
            for col, (txt, d) in enumerate((("−1s", -1.0), ("+1s", 1.0)), 2):
                b = QPushButton(txt); b.setFixedWidth(56); b.clicked.connect(lambda _=False, sb=sb, d=d: sb.setValue(sb.value() + d))
                g.addWidget(b, row, col)
            mark = QPushButton("📍 Aquí"); mark.setToolTip("Usar la posición actual del reproductor")
            mark.clicked.connect(lambda _=False, sb=sb: sb.setValue(self._abs_pos()))
            g.addWidget(mark, row, 4)
        self.dur_lbl = label("", "sub")
        g.addWidget(self.dur_lbl, 2, 0, 1, 5)
        self.start_sb.valueChanged.connect(self._range_changed); self.end_sb.valueChanged.connect(self._range_changed)
        right.addWidget(card(label("Recorte (segundos del vídeo original)"), g))

        f = QGridLayout(); f.setVerticalSpacing(8)
        self.layout_cb = QComboBox()
        for k, t in LAYOUTS:
            self.layout_cb.addItem(t, k)
        self.layout_cb.setCurrentIndex(max(0, self.layout_cb.findData(meta.get("layout_req", "auto"))))
        self.subs_cb = QComboBox()
        for k, t in SUB_STYLES:
            self.subs_cb.addItem(t, k)
        self.subs_cb.setCurrentIndex(max(0, self.subs_cb.findData(meta.get("sub_style", "mio"))))
        self.logo_cb = QComboBox()
        for k, t in LOGOS:
            self.logo_cb.addItem(t, k)
        self.logo_cb.setCurrentIndex(self.logo_cb.findData("poner" if meta.get("logo", True) else "no"))
        self.logo_cb.setToolTip("Solo cuenta con «Mi formato». Si el vídeo ya trae tu logo grabado de OBS, ese se queda.")
        self.hook_cb = QCheckBox("Título en pantalla al inicio"); self.hook_cb.setChecked(meta.get("hook_on", True))
        self.cuts_cb = QCheckBox("✂️ Cortes como los míos"); self.cuts_cb.setChecked(bool(meta.get("jump_cuts", False)))
        self.cuts_cb.setToolTip("Quita los silencios entre frases como haces tú (salvo si pasa algo en pantalla).")
        self.ghook_cb = QCheckBox("🎣 Empezar con gancho"); self.ghook_cb.setChecked(bool(meta.get("open_hook", False)))
        self.ghook_cb.setToolTip("El clip empieza con su mejor momento y luego arranca desde el principio.\n"
                                 "Se queda el gancho que eligió la IA; si cambias el inicio o el fin y ya no cabe, "
                                 "se elige el momento más fuerte.")
        f.addWidget(label("Formato"), 0, 0); f.addWidget(self.layout_cb, 0, 1)
        f.addWidget(label("Subtítulos"), 1, 0); f.addWidget(self.subs_cb, 1, 1)
        f.addWidget(label("Logo"), 2, 0); f.addWidget(self.logo_cb, 2, 1)
        f.addWidget(self.hook_cb, 3, 0, 1, 2)
        f.addWidget(self.cuts_cb, 5, 0, 1, 2); f.addWidget(self.ghook_cb, 6, 0, 1, 2)
        right.addWidget(card(f))
        right.addStretch(1)

        self.status = label("", "sub", True)
        right.addWidget(self.status)
        btns = QHBoxLayout()
        self.save_btn = QPushButton("💾 Guardar y exportar"); self.save_btn.setObjectName("primary")
        self.save_btn.clicked.connect(self._save)
        cancel = QPushButton("Cerrar"); cancel.clicked.connect(self.reject)
        btns.addWidget(self.save_btn, 1); btns.addWidget(cancel)
        right.addLayout(btns)
        if not self.has_source:
            for w in (self.start_sb, self.end_sb, self.layout_cb, self.subs_cb, self.logo_cb, self.hook_cb,
                      self.cuts_cb, self.ghook_cb):
                w.setEnabled(False)
            self.status.setText("ℹ️ El vídeo original ya no está: solo puedes cambiar el título (se renombra el archivo).")
            self.save_btn.setText("💾 Guardar título")
        root.addLayout(right, 4)

        if not llm.is_available():
            self.ai_note.setText("Sin la IA descargada propongo títulos con reglas básicas. "
                                 "Descárgala en Ajustes para títulos mucho mejores.")
        self.player.positionChanged.connect(self._on_pos)
        self._range_changed()
        self._load_media()

    # ---------------- reproductor
    def _time_spin(self, v: float) -> QDoubleSpinBox:
        sb = QDoubleSpinBox(); sb.setDecimals(1); sb.setRange(0, max(v + 3600, self.meta.get("duration_src", v + 600)))
        sb.setSingleStep(0.5); sb.setSuffix(" s"); sb.setValue(v)
        sb.setButtonSymbols(QDoubleSpinBox.NoButtons); sb.setAlignment(Qt.AlignCenter)
        return sb

    def _mode(self) -> str:
        return self.view_cb.currentData()

    def _load_media(self):
        src = self.meta["source"] if self._mode() == "src" else self.meta["file"]
        self.player.setSource(QUrl.fromLocalFile(src))
        self.player.setPosition(int(self._win_start() * 1000))
        self._update_slider_range()

    def _win_start(self) -> float:
        return max(0.0, self.start_sb.value() - MARGIN) if self._mode() == "src" else 0.0

    def _win_end(self) -> float:
        if self._mode() == "src":
            return self.end_sb.value() + MARGIN
        return (self.player.duration() or 600_000) / 1000

    def _update_slider_range(self):
        self.slider.setRange(int(self._win_start() * 1000), int(self._win_end() * 1000))

    def _abs_pos(self) -> float:
        return self.player.position() / 1000 if self._mode() == "src" else self.start_sb.value() + self.player.position() / 1000

    def _seek(self, ms: int):
        self.player.setPosition(ms)

    def _toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause(); self.play_btn.setText("▶ Reproducir tramo")
        else:
            if self._mode() == "src" and not (self.start_sb.value() <= self._abs_pos() < self.end_sb.value()):
                self.player.setPosition(int(self.start_sb.value() * 1000))
            self.player.play(); self.play_btn.setText("⏸ Pausa")

    def _on_pos(self, ms: int):
        if not self.slider.isSliderDown():
            self.slider.setValue(ms)
        a = self._abs_pos()
        self.time_lbl.setText(f"{fmt_t(a)}  ·  clip {a - self.start_sb.value():+.1f}s")
        if self._mode() == "src" and a >= self.end_sb.value() and self.player.playbackState() == QMediaPlayer.PlayingState:
            if self.loop_cb.isChecked():
                self.player.setPosition(int(self.start_sb.value() * 1000))
            else:
                self.player.pause(); self.play_btn.setText("▶ Reproducir tramo")

    def _range_changed(self):
        d = self.end_sb.value() - self.start_sb.value()
        self.dur_lbl.setText(f"Duración: {d:.1f} s" + ("  ⚠️ el fin debe ir después del inicio" if d <= 1 else ""))
        self._update_slider_range()

    # ---------------- títulos
    def _undo_title(self):
        if len(self.title_history) > 1:
            self.title_history.pop()
        self.title_edit.setText(self.title_history[-1])

    def _suggest(self):
        if self.busy:
            return
        self.busy = True
        self.suggest_btn.setEnabled(False); self.suggest_btn.setText("✨ Pensando…")
        meta, s = dict(self.meta), self.s
        start, end = self.start_sb.value(), self.end_sb.value()
        avoid = list(self.title_history)

        def job(wk):
            from ..pipeline import _active_profile, _any_title_profile, llm_title
            from ..titles import make_title
            from .. import stats
            profile = _active_profile(s)
            if profile is None or not profile.title_examples:
                profile = _any_title_profile()
            if llm.is_available() and s.use_llm and Path(meta["source"]).exists():
                return llm_title(meta["source"], start, end, meta.get("text", ""), profile, avoid, log=wk.log.emit,
                                 temperature=0.9)
            if llm.is_available() and s.use_llm:   # sin original: miramos el clip exportado
                from ..media import grab_frames
                frames = grab_frames(meta["file"], [1.0, (end - start) / 2, max(1.0, end - start - 1)])
                return llm.suggest_title(llm.LocalLLM.get(wk.log.emit), meta.get("text", ""), frames,
                                         profile.title_examples if profile else None, avoid, 0.9,
                                         weights=stats.boosted(profile.title_examples, profile.title_weights)
                                         if profile else None,
                                         guide=getattr(profile, "title_guide", "") or "",
                                         lessons=getattr(profile, "title_lessons", None))
            return make_title(meta.get("text", ""), profile, seed=random.randint(0, 9999), avoid=set())

        th, wk = start_worker(self, job)
        wk.log.connect(lambda m: self.ai_note.setText(m.splitlines()[-1][:140] if m else ""))
        wk.result.connect(self._got_title)

        def fin(ok, msg):
            self.busy = False
            self.suggest_btn.setEnabled(True); self.suggest_btn.setText("✨ Título recomendado")
            if not ok:
                self.ai_note.setText(f"⚠️ {msg}")
        wk.finished.connect(fin)
        th.start()

    def _got_title(self, title):
        if title:
            self.title_history.append(title)
            self.title_edit.setText(title)
            self.ai_note.setText("¿No te convence? Pulsa otra vez para otra idea, o ↩ para volver.")

    # ---------------- guardar
    def _save(self):
        title = self.title_edit.text().strip()
        if not title:
            QMessageBox.information(self, "Chispa", "Escribe un título (o pide uno recomendado ✨)."); return
        if self.end_sb.value() - self.start_sb.value() <= 1:
            QMessageBox.information(self, "Chispa", "El fin debe ir al menos 1 s después del inicio."); return
        self.player.stop(); self.player.setSource(QUrl())   # libera el archivo para poder reemplazarlo
        m = dict(self.meta)
        m.update(title=title, start=round(self.start_sb.value(), 2), end=round(self.end_sb.value(), 2),
                 layout_req=self.layout_cb.currentData(), sub_style=self.subs_cb.currentData(),
                 hook_on=self.hook_cb.isChecked(), outro=False,
                 logo=self.logo_cb.currentData() != "no", jump_cuts=self.cuts_cb.isChecked(),
                 open_hook=self.ghook_cb.isChecked())
        s = self.s
        has_source = self.has_source

        def job(wk):
            if has_source:
                from ..pipeline import render_from_meta
                return render_from_meta(m, s, log=wk.log.emit)
            return rename_only(m)

        self.save_btn.setEnabled(False); self.status.setText("Exportando… ⏳")
        th, wk = start_worker(self, job)
        wk.log.connect(lambda t: self.status.setText(t.splitlines()[-1][:160] if t else ""))
        wk.result.connect(lambda meta: (self.saved.emit(meta), self.accept()))

        def fin(ok, msg):
            self.save_btn.setEnabled(True)
            if not ok:
                self.status.setText(f"⚠️ {msg}")
                self._load_media()
        wk.finished.connect(fin)
        th.start()

    def closeEvent(self, e):
        self.player.stop()
        super().closeEvent(e)

    def reject(self):
        self.player.stop()
        super().reject()


def rename_only(meta: dict) -> dict:
    from ..naming import side, side_existing, unique_mp4
    from ..pipeline import _update_summary

    old = Path(meta["file"])
    new = unique_mp4(old.parent, meta["title"], keep=old)   # el archivo se llama igual que el título
    if old != new:
        old.replace(new)
        for ext in (".jpg", ".json"):
            p = side_existing(old, ext)
            if p is not None and p.exists():
                import shutil
                shutil.move(str(p), str(side(new, ext)))      # puede estar en otro disco (clips antiguos)
    jpg = side(new, ".jpg")
    meta.update(file=str(new), thumb=str(jpg) if jpg.exists() else "")
    side(new, ".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    _update_summary(new.parent, meta, old)
    return meta


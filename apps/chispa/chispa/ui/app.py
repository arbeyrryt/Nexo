"""Interfaz de escritorio de Chispa (PySide6)."""
from __future__ import annotations

import json
import sys
import time
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QFile, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QGuiApplication, QIcon, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QHeaderView, QTableWidget, QTableWidgetItem,
                               QApplication, QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFrame,
                               QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QTreeWidget, QTreeWidgetItem, QTreeWidgetItemIterator, QMainWindow, QMenu,
                               QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSpinBox,
                               QStackedWidget, QSystemTrayIcon, QVBoxLayout, QWidget)

from .. import calentar, feedback, historial, llm, review, stats
from ..config import profiles_dir, APP_NAME, APP_TAGLINE, VERSION, VIDEO_EXTS, Settings, app_root
from ..games import DEFAULT_GAMES
from ..style import StyleProfile
from ..watcher import FolderWatcher
from .common import _anotar
from .common import LAYOUTS, LOGOS, PERF_MODES, SUB_STYLES, card, fmt_t, label, start_worker
from .editor_pro import ProEditor
from . import mis_clips
from .monitor import ResourceBar
from .review_window import ReviewWindow
from .style_editor import StyleEditor
from .theme import QSS
from .visualizer import Visualizer


def page(title: str, subtitle: str) -> tuple[QWidget, QVBoxLayout]:
    w = QWidget(); w.setObjectName("page")
    lay = QVBoxLayout(w); lay.setContentsMargins(34, 28, 34, 28); lay.setSpacing(16)
    lay.addWidget(label(title, "h1")); lay.addWidget(label(subtitle, "sub", True))
    return w, lay


class DropZone(QFrame):
    files_dropped = Signal(list)

    def __init__(self):
        super().__init__()
        self.setObjectName("drop"); self.setAcceptDrops(True); self.setMinimumHeight(150)
        lay = QVBoxLayout(self); lay.setAlignment(Qt.AlignCenter)
        big = label("🎬"); big.setStyleSheet("font-size: 34pt;"); big.setAlignment(Qt.AlignCenter)
        t = label("Arrastra aquí tus directos o vídeos"); t.setStyleSheet("font-size: 13pt; font-weight:700;")
        t.setAlignment(Qt.AlignCenter)
        s = label("o haz clic para elegirlos · mp4, mkv, mov, flv, ts…", "sub"); s.setAlignment(Qt.AlignCenter)
        for x in (big, t, s):
            lay.addWidget(x)
        self.setCursor(Qt.PointingHandCursor)

    def _set_hover(self, v: bool):
        self.setProperty("hover", "true" if v else "false"); self.style().unpolish(self); self.style().polish(self)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction(); self._set_hover(True)

    def dragLeaveEvent(self, e):
        self._set_hover(False)

    def dropEvent(self, e):
        self._set_hover(False)
        files = []
        for u in e.mimeData().urls():
            p = Path(u.toLocalFile())
            if p.is_dir():
                files += [str(x) for x in p.rglob("*") if x.suffix.lower() in VIDEO_EXTS]
            elif p.suffix.lower() in VIDEO_EXTS:
                files.append(str(p))
        if files:
            self.files_dropped.emit(files)

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            e.ignore()
            return
        files, _ = QFileDialog.getOpenFileNames(self, "Elige vídeos", "",
                                                "Vídeos (" + " ".join("*" + x for x in VIDEO_EXTS) + ")")
        if files:
            self.files_dropped.emit(files)


class ClipCard(QFrame):
    def __init__(self, meta: dict, owner: "MainWindow", entry: dict | None = None):
        super().__init__()
        self.owner = owner
        self.entry = entry          # su sitio en la pestaña del directo (para que la lista sepa del clip editado)
        self.setObjectName("card")
        self.lay = QHBoxLayout(self); self.lay.setContentsMargins(14, 14, 14, 14); self.lay.setSpacing(14)
        self.build(meta)

    def build(self, meta: dict):
        self.meta = meta
        if self.entry is not None:
            self.entry["meta"] = meta
        while self.lay.count():
            it = self.lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
            elif it.layout():
                _clear_layout(it.layout())
        thumb = QLabel(); thumb.setFixedSize(108, 192); thumb.setAlignment(Qt.AlignCenter)
        thumb.setStyleSheet("background:#F4EEFA; border-radius:12px;")
        if meta.get("thumb") and Path(meta["thumb"]).exists():
            pm = QPixmap(); pm.loadFromData(Path(meta["thumb"]).read_bytes())   # sin caché: refleja re-exportaciones
            thumb.setPixmap(pm.scaled(108, 192, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        else:
            thumb.setText("🎞️")
        self.sel_cb = QCheckBox(); self.sel_cb.setToolTip("Seleccionar este clip")
        self.sel_cb.toggled.connect(lambda on: self.owner.card_selected(self.meta["file"], on))
        self.lay.addWidget(self.sel_cb)
        self.set_sel_mode(getattr(self.owner, "sel_mode", False))
        self.lay.addWidget(thumb)

        col = QVBoxLayout(); col.setSpacing(6)
        top = QHBoxLayout()
        title = label(meta["title"]); title.setStyleSheet("font-size:12pt; font-weight:700;"); title.setWordWrap(True)
        top.addWidget(title, 1)
        top.addWidget(label(f"★ {meta['score']:.0f}", "score"))
        col.addLayout(top)
        dur = meta["end"] - meta["start"]
        col.addWidget(label(f"⏱ {dur:.0f}s · desde {fmt_t(meta['start'])} · formato {meta.get('layout', '')}", "sub"))
        chips = QHBoxLayout(); chips.setSpacing(6)
        for r in meta.get("reasons", []):
            chips.addWidget(label(r, "chip"))
        chips.addStretch(1); col.addLayout(chips)
        text = meta.get("text", "")
        col.addWidget(label("“" + text[:220] + ("…" if len(text) > 220 else "") + "”", "sub", True))
        col.addStretch(1)
        btns = QHBoxLayout(); btns.setSpacing(8)
        play = QPushButton("▶ Ver"); play.setObjectName("soft")
        play.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(self.meta["file"])))
        edit = QPushButton("✏️ Editar"); edit.setObjectName("primary"); edit.setStyleSheet("padding: 9px 16px; font-size: 10.5pt;")
        edit.clicked.connect(lambda: self.owner.open_editor(self))
        folder = QPushButton("📁")
        folder.setToolTip("Abrir carpeta")
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(self.meta["file"]).parent))))
        copy = QPushButton("📋 Copiar título")
        copy.clicked.connect(lambda: (QGuiApplication.clipboard().setText(
            self.meta["title"] + "\n\n" + " ".join(self.meta.get("hashtags", []))), self.owner.toast("Título copiado 📋")))
        self.like = QPushButton("👍"); self.like.setObjectName("like"); self.like.setCheckable(True)
        self.dislike = QPushButton("👎"); self.dislike.setObjectName("dislike"); self.dislike.setCheckable(True)
        self.like.clicked.connect(lambda: self._rate(True))
        self.dislike.clicked.connect(lambda: self._rate(False))
        trash = QPushButton("🗑"); trash.setObjectName("danger")
        trash.setToolTip("Eliminar este clip: lo manda a la papelera de reciclaje (se borra de su carpeta)")
        trash.clicked.connect(lambda: self.owner.delete_clips([self.meta["file"]]))
        for b in (play, edit, copy, folder, trash):
            btns.addWidget(b)
        btns.addStretch(1); btns.addWidget(self.like); btns.addWidget(self.dislike)
        col.addLayout(btns)
        self.lay.addLayout(col, 1)

    def set_sel_mode(self, on: bool):
        self.sel_cb.setVisible(on)
        self.sync_sel()

    def sync_sel(self):
        self.sel_cb.blockSignals(True)
        self.sel_cb.setChecked(self.meta["file"] in getattr(self.owner, "_sel", ()))
        self.sel_cb.blockSignals(False)

    def mousePressEvent(self, e):
        # en «Seleccionar varios», un clic en la tarjeta la marca o desmarca
        if e.button() == Qt.LeftButton and getattr(self.owner, "sel_mode", False):
            self.sel_cb.toggle()
            e.accept()
            return
        super().mousePressEvent(e)

    def _rate(self, liked: bool):
        self.like.setChecked(liked); self.dislike.setChecked(not liked)
        n = feedback.add_rating(self.meta, liked)
        win = self.window()
        if hasattr(win, "refresh_ratings"):
            win.refresh_ratings()
        self.owner.toast(f"Gracias 💜 Chispa aprende de tus valoraciones ({n} en total)")


def _clear_layout(lay):
    while lay.count():
        it = lay.takeAt(0)
        if it.widget():
            it.widget().deleteLater()
        elif it.layout():
            _clear_layout(it.layout())


# ------------------------------------------------------------------ ventana principal
class MainWindow(QMainWindow):
    estado_listo = Signal(str, object)      # qué ha aprendido ya un estilo (se calcula en segundo plano)
    def __init__(self):
        super().__init__()
        self.s = Settings.load()
        self.queue: list[dict] = []     # {"path", "preset" ("" = la de la ventana), "ia" ("" = la de Ajustes)}
        self.running = False
        self._cola: list[dict] = []          # trabajos de estilos esperando su turno (de uno en uno)
        self._actual: dict | None = None     # el trabajo de estilo que se está haciendo
        self._estados: dict = {}             # estilo → lo que ya aprendió y lo que le falta
        self._est_calc: set = set()
        self.estado_listo.connect(self._on_estado)
        self.worker = None
        self.quitting = False
        self.watcher = FolderWatcher()
        self.setWindowTitle(f"{APP_NAME} · {APP_TAGLINE}")
        icon_path = app_root() / "assets" / "chispa.ico"
        self.icon = QIcon(str(icon_path)) if icon_path.exists() else QIcon()
        self.setWindowIcon(self.icon)
        self.resize(1240, 840)

        root = QWidget(); hl = QHBoxLayout(root); hl.setContentsMargins(0, 0, 0, 0); hl.setSpacing(0)
        side = QWidget(); side.setObjectName("sidebar"); side.setFixedWidth(220)
        sl = QVBoxLayout(side); sl.setContentsMargins(12, 8, 12, 16); sl.setSpacing(6)
        sl.addWidget(label("✦ Chispa", "logo")); sl.addWidget(label(APP_TAGLINE, "tagline", True))
        self.stack = QStackedWidget()
        self.nav_group = QButtonGroup(self); self.nav_group.setExclusive(True)
        pages = [("✨  Crear clips", self._page_create()), ("🎞️  Mis clips", self._page_results()),
                 ("🧠  Entrenar mi estilo", self._page_train()), ("⚙️  Ajustes", self._page_settings()),
                 ("📊  Historial", self._page_history())]
        for i, (name, w) in enumerate(pages):
            b = QPushButton(name); b.setObjectName("nav"); b.setCheckable(True)
            b.clicked.connect(lambda _=False, i=i: self.go(i))
            self.nav_group.addButton(b, i); sl.addWidget(b); self.stack.addWidget(w)
        self.review_nav = QPushButton("✂️  Revisar y editar"); self.review_nav.setObjectName("nav")
        self.review_nav.clicked.connect(lambda _=False: self.open_review())
        sl.insertWidget(sl.indexOf(self.nav_group.button(1)) + 1, self.review_nav)
        self.review_win = None
        sl.addStretch(1)
        self.watch_badge = label("", "chip", True); self.watch_badge.hide()
        sl.addWidget(self.watch_badge)
        self.status = label(f"v{VERSION}", "status", True); sl.addWidget(self.status)
        hl.addWidget(side); hl.addWidget(self.stack, 1)
        self.setCentralWidget(root)

        self._setup_tray()
        self.watch_timer = QTimer(self); self.watch_timer.setInterval(30_000); self.watch_timer.timeout.connect(self._watch_tick)
        self._apply_watch_state(initial=True)

        self.go(0)
        self._load_previous_results()
        self._refresh_train_info()
        self.refresh_pending()
        review.clean_proxies()
        # el editor de «Mis clips» al instante: lo de cada clip se prepara de fondo (y se aparta si estás trabajando)
        calentar.ocupado_si(lambda: bool(getattr(self, "running", False)))
        # la bandeja que llena otra app: al abrir y cada ~5 s
        self.inbox_timer = QTimer(self); self.inbox_timer.setInterval(5000)
        self.inbox_timer.timeout.connect(self._tick_bandeja); self.inbox_timer.start()
        QTimer.singleShot(1000, self._tick_bandeja)

    def _tick_bandeja(self):
        """Los videos que otra app dejó en la bandeja de Chispa pasan a la cola, y se vacía lo consumido."""
        try:
            items = historial.leer_bandeja_chispa()
            if not items:
                return
            en_cola = {historial._norm(e["path"]) for e in self.queue}
            consumidos, nuevos, repetidos = [], [], []
            mapa = None
            for it in items:
                r = str(it["ruta"])
                if not Path(r).exists():       # quizá aún se está guardando: se queda un día, luego se descarta
                    try:
                        t = float(it.get("t") or time.time())
                    except (TypeError, ValueError):
                        t = time.time()
                    if time.time() - t > 86400:
                        consumidos.append(r)
                    continue
                consumidos.append(r)
                k = historial._norm(r)
                if not historial.es_video(r) or k in en_cola:
                    continue
                if mapa is None:
                    mapa = historial.procesados(self.s.output_dir)
                if historial.ya_procesado(r, mapa):
                    repetidos.append(r)
                    continue
                en_cola.add(k); nuevos.append(r)
            if nuevos:
                for r in nuevos:
                    self.queue.append({"path": r, "preset": "", "ia": ""})
                self._render_queue()
                self.log.appendPlainText(f"📥 De otra app: {len(nuevos)} video(s) añadidos a la cola: "
                                         + ", ".join(Path(r).name for r in nuevos))
                self.toast(f"📥 {len(nuevos)} video(s) de otra app en la cola")
            if repetidos:
                self.log.appendPlainText("📥 De otra app, ya procesados (no los repito): "
                                         + ", ".join(Path(r).name for r in repetidos))
            if consumidos:
                historial.consumir_bandeja_chispa(consumidos)
        except Exception:  # noqa: BLE001  la bandeja nunca debe molestar al resto de la app
            pass

    def refresh_pending(self):
        n = review.pending_count()
        self.review_nav.setText(f"✂️  Revisar y editar ({n})" if n else "✂️  Revisar y editar")

    def open_review(self):
        if self.review_win is None:
            self.review_win = ReviewWindow(self)
        elif not self.review_win.worker:
            self.review_win.reload()
        self.review_win.show(); self.review_win.raise_(); self.review_win.activateWindow()

    def go(self, i: int):
        self.stack.setCurrentIndex(i); self.nav_group.button(i).setChecked(True)
        if i == 2:
            self._refresh_train_info()
        if i == 3:
            self._refresh_llm_state()
        if i == 4:
            self._refresh_history()

    def toast(self, msg: str):
        self.statusBar().showMessage(msg, 5000)

    # ---------------- bandeja del sistema (para el modo vigilante)
    def _setup_tray(self):
        self.tray = QSystemTrayIcon(self.icon, self)
        self.tray.setToolTip(f"{APP_NAME} · {APP_TAGLINE}")
        menu = QMenu()
        a_open = QAction("Abrir Chispa", self); a_open.triggered.connect(self._show_from_tray)
        a_quit = QAction("Salir", self); a_quit.triggered.connect(self._quit)
        menu.addAction(a_open); menu.addAction(a_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda r: self._show_from_tray() if r == QSystemTrayIcon.Trigger else None)
        self.tray.show()

    def _show_from_tray(self):
        self.showNormal(); self.raise_(); self.activateWindow()

    def _quit(self):
        self.quitting = True
        self.close()

    # ---------------- Crear
    def _page_create(self) -> QWidget:
        w, lay = page("Crear clips", "Suelta un directo de 1, 2 o 3 horas y Chispa encuentra los mejores momentos, "
                                     "los reencuadra en vertical, les pone subtítulos y un título gancho. Tú solo eliges cuáles subir.")
        self.drop = DropZone(); self.drop.files_dropped.connect(self._add_files)
        lay.addWidget(self.drop)
        self.queue_list = QFrame(); self.queue_list.setObjectName("card")
        self.queue_rows = QVBoxLayout(self.queue_list)
        self.queue_rows.setContentsMargins(10, 8, 10, 8); self.queue_rows.setSpacing(6)
        self.queue_list.hide()
        lay.addWidget(self.queue_list)
        self._restore_queue()

        self.mode_group = QButtonGroup(self)
        m1 = QPushButton("🎨  Mi estilo\nImita los clips con los que entrenaste a Chispa"); m1.setObjectName("seg")
        m2 = QPushButton("🚀  Improvisar\nChispa decide libremente lo más viral y clickbait"); m2.setObjectName("seg")
        for i, b in enumerate((m1, m2)):
            b.setCheckable(True); self.mode_group.addButton(b, i)
        (m1 if self.s.mode == "estilo" else m2).setChecked(True)
        modes = QHBoxLayout(); modes.addWidget(m1); modes.addWidget(m2)

        g = QGridLayout(); g.setHorizontalSpacing(14); g.setVerticalSpacing(8)
        self.n_min = QSpinBox(); self.n_min.setRange(1, 60); self.n_min.setValue(self.s.clips_min)
        self.n_max = QSpinBox(); self.n_max.setRange(1, 60); self.n_max.setValue(self.s.clips_max)
        self.d_min = QDoubleSpinBox(); self.d_min.setRange(5, 170); self.d_min.setSuffix(" s"); self.d_min.setValue(self.s.min_duration)
        self.d_max = QDoubleSpinBox(); self.d_max.setRange(8, 180); self.d_max.setSuffix(" s"); self.d_max.setValue(self.s.max_duration)
        for sb in (self.n_min, self.n_max, self.d_min, self.d_max):
            sb.setButtonSymbols(QSpinBox.NoButtons); sb.setAlignment(Qt.AlignCenter)
        for sb in (self.d_min, self.d_max):
            sb.setDecimals(0)
        self.layout_cb = QComboBox()
        for k, t in LAYOUTS:
            self.layout_cb.addItem(t, k)
        self.layout_cb.setCurrentIndex(max(0, self.layout_cb.findData(self.s.layout)))
        self.subs_cb = QComboBox()
        for k, t in SUB_STYLES:
            self.subs_cb.addItem(t, k)
        self.subs_cb.setCurrentIndex(max(0, self.subs_cb.findData(self.s.subtitle_style if self.s.subtitles else "ninguno")))
        self.hook_cb = QCheckBox("Título en pantalla al inicio"); self.hook_cb.setChecked(self.s.hook_title)
        self.join_cb = QCheckBox("🔗 Juntar situaciones de la misma historia"); self.join_cb.setChecked(self.s.combine_situations)
        self.join_cb.setToolTip("Si dos o más situaciones seguidas son la misma historia (la misma persecución, pelea o "
                                "broma que sigue),\nla IA las junta en un solo clip más largo. Solo si juntas quedan "
                                "igual o mejor que la mejor de ellas.\nCon «Todas las situaciones», una situación con nota "
                                "baja entra si va junto a otra buena.\nNecesita «IA de contexto y títulos».")
        self.llm_cb = QCheckBox("IA de contexto y títulos"); self.llm_cb.setChecked(self.s.use_llm)
        self.faces_cb = QCheckBox("Analizar caras"); self.faces_cb.setChecked(self.s.detect_faces)
        self.faces_cb.setToolTip("Localiza tu cara para seguirte y para encontrar tu facecam (formato cámara arriba + juego "
                                 "abajo).\nApagado es algo más rápido, pero el recorte será centrado o con fondo desenfocado.")
        self.auto_n_cb = QCheckBox("Nº de clips idóneo (lo decide la IA)"); self.auto_n_cb.setChecked(self.s.auto_count)
        self.auto_n_cb.setToolTip("Chispa saca solo los momentos que destacan de verdad: ni uno de relleno.")
        self.all_n_cb = QCheckBox("Todas las situaciones de la IA"); self.all_n_cb.setChecked(self.s.all_situations)
        self.all_n_cb.setToolTip("Saca un clip por cada situación que la IA encuentre en el directo con la nota mínima "
                                 "que elijas (6 o más de 10).\nLas de nota más baja se descartan, salvo que «Juntar "
                                 "situaciones» las una a otra buena.\nNecesita «IA de contexto y títulos» activada.")
        self.all_min_sb = QSpinBox(); self.all_min_sb.setRange(0, 10); self.all_min_sb.setValue(int(round(self.s.all_min_note)))
        self.all_min_sb.setPrefix("nota ≥ "); self.all_min_sb.setFixedWidth(110); self.all_min_sb.setAlignment(Qt.AlignCenter)
        self.all_min_sb.setButtonSymbols(QSpinBox.NoButtons)      # como «Estrechar»: se escribe o se usa la rueda
        self.all_min_sb.setToolTip("Nota mínima (de 0 a 10) que pone la IA para que una situación sea clip. 0 = todas.")
        self.score_le = QLineEdit(self.s.score_range); self.score_le.setFixedWidth(130)
        self.score_le.setPlaceholderText("★ puntos: 85 o 60-69")
        self.score_le.setToolTip("Solo los clips con estos puntos ★ (los de la tarjeta de cada clip, de 0 a 100):\n"
                                 "• «85» → de 85 para arriba\n• «60-69» o «60 a 69» → de 60 a 69\n"
                                 "• «hasta 70» → de 0 a 70\n• vacío → todos\n"
                                 "Con «Juntar situaciones», cuentan los puntos del clip ya juntado.")
        self.score_le.textChanged.connect(self._score_hint)
        if self.s.all_situations:
            self.auto_n_cb.setChecked(False)
        self.auto_d_cb = QCheckBox("Duración idónea (la decide la IA)"); self.auto_d_cb.setChecked(self.s.auto_duration)
        self.auto_d_cb.setToolTip("Con un estilo entrenado usa la duración típica de tus clips; si no, entre 15 y 60 s.\n"
                                  "Cada clip empieza y acaba donde mejor se entiende la frase.")
        self.layout_cb.setToolTip("🎨 Mi formato: copia el lienzo de tus clips entrenados (p. ej. 4:5), llena la altura sin "
                                  "barras negras,\nestrecha los lados para que quepa más imagen (tu avatar de la esquina "
                                  "queda fuera) y pone tu logo.\nAutomático de Chispa: el formato vertical 9:16 de siempre.")
        self.squeeze_sb = QSpinBox(); self.squeeze_sb.setRange(0, 40); self.squeeze_sb.setSuffix(" %")
        self.squeeze_sb.setValue(int(round(self.s.squeeze * 100)))
        self.squeeze_sb.setButtonSymbols(QSpinBox.NoButtons); self.squeeze_sb.setAlignment(Qt.AlignCenter)
        self.squeeze_sb.setFixedWidth(90)
        self.squeeze_sb.setToolTip("Cuánto se estrecha la imagen de lado a lado para que quepa más (tú usas ~20-25 %).")
        self.squeeze_lbl = label("Estrechar")
        self.logo_cb = QComboBox()
        for k, t in LOGOS:
            self.logo_cb.addItem(t, k)
        self.logo_cb.setCurrentIndex(self.logo_cb.findData("poner" if self.s.add_logo else "no"))
        self.logo_cb.setToolTip("Tu logo aprendido de tus clips.\n"
                                "• Poner mi logo: se añade donde lo pones tú, salvo que el directo ya lo traiga grabado "
                                "de OBS (así nunca salen dos).\n"
                                "• No poner logo: Chispa no lo añade nunca; si el directo ya lo trae, ese se queda.")
        self.logo_lbl = label("Logo")
        self.censor_cb = QCheckBox("🤐 Censurar groserías (pitido)"); self.censor_cb.setChecked(self.s.censor)
        self.censor_cb.setToolTip("Silencia cada grosería con un pitido y tapa media palabra en los subtítulos (pend***).")
        self.cuts_cb = QCheckBox("✂️ Cortes como los míos"); self.cuts_cb.setChecked(self.s.jump_cuts)
        self.cuts_cb.setToolTip("Edita como tú: quita los silencios entre frases (deja las pausas que dejas tú) salvo "
                                "cuando pasa algo en pantalla\n(disparos, golpes, gritos, risas, cambio de escena), y la "
                                "IA puede quitar ratos aburridos de en medio y pegar las partes buenas.\n"
                                "Lo aprende al entrenar tu estilo: vuelve a entrenarlo para que copie tus cortes.")
        self.ghook_cb = QCheckBox("🎣 Empezar con gancho"); self.ghook_cb.setChecked(self.s.open_hook)
        self.ghook_cb.setToolTip("Cada clip empieza con su mejor momento (unos 3-5 s: lo más gracioso, una muerte, un grito, "
                                 "una reacción)\ny luego arranca desde el principio hasta llegar ahí, como haces tú.\n"
                                 "Lo elige la IA mirando los ganchos de tus clips: los aprende al entrenar tu estilo.")
        self.zoom_cb = QCheckBox("🔍 Efectos de zoom"); self.zoom_cb.setChecked(self.s.zoom_fx)
        self.zoom_cb.setToolTip("Con tus zooms aprendidos (al entrenar, o el botón «🎬 Aprender sonidos y zooms» de tu "
                                "estilo):\nChispa hace TUS zooms — los de golpe, los suaves y los cortes con zoom — donde "
                                "los harías tú,\ncon cuánto amplías, cuánto se quedan y hacia dónde, pegados al milímetro "
                                "a la frase o a tu efecto de sonido.\nSi en tus clips no haces zoom, no pone ninguno.\n"
                                "Sin aprender: zoom rápido en los golpes fuertes del clip (disparos, gritos).")
        self.sfx_cb = QCheckBox("💥 Efectos de sonido"); self.sfx_cb.setChecked(self.s.sound_fx)
        self.sfx_cb.setToolTip("Con tus efectos aprendidos («Entrenar mi estilo» → «Mis efectos de sonido», o el botón "
                               "«🎬 Aprender sonidos y zooms» de tu estilo): la IA pone TUS sonidos donde los pondrías tú,"
                               "\nsegún lo que pasa en el clip, y cada uno al milímetro: a la distancia del final de la "
                               "frase a la que tú los pones.\n"
                               "Sin aprender: sonidos de serie en los golpes y un whoosh al empezar.")
        self.profile_cb = QComboBox()
        self.prof_del =QPushButton("🗑"); self.prof_del.setObjectName("danger"); self.prof_del.setToolTip("Borrar este estilo")
        self.prof_del.clicked.connect(lambda: self._delete_profile(self.profile_cb.currentData() or ""))
        prow = QHBoxLayout(); prow.addWidget(self.profile_cb, 1); prow.addWidget(self.prof_del)

        self.n_pair = self._pair(self.n_min, self.n_max)
        self.d_pair = self._pair(self.d_min, self.d_max)
        self.n_ideal = label("✨ Lo decide la IA", "ideal"); self.d_ideal = label("✨ La decide la IA", "ideal")
        g.addWidget(label("Nº de clips"), 0, 0); g.addWidget(self.n_pair, 0, 1); g.addWidget(self.n_ideal, 0, 1)
        g.addWidget(label("Duración"), 0, 2); g.addWidget(self.d_pair, 0, 3); g.addWidget(self.d_ideal, 0, 3)
        nrow = QHBoxLayout(); nrow.setContentsMargins(0, 0, 0, 0); nrow.addWidget(self.auto_n_cb); nrow.addSpacing(14)
        nrow.addWidget(self.all_n_cb); nrow.addWidget(self.all_min_sb); nrow.addWidget(self.score_le); nrow.addStretch(1)
        g.addLayout(nrow, 1, 1); g.addWidget(self.auto_d_cb, 1, 3)
        # son excluyentes: al marcar uno se quita el otro
        self.auto_n_cb.toggled.connect(lambda on: on and self.all_n_cb.setChecked(False))
        self.all_n_cb.toggled.connect(lambda on: on and self.auto_n_cb.setChecked(False))
        self.all_n_cb.toggled.connect(self._sync_ideal)
        g.addWidget(label("Formato"), 2, 0); g.addWidget(self.layout_cb, 2, 1)
        g.addWidget(label("Subtítulos"), 2, 2); g.addWidget(self.subs_cb, 2, 3)
        g.addWidget(label("Perfil de estilo"), 3, 0); g.addLayout(prow, 3, 1)
        g.addWidget(self.hook_cb, 3, 2, 1, 2)
        g.addWidget(self.llm_cb, 4, 0, 1, 2); g.addWidget(self.join_cb, 4, 2, 1, 2)
        g.addWidget(self.faces_cb, 5, 0, 1, 2)
        sq = QHBoxLayout(); sq.setContentsMargins(0, 0, 0, 0); sq.addWidget(self.squeeze_lbl); sq.addWidget(self.squeeze_sb)
        sq.addSpacing(14); sq.addWidget(self.logo_lbl); sq.addWidget(self.logo_cb, 1)
        g.addLayout(sq, 5, 2, 1, 2)
        g.addWidget(self.censor_cb, 6, 0, 1, 2); g.addWidget(self.zoom_cb, 6, 2)
        g.addWidget(self.sfx_cb, 6, 3)
        g.addWidget(self.cuts_cb, 7, 0, 1, 2); g.addWidget(self.ghook_cb, 7, 2, 1, 2)
        self.narr_cb = QCheckBox("🎙️ Narrador como el mío"); self.narr_cb.setChecked(self.s.narrator)
        self.narr_cb.setToolTip("Una voz aparte (como la que a veces pones en tus clips) que comenta el clip:\n"
                                "la IA escribe lo que diría tu narrador imitando tus ejemplos, una voz de Windows en español lo "
                                "lee\ncon un tono parecido y entra donde lo pondrías tú (al empezar, en medio o al final); el "
                                "clip baja mientras habla\ny lo que dice sale en los subtítulos.\n"
                                "Lo aprende el botón «🎙️ Aprender mi narrador» de tu estilo (o al entrenar uno nuevo). "
                                "Sin aprender: un narrador de serie, una frase al empezar.\nNecesita la IA (Qwen 3.6). "
                                "En el editor puedes quitarlo de cada clip.")
        self.noreview_cb = QCheckBox("⏩ Sin revisión (renderizar directo)"); self.noreview_cb.setChecked(self.s.no_review)
        self.noreview_cb.setToolTip("Marcada: Chispa saca los clips terminados en su carpeta, como siempre.\n"
                                    "Desmarcada: no renderiza nada todavía; los ves y editas en «Revisar y editar» y solo "
                                    "salen los que marques en verde.")
        g.addWidget(self.narr_cb, 8, 0, 1, 2); g.addWidget(self.noreview_cb, 8, 2, 1, 2)
        self.auto_n_cb.toggled.connect(self._sync_ideal); self.auto_d_cb.toggled.connect(self._sync_ideal)
        self.layout_cb.currentIndexChanged.connect(self._sync_ideal)
        self._sync_ideal()

        # velocidad / uso del PC
        self.perf_group = QButtonGroup(self)
        perf_row = QHBoxLayout(); perf_row.setSpacing(8)
        perf_row.addWidget(label("Velocidad"))
        for i, (k, t, tip) in enumerate(PERF_MODES):
            b = QPushButton(t); b.setObjectName("pill"); b.setCheckable(True); b.setToolTip(tip)
            self.perf_group.addButton(b, i); perf_row.addWidget(b)
            if k == self.s.perf_mode:
                b.setChecked(True)
        if self.perf_group.checkedId() < 0:
            self.perf_group.button(1).setChecked(True)
        perf_row.addStretch(1)
        self.game_cb = QComboBox()
        self.game_cb.addItem("Automático (Chispa lo mira)", "")
        for game in self.s.games or DEFAULT_GAMES:
            self.game_cb.addItem(game, game)
        self.game_cb.setToolTip("Solo para estilos con varios juegos. Elígelo si Chispa se equivoca (p. ej. tus juegos de "
                                "Roblox que parecen Arma). Vuelve a «Automático» al terminar.")
        self.compare_cb = QComboBox()
        self.compare_cb.setToolTip("Crea los clips dos veces, con tu estilo elegido y con este, en carpetas separadas "
                                   "para que compares. Vuelve a «No comparar» al terminar.")
        extra_row = QHBoxLayout(); extra_row.setSpacing(8)
        extra_row.addWidget(label("Juego del directo")); extra_row.addWidget(self.game_cb, 1)
        extra_row.addWidget(label("Comparar con")); extra_row.addWidget(self.compare_cb, 1)
        # configuraciones guardadas: todas las opciones de esta página con un nombre
        self.cfg_cb = QComboBox(); self.cfg_cb.setMinimumWidth(260)
        self.cfg_cb.setToolTip("Elige una configuración que guardaste y se ponen todas sus opciones.\n"
                               "«Seleccionar manualmente»: eliges tú cada opción (y puedes guardarlas con un nombre).")
        self.cfg_del = QPushButton("🗑 Borrar configuración"); self.cfg_del.setObjectName("danger")
        self.cfg_del.setToolTip("Borra la configuración elegida (tus clips y estilos no se tocan)")
        self.cfg_del.clicked.connect(self._delete_config)
        cfg_row = QHBoxLayout(); cfg_row.setSpacing(8)
        cfg_row.addWidget(label("Configuración")); cfg_row.addWidget(self.cfg_cb, 1); cfg_row.addWidget(self.cfg_del)
        self.cfg_save = QPushButton("💾  Guardar configuración"); self.cfg_save.setObjectName("soft")
        self.cfg_save.setToolTip("Guarda todas las opciones de arriba con un nombre, para elegirlas luego de un clic.")
        self.cfg_save.clicked.connect(self._save_config)
        save_row = QHBoxLayout(); save_row.addStretch(1); save_row.addWidget(self.cfg_save)
        lay.addWidget(card(cfg_row, modes, g, extra_row, perf_row, save_row))

        row = QHBoxLayout()
        self.go_btn = QPushButton("✨  Crear clips"); self.go_btn.setObjectName("primary")
        self.go_btn.clicked.connect(lambda: self._start())
        self.cancel_btn = QPushButton("Cancelar"); self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(lambda: self.worker and self.worker.cancel.set())
        self.pause_btn = QPushButton("⏸ Pausar"); self.pause_btn.setEnabled(False)
        self.pause_btn.setToolTip("Para el proceso justo donde está (la IA sigue cargada). Pulsa «Seguir» para continuar.")
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.skip_btn = QPushButton("⏭ Saltar este video"); self.skip_btn.setEnabled(False)
        self.skip_btn.setToolTip("Deja de hacer clips de este video (los que ya están hechos se quedan) y pasa al "
                                 "siguiente de la lista.")
        self.skip_btn.clicked.connect(self._skip_video)
        self.viz_cb = QCheckBox("👀 Visualizador"); self.viz_cb.setChecked(self.s.show_visualizer)
        self.viz_cb.setToolTip("Enseña en directo lo que hace Chispa: lo que escucha, lo que mira y los clips que monta.")
        self.viz_cb.toggled.connect(self._toggle_viz)
        row.addWidget(self.go_btn); row.addWidget(self.pause_btn); row.addWidget(self.skip_btn)
        row.addWidget(self.cancel_btn); row.addStretch(1); row.addWidget(self.viz_cb)
        lay.addLayout(row)
        self.bar = QProgressBar(); self.bar.setRange(0, 1000); self.bar.setValue(0); self.bar.setFormat("")
        self.bar.setMinimumHeight(24)
        self.stage = label("Listo para empezar 💫", "sub")
        self.times = label("", "sub"); self.times.hide()   # los tiempos se ven dentro de la barra
        lay.addWidget(self.bar); lay.addWidget(self.stage)
        self.viz = Visualizer(); self.viz.setVisible(self.s.show_visualizer)
        lay.addWidget(self.viz)
        self.log = QPlainTextEdit(); self.log.setReadOnly(True); self.log.setMinimumHeight(110)
        lay.addWidget(self.log, 1)
        self.clock = QTimer(self); self.clock.setInterval(1000); self.clock.timeout.connect(self._tick_clock)
        self.t_start = 0.0; self.p_now = 0.0; self.eta = None; self.p_hist = []
        self._cfg_applying = False
        self._refresh_profiles()
        self._refresh_configs(self.s.create_config)
        self.cfg_cb.currentIndexChanged.connect(self._config_chosen)
        # cambiar cualquier opción a mano = ya no es la configuración guardada: vuelve a «Seleccionar manualmente»
        for sb in (self.n_min, self.n_max, self.d_min, self.d_max, self.all_min_sb, self.squeeze_sb):
            sb.valueChanged.connect(self._config_touched)
        self.score_le.textEdited.connect(self._config_touched)
        for cb in (self.layout_cb, self.subs_cb, self.logo_cb, self.profile_cb):
            cb.currentIndexChanged.connect(self._config_touched)
        for ch in (self.hook_cb, self.llm_cb, self.faces_cb, self.auto_n_cb, self.all_n_cb, self.auto_d_cb, self.join_cb,
                   self.censor_cb, self.cuts_cb, self.ghook_cb, self.zoom_cb, self.sfx_cb, self.noreview_cb, self.narr_cb):
            ch.toggled.connect(self._config_touched)
        self.mode_group.buttonClicked.connect(self._config_touched)
        self.perf_group.buttonClicked.connect(self._config_touched)
        self.create_scroll = self._scroll(w)
        return self.create_scroll

    @staticmethod
    def _pair(a, b) -> QWidget:
        w = QWidget(); h = QHBoxLayout(w); h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(a); h.addWidget(label("a")); h.addWidget(b); return w

    def _sync_ideal(self):
        n_on, d_on = self.auto_n_cb.isChecked(), self.auto_d_cb.isChecked()
        todas = self.all_n_cb.isChecked()
        self.n_ideal.setText("📋 Todas las que encuentre la IA" if todas else "✨ Lo decide la IA")
        self.n_pair.setVisible(not (n_on or todas)); self.n_ideal.setVisible(n_on or todas)
        self.all_min_sb.setVisible(todas)
        self.score_le.setVisible(todas)
        self.d_pair.setVisible(not d_on); self.d_ideal.setVisible(d_on)
        mio = self.layout_cb.currentData() == "mio"
        self.squeeze_sb.setVisible(mio); self.squeeze_lbl.setVisible(mio)
        self.logo_cb.setVisible(mio); self.logo_lbl.setVisible(mio)     # el logo es parte de «Mi formato»

    def _toggle_viz(self, on: bool):
        self.viz.setVisible(on)
        self.s.show_visualizer = on; self.s.save()

    # ---------------- contadores de tiempo
    def _on_progress(self, p: float, text: str):
        self.p_now = p
        self.bar.setValue(int(p * 1000))
        self.stage.setText(text)
        self.viz.set_stage(text)

    def _toggle_pause(self):
        if not (self.running and self.worker):
            return
        ctl = self.worker.cancel
        if ctl.paused.is_set():
            ctl.paused.clear()
            if self.paused_at:          # el rato en pausa no cuenta para el tiempo ni para lo que falta
                self.t_start += time.time() - self.paused_at
                self.p_hist = []
            self.paused_at = None
            self.pause_btn.setText("⏸ Pausar")
            self.log.appendPlainText("▶️ Sigo donde lo dejé.")
            _anotar("ACCION", "Seguir (quitar pausa)")
        else:
            ctl.paused.set()
            self.paused_at = time.time()
            self.pause_btn.setText("▶ Seguir")
            self.log.appendPlainText("⏸️ En pausa: termino lo que estaba haciendo en este instante y me quedo quieto.")
            _anotar("ACCION", "Pausar")
            self._tick_clock()

    def _skip_video(self):
        if self.running and self.worker:
            self.worker.cancel.skip.set()
            if self.worker.cancel.paused.is_set():
                self._toggle_pause()          # el siguiente video empieza sin pausa
            self.log.appendPlainText("⏭️ Saltando este video…")
            _anotar("ACCION", "Saltar este video")

    def _tick_clock(self):
        if getattr(self, "paused_at", None):
            self.bar.setFormat(f"{self.p_now:.0%}   ·   ⏸ En pausa (pulsa «Seguir»)")
            return
        now = time.time()
        el = now - self.t_start
        p = self.p_now
        self.p_hist.append((now, p))
        self.p_hist = self.p_hist[-120:]
        txt = f"⏱ {fmt_t(el)} transcurrido"
        if p > 0.03 and el > 5:
            raw = el * (1 - p) / p                       # ritmo medio desde el principio
            old = [(t, q) for t, q in self.p_hist if now - t >= 25]
            if old and p > old[-1][1]:                   # ritmo de los últimos ~25 s (se adapta a cada etapa)
                t1, q1 = old[-1]
                raw = 0.5 * raw + 0.5 * (1 - p) * (now - t1) / (p - q1)
            self.eta = raw if self.eta is None else 0.8 * max(0.0, self.eta - 1) + 0.2 * raw
            rest = f"⌛ faltan ~{fmt_t(max(1.0, self.eta)) if p < 1 else '0:00:00'}"
        else:
            rest = "⌛ calculando…"
        self.bar.setFormat(f"{p:.0%}   ·   {txt}   ·   {rest}")
        self.times.setText(f"{txt}  ·  {rest}")

    @staticmethod
    def _scroll(w: QWidget) -> QScrollArea:
        sa = QScrollArea(); sa.setWidgetResizable(True); sa.setWidget(w)
        sa._auto = mis_clips.AutoScroll(sa)        # clic con la rueda y mover: se desplaza solo
        return sa

    # ---------------- configuraciones guardadas
    def _refresh_configs(self, select: str = ""):
        from ..config import load_configs
        self._cfg_applying = True
        try:
            self.cfg_cb.clear(); self.cfg_cb.addItem("✋ Seleccionar manualmente", "")
            for name in sorted(load_configs(), key=str.lower):
                self.cfg_cb.addItem("⚙️ " + name, name)
            i = self.cfg_cb.findData(select) if select else 0
            self.cfg_cb.setCurrentIndex(max(0, i))
        finally:
            self._cfg_applying = False
        if select and i > 0:
            self._apply_config(load_configs().get(select, {}))
        self._sync_config_buttons()
        self._render_queue()

    def _sync_config_buttons(self):
        manual = not self.cfg_cb.currentData()
        self.cfg_save.setVisible(manual)          # «Guardar configuración» solo en «Seleccionar manualmente»
        self.cfg_del.setEnabled(not manual)

    def _config_chosen(self, _=None):
        if self._cfg_applying:
            return
        from ..config import load_configs
        name = self.cfg_cb.currentData() or ""
        if name:
            self._apply_config(load_configs().get(name, {}))
            self.toast(f"Configuración «{name}» puesta ⚙️")
        self.s.create_config = name; self.s.save()
        _anotar("ACCION", f"Configuración: {name or 'manual'}")
        self._sync_config_buttons()

    def _score_hint(self, txt: str = "") -> None:
        """Enseña cómo entendió Chispa lo que escribiste en los puntos ★ (en amarillo si no lo entiende)."""
        from ..pipeline import parse_score_range, score_range_text
        txt = (txt or "").strip()
        rng = parse_score_range(txt)
        if not txt:
            self.score_le.setStyleSheet("")
            self.score_le.setStatusTip("")
        elif rng is None:
            self.score_le.setStyleSheet("QLineEdit{border:1px solid #D9A400;}")   # aún sin número: no filtra
            self.score_le.setStatusTip("Escribe un número (85) o un rango (60-69)")
        else:
            self.score_le.setStyleSheet("")
            self.score_le.setStatusTip(f"Solo clips con {score_range_text(rng)} puntos")

    def _config_touched(self, *_):
        if self._cfg_applying or not self.cfg_cb.currentData():
            return
        self._cfg_applying = True
        try:
            self.cfg_cb.setCurrentIndex(0)
        finally:
            self._cfg_applying = False
        self.s.create_config = ""; self.s.save()
        self._sync_config_buttons()

    def _apply_config(self, c: dict):
        """Pone en la página todas las opciones de una configuración guardada."""
        if not c:
            return
        self._cfg_applying = True
        try:
            if "mode" in c:
                self.mode_group.button(0 if c["mode"] == "estilo" else 1).setChecked(True)
            for sb, k, f in ((self.n_min, "clips_min", int), (self.n_max, "clips_max", int),
                             (self.d_min, "min_duration", float), (self.d_max, "max_duration", float),
                             (self.all_min_sb, "all_min_note", lambda v: int(round(v)))):
                if k in c:
                    sb.setValue(f(c[k]))
            if "squeeze" in c:
                self.squeeze_sb.setValue(int(round(c["squeeze"] * 100)))
            if "score_range" in c:
                self.score_le.setText(str(c["score_range"] or ""))
            for cb, val in ((self.layout_cb, c.get("layout")), (self.logo_cb, None if "add_logo" not in c else
                                                                ("poner" if c["add_logo"] else "no")),
                            (self.subs_cb, None if "subtitle_style" not in c else
                             (c["subtitle_style"] if c.get("subtitles", True) else "ninguno"))):
                if val is not None and cb.findData(val) >= 0:
                    cb.setCurrentIndex(cb.findData(val))
            if "active_profile" in c:
                i = self.profile_cb.findData(c["active_profile"])
                if i < 0:
                    self.toast(f"El estilo «{c['active_profile']}» ya no existe: elige otro")
                self.profile_cb.setCurrentIndex(max(0, i))
            for ch, k in ((self.hook_cb, "hook_title"), (self.llm_cb, "use_llm"), (self.faces_cb, "detect_faces"),
                          (self.auto_d_cb, "auto_duration"), (self.join_cb, "combine_situations"),
                          (self.censor_cb, "censor"), (self.cuts_cb, "jump_cuts"), (self.ghook_cb, "open_hook"),
                          (self.zoom_cb, "zoom_fx"), (self.sfx_cb, "sound_fx"), (self.auto_n_cb, "auto_count"),
                          (self.all_n_cb, "all_situations"), (self.noreview_cb, "no_review"), (self.narr_cb, "narrator")):
                if k in c:
                    ch.setChecked(bool(c[k]))
            if "perf_mode" in c:
                i = next((n for n, (k, _, _) in enumerate(PERF_MODES) if k == c["perf_mode"]), -1)
                if i >= 0:
                    self.perf_group.button(i).setChecked(True)
            self._sync_ideal()
        finally:
            self._cfg_applying = False

    def _save_config(self):
        from PySide6.QtWidgets import QInputDialog

        from ..config import CONFIG_KEYS, load_configs, save_configs
        name, ok = QInputDialog.getText(self, APP_NAME, "Nombre de esta configuración\n(p. ej. «GTA todas las situaciones»):")
        name = (name or "").strip()
        if not ok or not name:
            return
        data = load_configs()
        if name in data and QMessageBox.question(
                self, APP_NAME, f"Ya hay una configuración llamada «{name}». ¿Cambiarla por la de ahora?") != QMessageBox.Yes:
            return
        self._collect_settings()
        data[name] = {k: getattr(self.s, k) for k in CONFIG_KEYS}
        save_configs(data)
        _anotar("ACCION", f"Guardar configuración «{name}»: {data[name]}")
        self._refresh_configs(name)
        self.s.create_config = name; self.s.save()
        self.toast(f"Configuración «{name}» guardada 💾")

    def _delete_config(self):
        from ..config import load_configs, save_configs
        name = self.cfg_cb.currentData() or ""
        if not name:
            return
        if QMessageBox.question(self, APP_NAME, f"¿Borrar la configuración «{name}»?\n\nSolo se borra la configuración "
                                "guardada: tus clips y tus estilos no se tocan.") != QMessageBox.Yes:
            return
        data = load_configs(); data.pop(name, None); save_configs(data)
        _anotar("ACCION", f"Borrar configuración «{name}»")
        self.s.create_config = ""; self.s.save()
        self._refresh_configs("")
        self.toast(f"Configuración «{name}» borrada")

    def _refresh_profiles(self):
        fb = StyleProfile.for_format()
        none_txt = f"— ninguno — (formato de «{fb.name}»)" if fb else "— ninguno —"
        self.profile_cb.blockSignals(True)       # rellenar la lista no es «cambiar el estilo a mano»
        self.profile_cb.clear(); self.profile_cb.addItem(none_txt, "")
        for n in StyleProfile.list_names():
            self.profile_cb.addItem(n, n)
        self.profile_cb.setCurrentIndex(max(0, self.profile_cb.findData(self.s.active_profile)))
        self.profile_cb.blockSignals(False)
        self.compare_cb.clear(); self.compare_cb.addItem("No comparar", "")
        for n in StyleProfile.list_names():
            self.compare_cb.addItem(n, n)

    def _add_files(self, files: list[str], ask: bool = True):
        if ask:
            try:       # videos que ya procesaste: avisa en vez de repetirlos sin querer
                mapa = historial.procesados(self.s.output_dir)
                ya = [f for f in files if historial.ya_procesado(f, mapa) and not any(e["path"] == f for e in self.queue)]
                if ya:
                    box = QMessageBox(QMessageBox.Question, APP_NAME,
                                      f"{len(ya)} de estos videos ya los procesaste antes:\n\n"
                                      + "\n".join("• " + Path(f).name for f in ya[:6]) + ("\n…" if len(ya) > 6 else "")
                                      + "\n\n¿Los añado otra vez a la cola?", parent=self)
                    only_new = box.addButton("Solo los nuevos", QMessageBox.AcceptRole)
                    all_b = box.addButton("Añadir todos", QMessageBox.DestructiveRole)
                    box.addButton("Cancelar", QMessageBox.RejectRole)
                    box.exec()
                    if box.clickedButton() is only_new:
                        files = [f for f in files if f not in ya]
                    elif box.clickedButton() is not all_b:
                        return
            except Exception:  # noqa: BLE001
                pass
        for f in files:
            if not any(e["path"] == f for e in self.queue):
                self.queue.append({"path": f, "preset": "", "ia": ""})
        self._render_queue()

    # ---- la cola sobrevive a un cierre (se va la luz, la cierras sin querer...)
    def _save_queue(self):
        try:
            import nexo_estado
            if self.queue:
                nexo_estado.guardar("chispa", "cola", [dict(e) for e in self.queue])
            else:
                nexo_estado.borrar("chispa", "cola")
        except Exception:  # noqa: BLE001
            pass

    def _restore_queue(self):
        try:
            import nexo_estado
            data = nexo_estado.cargar("chispa", "cola", []) or []
        except Exception:  # noqa: BLE001
            return
        back = [{"path": e["path"], "preset": e.get("preset", ""), "ia": e.get("ia", "")}
                for e in data if isinstance(e, dict) and e.get("path") and Path(e["path"]).exists()]
        if back:
            self.queue = back
            self._render_queue()
            QTimer.singleShot(1500, lambda: self.toast(f"Recuperé tu cola de {len(back)} video(s) de la última vez 📋"))

    def _render_queue(self):
        """Cada video de la cola con su preset y su IA de contexto y títulos (y botón para duplicarlo)."""
        if not hasattr(self, "queue_rows"):
            return
        from ..config import load_configs
        _clear_layout(self.queue_rows)
        presets = sorted(load_configs(), key=str.lower)
        for e in self.queue:
            row = QHBoxLayout(); row.setSpacing(6)
            name = QLabel("🎞️  " + Path(e["path"]).name); name.setToolTip(e["path"])
            name.setMinimumWidth(120)
            pre = QComboBox(); pre.addItem("⚙️ La configuración de la ventana", "")
            for n in presets:
                pre.addItem("⚙️ " + n, n)
            if e["preset"] and pre.findData(e["preset"]) < 0:
                pre.addItem(f"⚠️ {e['preset']} (ya no existe)", e["preset"])
            pre.setCurrentIndex(max(0, pre.findData(e["preset"])))
            pre.setToolTip("Preset para ESTE video. «La configuración de la ventana» = las opciones de abajo.")
            pre.currentIndexChanged.connect(lambda _=0, e=e, cb=pre: (e.__setitem__("preset", cb.currentData() or ""), self._save_queue()))
            ia = QComboBox(); ia.addItem("🧠 IA de Ajustes", "")
            for k, spec in llm.MODELS.items():
                t = "🧠 " + spec["label"].split(" · ")[0]
                ia.addItem(t if llm.model_downloaded(k) else f"{t} · no descargada", k)
            ia.setCurrentIndex(max(0, ia.findData(e["ia"])))
            ia.setToolTip("IA de contexto y títulos para ESTE video (solo cuenta si «IA de contexto y títulos» está "
                          "activada en su configuración).")
            ia.currentIndexChanged.connect(lambda _=0, e=e, cb=ia: (e.__setitem__("ia", cb.currentData() or ""), self._save_queue()))
            for cb in (pre, ia):
                cb.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                cb.setMinimumContentsLength(14)
            dup = QPushButton("⧉ Duplicar"); dup.setObjectName("small")
            dup.setToolTip("Otra copia de este video en la cola, para hacerle clips con otro preset o IA")
            dup.clicked.connect(lambda _=False, e=e: self._dup_entry(e))
            rm = QPushButton("✕"); rm.setObjectName("danger"); rm.setToolTip("Quitar de la cola")
            rm.clicked.connect(lambda _=False, e=e: self._remove_entry(e))
            row.addWidget(name, 2); row.addWidget(pre, 2); row.addWidget(ia, 2); row.addWidget(dup); row.addWidget(rm)
            self.queue_rows.addLayout(row)
        self.queue_list.setVisible(bool(self.queue))
        self._save_queue()

    def _dup_entry(self, e: dict):
        i = next(n for n, x in enumerate(self.queue) if x is e)
        self.queue.insert(i + 1, dict(e))
        self._render_queue()

    def _remove_entry(self, e: dict):
        if self.running and any(e is x for x in getattr(self, "_running_entries", [])):
            self.toast("Ese video se está procesando ahora: usa «Saltar este video» o «Cancelar»")
            return
        self.queue = [x for x in self.queue if x is not e]
        self._render_queue()

    def _entry_settings(self, e: dict, base: Settings) -> tuple[Settings, str]:
        """Los ajustes de un video de la cola: su preset (si tiene) sobre los de la ventana, y su IA."""
        from ..config import CONFIG_KEYS, load_configs
        st, note = base, ""
        if e["preset"]:
            c = load_configs().get(e["preset"])
            if c is None:
                note = f"⚠️ El preset «{e['preset']}» ya no existe: uso la configuración de la ventana"
            else:
                st = replace(base, **{k: c[k] for k in CONFIG_KEYS if k in c}, create_config=e["preset"])
        if e["ia"] and e["ia"] in llm.MODELS:
            st = replace(st, llm_model=e["ia"],
                         label_tag=llm.MODELS[e["ia"]]["label"].split(" (")[0].split(" · ")[0])
        return st, note

    def _collect_settings(self):
        s = self.s
        s.mode = "estilo" if self.mode_group.checkedId() == 0 else "improvisar"
        s.clips_min, s.clips_max = min(self.n_min.value(), self.n_max.value()), max(self.n_min.value(), self.n_max.value())
        s.min_duration, s.max_duration = min(self.d_min.value(), self.d_max.value()), max(self.d_min.value(), self.d_max.value())
        s.layout = self.layout_cb.currentData()
        sub = self.subs_cb.currentData(); s.subtitles = sub != "ninguno"; s.subtitle_style = sub if sub != "ninguno" else s.subtitle_style
        s.hook_title = self.hook_cb.isChecked()
        s.combine_situations = self.join_cb.isChecked()
        s.all_min_note = float(self.all_min_sb.value())
        s.score_range = self.score_le.text().strip()
        s.use_llm = self.llm_cb.isChecked()
        s.detect_faces = self.faces_cb.isChecked()
        s.auto_count = self.auto_n_cb.isChecked()
        s.all_situations = self.all_n_cb.isChecked()
        s.auto_duration = self.auto_d_cb.isChecked()
        s.squeeze = self.squeeze_sb.value() / 100.0
        s.add_logo = self.logo_cb.currentData() != "no"
        s.censor = self.censor_cb.isChecked()
        s.jump_cuts = self.cuts_cb.isChecked()
        s.open_hook = self.ghook_cb.isChecked()
        s.zoom_fx = self.zoom_cb.isChecked()
        s.sound_fx = self.sfx_cb.isChecked()
        s.no_review = self.noreview_cb.isChecked()
        s.narrator = self.narr_cb.isChecked()
        s.perf_mode = PERF_MODES[max(0, self.perf_group.checkedId())][0]
        s.show_visualizer = self.viz_cb.isChecked()
        s.active_profile = self.profile_cb.currentData() or ""
        s.force_game = ""
        s.create_config = self.cfg_cb.currentData() or ""      # la que de verdad está puesta (no una ya borrada)
        s.save()

    def _start(self, auto: bool = False):
        if self.running:
            return
        if not self.queue:
            if not auto:
                QMessageBox.information(self, APP_NAME, "Primero añade al menos un vídeo 🎬")
            return
        self._collect_settings()
        if self.s.layout == "mio" and not auto:
            chosen = StyleProfile.load(self.s.active_profile) if self.s.active_profile else None
            if StyleProfile.for_format(chosen) is None:
                r = QMessageBox.question(
                    self, APP_NAME, "Elegiste «Mi formato», pero no hay ningún estilo entrenado del que copiarlo.\n\n"
                    "¿Crear los clips con el formato automático de Chispa?")
                if r != QMessageBox.Yes:
                    return
        entries = list(self.queue)
        self._running_entries = entries
        videos = [e["path"] for e in entries]
        _anotar("ACCION", f"Crear clips · videos: {entries}")
        _anotar("AJUSTES", {k: v for k, v in vars(self.s).items() if k != "watch_processed"})
        # copia para esta tanda: el juego elegido a mano y la comparación no se quedan guardados
        base = replace(self.s, force_game="" if auto else self.game_cb.currentData() or "")
        other = "" if auto else self.compare_cb.currentData() or ""
        plans = []          # por video: (ruta, [ajustes de cada pasada], aviso, descripción)
        for e in entries:
            settings, note = self._entry_settings(e, base)
            runs = [settings]
            if other and other != settings.active_profile:
                tag = f"{settings.label_tag}, " if settings.label_tag else ""
                runs = [replace(settings, label_tag=f"{tag}A {settings.active_profile or 'sin estilo'}"),
                        replace(settings, label_tag=f"{tag}B {other}", active_profile=other)]
            what = " · ".join(x for x in (f"preset «{e['preset']}»" if e["preset"] and not note else "",
                                         f"IA {settings.label_tag}" if e["ia"] else "") if x)
            plans.append((e["path"], runs, note, e["ia"], what))
        self._any_review = any(not st.no_review for _, runs, _, _, _ in plans for st in runs)
        if any(st.use_llm for _, runs, _, _, _ in plans for st in runs) and not llm.is_available():
            self.log.appendPlainText("ℹ️ La IA de títulos no está descargada (Ajustes). Sigo con reglas básicas.")

        def job(wk):
            from ..pipeline import Cancelled, run
            from .. import prefetch

            def ahead_of(n):
                """Se llama cuando el video n ya tiene su audio: deja listo el siguiente mientras la gráfica trabaja."""
                if n >= len(plans):
                    return
                nxt, runs_n = plans[n][0], plans[n][1]
                st = runs_n[0]
                faces = bool(st.detect_faces or st.layout in ("split", "cara", "mio"))
                wk.log.emit("⏩ Mientras la IA trabaja, preparo el siguiente video…")
                prefetch.empezar(nxt, faces, st.use_gpu, wk.cancel, wk.log.emit)
            for n, (v, runs, note, ia, what) in enumerate(plans, 1):
                name = Path(v).stem
                short = name if len(name) <= 48 else name[:46] + "…"
                wk.log.emit(f"——— Vídeo {n}/{len(videos)}: {name}{' · ' + what if what else ''} ———")
                if note:
                    wk.log.emit(note)
                if ia and ia not in llm.MODELS:
                    ia = ""            # esa IA ya no está en Chispa: la de Ajustes
                if ia and not llm.model_downloaded(ia):
                    wk.log.emit(f"⚠️ La IA elegida para este video no está descargada: uso {llm.model_label()}")
                llm.use_model(ia)
                try:
                    for st in runs:
                        if len(runs) > 1:
                            wk.log.emit(f"⚖️ Comparación: {st.label_tag}")
                        tm, res = {}, None
                        try:
                            res = run(v, st, lambda p, t: wk.progress.emit(p, f"[{n}/{len(videos)}] {short} · {t}"),
                                      wk.log.emit, wk.cancel, on_clip=wk.clip.emit, peek=wk.peek.emit,
                                      ahead=(lambda n=n: ahead_of(n)), timing=tm)
                        finally:
                            self._after_run(wk, v, st, tm, res)
                except Cancelled:
                    if wk.cancel.stopped() or not wk.cancel.skip.is_set():
                        raise
                    wk.cancel.skip.clear()
                    wk.log.emit(f"⏭️ Saltaste «{name}»: los clips que ya estaban hechos se quedan. Sigo con el siguiente.")
                except Exception as e:  # noqa: BLE001
                    if len(videos) == 1 or wk.cancel.stopped():
                        raise
                    # con varios videos, uno que falla no tumba a los demás
                    wk.log.emit(f"⚠️ No pude hacer clips de «{name}»: {e}. Sigo con el siguiente.")
                finally:
                    llm.use_model("")

        self._job_hist = []
        self._job_groups = []
        self.running = True
        if not auto:
            self.log.clear()
            self._pending_before = review.pending_count()
        self.go_btn.setEnabled(False); self.cancel_btn.setEnabled(True)
        self.pause_btn.setEnabled(True); self.pause_btn.setText("⏸ Pausar")
        self.skip_btn.setEnabled(len(videos) > 1); self.paused_at = None
        th, self.worker = start_worker(self, job)
        self.worker.progress.connect(self._on_progress)
        self.worker.log.connect(self.log.appendPlainText)
        self.worker.clip.connect(self._add_result)
        self.worker.peek.connect(self.viz.peek)
        self.worker.finished.connect(lambda ok, msg: self._done(ok, msg, entries, auto))
        self.t_start = time.time(); self.p_now = 0.0; self.eta = None; self.p_hist = []
        self.viz.start(); self._tick_clock(); self.clock.start()
        QTimer.singleShot(150, lambda: self.create_scroll.ensureWidgetVisible(
            self.viz if self.viz.isVisible() else self.bar, 0, 40))
        th.start()

    def _after_run(self, wk, video: str, st, tm: dict, res):
        """Termina una pasada de un video (en el hilo del trabajo): desglose de tiempos al registro e historial."""
        try:
            if not res or not tm:
                return
            historial.registrar(video, st, tm, res, ok=True)
            self._job_hist.append((Path(video).stem, historial.preset_de(st), tm, len(res)))
            wk.log.emit(f"⏱ Desglose de «{Path(video).stem[:40]}»: {historial.linea_etapas(tm)}")
        except Exception:  # noqa: BLE001
            pass

    def _job_summary(self) -> str:
        hist = getattr(self, "_job_hist", [])
        if not hist:
            return ""
        tot = {k: sum(h[2].get("etapas", {}).get(k, 0.0) for h in hist) for k, _ in historial.ETAPAS}
        all_t = sum(h[2].get("total", 0.0) for h in hist)
        n_clips = sum(h[3] for h in hist)
        det = " · ".join(f"{name} {historial.fmt(tot[k])}" for k, name in historial.ETAPAS)
        return (f"📊 Resumen del trabajo: {len(hist)} pasada(s), {n_clips} clips en {historial.fmt(all_t)}\n"
                f"   Por etapa: {det}")

    def _done(self, ok: bool, msg: str, entries: list[dict], auto: bool):
        self.running = False
        self._running_entries = []
        llm.use_model("")
        try:
            summary = self._job_summary()
            if summary:
                self.log.appendPlainText(summary)
            if hasattr(self, "hist_cmp"):
                self._refresh_history()
        except Exception:  # noqa: BLE001
            pass
        videos = [e["path"] for e in entries]
        self.clock.stop()
        el = fmt_t(time.time() - self.t_start)
        self.bar.setFormat(f"{'100%' if ok else ''}   ·   ⏱ {el} en total")
        self.times.setText(f"⏱ {el} en total")
        self.viz.stop("¡Clips listos! ✨" if ok else f"⚠️ {msg}")
        self.go_btn.setEnabled(True); self.cancel_btn.setEnabled(False)
        self.pause_btn.setEnabled(False); self.pause_btn.setText("⏸ Pausar"); self.skip_btn.setEnabled(False)
        self.paused_at = None
        if not auto:
            self.game_cb.setCurrentIndex(0); self.compare_cb.setCurrentIndex(0)
        self.queue = [x for x in self.queue if not any(x is e for e in entries)]
        self._render_queue()
        self.refresh_pending()
        new_drafts = review.pending_count() > getattr(self, "_pending_before", 0)
        if ok and getattr(self, "_any_review", not self.s.no_review):
            self.stage.setText("¡Clips listos para revisar! Marca en verde los que quieras renderizar ✂️")
            self.tray.showMessage(APP_NAME, "Tus clips están listos para revisar ✂️", self.icon, 6000)
        elif ok:
            self.stage.setText("¡Clips listos! Revísalos en «Mis clips» 🎉")
            if self.isVisible() and not auto:
                self.go(1)
            self.tray.showMessage(APP_NAME, f"¡Clips listos de {len(videos)} vídeo(s)! 🎉", self.icon, 6000)
        else:
            self.stage.setText(f"⚠️ {msg}")
            if msg != "Cancelado" and not auto:
                QMessageBox.warning(self, APP_NAME, f"Algo salió mal:\n{msg}")
            elif auto:
                self.tray.showMessage(APP_NAME, f"No pude procesar una grabación: {msg}", self.icon, 6000)
        if self.queue:   # quedan grabaciones del vigilante en cola
            QTimer.singleShot(1000, lambda: self._start(auto=True))
        elif new_drafts and not auto and self.isVisible():
            QTimer.singleShot(200, self.open_review)
        try:      # lo recién hecho, preparado para editar en el orden en que lo ves (el directo de arriba, primero)
            for key in getattr(self, "_job_groups", []):
                g = self._groups.get(key)
                if g is not None:
                    calentar.pedir([e["meta"] for e in g.clips()], self.s, primero=True, limite=60)
        except Exception:  # noqa: BLE001
            pass
        if ok and new_drafts:      # los clips en revisión, también listos para abrirlos al instante
            try:
                calentar.pedir([m for p in review.load_projects()[:4] for m in p["clips"]], self.s, limite=80)
            except Exception:  # noqa: BLE001
                pass

    # ---------------- Historial: comparación de presets, tiempos por etapa y videos ya procesados
    @staticmethod
    def _table(headers: list[str], height: int) -> QTableWidget:
        t = QTableWidget(0, len(headers)); t.setHorizontalHeaderLabels(headers)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers); t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setAlternatingRowColors(True); t.verticalHeader().setVisible(False)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        t.horizontalHeader().setStretchLastSection(True)
        t.setMinimumHeight(height); t.setMaximumHeight(height)
        return t

    def _page_history(self) -> QWidget:
        w, lay = page("Historial", "Compara tus presets (cuánto tardan y cuántos clips aprobaste), mira en qué etapa se va el "
                                   "tiempo y qué videos ya procesaste.")
        self.hist_cmp = self._table(["Preset", "Videos", "Clips", "Aprobados", "Rechazados", "Pendientes",
                                     "Tiempo total", "Tiempo por video"], 230)
        self.hist_runs = self._table(["Video", "Preset", "Audio", "Transcripción", "Análisis", "Render", "Total", "Clips",
                                      "Aprobados", "Rechazados"], 300)
        self.hist_done = self._table(["Video", "Última vez", "Clips", "Presets", ""], 300)
        self.hist_note = label("", "sub", True)
        lay.addWidget(card(label("Comparación de presets", "h1"),
                           label("Cada fila suma todas las veces que usaste ese preset. «Aprobados» = clips que renderizaste "
                                 "desde la revisión (o que salieron directos sin revisión); «Rechazados» = los que quitaste.",
                                 "sub", True), self.hist_cmp))
        lay.addWidget(card(label("Tiempo por etapa (últimas pasadas)", "h1"), self.hist_runs))
        lay.addWidget(card(label("Videos ya procesados", "h1"), self.hist_done, self.hist_note))
        lay.addStretch(1)
        return self._scroll(w)

    def _refresh_history(self):
        try:
            t = self.hist_cmp
            filas = historial.comparar()
            t.setRowCount(len(filas))
            for r, f in enumerate(filas):
                vals = [f["preset"], f["videos"], f["clips"], f["aprobados"], f["rechazados"], f["pendientes"],
                        historial.fmt(f["tiempo"]), historial.fmt(f["medio"])]
                for c, v in enumerate(vals):
                    t.setItem(r, c, QTableWidgetItem(str(v)))
            runs = list(reversed(historial.cargar()[-50:]))
            t = self.hist_runs
            t.setRowCount(len(runs))
            for r, e in enumerate(runs):
                et = e.get("etapas", {})
                vals = [e.get("nombre", ""), e.get("preset", ""), *(historial.fmt(et.get(k, 0)) for k, _ in historial.ETAPAS),
                        historial.fmt(e.get("total", 0)), e.get("clips", 0), e.get("aprobados", 0), e.get("rechazados", 0)]
                for c, v in enumerate(vals):
                    t.setItem(r, c, QTableWidgetItem(str(v)))
            mapa = sorted(historial.procesados(self.s.output_dir).values(), key=lambda d: d["t"], reverse=True)
            t = self.hist_done
            t.setRowCount(len(mapa))
            for r, d in enumerate(mapa):
                vals = [d["nombre"] or Path(d["video"]).stem,
                        time.strftime("%Y-%m-%d %H:%M", time.localtime(d["t"])) if d["t"] else "",
                        d["clips"], ", ".join(d["presets"])]
                for c, v in enumerate(vals):
                    t.setItem(r, c, QTableWidgetItem(str(v)))
                b = QPushButton("📁 Abrir carpeta"); b.setObjectName("small")
                b.clicked.connect(lambda _=False, d=d: self._open_done_folder(d))
                t.setCellWidget(r, 4, b)
                t.setRowHeight(r, 42)
            self.hist_note.setText("" if mapa else "Aún no hay videos procesados.")
        except Exception as e:  # noqa: BLE001
            self.hist_note.setText(f"⚠️ No pude leer el historial: {e}")

    def _open_done_folder(self, d: dict):
        for p in (d.get("carpeta"), self.s.output_dir):
            if p and Path(p).exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
                return
        self.toast("Esa carpeta ya no existe")

    def _all_files(self) -> list[str]:
        return [f for g in self._groups.values() for f in g.files()]

    # ---------------- Resultados
    def _page_results(self) -> QWidget:
        w, lay = page("Mis clips", "Todos los clips que ha hecho Chispa, por directo: pulsa un directo para ver sus clips "
                                   "(ordenados por puntuación). Pulsa ✏️ Editar para ajustar el recorte o pedir un título "
                                   "recomendado. Dale 👍 o 👎: Chispa aprende de tus gustos.")
        self.sel_mode, self._sel, self._groups = False, set(), {}
        top = QHBoxLayout()
        ob = QPushButton("📂 Abrir carpeta de salida"); ob.setObjectName("soft")
        ob.clicked.connect(lambda: (Path(self.s.output_dir).mkdir(parents=True, exist_ok=True),
                                    QDesktopServices.openUrl(QUrl.fromLocalFile(self.s.output_dir))))
        lb = QPushButton("🔄 Actualizar lista"); lb.clicked.connect(self._load_previous_results)
        lb.setToolTip("Vuelve a leer todos los clips de la carpeta de salida")
        self.clean_btn = QPushButton("🧹 Limpiar lista")
        self.clean_btn.setToolTip("Quita de esta lista los clips que hay ahora (NO borra ningún video: siguen en su "
                                  "carpeta).\nLos clips nuevos que hagas sí saldrán. Se deshace con «👁 Ver ocultos».")
        self.clean_btn.clicked.connect(self._clean_list)
        self.hidden_btn = QPushButton("👁 Ver ocultos"); self.hidden_btn.clicked.connect(self._show_hidden)
        self.hidden_btn.setToolTip("Vuelve a enseñar los clips que quitaste con «🧹 Limpiar lista»")
        self.hidden_btn.hide()
        self.sel_toggle = QPushButton("☑ Seleccionar varios"); self.sel_toggle.setCheckable(True); self.sel_toggle.setObjectName("pill")
        self.sel_toggle.setToolTip("Marca varios clips (o directos enteros) para eliminarlos de una vez")
        self.sel_toggle.toggled.connect(self._toggle_sel_mode)
        rl = QPushButton("🔗 Volver a poner un directo"); rl.setObjectName("soft")
        rl.setToolTip("¿Moviste o borraste el directo y ya no puedes editar sus clips completos?\n"
                      "Elige el video y Chispa lo vuelve a enlazar: al darle ✏️ Editar, el clip sale tal como lo "
                      "dejaste\n(cortes, subtítulos, zooms, sonidos, textos…). Si es el mismo archivo, ni siquiera "
                      "tiene que volver a analizarlo.")
        rl.clicked.connect(lambda: self.relink_directo())
        for b in (ob, lb, rl, self.clean_btn, self.hidden_btn, self.sel_toggle):
            top.addWidget(b)
        top.addStretch(1)
        lay.addLayout(top)
        self.sel_bar = QFrame(); self.sel_bar.setObjectName("row")
        sb = QHBoxLayout(self.sel_bar); sb.setContentsMargins(12, 8, 12, 8); sb.setSpacing(8)
        self.sel_lbl = label("0 seleccionados")
        s_all = QPushButton("Todos"); s_all.setObjectName("small"); s_all.clicked.connect(lambda: self.select_files(self._all_files()))
        s_none = QPushButton("Ninguno"); s_none.setObjectName("small"); s_none.clicked.connect(lambda: self.select_files([], clear=True))
        self.sel_recut = QPushButton("✂️ Rehacer cortes"); self.sel_recut.setObjectName("soft")
        self.sel_recut.setToolTip("Vuelve a cortar los clips seleccionados con la forma nueva de cortar (sin comerse "
                                  "tiroteos, muertes ni lo que pasa en pantalla)\ny sobrescribe cada archivo. Los "
                                  "que cortaste tú a mano en el editor no se tocan.")
        self.sel_recut.clicked.connect(lambda: self.recut_clips(sorted(self._sel)))
        self.sel_del = QPushButton("🗑 Eliminar seleccionados"); self.sel_del.setObjectName("danger")
        self.sel_del.clicked.connect(lambda: self.delete_clips(sorted(self._sel)))
        for x in (self.sel_lbl, s_all, s_none):
            sb.addWidget(x)
        sb.addStretch(1); sb.addWidget(self.sel_recut); sb.addWidget(self.sel_del)
        self.sel_bar.hide()
        lay.addWidget(self.sel_bar)
        self.rating_lbl = label("", "sub", True)
        lay.addWidget(self.rating_lbl)
        self.refresh_ratings()
        self.clips_sum = label("", "sub")
        lay.addWidget(self.clips_sum)
        self.results_box = QVBoxLayout(); self.results_box.setSpacing(12)
        self.empty_lbl = label("Aún no hay clips. ¡Crea los primeros! ✨", "sub")
        self.results_box.addWidget(self.empty_lbl)
        lay.addLayout(self.results_box); lay.addStretch(1)
        return self._scroll(w)

    def refresh_ratings(self):
        pos, neg = feedback.counts()
        left = max(0, 6 - pos - neg)
        if feedback.load_model() is not None:
            msg = "Chispa ya usa tus gustos al elegir momentos. Cuantos más califiques, mejor."
        elif left:
            msg = f"Califica {left} clips más (con algún 👍 y algún 👎) para que Chispa aprenda tus gustos."
        else:
            msg = "Falta al menos un 👍 y un 👎 distintos para que Chispa aprenda tus gustos."
        self.rating_lbl.setText(f"⭐ Llevas 👍 {pos} · 👎 {neg}. {msg}")

    # ---- «Mis clips»: todos los clips, por directo
    def _make_card(self, meta: dict, entry: dict) -> "ClipCard":
        return ClipCard(meta, self, entry)

    def _new_group(self, key: str, nombre: str, t: float, top: bool) -> "mis_clips.ClipGroup":
        g = mis_clips.ClipGroup(self, key, nombre, t, self._make_card)
        g.set_sel_mode(self.sel_mode)
        self._groups[key] = g
        if top:
            self.results_box.insertWidget(1, g)
        else:
            self.results_box.addWidget(g)
        return g

    def _drop_group(self, key: str):
        g = self._groups.pop(key, None)
        if g is not None:
            g.setParent(None); g.deleteLater()

    def _refresh_summary(self):
        n = sum(len(g.clips()) for g in self._groups.values())
        self.empty_lbl.setVisible(n == 0)
        hid = len(mis_clips.ocultos())
        self.hidden_btn.setText(f"👁 Ver ocultos ({hid})"); self.hidden_btn.setVisible(hid > 0)
        self.clips_sum.setText(f"🎞️ {n} clips de {len(self._groups)} directos" if n else "")

    def _add_result(self, meta: dict, top=True):
        # un clip recién hecho (o recién renderizado desde la revisión): a la pestaña de su directo, arriba
        key, nombre = mis_clips.clave_de(meta)
        hid = mis_clips.ocultos()
        if mis_clips._norm(meta.get("file", "")) in hid:          # lo volviste a hacer: que se vea
            hid.discard(mis_clips._norm(meta["file"])); mis_clips.guardar_ocultos(hid)
        g = self._groups.get(key)
        if g is None:
            g = self._new_group(key, nombre, time.time(), top)
        elif top and self.results_box.indexOf(g) != 1:
            self.results_box.removeWidget(g); self.results_box.insertWidget(1, g)
        g.add_new(meta)
        if not g.is_open:
            g.set_open(True)
        self._refresh_summary()
        try:      # en cuanto se pueda, que abrirlo en el editor sea instantáneo
            calentar.pedir([meta], self.s)
            jg = getattr(self, "_job_groups", None)
            if self.running and jg is not None and key not in jg:
                jg.append(key)
        except Exception:  # noqa: BLE001
            pass

    def _load_previous_results(self):
        abiertos = {k for k, g in self._groups.items() if g.is_open}
        primera = not self._groups and not getattr(self, "_mis_cargado", False)
        for k in list(self._groups):
            self._drop_group(k)
        try:
            datos, _ = mis_clips.cargar(self.s.output_dir)
        except Exception as e:  # noqa: BLE001
            datos = []
            self.toast(f"⚠️ No pude leer los clips: {e}")
        for i, d in enumerate(datos):
            g = self._new_group(d["key"], d["nombre"], d["t"], top=False)
            for tanda in d["tandas"]:
                g.add_tanda(tanda, multi=len(d["tandas"]) > 1)
            g.refresh_head()
            if d["key"] in abiertos or (primera and i == 0):
                g.set_open(True)
        self._mis_cargado = True
        if primera and datos:      # el último directo, preparado para editar (despacio, al poco de abrir Chispa)
            ultimos = [m for t in datos[0]["tandas"] for m in t["metas"]]
            QTimer.singleShot(8000, lambda: calentar.pedir(ultimos, self.s, limite=40))
        vivos = set(self._all_files())
        self._sel &= vivos
        self._sel_changed()
        self._refresh_summary()

    def _clean_list(self):
        files = self._all_files()
        if not files:
            self.toast("La lista ya está vacía")
            return
        if QMessageBox.question(
                self, "Limpiar lista",
                f"Quito de esta lista los {len(files)} clips que hay ahora.\n\n"
                "NO se borra ningún video: siguen en su carpeta. Los clips nuevos que hagas sí saldrán aquí.\n"
                "Para volver a verlos: «👁 Ver ocultos».") != QMessageBox.Yes:
            return
        hid = mis_clips.ocultos() | {mis_clips._norm(f) for f in files}
        mis_clips.guardar_ocultos(hid)
        _anotar("ACCION", f"Limpiar lista de Mis clips: {len(files)} clips ocultos")
        self._load_previous_results()
        self.toast(f"🧹 Lista limpia ({len(files)} clips ocultos; los videos siguen en su carpeta)")

    def _show_hidden(self):
        n = len(mis_clips.ocultos())
        mis_clips.guardar_ocultos(set())
        self._load_previous_results()
        self.toast(f"👁 {n} clips vuelven a la lista")

    # ---- volver a poner un directo que ya no está
    def relink_directo(self, key: str | None = None):
        from .. import relink
        faltan = {k: g for k, g in self._groups.items() if g.source_missing()}
        if key is not None and key not in faltan:
            self.toast("Ese directo ya está en su sitio ✔")
            return
        if not faltan:
            QMessageBox.information(self, "Volver a poner un directo",
                                    "Todos los directos de tus clips están en su sitio: ya puedes editarlos completos ✔")
            return
        vid = "Vídeos (" + " ".join("*" + x for x in VIDEO_EXTS) + ")"
        if key is not None:
            g = faltan[key]
            start = str(Path(g.source()).parent) if Path(g.source()).parent.exists() else ""
            f, _ = QFileDialog.getOpenFileName(self, f"¿Dónde está ahora «{Path(g.source()).name}»?", start, vid)
            pares = [(g, f)] if f else []
        else:
            files, _ = QFileDialog.getOpenFileNames(
                self, "Elige el directo (o varios) que ya no estaba en su sitio", "", vid)
            pares, libres = [], dict(faltan)
            for f in files:
                g = next((g for g in libres.values() if Path(g.source()).name.lower() == Path(f).name.lower()), None)
                if g is None:          # le cambiaste el nombre: que digas cuál es
                    ops = [f"{g.nombre}  ({len(g.clips())} clips)" for g in libres.values()]
                    if not ops:
                        break
                    sel, ok = QInputDialog.getItem(self, "¿De qué directo es?",
                                                   f"«{Path(f).name}» no se llama como ningún directo que falte.\n"
                                                   "¿De cuál de estos es?", ops, 0, False)
                    if not ok:
                        continue
                    g = list(libres.values())[ops.index(sel)]
                libres.pop(g.key, None)
                pares.append((g, f))
        hechos = []
        for g, f in pares:
            r = self._relink_one(relink, g, f)
            if r:
                hechos.append(r)
        if not hechos:
            return
        self._load_previous_results()
        n = sum(x[0] for x in hechos)
        rapido = all(x[1] != 0 for x in hechos)
        QMessageBox.information(
            self, "Directo puesto 🔗",
            f"Listo: {n} clips de {len(hechos)} directo{'s' if len(hechos) > 1 else ''} se pueden editar completos "
            "otra vez, tal como los dejaste.\n\n"
            + ("Chispa reutiliza lo que ya había analizado de ese directo: el editor abre rápido."
               if rapido else
               "No encontré el análisis de antes (el archivo cambió o se borró la caché): la primera vez que "
               "edites uno de sus clips tardará un poco más, porque vuelve a leer el directo.")
            + "\n\nAl guardar un clip con el mismo título, se sobrescribe el mismo archivo (no sale otro).")

    def _relink_one(self, relink, g, new: str):
        old = g.source()
        try:
            from ..media import probe
            dur = probe(new).duration
            fin = max(float(e["meta"].get("end", 0)) for e in g.clips())
            if dur + 2 < fin and QMessageBox.question(
                    self, "¿Es el mismo directo?",
                    f"«{Path(new).name}» dura {fmt_t(dur)} pero los clips de «{g.nombre}» llegan hasta {fmt_t(fin)}.\n"
                    "No parece el mismo directo. ¿Usarlo igual?") != QMessageBox.Yes:
                return None
        except Exception as e:  # noqa: BLE001
            if QMessageBox.question(self, "¿Es un video?", f"No pude leer «{Path(new).name}» ({e}). ¿Usarlo igual?")                     != QMessageBox.Yes:
                return None
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            n_cache = relink.alias_cache(old, new)
            n = relink.update_refs(old, new, mis_clips._resumenes(self.s.output_dir))
        finally:
            QApplication.restoreOverrideCursor()
        _anotar("ACCION", f"Directo vuelto a poner: {old} -> {new} ({n} clips, análisis {n_cache})")
        try:
            self.refresh_pending()
        except Exception:  # noqa: BLE001
            pass
        return n, n_cache

    # ---- seleccionar varios
    def _toggle_sel_mode(self, on: bool):
        self.sel_mode = on
        if not on:
            self._sel.clear()
        for g in self._groups.values():
            g.set_sel_mode(on)
        self.sel_bar.setVisible(on)
        self._sel_changed()

    def card_selected(self, file: str, on: bool):
        if on:
            self._sel.add(file)
        else:
            self._sel.discard(file)
        self._sel_changed()

    def select_files(self, files: list[str], toggle: bool = False, clear: bool = False):
        if clear:
            self._sel.clear()
        elif toggle and files and all(f in self._sel for f in files):
            self._sel.difference_update(files)
        else:
            self._sel.update(files)
        for g in self._groups.values():
            for e in g.clips():
                if e["card"] is not None:
                    e["card"].sync_sel()
        self._sel_changed()

    def _sel_changed(self):
        n = len(self._sel)
        self.sel_lbl.setText(f"{n} seleccionado{'s' if n != 1 else ''}")
        self.sel_del.setEnabled(n > 0)
        self.sel_recut.setEnabled(n > 0 and not getattr(self, "_recutting", False))

    # ---- rehacer los cortes (con la forma nueva de cortar)
    def recut_clips(self, files: list[str]):
        import copy
        entries = {e["meta"]["file"]: e for g in self._groups.values() for e in g.clips()}
        metas = [entries[f]["meta"] for f in files if f in entries]
        ok, mano, sin_src, sin_cortes = [], 0, 0, 0
        for m in metas:
            if not m.get("jump_cuts"):
                sin_cortes += 1
            elif not Path(m.get("source", "")).exists():
                sin_src += 1
            elif m.get("manual_keep"):
                mano += 1
            else:
                ok.append(m)
        notas = "".join(x for x in (
            f"\n• {mano} los cortaste tú a mano en el editor: no los toco." if mano else "",
            f"\n• {sin_src} no tienen su directo («🔗 Volver a poner un directo» primero)." if sin_src else "",
            f"\n• {sin_cortes} se hicieron sin «Cortes como los míos»: no tienen cortes que rehacer." if sin_cortes else ""))
        if not ok:
            QMessageBox.information(self, "Rehacer cortes", "No hay clips que pueda volver a cortar." + notas)
            return
        self._collect_settings()
        estilo = self.s.active_profile or "ninguno"
        if QMessageBox.question(
                self, "Rehacer cortes",
                f"Vuelvo a cortar {len(ok)} clip{'s' if len(ok) > 1 else ''} con la forma nueva: no se come "
                "tiroteos, muertes ni lo que pasa en pantalla, y no deja trocitos sueltos.\n\n"
                "Cada clip se SOBRESCRIBE (mismo archivo, mismo título). Tarda unos 30 s por clip.\n"
                f"Tus cortes aprendidos: los del estilo con el que se hizo cada clip; si no lo sabe, «{estilo}»."
                + notas) != QMessageBox.Yes:
            return
        s = replace(self.s)
        todo = [copy.deepcopy(m) for m in ok]

        def job(wk):
            from ..pipeline import render_from_meta
            hechos, fallos = 0, []
            for i, m in enumerate(todo, 1):
                if wk.cancel.is_set():
                    break
                wk.progress.emit((i - 1) / len(todo), f"✂️ Rehaciendo cortes {i}/{len(todo)}: {m['title'][:50]}")
                old = m["file"]
                m["manual_keep"] = None
                if m.get("mode") == "estilo" and not m.get("profile") and s.active_profile:
                    m["profile"] = s.active_profile          # que lo recuerde para la próxima vez
                try:
                    r = render_from_meta(m, s, log=lambda *_: None)
                    r["_old_file"] = old
                    wk.clip.emit(r)
                    hechos += 1
                except Exception as e:  # noqa: BLE001
                    fallos.append(f"{m['title'][:40]}: {e}")
            return hechos, fallos

        self._recutting = True
        self._sel_changed()
        th, wk = start_worker(self, job)
        wk.progress.connect(lambda p, t: self.clips_sum.setText(f"{t}  ({p:.0%})"))
        wk.clip.connect(self._recut_done)

        def fin(ok_, msg):
            self._recutting = False
            self._sel_changed()
            self._refresh_summary()
            if not ok_:
                self.toast(f"⚠️ Rehacer cortes: {msg}")

        def res(r):
            hechos, fallos = r
            self.toast(f"✂️ {hechos} clip{'s' if hechos != 1 else ''} con los cortes nuevos"
                       + (f" · ⚠️ {len(fallos)} fallaron" if fallos else ""))
            if fallos:
                QMessageBox.warning(self, "Rehacer cortes", "No pude con estos:\n" + "\n".join(fallos[:10]))
        wk.result.connect(res)
        wk.finished.connect(fin)
        _anotar("ACCION", f"Rehacer cortes de {len(todo)} clips")
        th.start()

    def _recut_done(self, meta: dict):
        old = meta.pop("_old_file", meta["file"])
        for g in self._groups.values():
            for e in g.clips():
                if e["meta"]["file"] == old:
                    e["meta"] = meta
                    if e["card"] is not None:
                        e["card"].build(meta)
                    if old in self._sel:
                        self._sel.discard(old); self._sel.add(meta["file"])
                    return

    # ---- eliminar (a la papelera de reciclaje)
    def delete_clips(self, files: list[str]):
        files = [f for f in dict.fromkeys(files) if f]
        if not files:
            self.toast("No hay clips seleccionados")
            return
        if len(files) == 1:
            meta = next((e["meta"] for g in self._groups.values() for e in g.clips() if e["meta"]["file"] == files[0]),
                        {})
            what = f"«{meta.get('title') or Path(files[0]).stem}»"
        else:
            what = f"estos {len(files)} clips"
        if QMessageBox.question(self, "Eliminar", f"¿Eliminar {what}?\n\nSe borra{'n' if len(files) > 1 else ''} de "
                                "su carpeta y va{'n' if len(files) > 1 else ''} a la papelera de reciclaje "
                                "(de ahí los puedes recuperar).") != QMessageBox.Yes:
            return
        ok, fail = set(), []
        for f in files:
            if not Path(f).exists() or QFile.moveToTrash(f):
                ok.add(mis_clips._norm(f))
            else:
                fail.append(f)
        for k in list(self._groups):
            g = self._groups[k]
            g.remove_files(ok)
            if not g.clips():
                self._drop_group(k)
        self._sel = {f for f in self._sel if mis_clips._norm(f) not in ok}
        self._sel_changed()
        self._refresh_summary()
        _anotar("ACCION", f"Eliminar clips (papelera): {len(ok)} ok, {len(fail)} fallaron")
        if fail:
            self.toast(f"🗑 {len(ok)} a la papelera · ⚠️ {len(fail)} no se pudieron (¿están abiertos en otro programa?)")
        else:
            self.toast(f"🗑 {len(ok)} clip{'s' if len(ok) != 1 else ''} a la papelera de reciclaje")

    def open_editor(self, cardw: ClipCard):
        from .editor import ClipEditor

        self._collect_settings()
        editor = ProEditor if Path(cardw.meta.get("source", "")).exists() else ClipEditor
        dlg = editor(cardw.meta, self.s, self)
        if editor is ProEditor:      # mientras editas este, los demás de su directo se van preparando
            try:
                g = self._groups.get(mis_clips.clave_de(cardw.meta)[0])
                metas = [e["meta"] for e in g.clips()] if g is not None else []
                me = mis_clips._norm(cardw.meta.get("file", ""))
                i = next((n for n, m in enumerate(metas) if mis_clips._norm(m.get("file", "")) == me), -1)
                calentar.pedir(metas[i + 1:] + metas[:max(0, i)], self.s, primero=True, limite=40)
            except Exception:  # noqa: BLE001
                pass
        dlg.saved.connect(lambda meta: (cardw.build(meta), self.toast("Clip actualizado ✔")))
        dlg.exec()

    # ---------------- Entrenar
    def _page_train(self) -> QWidget:
        w, lay = page("Entrenar mi estilo", "Dale a Chispa la carpeta con tus clips ya editados (puede tener subcarpetas). "
                                            "Aprende qué momentos eliges, cuánto duran, tu ritmo y tus temas; tu identidad "
                                            "visual (fuente, colores y posición de subtítulos, título al inicio, tu logo) "
                                            "y cómo titulas (de los nombres de archivo).")
        self.prof_name = QLineEdit(); self.prof_name.setPlaceholderText("Ponle un nombre nuevo: ej. «gta 6», «arma reforger»…")
        self.prof_dir = QLineEdit(); self.prof_dir.setPlaceholderText("Carpeta con tus clips editados…")
        pick = QPushButton("Elegir carpeta"); pick.clicked.connect(self._pick_train_dir)
        self.max_clips = QSpinBox(); self.max_clips.setRange(10, 1_000_000); self.max_clips.setSingleStep(50)
        self.max_clips.setValue(self.s.train_max_clips or 300); self.max_clips.setButtonSymbols(QSpinBox.NoButtons)
        self.max_clips.setAlignment(Qt.AlignCenter); self.max_clips.setFixedWidth(90)
        self.train_all = QCheckBox("Todos, sin límite")
        self.train_all.setChecked(self.s.train_max_clips == 0)
        self.train_all.toggled.connect(lambda on: (self.max_clips.setEnabled(not on), self._update_train_count()))
        self.max_clips.setEnabled(not self.train_all.isChecked())
        self.max_clips.valueChanged.connect(lambda *_: self._update_train_count())
        self.prof_dir.editingFinished.connect(self._scan_train_dir)
        self.train_count = label("", "sub", True); self.train_count.setTextFormat(Qt.RichText)
        self._train_found: list = []
        self.train_dirs = QTreeWidget(); self.train_dirs.setHeaderHidden(True); self.train_dirs.setMinimumHeight(170)
        self.train_dirs.setMaximumHeight(340); self.train_dirs.hide()
        self.train_dirs.itemChanged.connect(lambda *_: self._update_train_count())
        self.train_tools = QWidget(); tl = QHBoxLayout(self.train_tools); tl.setContentsMargins(0, 0, 0, 0)
        for txt, fn in (("☑ Marcar todas", lambda: self._train_check_all(True)),
                        ("☐ Quitar todas", lambda: self._train_check_all(False)),
                        ("▾ Abrir todo", lambda: self.train_dirs.expandAll()),
                        ("▸ Cerrar todo", lambda: (self.train_dirs.collapseAll(), self.train_dirs.expandToDepth(0)))):
            b = QPushButton(txt); b.clicked.connect(fn); tl.addWidget(b)
        tl.addStretch(1); self.train_tools.hide()
        r1 = QHBoxLayout(); r1.addWidget(label("Nombre del perfil")); r1.addWidget(self.prof_name, 1)
        r2 = QHBoxLayout(); r2.addWidget(self.prof_dir, 1); r2.addWidget(pick)
        r3 = QHBoxLayout(); r3.addWidget(label("Analizar a fondo")); r3.addWidget(self.train_all)
        r3.addWidget(label("o solo los")); r3.addWidget(self.max_clips)
        r3.addWidget(label("más recientes", "sub")); r3.addStretch(1)
        rb = QHBoxLayout()
        self.train_btn = QPushButton("🧠  Aprender mi estilo"); self.train_btn.setObjectName("primary")
        self.train_btn.clicked.connect(self._train)
        self.train_cancel = QPushButton("Cancelar"); self.train_cancel.setEnabled(False)
        rb.addWidget(self.train_btn, 1); rb.addWidget(self.train_cancel)
        self.train_bar = QProgressBar(); self.train_bar.setRange(0, 1000); self.train_bar.setFormat("")
        self.train_stage = label("", "sub", True)
        self.games_edit = QLineEdit(", ".join(self.s.games or DEFAULT_GAMES))
        self.games_edit.setToolTip("Chispa aprende cómo editas cada uno de estos juegos y, al crear clips, mira a cuál "
                                   "juegas.\nSi el nombre de una carpeta o de un archivo dice el juego, le hace caso.")
        rg = QHBoxLayout(); rg.addWidget(label("Mis juegos")); rg.addWidget(self.games_edit, 1)
        self.train_res = ResourceBar()
        self.train_turbo = label("⚡ El entrenamiento siempre usa «Máxima velocidad» (todo tu PC).", "sub", True)
        lay.addWidget(card(r1, r2, self.train_tools, self.train_dirs, self.train_count, rg, r3, rb, self.train_bar, self.train_stage,
                           self.train_turbo, self.train_res))
        if self.prof_dir.text():
            self._scan_train_dir()
        # tus efectos de sonido
        self.sfx_dir = QLineEdit(self.s.sound_library); self.sfx_dir.setPlaceholderText("Carpeta con tus efectos de sonido…")
        sfx_pick = QPushButton("Elegir carpeta"); sfx_pick.clicked.connect(self._pick_sfx_dir)
        self.sfx_learn = QPushButton("🔊  Aprender mis efectos de sonido"); self.sfx_learn.setObjectName("primary")
        self.sfx_learn.clicked.connect(self._learn_sfx)
        self.sfx_stage = label("", "sub", True)
        sr1 = QHBoxLayout(); sr1.addWidget(self.sfx_dir, 1); sr1.addWidget(sfx_pick)
        lay.addWidget(card(label("🔊 Mis efectos de sonido", "h1"),
                           label("Dale a Chispa tu carpeta de sonidos (mp3, wav… también recopilaciones con muchos sonidos "
                                 "seguidos). Escucha tus clips del estilo en uso, encuentra cuáles de tus sonidos pones, "
                                 "en qué momento y a qué volumen, y al crear clips con «💥 Efectos de sonido» los pone "
                                 "como tú según lo que pasa. También se aprende solo cada vez que entrenas un estilo.",
                                 "sub", True), sr1, self.sfx_learn, self.sfx_stage))
        self.styles_box = QVBoxLayout(); self.styles_box.setSpacing(8)
        lay.addWidget(card(label("Mis estilos guardados", "h1"),
                           label("Cada entrenamiento se guarda como un estilo aparte (entrenar uno nuevo no borra los "
                                 "demás). Elige cuál usar o borra los que ya no necesites.", "sub", True),
                           self.styles_box))
        imp = QPushButton("📊 Importar estadísticas"); imp.setObjectName("soft"); imp.clicked.connect(self._import_stats)
        wipe = QPushButton("Quitarlas"); wipe.clicked.connect(lambda: (stats.clear(), self._refresh_stats()))
        sr = QHBoxLayout(); sr.addWidget(imp); sr.addWidget(wipe); sr.addStretch(1)
        self.stats_lbl = label("", "sub", True)
        lay.addWidget(card(label("Lo que funcionó", "h1"),
                           label("En TikTok Studio (o YouTube Studio), en la parte de analíticas, descarga los datos de tu "
                                 "contenido en CSV o Excel e impórtalos aquí. Chispa imitará más los clips con más vistas. "
                                 "Se guarda solo en tu PC.", "sub", True), sr, self.stats_lbl))
        self._refresh_stats()
        self.train_info = label("", "", False); self.train_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.train_info.setTextFormat(Qt.RichText); self.train_info.setStyleSheet("font-size: 11pt;")
        self.view_profile = ""           # el estilo que estás viendo/editando abajo (vacío = el que está en uso)
        self.style_editor = StyleEditor(self._style_saved)
        self.info_card = card(label("Lo que Chispa sabe de ti", "h1"), self.train_info, self.style_editor)
        lay.addWidget(self.info_card)
        lay.addStretch(1)
        self.train_scroll = self._scroll(w)
        return self.train_scroll

    def _pick_sfx_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Carpeta con tus efectos de sonido", self.sfx_dir.text() or "")
        if d:
            self.sfx_dir.setText(d)
            self.s.sound_library = d; self.s.save()
            self._estados.clear(); self._refresh_styles()

    def _learn_sfx(self):
        """Aprende tus efectos de sonido en el estilo que estás viendo (o el que está en uso), sin volver a entrenarlo."""
        folder = self.sfx_dir.text().strip()
        if not folder or not Path(folder).is_dir():
            QMessageBox.information(self, APP_NAME, "Elige la carpeta con tus efectos de sonido 🔊"); return
        if self.running:
            QMessageBox.information(self, APP_NAME, "Espera a que termine el trabajo en curso."); return
        names = StyleProfile.list_names()
        name = self.view_profile if self.view_profile in names else self.s.active_profile
        prof = StyleProfile.load(name) if name else None
        if prof is None or not prof.source_folder or not Path(prof.source_folder).is_dir():
            QMessageBox.information(self, APP_NAME, "Primero entrena un estilo con tus clips: los sonidos se aprenden "
                                    "escuchando esos clips."); return
        self.s.sound_library = folder; self.s.save()
        settings = self.s
        out_dir = Path(settings.output_dir).resolve() if settings.output_dir else None

        def job(wk):
            from ..sonidos import learn
            from ..style import StyleProfile as SP
            clips = []
            for f in Path(prof.source_folder).rglob("*"):
                if f.suffix.lower() not in VIDEO_EXTS or ".chispa" in f.parts:
                    continue
                try:      # los clips que hizo Chispa no son tuyos: no enseñan tus sonidos
                    if out_dir and f.resolve().is_relative_to(out_dir):
                        continue
                except Exception:  # noqa: BLE001
                    pass
                clips.append(f)
            clips.sort(key=lambda f: f.stat().st_mtime, reverse=True)
            maxc = settings.train_max_clips or len(clips)
            clips = [str(f) for f in clips[:max(maxc, prof.n_clips or 0)]]
            wk.log.emit(f"🔊 Escucho {len(clips)} de tus clips de «{name}»…")
            sfx = learn(clips, folder, settings, wk.progress.emit, wk.log.emit, wk.cancel)
            p2 = SP.load(name)
            p2.sfx = sfx
            p2.save()
            return sfx

        self.running = True
        self.sfx_learn.setEnabled(False)
        th, wk = start_worker(self, job)
        wk.progress.connect(lambda p, t: self.sfx_stage.setText(f"{p:.0%} · {t}"))
        wk.log.connect(lambda m: self.sfx_stage.setText(m.splitlines()[-1] if m else ""))

        def fin(ok, msg):
            self.running = False
            self.sfx_learn.setEnabled(True)
            if ok:
                self.sfx_stage.setText(f"¡Listo! Tus efectos de sonido quedaron aprendidos en «{name}». Actívalos en "
                                       "«Crear clips» → «💥 Efectos de sonido».")
            else:
                self.sfx_stage.setText(f"⚠️ {msg}")
            self._refresh_train_info()
        wk.finished.connect(fin)
        _anotar("ACCION", f"Aprender efectos de sonido · estilo «{name}» · carpeta {folder}")
        th.start()

    def _refresh_stats(self):
        data = stats.load()
        if not data:
            self.stats_lbl.setText("Todavía no has importado estadísticas."); return
        prof = StyleProfile.for_format(StyleProfile.load(self.s.active_profile) if self.s.active_profile else None)
        text = f"✅ {len(data)} vídeos con sus vistas."
        if prof is not None and prof.title_examples:
            found = sum(v is not None for v in stats.views_for(prof.title_examples, data))
            text += f" Coinciden con {found} clips del estilo «{prof.name}» (se emparejan por el título)."
        self.stats_lbl.setText(text)

    def _import_stats(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Estadísticas de tus vídeos", "", "CSV o Excel (*.csv *.xlsx)")
        if not files:
            return
        try:
            stats.import_files(files)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, APP_NAME, f"No pude leer las estadísticas:\n{e}"); return
        self._refresh_stats()
        self.toast("Estadísticas importadas ✔")

    def _restore_style(self):
        if self.running:
            QMessageBox.information(self, APP_NAME, "Espera a que termine el trabajo en curso."); return
        base = profiles_dir().parent / "copias"
        folder = QFileDialog.getExistingDirectory(self, "Elige la copia que quieres recuperar", str(base))
        if not folder:
            return
        try:
            name = StyleProfile.restore(folder)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, APP_NAME, str(e)); return
        self._refresh_profiles(); self._refresh_train_info()
        self.toast(f"Estilo «{name}» recuperado ✔")

    def _pick_train_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Carpeta con tus clips editados (se revisan también sus subcarpetas)")
        if d:
            self.prof_dir.setText(d)
            self._scan_train_dir()

    def _scan_train_dir(self):
        """Entra en la carpeta y en TODAS sus subcarpetas (a cualquier profundidad) y cuenta los clips, para que
        elijas con casillas qué carpetas entran en el estilo."""
        from ..style import rel_folder

        folder = self.prof_dir.text().strip()
        self._train_found = []
        self.train_dirs.blockSignals(True); self.train_dirs.clear(); self.train_dirs.blockSignals(False)
        self.train_dirs.hide(); self.train_tools.hide()
        if not folder:
            self.train_count.setText(""); return
        if not Path(folder).is_dir():
            self.train_count.setText("😕 Esa carpeta no existe."); return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self._train_found = [(rel_folder(p, folder), p) for p in Path(folder).rglob("*")
                                 if p.suffix.lower() in VIDEO_EXTS and p.is_file()]
        except OSError:
            pass
        finally:
            QApplication.restoreOverrideCursor()
        direct: dict = {}
        for rel, _ in self._train_found:
            direct[rel] = direct.get(rel, 0) + 1
        if len(direct) > 1:   # varias carpetas: elige cuáles usar (p. ej. quita la de otro juego)
            self._build_train_tree(direct)
        self._update_train_count()

    def _build_train_tree(self, direct: dict):
        """Árbol de carpetas con casillas. Cada carpeta con clips propios cuenta con ellos; si además tiene subcarpetas,
        sus clips sueltos salen aparte como «(clips sueltos aquí)». Marcar una carpeta marca todo lo que tiene dentro."""
        tree = self.train_dirs
        tree.blockSignals(True)
        nodes: dict = {}                       # ruta -> item
        totals: dict = {}                      # ruta -> clips con todas sus subcarpetas
        for rel, n in direct.items():
            if rel == "(sueltos)":
                continue
            parts = rel.split("/")
            for k in range(1, len(parts) + 1):
                key = "/".join(parts[:k])
                totals[key] = totals.get(key, 0) + n
        for key in sorted(totals, key=lambda s: [x.lower() for x in s.split("/")]):
            parent = nodes.get("/".join(key.split("/")[:-1]))
            it = QTreeWidgetItem(parent) if parent is not None else QTreeWidgetItem(tree)
            it.setText(0, f"📁 {key.split('/')[-1]}  ·  {totals[key]} clips")
            nodes[key] = it
        for key, it in nodes.items():
            sub = [c for c in nodes if c.startswith(key + "/") and "/" not in c[len(key) + 1:]]
            n = direct.get(key, 0)
            if sub:
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
                if n:
                    own = QTreeWidgetItem(it)
                    own.setText(0, f"🎞 (clips sueltos aquí)  ·  {n}")
                    own.setData(0, Qt.UserRole, key)
                    own.setFlags(own.flags() | Qt.ItemIsUserCheckable)
                    own.setCheckState(0, Qt.Checked)
            else:
                it.setData(0, Qt.UserRole, key)
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                it.setCheckState(0, Qt.Checked)
        if direct.get("(sueltos)"):
            raiz = QTreeWidgetItem(tree)
            raiz.setText(0, f"🎞 (clips sueltos en la carpeta principal)  ·  {direct['(sueltos)']}")
            raiz.setData(0, Qt.UserRole, "(sueltos)")
            raiz.setFlags(raiz.flags() | Qt.ItemIsUserCheckable)
            raiz.setCheckState(0, Qt.Checked)
        for key, it in nodes.items():          # los contenedores se marcan al final, según lo que tienen dentro
            if it.childCount():
                it.setCheckState(0, Qt.Checked)
        tree.expandToDepth(0)
        tree.blockSignals(False)
        tree.show(); self.train_tools.show()

    def _train_check_all(self, on: bool):
        self.train_dirs.blockSignals(True)
        it = QTreeWidgetItemIterator(self.train_dirs)
        while it.value():
            if it.value().flags() & Qt.ItemIsUserCheckable:
                it.value().setCheckState(0, Qt.Checked if on else Qt.Unchecked)
            it += 1
        self.train_dirs.blockSignals(False)
        self._update_train_count()

    def _train_selected_dirs(self) -> list[str] | None:
        """Carpetas marcadas (None = todas, o no hay árbol)."""
        if self.train_dirs.isHidden() or self.train_dirs.topLevelItemCount() == 0:
            return None
        out = []
        it = QTreeWidgetItemIterator(self.train_dirs)
        while it.value():
            x = it.value()
            d = x.data(0, Qt.UserRole)
            if d and x.checkState(0) == Qt.Checked:
                out.append(d)
            it += 1
        return out

    def _update_train_count(self):
        if not self._train_found:
            if self.prof_dir.text().strip() and Path(self.prof_dir.text().strip()).is_dir():
                self.train_count.setText("😕 No encontré vídeos en esa carpeta ni en sus subcarpetas.")
            return
        sel = self._train_selected_dirs()
        files = [p for top, p in self._train_found if sel is None or top in sel]
        if not files:
            self.train_count.setText("☝️ Marca al menos una carpeta."); return
        n = len(files) if self.train_all.isChecked() else min(len(files), self.max_clips.value())
        secs = n * 13      # analizar + que la IA reconozca el juego
        eta = f"{secs // 3600} h {secs % 3600 // 60:02d} min" if secs >= 3600 else f"{max(1, secs // 60)} min"
        n_dirs = len({top for top, _ in self._train_found if sel is None or top in sel})
        self.train_count.setText(f"📂 <b>{len(files)} clips</b> en {n_dirs} carpeta(s) (Chispa entra también en "
                                 f"las subcarpetas). Analizará a fondo <b>{n}</b> · unas <b>{eta}</b> la primera vez "
                                 "(lo ya transcrito va más rápido; el PC no se dormirá mientras tanto).")

    def _refresh_train_info(self):
        pos, neg = feedback.counts()
        parts = []
        names = StyleProfile.list_names()
        view = getattr(self, "view_profile", "")
        if view not in names:
            view = self.s.active_profile if self.s.active_profile in names else (names[0] if names else "")
        prof = StyleProfile.load(view) if view else None
        if hasattr(self, "style_editor"):
            self.style_editor.show_style(view if prof else "")
        parts.append(f"<b>Perfil «{prof.name}»</b><br>" + prof.summary().replace("\n", "<br>") if prof
                     else "Todavía no hay ningún perfil entrenado.")
        learned = "activo ✅" if feedback.load_model() is not None else "se activa con 6+ valoraciones (con 👍 y 👎)"
        parts.append(f"<br><br><b>Valoraciones:</b> 👍 {pos} · 👎 {neg} — modelo de gustos {learned}")
        self.train_info.setText("".join(parts))
        if hasattr(self, "styles_box"):
            self._refresh_styles()

    # ---------------- estilos guardados
    def _refresh_styles(self):
        _clear_layout(self.styles_box)
        names = StyleProfile.list_names()
        rec = QPushButton("♻ Recuperar una copia"); rec.setObjectName("small"); rec.clicked.connect(self._restore_style)
        self.styles_box.addWidget(rec, 0, Qt.AlignLeft)
        if not names:
            self.styles_box.addWidget(label("Aún no hay estilos. Entrena el primero arriba 👆", "sub"))
            return
        for n in names:
            prof = StyleProfile.load(n)
            row = QFrame(); row.setObjectName("row")
            v = QVBoxLayout(row); v.setContentsMargins(12, 8, 12, 8); v.setSpacing(6)
            est = self._estados.get(n)
            if est is None:
                self._calc_estado(n)
            st = label(self._estado_html(est, prof))
            st.setTextFormat(Qt.RichText); st.setWordWrap(True)
            v.addWidget(st)
            h = QHBoxLayout(); h.setSpacing(10)
            v.addLayout(h)
            active = n == self.s.active_profile
            info = f"{prof.n_clips} clips · {prof.dur_mean:.0f}s de media" if prof else "perfil dañado"
            if prof and (getattr(prof, "sfx", None) or {}).get("sounds"):
                info += f" · {len(prof.sfx['sounds'])} sonidos tuyos"
            if prof and getattr(prof, "title_lessons", None):
                info += f" · 📝 {len(prof.title_lessons)} títulos entendidos"
            zl = (getattr(prof, "zoom", None) or {}) if prof else {}
            if zl.get("n_clips"):
                nz = sum(k["n"] for k in (zl.get("kinds") or {}).values())
                info += f" · 🔍 {nz} zooms tuyos" if nz else " · 🔍 sin zooms"
            t = label(f"<b>{'✔ ' if active else ''}{n}</b>  <span style='color:#8E8699'>{info}</span>")
            t.setTextFormat(Qt.RichText)
            h.addWidget(t, 1)
            use = QPushButton("En uso" if active else "Usar este"); use.setObjectName("small"); use.setEnabled(not active)
            use.clicked.connect(lambda _=False, n=n: self._use_profile(n))
            dl = QPushButton("🗑 Borrar"); dl.setObjectName("danger")
            dl.clicked.connect(lambda _=False, n=n: self._delete_profile(n))
            ed = QPushButton("✏️ Ver / editar"); ed.setObjectName("small")
            ed.clicked.connect(lambda _=False, n=n: self._view_style(n))
            from ..estado_estilo import falta
            tt = QPushButton(); tt.setObjectName("small")
            tt.setToolTip("La IA mira cada clip con el que se entrenó este estilo junto a SU título y entiende por qué "
                          "le pusiste ese título. Así los títulos de los clips nuevos salen como escritos por ti.\n"
                          "Solo mira los clips que aún no había entendido (lo de antes se guarda).\n"
                          "Si hay otro trabajo en marcha, este espera su turno (en cola).")
            tt.clicked.connect(lambda _=False, n=n: self._learn_titles(n))
            self._boton_estado(tt, (n, "titulos"), "📝 Aprender títulos", "Títulos aprendidos",
                               falta(est.get("titulos")) if est and "titulos" in est else None)
            add = QPushButton("➕ Añadir clips"); add.setObjectName("small")
            add.setToolTip("Suma a este estilo los clips NUEVOS de la carpeta (y subcarpetas marcadas) que elegiste "
                           "arriba en «Entrenar». Los clips que ya conoce se saltan: no se vuelve a entrenar todo.\n"
                           "Los títulos, sonidos y zooms de los clips nuevos quedan pendientes: se aprenden con sus "
                           "botones (solo miran lo que falta).")
            add.clicked.connect(lambda _=False, n=n: self._add_clips(n))
            self._boton_estado(add, (n, "add"), "➕ Añadir clips", "", None)
            sz = QPushButton(); sz.setObjectName("small")
            sz.setToolTip("Mira y escucha los clips con los que se entrenó este estilo y aprende, al milímetro:\n"
                          "• tus ZOOMS: cuándo los haces, de qué tipo (de golpe, suave, corte con zoom), cuánto amplías, "
                          "cuánto se quedan y después de qué frases o sonidos\n"
                          "  (los zooms del juego, como apuntar con el arma, no cuentan);\n"
                          "• tus EFECTOS DE SONIDO (con la carpeta elegida en «🔊 Mis efectos de sonido»): cuáles usas y "
                          "en qué segundo exacto.\n"
                          "Así «🔍 Efectos de zoom» y «💥 Efectos de sonido» de «Crear clips» los hacen como tú, sin "
                          "improvisar (cada uno por separado). Solo mira los clips que faltan; lo ya visto se guarda.\n"
                          "Si hay otro trabajo en marcha, este espera su turno (en cola).")
            sz.clicked.connect(lambda _=False, n=n: self._learn_sound_zoom(n))
            pend = None
            if est and "zooms" in est:
                pend = falta(est.get("zooms")) + falta(est.get("sonidos"))
            self._boton_estado(sz, (n, "sz"), "🎬 Aprender sonidos y zooms", "Sonidos y zooms aprendidos", pend)
            from .. import narrador
            nr = QPushButton(); nr.setObjectName("small")
            nd = narrador.leer(n)
            nr.setToolTip("Escucha las voces de los clips de este estilo y busca a tu NARRADOR: la otra voz que a veces "
                          "pones (una voz que lee, de TikTok o CapCut…).\nAprende en qué clips sale, en qué momento, cuánto "
                          "habla, qué dice y cómo suena, para que «🎙️ Narrador como el mío» de «Crear clips» haga "
                          "narraciones parecidas.\nNo toca nada más del estilo. Lo ya escuchado se guarda: repetirlo es "
                          "rápido.\nSi hay otro trabajo en marcha, este espera su turno (en cola).")
            nr.clicked.connect(lambda _=False, n=n: self._learn_narrator(n))
            self._boton_estado(nr, (n, "narr"), "🎙️ Aprender mi narrador", "", None)
            if nd is not None and not (self._actual is not None and self._actual["key"] == (n, "narr")) \
                    and not any(c["key"] == (n, "narr") for c in self._cola):
                nr.setText("🎙️ Narrador aprendido ↻" if nd.get("aprendido") else "🎙️ Sin narrador ↻")
            ct = QPushButton(); ct.setObjectName("small")
            ct.setToolTip("Mira los silencios que DEJAS en tus clips (los que no cortas: un tiroteo, una persecución…) y "
                          "cuánta acción tienen, para que «✂️ Cortes como los míos» deje enteros los mismos que tú, en "
                          "vez de una regla fija.\nNo reentrena nada: solo escucha el audio de tus clips (los que ya "
                          "tenían su transcripción guardada) y suma eso al estilo. Antes guarda una copia.\n"
                          "Si hay otro trabajo en marcha, este espera su turno (en cola).")
            ct.clicked.connect(lambda _=False, n=n: self._learn_cuts(n))
            self._boton_estado(ct, (n, "cortes"), "✂️ Aprender mis cortes", "", None)
            sl_ = ((getattr(prof, "edit", None) or {}).get("sil") or {}) if prof else {}
            if prof is not None and (getattr(prof, "edit", None) or {}) and sl_.get("v") \
                    and not (self._actual is not None and self._actual["key"] == (n, "cortes")) \
                    and not any(c["key"] == (n, "cortes") for c in self._cola):
                ct.setText("✂️ Cortes aprendidos ↻")
            for b in (tt, add, sz, nr, ct):
                if prof is None:
                    b.setEnabled(False)
            h.addWidget(add); h.addWidget(tt); h.addWidget(sz); h.addWidget(nr); h.addWidget(ct)
            h.addWidget(ed); h.addWidget(use)
            h.addWidget(dl)
            self.styles_box.addWidget(row)

    # ---- qué ha aprendido cada estilo y qué le falta
    def _calc_estado(self, n: str) -> None:
        if n in self._est_calc:
            return
        self._est_calc.add(n)
        settings = self.s

        def run():
            try:
                from ..estado_estilo import estado
                prof = StyleProfile.load(n, raw=True)
                est = estado(prof, settings) if prof is not None else {}
            except Exception as e:  # noqa: BLE001
                print(f"estado de {n}: {e}")
                est = {}
            self.estado_listo.emit(n, est)
        import threading
        threading.Thread(target=run, daemon=True, name="estado-estilo").start()

    def _on_estado(self, n: str, est) -> None:
        self._est_calc.discard(n)
        self._estados[n] = est or {}
        if hasattr(self, "styles_box"):
            self._refresh_styles()

    @staticmethod
    def _estado_html(est, prof) -> str:
        if est is None:
            return "<span style='color:#8E8699'>⏳ Revisando qué ha aprendido este estilo…</span>"
        if not est or prof is None:
            return ""
        from ..estado_estilo import falta
        ok, mal = "#7BE0A0", "#FFD479"

        def parte(icono, nombre, par, extra=""):
            if par is None:
                return f"<span style='color:#8E8699'>{icono} {nombre}: elige tu carpeta de sonidos</span>"
            h, tot = par
            if tot == 0:
                return f"<span style='color:#8E8699'>{icono} {nombre}: sin clips que estudiar</span>"
            if h >= tot:
                return f"<span style='color:{ok}'>✔ {nombre} aprendidos de {tot} clips{extra}</span>"
            return f"<span style='color:{mal}'>{icono} {nombre}: {h} de {tot} — faltan {tot - h} clips por aprender</span>"
        partes = [parte("📝", "títulos", est.get("titulos")), parte("🔊", "sonidos", est.get("sonidos")),
                  parte("🔍", "zooms", est.get("zooms"), (
            f" (en {est.get('zooms_con', 0)} haces zoom, {est.get('zooms_n', 0)} zooms en total)"
            if est.get("zooms_n") else " (no haces zoom en ninguno)"))]
        pend = falta(est.get("titulos")) + falta(est.get("sonidos")) + falta(est.get("zooms"))
        cab = "" if pend else f"<b style='color:{ok}'>✔ Todo aprendido de los {est.get('total', 0)} clips de este estilo</b><br>"
        if pend:
            cab = (f"<b style='color:{mal}'>Quedan clips por aprender</b> "
                   f"<span style='color:#8E8699'>(el estilo tiene {est.get('total', 0)} clips)</span><br>")
        return cab + "  ·  ".join(partes)

    def _boton_estado(self, btn, key: tuple, texto: str, listo: str, pendientes) -> None:
        """Pone el botón en su estado: aprendiendo ahora, en cola, aprendido (verde) o normal con lo que falta."""
        verde = ("QPushButton:disabled{color:#7BE0A0;border:1px solid #3E8E62;background:rgba(62,142,98,0.18);}")
        ambar = ("QPushButton:disabled{color:#FFD479;border:1px solid #9A7B2E;background:rgba(154,123,46,0.15);}")
        if self._actual is not None and self._actual["key"] == key:
            btn.setText("⏳ Aprendiendo ahora…"); btn.setEnabled(False); btn.setStyleSheet(ambar)
        elif any(c["key"] == key for c in self._cola):
            pos = [c["key"] for c in self._cola].index(key) + 1
            btn.setText(f"🕐 En cola ({pos}º)"); btn.setEnabled(False); btn.setStyleSheet(ambar)
        elif pendientes == 0 and listo:
            btn.setText("✔ " + listo); btn.setEnabled(False); btn.setStyleSheet(verde)
        else:
            btn.setText(texto + (f" (faltan {pendientes})" if pendientes else ""))

    # ---- trabajos de estilos: de uno en uno, los demás en cola
    def _style_job(self, title: str, job, done_msg, key: tuple | None = None):
        """Un trabajo largo sobre un estilo guardado, con la barra de «Entrenar» (y su botón Cancelar). Si ya hay uno
        en marcha, este se pone en cola y empieza cuando termine el anterior (no se hacen dos a la vez)."""
        item = {"key": key or (title, "x"), "title": title, "job": job, "done": done_msg}
        if self._actual is not None:
            if item["key"] == self._actual["key"] or any(c["key"] == item["key"] for c in self._cola):
                return
            self._cola.append(item)
            self.train_stage.setText(f"{self._actual['title']}   ·   🕐 {len(self._cola)} en cola")
            self._refresh_styles()
            return
        self._arrancar(item)

    def _arrancar(self, item: dict) -> None:
        self._actual = item
        self.running = True
        self.train_btn.setEnabled(False); self.train_cancel.setEnabled(True)
        self.train_stage.setText(item["title"] + (f"   ·   🕐 {len(self._cola)} en cola" if self._cola else ""))
        th, wk = start_worker(self, item["job"])

        def cancelar():
            self._cola.clear()          # cancelar para el trabajo de ahora y vacía la cola
            wk.cancel.set()
        self.train_cancel.clicked.connect(cancelar)
        wk.progress.connect(lambda p, t: (self.train_bar.setValue(int(p * 1000)), self.train_stage.setText(
            t + (f"   ·   🕐 {len(self._cola)} en cola" if self._cola else ""))))
        wk.log.connect(lambda m: self.train_stage.setText(m.splitlines()[-1] if m else ""))

        def fin(ok, msg):
            self.running = False
            try:
                self.train_cancel.clicked.disconnect(cancelar)
            except Exception:  # noqa: BLE001
                pass
            self._estados.clear()        # lo que aprendió cada estilo cambió: se vuelve a mirar
            self._actual = None
            sigue = self._cola.pop(0) if self._cola else None
            self.train_btn.setEnabled(True); self.train_cancel.setEnabled(False)
            if ok:
                self.train_stage.setText(item["done"](wk))
                self.tray.showMessage(APP_NAME, item["done"](wk), self.icon, 5000)
            else:
                self.train_stage.setText(f"⚠️ {msg}")
            self._refresh_profiles(); self._refresh_train_info()
            if sigue is not None:
                QTimer.singleShot(400, lambda: self._arrancar(sigue))
        wk.finished.connect(fin)
        th.start()
        QTimer.singleShot(60, lambda: self.train_scroll.ensureWidgetVisible(self.train_bar, 50, 160))
        self._refresh_styles()

    def _learn_titles(self, name: str):
        if self.running and self._actual is None:
            QMessageBox.information(self, APP_NAME, "Espera a que termine el trabajo en curso."); return
        if not llm.is_available():
            QMessageBox.information(self, APP_NAME, "Para entender tus títulos hace falta la IA (Qwen 3.6). "
                                    "Descárgala en Ajustes."); return
        settings = self.s
        res = {}

        def job(wk):
            from .. import titulos_ctx
            from ..media import set_performance
            set_performance("maximo", settings.use_gpu)      # como entrenar: en turbo
            try:
                prof = StyleProfile.load(name, raw=True)
                if prof is None:
                    raise RuntimeError(f"No encuentro el estilo «{name}».")
                StyleProfile.backup(name)
                def parcial(lecs):
                    prof.title_lessons = lecs
                    prof.save()
                res["n"] = titulos_ctx.aprender_titulos(prof, settings, wk.progress.emit, wk.log.emit, wk.cancel,
                                                        guardar=parcial)
                prof.save()
            finally:
                llm.LocalLLM.shutdown()
                set_performance(settings.perf_mode, settings.use_gpu)

        self._style_job(f"📝 Entendiendo los títulos de «{name}»…", job,
                        lambda wk: f"📝 «{name}»: {res.get('n', 0)} títulos tuyos entendidos ✔ Los clips nuevos ya los usan.",
                        (name, "titulos"))

    def _learn_sound_zoom(self, name: str):
        if self.running and self._actual is None:
            QMessageBox.information(self, APP_NAME, "Espera a que termine el trabajo en curso."); return
        settings = self.s
        lib = self.sfx_dir.text().strip()
        if lib and Path(lib).is_dir() and lib != settings.sound_library:
            settings.sound_library = lib; settings.save()
            self._estados.clear()
        res = {}

        def job(wk):
            from ..media import set_performance
            from ..style import aprender_sonidos_zooms
            from ..zooms import describe
            set_performance("maximo", settings.use_gpu)      # como entrenar: en turbo
            try:
                prof = StyleProfile.load(name, raw=True)
                if prof is None:
                    raise RuntimeError(f"No encuentro el estilo «{name}».")
                if prof.name != name:
                    raise RuntimeError("El estilo no es el que se pidió.")
                StyleProfile.backup(name)
                res.update(aprender_sonidos_zooms(prof, settings, wk.progress.emit, wk.log.emit, wk.cancel,
                                                  guardar=prof.save))
                prof.save()
                res["zoom"] = (describe(prof.zoom) or [""])[0]
                res["sfx"] = len((prof.sfx or {}).get("sounds") or {})
            finally:
                set_performance(settings.perf_mode, settings.use_gpu)

        def done(wk):
            msg = f"🎬 «{name}»: zooms aprendidos de {res.get('zoom_clips', 0)} clips"
            if res.get("sfx_clips"):
                msg += f" y {res.get('sfx', 0)} sonidos tuyos de {res['sfx_clips']} clips"
            return msg + " ✔ «Crear clips» ya los hace como tú."

        self._style_job(f"🎬 Aprendiendo los sonidos y zooms de «{name}»…", job, done, (name, "sz"))

    def _learn_cuts(self, name: str):
        if self.running and self._actual is None:
            QMessageBox.information(self, APP_NAME, "Espera a que termine el trabajo en curso."); return
        settings = self.s
        res = {}

        def job(wk):
            from ..style import aprender_silencios
            prof = aprender_silencios(name, settings, wk.progress.emit, wk.log.emit, wk.cancel)
            res.update((getattr(prof, "edit", None) or {}).get("sil") or {})

        def done(wk):
            if res.get("ok"):
                return (f"✂️ «{name}»: dejas ~{res.get('rate', 0):.1f} silencios largos por minuto (de {res.get('n', 0)} "
                        "clips) ✔ «Cortes como los míos» ya deja los mismos que tú.")
            return f"✂️ «{name}»: no hay suficientes clips tuyos con cortes para aprender qué silencios dejas."

        self._style_job(f"✂️ Aprendiendo qué silencios no cortas en «{name}»…", job, done, (name, "cortes"))

    def _learn_narrator(self, name: str):
        if self.running and self._actual is None:
            QMessageBox.information(self, APP_NAME, "Espera a que termine el trabajo en curso."); return
        settings = self.s
        res = {}

        def job(wk):
            from .. import narrador
            from ..titulos_ctx import archivos_del_estilo
            prof = StyleProfile.load(name, raw=True)
            if prof is None:
                raise RuntimeError(f"No encuentro el estilo «{name}».")
            files = archivos_del_estilo(prof)
            if not files:
                raise RuntimeError("No encuentro los clips con los que se entrenó este estilo (¿se movió la carpeta?).")
            out = narrador.aprender(files, settings, wk.progress.emit, wk.log.emit, wk.cancel)
            narrador.guardar(name, out or {})
            res.update(out or {}, n=len(files))

        def done(wk):
            if res.get("clips"):
                return (f"🎙️ «{name}»: tu narrador sale en {res.get('clips', 0)} de {res.get('de') or res.get('n', 0)} clips "
                        f"({res.get('share', 0) * 100:.0f}%) ✔ «🎙️ Narrador como el mío» ya lo imita.")
            return (f"🎙️ «{name}»: escuché {res.get('n', 0)} clips y no encontré otra voz constante aparte de la tuya. "
                    "«🎙️ Narrador como el mío» usará uno de serie.")

        self._style_job(f"🎙️ Buscando tu narrador en «{name}»…", job, done, (name, "narr"))

    def _add_clips(self, name: str):
        if self.running and self._actual is None:
            QMessageBox.information(self, APP_NAME, "Espera a que termine el trabajo en curso."); return
        folder = self.prof_dir.text().strip()
        if not folder or not Path(folder).is_dir():
            QMessageBox.information(self, APP_NAME, "Arriba, en «Entrenar», elige la carpeta con los clips nuevos (y "
                                    "marca sus subcarpetas). Luego vuelve a pulsar «➕ Añadir clips» en el estilo."); return
        only = self._train_selected_dirs()
        if only == []:
            QMessageBox.information(self, APP_NAME, "Marca al menos una carpeta para aprender de ella 📁"); return
        r = QMessageBox.question(self, APP_NAME, f"¿Añadir al estilo «{name}» los clips nuevos de:\n{folder}\n"
                                 "(solo las carpetas marcadas)?\n\nLos clips que el estilo ya conoce se saltan. "
                                 "Antes guardo una copia del estilo.\nSus títulos, sonidos y zooms quedarán pendientes "
                                 "(con sus botones se aprenden solo los que faltan).")
        if r != QMessageBox.Yes:
            return
        settings = self.s
        res = {}

        def job(wk):
            from ..media import set_performance
            from ..style import add_to_profile
            set_performance("maximo", settings.use_gpu)      # entrenar: siempre en turbo
            try:
                _, res["n"] = add_to_profile(name, folder, settings, wk.progress.emit, wk.log.emit, wk.cancel,
                                             only_dirs=only)
            finally:
                llm.LocalLLM.shutdown()
                set_performance(settings.perf_mode, settings.use_gpu)

        self._style_job(f"➕ Añadiendo clips a «{name}»…", job,
                        lambda wk: f"➕ «{name}» aprendió {res.get('n', 0)} clips nuevos ✔ Faltan por aprender sus "
                                   "títulos, sonidos y zooms (botones del estilo).", (name, "add"))

    def _view_style(self, name: str):
        self.view_profile = name
        self._refresh_train_info()
        QTimer.singleShot(60, lambda: self.train_scroll.verticalScrollBar().setValue(self.info_card.y() - 10))

    def _style_saved(self, message: str):
        self._refresh_train_info(); self._refresh_stats()
        self.toast(message)

    def _use_profile(self, name: str):
        self.view_profile = name
        self.s.active_profile = name; self.s.mode = "estilo"; self.s.save()
        self._refresh_profiles(); self.mode_group.button(0).setChecked(True)
        self._refresh_train_info()
        self.toast(f"Estilo «{name}» activado ✔")

    def _delete_profile(self, name: str):
        if not name:
            QMessageBox.information(self, APP_NAME, "Elige primero un estilo en la lista."); return
        if self.running:
            QMessageBox.information(self, APP_NAME, "Espera a que termine el trabajo en curso."); return
        r = QMessageBox.question(self, APP_NAME, f"¿Borrar el estilo «{name}»?\n\nSe borra lo que Chispa aprendió con él "
                                 "Tus clips y los demás estilos no se tocan.\n"
                                 "Antes guardo una copia: la puedes traer de vuelta con «Recuperar una copia».")
        if r != QMessageBox.Yes:
            return
        StyleProfile.delete(name)
        if self.s.active_profile == name:
            rest = StyleProfile.list_names()
            self.s.active_profile = rest[0] if rest else ""
            self.s.save()
        self._refresh_profiles(); self._refresh_train_info()
        self.toast(f"Estilo «{name}» borrado 🗑")

    def _train(self):
        name = self.prof_name.text().strip() or "mi_estilo"
        name = "".join(ch for ch in name if ch not in '<>:"/\\|?*').strip() or "mi_estilo"
        folder = self.prof_dir.text().strip()
        if not folder or not Path(folder).is_dir():
            QMessageBox.information(self, APP_NAME, "Elige la carpeta con tus clips 📁"); return
        if self.running:
            QMessageBox.information(self, APP_NAME, "Espera a que termine la creación de clips en curso."); return
        if StyleProfile.exists(name):
            r = QMessageBox.question(self, APP_NAME, f"Ya tienes un estilo llamado «{name}».\n\n¿Quieres sustituirlo por "
                                     "este entrenamiento nuevo? (Si no, cambia el nombre para guardarlo aparte.)")
            if r != QMessageBox.Yes:
                return
        only = self._train_selected_dirs()
        if only == []:
            QMessageBox.information(self, APP_NAME, "Marca al menos una carpeta para aprender de ella 📁"); return
        maxc = 0 if self.train_all.isChecked() else self.max_clips.value()   # 0 = todos
        self.s.train_max_clips = maxc
        self.s.games = [g.strip() for g in self.games_edit.text().split(",") if g.strip()]
        self.s.save()
        settings = self.s

        def job(wk):
            from ..media import set_performance
            from ..style import train_profile
            set_performance("maximo", settings.use_gpu)      # entrenar: siempre en turbo
            try:
                train_profile(name, folder, settings, wk.progress.emit, wk.log.emit, max_clips=maxc, cancel=wk.cancel,
                              only_dirs=only)
            finally:
                llm.LocalLLM.shutdown()                       # la IA estaba en modo turbo
                set_performance(settings.perf_mode, settings.use_gpu)   # y vuelve tu velocidad de siempre

        self.running = True
        self.train_btn.setEnabled(False); self.train_cancel.setEnabled(True)
        th, wk = start_worker(self, job)
        self.train_cancel.clicked.connect(wk.cancel.set)
        wk.progress.connect(lambda p, t: (self.train_bar.setValue(int(p * 1000)), self.train_stage.setText(t)))
        wk.log.connect(lambda m: self.train_stage.setText(m.splitlines()[-1] if m else ""))

        def fin(ok, msg):
            self.running = False
            self.train_btn.setEnabled(True); self.train_cancel.setEnabled(False)
            if ok:
                self.s.active_profile = name; self.s.mode = "estilo"; self.s.save()
                self._refresh_profiles(); self.mode_group.button(0).setChecked(True)
                self.train_stage.setText("¡Perfil aprendido! Ya está activo en «Crear clips» 💜")
                self.tray.showMessage(APP_NAME, "¡Ya conozco tu estilo! 💜", self.icon, 5000)
            else:
                self.train_stage.setText(f"⚠️ {msg}")
            self._refresh_train_info()
        wk.finished.connect(fin)
        th.start()

    # ---------------- Ajustes
    def _page_settings(self) -> QWidget:
        w, lay = page("Ajustes", "Todo funciona en tu PC, sin internet ni programas externos "
                                 "(solo se descargan una vez los modelos de IA).")
        self.out_edit = QLineEdit(self.s.output_dir)
        ob = QPushButton("Cambiar")
        ob.clicked.connect(lambda: (d := QFileDialog.getExistingDirectory(self, "Carpeta de salida")) and self.out_edit.setText(d))
        self.model_cb = QComboBox()
        for k, t in [("large-v3-turbo", "Turbo · máxima calidad y rápido (recomendado con GPU)"),
                     ("large-v3", "Large v3 · la más precisa, más lenta"), ("medium", "Medium · equilibrado"),
                     ("small", "Small · rápido, para PCs sin GPU"), ("base", "Base · muy rápido, menos preciso")]:
            self.model_cb.addItem(t, k)
        self.model_cb.setCurrentIndex(max(0, self.model_cb.findData(self.s.whisper_model)))
        self.lang_cb = QComboBox()
        for k, t in [("es", "Español"), ("auto", "Detectar automáticamente"), ("en", "Inglés"), ("pt", "Portugués")]:
            self.lang_cb.addItem(t, k)
        self.lang_cb.setCurrentIndex(max(0, self.lang_cb.findData(self.s.language)))
        self.gpu_cb = QCheckBox("Usar la tarjeta gráfica (mucho más rápido)"); self.gpu_cb.setChecked(self.s.use_gpu)
        self.kw_edit = QLineEdit(", ".join(self.s.extra_keywords))
        self.kw_edit.setPlaceholderText("Tus muletillas o palabras clave: ej. «güey, qué pedo, tostonazo»")
        g = QGridLayout(); g.setVerticalSpacing(10)
        g.addWidget(label("Carpeta de salida"), 0, 0); g.addWidget(self.out_edit, 0, 1); g.addWidget(ob, 0, 2)
        g.addWidget(label("Modelo de voz (IA)"), 1, 0); g.addWidget(self.model_cb, 1, 1, 1, 2)
        self.model_cb.setToolTip("Es la IA que ESCUCHA y transcribe lo que dices (subtítulos y búsqueda de momentos).\n"
                                 "No es la IA de títulos. «Turbo» es la mejor opción: rápida y precisa.\n"
                                 "La velocidad general se elige en «Crear clips» → Velocidad.")
        g.addWidget(label("Idioma"), 2, 0); g.addWidget(self.lang_cb, 2, 1, 1, 2)
        g.addWidget(label("Palabras clave extra"), 3, 0); g.addWidget(self.kw_edit, 3, 1, 1, 2)
        g.addWidget(self.gpu_cb, 4, 1, 1, 2)
        save = QPushButton("💾 Guardar ajustes"); save.setObjectName("primary"); save.clicked.connect(self._save_settings)
        lay.addWidget(card(label("General", "h1"), g, save))

        # IA de títulos
        self.llm_state = label("", "", True)
        self.llm_dl = QPushButton("⬇️ Descargar la IA más lista (Qwen 3.6 35B · ~19,7 GB, una sola vez)")
        self.llm_dl.setObjectName("soft")
        self.llm_dl.clicked.connect(self._download_llm)
        self.llm_bar = QProgressBar(); self.llm_bar.setRange(0, 1000); self.llm_bar.setFormat(""); self.llm_bar.hide()
        self.llm_model_cb = QComboBox()
        for k, t in (("qwen36", "Qwen 3.6 35B (visión)"),):
            self.llm_model_cb.addItem(t if llm.model_downloaded(k) else f"{t} · no descargada", k)
        self.llm_model_cb.setCurrentIndex(max(0, self.llm_model_cb.findData(self.s.llm_model)))
        self.llm_model_cb.currentIndexChanged.connect(self._choose_llm)
        pick_llm = QHBoxLayout(); pick_llm.addWidget(label("IA que se usa")); pick_llm.addWidget(self.llm_model_cb, 1)
        lay.addWidget(card(label("🧠 IA de contexto y títulos", "h1"), pick_llm,
                           label("Una IA que corre en tu PC, sin internet. Con la IA grande (Qwen 3.6) Chispa lee el "
                                 "directo ENTERO como un editor: encuentra las situaciones completas (un tiroteo, un susto, "
                                 "una conversación graciosa) aunque no hables, y decide dónde empieza y acaba cada clip. "
                                 "También mira fotogramas para poner títulos con tu estilo y da el botón «✨ Título "
                                 "recomendado» del editor.", "sub", True),
                           self.llm_state, self.llm_dl, self.llm_bar))

        # Modo vigilante
        self.watch_cb = QCheckBox("Activar modo vigilante"); self.watch_cb.setChecked(self.s.watch_enabled)
        self.watch_cb.toggled.connect(self._toggle_watch)
        self.watch_dir = QLineEdit(self.s.watch_folder); self.watch_dir.setPlaceholderText("Carpeta donde OBS guarda tus directos…")
        wb = QPushButton("Elegir carpeta"); wb.clicked.connect(self._pick_watch_dir)
        wr = QHBoxLayout(); wr.addWidget(self.watch_dir, 1); wr.addWidget(wb)
        self.watch_state = label("", "sub", True)
        lay.addWidget(card(label("👁️ Modo vigilante", "h1"),
                           label("Cuando termines un directo y la grabación se cierre, Chispa la detecta y crea los clips "
                                 "sola, con la configuración de «Crear clips». Al cerrar la ventana sigue trabajando en la "
                                 "bandeja del sistema (junto al reloj). Solo procesa grabaciones NUEVAS.", "sub", True),
                           wr, self.watch_cb, self.watch_state))
        lay.addStretch(1)
        self._refresh_llm_state()
        return self._scroll(w)

    def _save_settings(self):
        s = self.s
        s.output_dir = self.out_edit.text().strip() or s.output_dir
        s.whisper_model = self.model_cb.currentData(); s.language = self.lang_cb.currentData()
        s.use_gpu = self.gpu_cb.isChecked()
        s.extra_keywords = [k.strip() for k in self.kw_edit.text().split(",") if k.strip()]
        s.save(); self.toast("Ajustes guardados ✔")

    def _choose_llm(self, *_):
        """Se guarda al momento; la próxima vez que Chispa use la IA arranca con la elegida."""
        k = self.llm_model_cb.currentData()
        self.s.llm_model = k; self.s.save()
        self._refresh_llm_state()
        self.toast(f"IA elegida: {llm.MODELS[k]['label'].split(' (')[0]} ✔" if llm.model_downloaded(k)
                   else "Esa IA no está descargada: se usará la otra")

    def _refresh_llm_state(self):
        if llm.is_available() and llm.is_smart():
            self.llm_state.setText(f"✅ Lista: {llm.model_label()}")
            self.llm_dl.hide()
        elif not llm.server_exe().exists():
            self.llm_state.setText("⚠️ Falta el motor de IA dentro de la app (bin\\llama). Reinstala Chispa.")
            self.llm_dl.hide()
        else:
            self.llm_state.setText("No descargada todavía.")
            self.llm_dl.show()

    def _download_llm(self):
        self.llm_dl.setEnabled(False); self.llm_bar.show()
        th, wk = start_worker(self, lambda wk: llm.download(wk.progress.emit))
        wk.progress.connect(lambda p, t: (self.llm_bar.setValue(int(p * 1000)), self.llm_state.setText(t)))

        def fin(ok, msg):
            self.llm_dl.setEnabled(True); self.llm_bar.hide()
            if not ok:
                self.llm_state.setText(f"⚠️ No se pudo descargar: {msg}")
            else:
                self._refresh_llm_state()
        wk.finished.connect(fin)
        th.start()

    # ---------------- Modo vigilante
    def _pick_watch_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Carpeta de grabaciones")
        if d:
            self.watch_dir.setText(d)
            if self.watch_cb.isChecked():
                self._toggle_watch(True)

    def _toggle_watch(self, on: bool):
        folder = self.watch_dir.text().strip()
        if on and not Path(folder).is_dir():
            QMessageBox.information(self, APP_NAME, "Elige primero la carpeta donde se guardan tus grabaciones 📁")
            self.watch_cb.blockSignals(True); self.watch_cb.setChecked(False); self.watch_cb.blockSignals(False)
            return
        if on and folder != self.s.watch_folder:
            # punto de partida: lo que ya está en la carpeta no se procesa
            self.s.watch_processed = FolderWatcher.list_videos(folder)
        self.s.watch_folder = folder
        self.s.watch_enabled = on
        self.s.save()
        self._apply_watch_state()

    def _apply_watch_state(self, initial: bool = False):
        on = self.s.watch_enabled and Path(self.s.watch_folder or "-").is_dir()
        if on:
            if initial and not self.s.watch_processed:
                self.s.watch_processed = FolderWatcher.list_videos(self.s.watch_folder); self.s.save()
            self.watch_timer.start()
            txt = f"👁️ Vigilando {self.s.watch_folder}"
        else:
            self.watch_timer.stop()
            txt = "Desactivado."
        if hasattr(self, "watch_state"):
            self.watch_state.setText(txt)
        self.watch_badge.setText("👁️ Modo vigilante activo"); self.watch_badge.setVisible(on)

    def _watch_tick(self):
        if not self.s.watch_enabled:
            return
        processed = set(self.s.watch_processed)
        ready = self.watcher.ready_files(self.s.watch_folder, processed)
        if not ready:
            return
        for f in ready:
            self.s.watch_processed.append(f)
        self.s.save()
        self._add_files(ready, ask=False)
        names =", ".join(Path(f).name for f in ready)
        self.log.appendPlainText(f"👁️ Grabación nueva detectada: {names}")
        self.tray.showMessage(APP_NAME, f"Grabación nueva detectada: {names}. Creando clips… ✨", self.icon, 6000)
        self._start(auto=True)

    # ---------------- cierre
    def closeEvent(self, e):
        if self.s.watch_enabled and not self.quitting:
            e.ignore(); self.hide()
            self.tray.showMessage(APP_NAME, "Sigo vigilando tus grabaciones aquí 👁️ (clic derecho → Salir para cerrar)",
                                  self.icon, 4000)
            return
        if self.worker:
            self.worker.cancel.set()
        llm.LocalLLM.shutdown()
        self.tray.hide()
        super().closeEvent(e)
        QApplication.quit()


def main():
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("chispa.autoclips")
    app = QApplication(sys.argv)
    try:
        import nexo_registro
        nexo_registro.vigilar_qt(app)
    except Exception:
        pass
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(QSS)
    w = MainWindow(); w.show()
    if "--minimizado" in sys.argv and w.s.watch_enabled:
        w.hide()
    sys.exit(app.exec())

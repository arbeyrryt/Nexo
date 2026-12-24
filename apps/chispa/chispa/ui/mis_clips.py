"""«Mis clips»: todos los clips que ha hecho Chispa (de todas las sesiones), agrupados por directo en pestañas que se
despliegan, más el desplazamiento automático con la rueda del ratón (clic con la rueda y mover hacia abajo o arriba).

La lista NO es una caché: se lee de los resumen.json de cada tanda (datos\\clips). «Limpiar lista» solo
oculta los clips de la lista (se apunta en mis_clips_ocultos.json); los videos se quedan donde están."""
from __future__ import annotations

import json
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from .. import historial
from ..config import data_dir
from ..naming import find_summary, summaries_in, summary_folder
from .common import label

OCULTOS_FILE = data_dir() / "mis_clips_ocultos.json"


# ------------------------------------------------------------------ datos
def _norm(p: str) -> str:
    return historial._norm(p) if p else ""


def ocultos() -> set[str]:
    try:
        return set(json.loads(OCULTOS_FILE.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001
        return set()


def guardar_ocultos(s: set[str]) -> None:
    try:
        OCULTOS_FILE.write_text(json.dumps(sorted(s), ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _resumenes(output_dir: str) -> list[Path]:
    """Todos los resumen.json: los de la carpeta de salida y los de las carpetas que apunta el historial (por si
    alguna vez cambiaste la carpeta de salida)."""
    fs: list[Path] = []
    o = Path(output_dir) if output_dir else None
    if o and o.exists():
        fs += summaries_in(o)
    try:
        for e in historial.cargar():
            c = e.get("carpeta") or ""
            if c:
                f = find_summary(Path(c))
                if f is not None:
                    fs.append(f)
    except Exception:  # noqa: BLE001
        pass
    out, seen = [], set()
    for f in fs:
        k = _norm(str(f))
        if k in seen:
            continue
        seen.add(k)
        try:
            if f.is_file():
                out.append(f)
        except OSError:
            pass
    return out


def cargar(output_dir: str) -> tuple[list[dict], int]:
    """Los directos con sus clips: [{key, nombre, t, tandas: [{nombre, carpeta, t, metas}]}], del más reciente al más
    viejo. Devuelve también cuántos clips están ocultos («Limpiar lista»)."""
    hid = ocultos()
    grupos: dict[str, dict] = {}
    n_hid = 0
    for f in _resumenes(output_dir):
        try:
            metas = json.loads(f.read_text(encoding="utf-8"))
            t = f.stat().st_mtime
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(metas, list):
            continue
        folder = summary_folder(f)
        vivos = []
        for m in metas:
            try:
                if not Path(m["file"]).exists():
                    continue
            except Exception:  # noqa: BLE001
                continue
            if _norm(m["file"]) in hid:
                n_hid += 1
                continue
            vivos.append(m)
        if not vivos:
            continue
        src = next((m.get("source") for m in vivos if m.get("source")), "")
        key = _norm(src) or _norm(str(folder))
        nombre = Path(src).stem if src else folder.name
        g = grupos.setdefault(key, {"key": key, "nombre": nombre, "t": 0.0, "tandas": []})
        g["t"] = max(g["t"], t)
        tanda = folder.name[len(nombre):].strip() if folder.name.startswith(nombre) else folder.name
        g["tandas"].append({"nombre": tanda or folder.name, "carpeta": str(folder), "t": t,
                            "metas": sorted(vivos, key=lambda m: m.get("score", 0), reverse=True)})
    out = sorted(grupos.values(), key=lambda g: g["t"], reverse=True)
    for g in out:
        g["tandas"].sort(key=lambda x: x["t"], reverse=True)
    return out, n_hid


def clave_de(meta: dict) -> tuple[str, str]:
    """(clave del directo, nombre) de un clip recién hecho."""
    src = meta.get("source") or ""
    if src:
        return _norm(src), Path(src).stem
    folder = Path(meta.get("file", "")).parent
    return _norm(str(folder)), folder.name


# ------------------------------------------------------------------ un directo (pestaña que se despliega)
class ClipGroup(QFrame):
    """Un directo: cabecera (pulsa para desplegar) y sus clips. Las tarjetas se crean al desplegar, poco a poco,
    para que abrir «Mis clips» sea instantáneo aunque haya cientos de clips."""

    def __init__(self, owner, key: str, nombre: str, t: float, make_card):
        super().__init__()
        self.owner, self.key, self.nombre, self.t = owner, key, nombre, t
        self.make_card = make_card
        self.setObjectName("card")
        self.entries: list[dict] = []          # {"kind": "tanda", "text"} | {"kind": "clip", "meta", "card"}
        self.built = False
        self.is_open = False
        self._gen = 0
        lay = QVBoxLayout(self); lay.setContentsMargins(10, 8, 10, 8); lay.setSpacing(8)
        head = QHBoxLayout(); head.setSpacing(8)
        self.toggle = QPushButton(); self.toggle.setObjectName("grouphead"); self.toggle.setCursor(Qt.PointingHandCursor)
        self.toggle.clicked.connect(lambda: self.set_open(not self.is_open))
        self.count_lbl = label("", "chip")
        self.sel_btn = QPushButton("☑ Todo este directo"); self.sel_btn.setObjectName("small")
        self.sel_btn.setToolTip("Selecciona (o quita) todos los clips de este directo")
        self.sel_btn.clicked.connect(lambda: self.owner.select_files(self.files(), toggle=True))
        self.sel_btn.setVisible(False)
        self.relink_btn = QPushButton("🔗 Poner el directo"); self.relink_btn.setObjectName("soft")
        self.relink_btn.setToolTip("El directo de estos clips ya no está donde estaba: búscalo para volver a editarlos "
                                   "completos.\nChispa recuerda todo lo que les hizo (cortes, subtítulos, zooms…).")
        self.relink_btn.clicked.connect(lambda: self.owner.relink_directo(self.key))
        self.relink_btn.hide()
        head.addWidget(self.toggle, 1); head.addWidget(self.relink_btn); head.addWidget(self.count_lbl)
        head.addWidget(self.sel_btn)
        lay.addLayout(head)
        self.body = QWidget(); self.body.setVisible(False)
        self.bl = QVBoxLayout(self.body); self.bl.setContentsMargins(0, 4, 0, 4); self.bl.setSpacing(12)
        self.loading = label("Cargando clips…", "sub"); self.bl.addWidget(self.loading); self.loading.hide()
        lay.addWidget(self.body)

    # ---- contenido
    def add_tanda(self, tanda: dict, multi: bool):
        if multi:
            self.entries.append({"kind": "tanda", "text": f"📁 {tanda['nombre']} · "
                                                          f"{time.strftime('%d/%m/%Y %H:%M', time.localtime(tanda['t']))}",
                                 "carpeta": tanda["carpeta"], "w": None})
        for m in tanda["metas"]:
            self.entries.append({"kind": "clip", "meta": m, "card": None})

    def add_new(self, meta: dict):
        """Un clip recién hecho (en esta sesión): arriba del todo."""
        self.t = time.time()
        for e in self.entries:      # re-exportado con el mismo archivo: se cambia la tarjeta que había
            if e["kind"] == "clip" and _norm(e["meta"]["file"]) == _norm(meta["file"]):
                e["meta"] = meta
                if e["card"] is not None:
                    e["card"].build(meta)
                return
        e = {"kind": "clip", "meta": meta, "card": None}
        self.entries.insert(0, e)
        if self.built:
            e["card"] = self.make_card(meta, e)
            self.bl.insertWidget(1, e["card"])
        self.refresh_head()

    def source(self) -> str:
        return next((e["meta"].get("source") for e in self.clips() if e["meta"].get("source")), "")

    def source_missing(self) -> bool:
        s = self.source()
        try:
            return bool(s) and not Path(s).exists()
        except OSError:
            return True

    def clips(self) -> list[dict]:
        return [e for e in self.entries if e["kind"] == "clip"]

    def files(self) -> list[str]:
        return [e["meta"]["file"] for e in self.clips()]

    def remove_files(self, keys: set[str]) -> None:
        keep = []
        for e in self.entries:
            if e["kind"] == "clip" and _norm(e["meta"]["file"]) in keys:
                if e["card"] is not None:
                    e["card"].setParent(None); e["card"].deleteLater()
                continue
            keep.append(e)
        # una tanda que se quedó sin clips: fuera su título
        out = []
        for i, e in enumerate(keep):
            if e["kind"] == "tanda" and (i + 1 >= len(keep) or keep[i + 1]["kind"] == "tanda"):
                if e.get("w") is not None:
                    e["w"].setParent(None); e["w"].deleteLater()
                continue
            out.append(e)
        self.entries = out
        self.refresh_head()

    def refresh_head(self):
        n = len(self.clips())
        tandas = sum(1 for e in self.entries if e["kind"] == "tanda")
        arrow = "▼" if self.is_open else "▶"
        falta = self.source_missing()
        self.relink_btn.setVisible(falta)
        self.toggle.setToolTip(("⚠️ El directo ya no está en: " if falta else "Directo: ") + (self.source() or "?"))
        self.toggle.setText(f"{arrow}   🎬 {self.nombre}")
        self.count_lbl.setText(f"{n} clips" + (f" · {tandas} tandas" if tandas > 1 else "") + " · "
                               + time.strftime("%d/%m/%Y %H:%M", time.localtime(self.t)))

    # ---- desplegar
    def set_open(self, on: bool):
        self.is_open = on
        self.body.setVisible(on)
        self.refresh_head()
        if on and not self.built:
            self.built = True
            self._gen += 1
            self.loading.show()
            self._pending = list(self.entries)
            QTimer.singleShot(0, lambda g=self._gen: self._build_step(g))

    def _build_step(self, gen: int):
        if gen != self._gen:
            return
        for _ in range(10):        # 10 tarjetas cada vez: la ventana sigue respondiendo
            if not self._pending:
                self.loading.hide()
                return
            e = self._pending.pop(0)
            if e not in self.entries:
                continue
            if e["kind"] == "tanda":
                w = label(e["text"], "vizhead"); w.setToolTip(e["carpeta"]); e["w"] = w
            else:
                if e["card"] is None:
                    e["card"] = self.make_card(e["meta"], e)
                w = e["card"]
            self.bl.addWidget(w)
        QTimer.singleShot(0, lambda: self._build_step(gen))

    def set_sel_mode(self, on: bool):
        self.sel_btn.setVisible(on)
        for e in self.clips():
            if e["card"] is not None:
                e["card"].set_sel_mode(on)


# ------------------------------------------------------------------ clic con la rueda: desplazamiento automático
class AutoScroll(QObject):
    """Como en el navegador: clic con la rueda en una zona vacía y mueve el ratón hacia abajo o arriba; cuanto más
    lejos, más rápido. Se para con otro clic, Esc o la rueda. Si mantienes la rueda pulsada, se para al soltarla."""

    DEAD = 10

    def __init__(self, area):
        super().__init__(area)
        self.area = area
        self.active = False
        self.anchor = QPoint()
        self.acc = 0.0
        self.dragged = False
        self.timer = QTimer(self); self.timer.setInterval(16); self.timer.timeout.connect(self._tick)
        self.mark = QLabel("⇕", area)
        self.mark.setAlignment(Qt.AlignCenter); self.mark.setFixedSize(34, 34)
        self.mark.setStyleSheet("background: rgba(155,127,200,0.85); color: white; border-radius: 17px; "
                                "font-size: 15pt; font-weight: 700;")
        self.mark.setAttribute(Qt.WA_TransparentForMouseEvents); self.mark.hide()
        area.viewport().installEventFilter(self)

    def eventFilter(self, obj, e):
        t = e.type()
        if not self.active:
            if (t == QEvent.MouseButtonPress and obj is self.area.viewport() and e.button() == Qt.MiddleButton
                    and self.area.verticalScrollBar().maximum() > 0):
                self._start(e.globalPosition().toPoint())
                return True
            return False
        if t in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            self._stop()
            return True
        if t == QEvent.MouseButtonRelease:
            if e.button() == Qt.MiddleButton and self.dragged:
                self._stop()
            return True
        if t == QEvent.KeyPress and e.key() == Qt.Key_Escape:
            self._stop()
            return True
        if t in (QEvent.Wheel, QEvent.WindowDeactivate, QEvent.ApplicationDeactivate, QEvent.Hide):
            if t != QEvent.Hide or obj is self.area:
                self._stop()
        return False

    def _start(self, pos: QPoint):
        self.active, self.anchor, self.acc, self.dragged = True, pos, 0.0, False
        QApplication.instance().installEventFilter(self)
        QApplication.setOverrideCursor(Qt.SizeVerCursor)
        p = self.area.mapFromGlobal(pos)
        self.mark.move(p.x() - 17, p.y() - 17); self.mark.raise_(); self.mark.show()
        self.timer.start()

    def _stop(self):
        if not self.active:
            return
        self.active = False
        self.timer.stop()
        QApplication.instance().removeEventFilter(self)
        QApplication.restoreOverrideCursor()
        self.mark.hide()

    def _tick(self):
        if not self.area.isVisible():
            self._stop()
            return
        dy = QCursor.pos().y() - self.anchor.y()
        if abs(dy) > 25:
            self.dragged = True
        if abs(dy) <= self.DEAD:
            return
        v = ((abs(dy) - self.DEAD) * 0.2) ** 1.25
        self.acc += v if dy > 0 else -v
        step = int(self.acc)
        self.acc -= step
        if step:
            sb = self.area.verticalScrollBar()
            sb.setValue(sb.value() + step)

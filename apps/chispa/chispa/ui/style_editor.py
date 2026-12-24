"""Formulario para cambiar a mano los valores de un estilo. Lo que dejes vacío se queda como se aprendió."""
from __future__ import annotations

import re

from PySide6.QtWidgets import QComboBox, QGridLayout, QHBoxLayout, QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWidget

from .. import overrides
from ..style import StyleProfile
from .common import label

# (clave, texto, mínimo, máximo, cómo sacar lo aprendido)
NUMBERS = [
    ("⏱️ Duración de los clips", [
        ("dur_mean", "Duración típica (segundos)", 8, 600, lambda p: p.dur_mean),
        ("dur_std", "Variación ± (segundos)", 0, 300, lambda p: p.dur_std),
    ]),
    ("✂️ Cortes y ganchos", [
        ("pause_max", "Pausas que dejas al hablar (segundos)", 0.1, 3, lambda p: (p.edit or {}).get("pause_max")),
        ("cpm", "Cortes por minuto", 1, 60, lambda p: (p.edit or {}).get("cpm_tight")),
        ("hook_len", "Duración del gancho (segundos)", 1.5, 10, lambda p: (p.hooks or {}).get("len_med")),
    ]),
    ("🗣️ Habla y escenas (para elegir momentos)", [
        ("wps", "Ritmo de habla (palabras por segundo)", 0, 8, lambda p: (p.feat_mean or {}).get("wps")),
        ("scene_rate", "Cortes de escena por minuto", 0, 120, lambda p: (p.feat_mean or {}).get("scene_rate")),
    ]),
    ("🏷️ Títulos", [
        ("title_upper", "Títulos en MAYÚSCULAS (% · 50 o más = sí)", 0, 100, lambda p: p.title_upper_ratio * 100),
        ("title_emoji", "Con emojis (% · 30 o más = sí)", 0, 100, lambda p: p.title_emoji_ratio * 100),
        ("title_words", "Palabras por título", 2, 20, lambda p: p.title_avg_words),
        ("title_y", "Altura del título al inicio (% desde arriba)", 5, 95,
         lambda p: (p.visual or {}).get("title_y", 0.27) * 100),
    ]),
    ("💬 Subtítulos", [
        ("sub_y", "Altura (% desde arriba)", 5, 95, lambda p: ((p.visual or {}).get("sub_y") or 0) * 100 or None),
    ]),
    ("📱 Otros", [
        ("vertical", "Verticales (% · solo informativo)", 0, 100, lambda p: p.vertical_ratio * 100),
    ]),
]


def _fmt(x) -> str:
    return "—" if x is None else f"{x:.2f}".rstrip("0").rstrip(".")


class StyleEditor(QWidget):
    def __init__(self, on_saved):
        super().__init__()
        self.name = ""
        self.on_saved = on_saved
        self.fields: dict[str, QLineEdit] = {}
        self.combos: dict[str, QComboBox] = {}
        self.hints: dict[str, object] = {}
        lay = QVBoxLayout(self); lay.setContentsMargins(0, 6, 0, 0); lay.setSpacing(10)
        lay.addWidget(label("✏️ Cambiar valores de este estilo", "h1"))
        lay.addWidget(label("Lo que dejes vacío o en «Como se aprendió» no cambia: en gris ves lo aprendido. Lo tuyo se "
                            "guarda aparte, no hace falta volver a entrenar.", "sub", True))

        # tu formato: lo más importante, arriba
        lay.addWidget(label("📐 Tu formato"))
        g = self._grid()
        self._combo(g, 0, "layout", "Encuadre", overrides.LAYOUT_CHOICES)
        self.res_w, self.res_h = QLineEdit(), QLineEdit()
        for e, t in ((self.res_w, "ancho"), (self.res_h, "alto")):
            e.setPlaceholderText(t); e.setFixedWidth(90)
        row = QHBoxLayout(); row.addWidget(self.res_w); row.addWidget(label("×")); row.addWidget(self.res_h)
        self.res_hint = label("", "sub"); row.addWidget(self.res_hint); row.addStretch(1)
        g.addWidget(label("Resolución (píxeles)"), 1, 0); g.addLayout(row, 1, 1)
        lay.addLayout(g)
        lay.addWidget(label("El encuadre y la resolución se usan cuando en «Crear clips» el Formato está en «Mi formato». "
                            "Con cámara arriba, cara o fondo desenfocado, si tu resolución no es 9:16 quedan franjas "
                            "negras; con «Llenar» se recorta y no quedan.", "sub", True))

        for title, items in NUMBERS:
            lay.addWidget(label(title))
            g = self._grid()
            for i, (key, text, *_rest) in enumerate(items):
                e = QLineEdit(); e.setFixedWidth(190)
                self.fields[key] = e
                g.addWidget(label(text), i, 0); g.addWidget(e, i, 1)
            if title.startswith("💬"):
                self._combo(g, 1, "one_word", "Cómo salen", [(True, "Una palabra cada vez"), (False, "Por frases")])
                e = QLineEdit(); e.setFixedWidth(190); self.sub_colors = e
                g.addWidget(label("Colores (#FFFFFF, #FFE679)"), 2, 0); g.addWidget(e, 2, 1)
                self._combo(g, 3, "title_overlay", "Título escrito al inicio", [(True, "Sí"), (False, "No")])
            lay.addLayout(g)
        lay.addWidget(label("La duración solo cuenta con «Duración idónea» activada en «Crear clips». Los cortes y el "
                            "gancho, con «Cortes como los míos» y «Empezar con gancho».", "sub", True))

        row = QHBoxLayout()
        save = QPushButton("💾 Guardar cambios"); save.setObjectName("primary"); save.clicked.connect(self.save)
        reset = QPushButton("↩ Volver a lo aprendido"); reset.clicked.connect(self.reset)
        self.status = label("", "sub", True)
        row.addWidget(save); row.addWidget(reset); row.addWidget(self.status, 1)
        lay.addLayout(row)

    @staticmethod
    def _grid() -> QGridLayout:
        g = QGridLayout(); g.setVerticalSpacing(8); g.setHorizontalSpacing(14)
        g.setColumnMinimumWidth(0, 330); g.setColumnStretch(2, 1)
        return g

    def _combo(self, g: QGridLayout, row: int, key: str, text: str, choices):
        c = QComboBox()
        c.addItem("Como se aprendió", None)
        for value, t in choices:
            c.addItem(t, value)
        self.combos[key] = c
        g.addWidget(label(text), row, 0); g.addWidget(c, row, 1)

    # ---------------- datos
    def show_style(self, name: str):
        learned = StyleProfile.load(name, raw=True) if name else None
        self.setVisible(learned is not None)
        if learned is None:
            self.name = ""
            return
        self.name = name
        data = overrides.load(name)
        for _title, items in NUMBERS:
            for key, _text, _lo, _hi, get in items:
                e = self.fields[key]
                e.setText(_fmt(data[key]) if key in data else "")
                e.setPlaceholderText(f"aprendido: {_fmt(get(learned))}")
        v = learned.visual or {}
        lay = {"split": "cámara arriba + juego abajo", "cara": "centrado en tu cara",
               "desenfoque": "fondo desenfocado"}.get(learned.layout_guess, "automático")
        cw, ch = v.get("canvas") or (1080, 1920)
        if abs(cw / ch - 9 / 16) > 0.03:
            lay = "llenar todo el cuadro"
        self.combos["layout"].setItemText(0, f"Como se aprendió ({lay})")
        self.combos["one_word"].setItemText(0, "Como se aprendió (%s)" % ("una palabra" if v.get("one_word") else "frases"))
        self.combos["title_overlay"].setItemText(0, "Como se aprendió (%s)" % ("sí" if v.get("title_overlay") else "no"))
        for key, c in self.combos.items():
            c.setCurrentIndex(max(0, c.findData(data[key])) if key in data else 0)
        self.res_w.setText(str(data.get("res_w", ""))); self.res_h.setText(str(data.get("res_h", "")))
        self.res_hint.setText(f"aprendido: {cw} × {ch}")
        self.sub_colors.setText(", ".join(data.get("sub_colors", [])))
        self.sub_colors.setPlaceholderText("aprendido: " + (", ".join(v.get("sub_colors", [])) or "—"))
        self.status.setText(f"✏️ {len(data)} valor(es) cambiados por ti" if data else "Todo como se aprendió")

    def _collect(self) -> dict:
        """Lo escrito en el formulario; ValueError con un mensaje claro si algo no vale."""
        data: dict = {}
        for _title, items in NUMBERS:
            for key, text, lo, hi, _get in items:
                s = self.fields[key].text().strip().replace(",", ".").rstrip("%s ")
                if not s:
                    continue
                try:
                    x = float(s)
                except ValueError:
                    raise ValueError(f"«{text}»: escribe un número.") from None
                if not lo <= x <= hi:
                    raise ValueError(f"«{text}»: tiene que estar entre {_fmt(lo)} y {_fmt(hi)}.")
                data[key] = x
        w, h = self.res_w.text().strip(), self.res_h.text().strip()
        if w or h:
            if not (w.isdigit() and h.isdigit()):
                raise ValueError("Resolución: escribe el ancho y el alto en números (p. ej. 1080 y 1350).")
            for x in (int(w), int(h)):
                if not overrides.MIN_SIDE <= x <= overrides.MAX_SIDE:
                    raise ValueError(f"Resolución: cada lado entre {overrides.MIN_SIDE} y {overrides.MAX_SIDE}.")
            data["res_w"], data["res_h"] = int(w) // 2 * 2, int(h) // 2 * 2    # el vídeo pide números pares
        colors = [c for c in re.split(r"[,\s]+", self.sub_colors.text().strip()) if c]
        if colors:
            if not all(re.fullmatch(r"#[0-9a-fA-F]{6}", c) for c in colors):
                raise ValueError("Colores: usa el formato #RRGGBB, separados por comas.")
            data["sub_colors"] = [c.upper() for c in colors]
        for key, c in self.combos.items():
            if c.currentData() is not None:
                data[key] = c.currentData()
        return data

    def save(self):
        if not self.name:
            return
        try:
            data = self._collect()
        except ValueError as e:
            QMessageBox.warning(self, "Chispa", str(e)); return
        overrides.save(self.name, data)
        self.on_saved(f"Estilo «{self.name}» guardado ✔")

    def reset(self):
        if not self.name:
            return
        if overrides.load(self.name) and QMessageBox.question(
                self, "Chispa", f"¿Quitar tus cambios de «{self.name}» y dejar todo como se aprendió?") != QMessageBox.Yes:
            return
        overrides.save(self.name, {})
        self.on_saved(f"«{self.name}» vuelve a como se aprendió ✔")

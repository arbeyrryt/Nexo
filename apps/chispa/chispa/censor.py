"""Censura de groserías: pitido en el audio y la mitad de la palabra tapada en los subtítulos."""
from __future__ import annotations

import re
import unicodedata

# Raíces de groserías (español de México y general). Se comparan sin acentos y en minúsculas.
_PREFIXES = (
    "verg", "pendej", "ching", "putaz", "putiz", "putis", "putamadre", "mierd", "cabron", "culer", "mamon",
    "mamad", "mamar", "mames", "mamen", "joder", "jodid", "jodan", "jodet", "carajo", "malparid", "gilipoll",
    "hijueputa", "hijoeputa", "madrazo", "madriza", "madreado", "ojete", "panocha", "maricon", "pinche",
    "pelotud", "boludo", "conchatu", "conchetum", "culiad", "culiao", "mamabicho", "mamaguevo", "guevon",
    "chingu", "chinga", "puteada", "puteado", "putead", "cagada", "mrd", "pnch", "chvrg", "culia",
)
# Palabras exactas
_EXACT = {"puta", "putas", "puto", "putos", "putita", "putito", "culo", "culos", "coño", "cono", "pito", "pitos",
          "verga", "vergas", "ptm", "alv", "vrg", "pndj", "hdp", "mmv", "mamada", "joto", "jotos", "marica", "zorra", "zorras", "cagar", "caga", "cago", "cagan",
          "mrda"}
# Empiezan como una grosería pero no lo son
_SAFE_PREFIXES = ("verguenz", "vergel", "pincharl", "pinchaz", "pinchar")


def _norm(word: str) -> str:
    w = unicodedata.normalize("NFD", word.lower())
    w = "".join(c for c in w if unicodedata.category(c) != "Mn")
    w = re.sub(r"[^a-z]", "", w)
    return re.sub(r"(.)\1{2,}", r"\1", w)      # «puuuuta», «chingaaaa» → «puta», «chinga»


def is_profane(word: str) -> bool:
    w = _norm(word)
    if len(w) < 3:
        return False
    if w in _EXACT:
        return True
    if w.startswith(_SAFE_PREFIXES):
        return False
    return w.startswith(_PREFIXES)


def mask(word: str) -> str:
    """Tapa la segunda mitad de las letras: «pendejo» → «pend***»."""
    letters = [i for i, c in enumerate(word) if c.isalpha()]
    if len(letters) < 2:
        return word
    keep = (len(letters) + 1) // 2
    hide = set(letters[keep:])
    return "".join("*" if i in hide else c for i, c in enumerate(word))


def mask_text(text: str) -> str:
    return " ".join(mask(t) if is_profane(t) else t for t in text.split(" "))


def beep_intervals(words, clip_start: float, clip_end: float) -> list[tuple[float, float]]:
    """Tramos (en segundos dentro del clip) del pitido: UNO por cada grosería, centrado justo en la mitad de la
    palabra (dura la mitad de la palabra, entre 0,16 y 0,40 s). Solo se silencia ese trozo del medio."""
    out: list[tuple[float, float]] = []
    total = clip_end - clip_start
    for w in words:
        if w.end <= clip_start or w.start >= clip_end or not is_profane(w.text):
            continue
        mid = (w.start + w.end) / 2 - clip_start
        half = min(0.20, max(0.08, (w.end - w.start) * 0.25))
        a, b = max(0.0, mid - half), min(total, mid + half)
        if b > a:
            out.append((a, b))
    return out

"""Nombres de archivo de los clips: exactamente el título (como nombras tú tus clips), sin números ni guiones bajos.

Las miniaturas y los datos internos de cada clip se guardan en los datos de Chispa (datos\\clips), NO en la carpeta de
salida: ahí solo hay vídeos y Windows cuenta exactamente los que ves. Antes iban en una subcarpeta oculta «.chispa»
junto a los clips; si queda alguna, se sigue leyendo."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from .config import data_dir

SIDE_DIR = ".chispa"          # la subcarpeta oculta de antes (solo se lee)
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def clean_name(title: str, max_len: int = 120) -> str:
    """Título → nombre de archivo válido en Windows, cambiando lo mínimo."""
    t = _BAD.sub("", title or "").replace("\n", " ")
    t = re.sub(r"\s+", " ", t).strip().rstrip(". ")
    if len(t) > max_len:
        t = t[:max_len].rsplit(" ", 1)[0].rstrip(". ") or t[:max_len]
    if not t or t.lower() in _RESERVED:
        t = f"clip {t}".strip()
    return t


# Windows y VLC no abren rutas de 260 caracteres o más.
MAX_RUTA = 255


def name_room(folder: Path) -> int:
    """Letras que puede tener el nombre de un clip en esta carpeta sin que ni el vídeo ni sus acompañantes
    («nombre portada.jpg» y « (99)» si se repite) pasen de MAX_RUTA."""
    return max(20, min(120, MAX_RUTA - len(os.path.abspath(folder)) - 13 - 5))


def unique_mp4(folder: Path, title: str, keep: Path | None = None) -> Path:
    """Ruta libre para el clip; si ya existe uno con ese título añade « (2)», « (3)»…
    `keep` es el archivo actual del propio clip (al renombrar no cuenta como ocupado)."""
    base = clean_name(title, name_room(folder))
    p = folder / f"{base}.mp4"
    n = 2
    while p.exists() and (keep is None or p.resolve() != Path(keep).resolve()):
        p = folder / f"{base} ({n}).mp4"
        n += 1
    return p


def side_root() -> Path:
    return data_dir() / "clips"


def _side_path(folder: Path) -> Path:
    key = os.path.normcase(os.path.abspath(folder))
    return side_root() / hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def side_dir(folder: Path) -> Path:
    """Donde se guardan las miniaturas y los datos de los clips de esta carpeta (en los datos de Chispa)."""
    d = _side_path(folder)
    d.mkdir(parents=True, exist_ok=True)
    c = d / "carpeta.txt"
    if not c.exists():
        c.write_text(os.path.abspath(folder), encoding="utf-8")
    return d


def side(mp4: Path, ext: str) -> Path:
    """Archivo acompañante (.jpg miniatura, .json datos) de un clip."""
    mp4 = Path(mp4)
    return side_dir(mp4.parent) / f"{mp4.stem}{ext}"


def side_existing(mp4: Path, ext: str) -> Path | None:
    """El acompañante, esté en los datos de Chispa o donde lo dejaban las versiones antiguas (.chispa o al lado)."""
    mp4 = Path(mp4)
    for p in (_side_path(mp4.parent) / f"{mp4.stem}{ext}", mp4.parent / SIDE_DIR / f"{mp4.stem}{ext}",
              mp4.with_suffix(ext)):
        if p.exists():
            return p
    return None


def summary_path(folder: Path) -> Path:
    return side_dir(folder) / "resumen.json"


def find_summary(folder: Path) -> Path | None:
    folder = Path(folder)
    for p in (_side_path(folder) / "resumen.json", folder / SIDE_DIR / "resumen.json", folder / "resumen.json"):
        if p.exists():
            return p
    return None


def summary_folder(resumen: Path) -> Path:
    """La carpeta de clips a la que pertenece un resumen.json."""
    d = Path(resumen).parent
    if d.name == SIDE_DIR:
        return d.parent
    if d.parent == side_root():
        try:
            return Path((d / "carpeta.txt").read_text(encoding="utf-8").strip())
        except OSError:
            pass
    return d


def summaries_in(output_dir: Path) -> list[Path]:
    """Los resumen.json de las tandas que hay en la carpeta de salida."""
    out = []
    for d in Path(output_dir).iterdir():
        try:
            f = find_summary(d) if d.is_dir() else None
        except OSError:
            f = None
        if f is not None:
            out.append(f)
    return out

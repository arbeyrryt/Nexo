"""Lo que funcionó: importa las estadísticas de tus vídeos publicados (TikTok Studio, YouTube Studio… en CSV o
Excel) para que la IA imite más los clips que tuvieron vistas. Se guarda solo en tu PC."""
from __future__ import annotations

import bisect
import csv
import io
import json
import re
import unicodedata
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from .config import data_dir

STATS_FILE = data_dir() / "estadisticas.json"
_TITLE_HEADS = ("video title", "titulo del video", "titulo", "title", "descripcion", "description", "caption",
                "contenido", "content")
_VIEW_HEADS = ("total views", "video views", "visualizaciones", "reproducciones", "vistas", "views", "plays")


def key(title: str) -> str:
    """Un título reducido a lo comparable: sin #etiquetas, @menciones, emojis, tildes ni signos."""
    t = re.sub(r"[#@]\S+", " ", title.lower())
    t = unicodedata.normalize("NFD", t)
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return " ".join(re.findall(r"[a-z0-9]+", t))


def _number(text: str) -> float | None:
    """«1,234», «1.234», «12.5K», «3,4 mil», «1.2M» → número."""
    t = str(text).strip().lower().replace("\xa0", " ")
    m = re.fullmatch(r"([\d.,\s]+?)\s*(k|mil|m|mill|millones)?", t)
    if not m or not any(c.isdigit() for c in m.group(1)):
        return None
    num, unit = m.group(1).replace(" ", ""), m.group(2)
    if unit:
        value = float(num.replace(",", "."))
        return value * (1_000 if unit in ("k", "mil") else 1_000_000)
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", num):
        return float(re.sub(r"[.,]", "", num))
    return float(num.replace(",", "."))


def _xlsx_rows(path: Path) -> list[list[str]]:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(f"{ns}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{ns}t")))
        sheet = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))[0]
        rows = []
        for row in ET.fromstring(z.read(sheet)).iter(f"{ns}row"):
            cells: dict[int, str] = {}
            for i, c in enumerate(row.iter(f"{ns}c")):
                letters = re.match(r"[A-Z]*", c.get("r", "")).group()
                col = i
                if letters:
                    col = 0
                    for ch in letters:
                        col = col * 26 + ord(ch) - 64
                    col -= 1
                v = c.find(f"{ns}v")
                if c.get("t") == "s" and v is not None:
                    cells[col] = shared[int(v.text)]
                elif c.get("t") == "inlineStr":
                    cells[col] = "".join(t.text or "" for t in c.iter(f"{ns}t"))
                else:
                    cells[col] = v.text if v is not None else ""
            rows.append([cells.get(i, "") for i in range(max(cells, default=-1) + 1)])
    return rows


def _rows(path: Path) -> list[list[str]]:
    if path.suffix.lower() == ".xlsx":
        return _xlsx_rows(path)
    raw = path.read_bytes()
    enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    try:
        text = raw.decode(enc)
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    first = text.split("\n", 1)[0]
    sep = max(",;\t", key=first.count)
    return list(csv.reader(io.StringIO(text), delimiter=sep))


def read_file(path: str) -> dict[str, float]:
    """{título: vistas} de un archivo de estadísticas."""
    rows = _rows(Path(path))
    for h, row in enumerate(rows[:15]):
        heads = [key(str(c)) for c in row]
        title = next((heads.index(n) for n in _TITLE_HEADS if n in heads), None)
        views = next((i for n in _VIEW_HEADS for i, x in enumerate(heads) if n in x), None)
        if title is not None and views is not None and title != views:
            out: dict[str, float] = {}
            for r in rows[h + 1:]:
                if len(r) <= max(title, views):
                    continue
                k, v = key(r[title]), _number(r[views])
                if k and v is not None:
                    out[k] = max(v, out.get(k, 0.0))
            if out:
                return out
    raise ValueError("No encontré una columna de título y otra de visualizaciones en ese archivo.")


def load() -> dict[str, float]:
    try:
        return json.loads(STATS_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def import_files(paths: list[str]) -> int:
    """Añade las estadísticas de esos archivos a las ya guardadas. Devuelve cuántos vídeos hay en total."""
    data = load()
    for p in paths:
        for k, v in read_file(p).items():
            data[k] = max(v, data.get(k, 0.0))
    STATS_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return len(data)


def clear() -> None:
    STATS_FILE.unlink(missing_ok=True)


def views_for(titles: list[str], data: dict[str, float] | None = None) -> list[float | None]:
    """Las vistas de cada título de tus clips (None si no está en las estadísticas). La publicación suele ser el
    título del archivo, a veces con más texto detrás."""
    data = load() if data is None else data
    if not data:
        return [None] * len(titles)
    published = sorted(data)
    out = []
    for t in titles:
        k = key(t)
        v = data.get(k)
        if v is None and len(k) >= 12 and len(k.split()) >= 3:
            i = bisect.bisect_left(published, k + " ")            # la publicación empieza por tu título
            if i < len(published) and published[i].startswith(k + " "):
                v = data[published[i]]
        out.append(v)
    return out


def boosted(titles: list[str], weights: list[float] | None = None) -> list[float] | None:
    """Los pesos de tus clips, multiplicados según cómo le fue a cada uno (de x0,5 a x2). Sin estadísticas, igual."""
    base = list(weights) if weights and len(weights) == len(titles) else None
    data = load()
    if not data:
        return base
    base = base or [1.0] * len(titles)
    ranking = sorted(data.values())
    out = []
    for w, v in zip(base, views_for(titles, data)):
        if v is not None:
            w *= 0.5 + 1.5 * bisect.bisect_right(ranking, v) / len(ranking)
        out.append(w)
    return out


def top_examples(examples: list[tuple[str, str]], n: int = 8) -> list[tuple[str, str]]:
    """Tus clips con más vistas (para decírselo a la IA con todas las letras)."""
    scored = [(v, e) for v, e in zip(views_for([t for t, _ in examples]), examples) if v is not None]
    return [e for _, e in sorted(scored, key=lambda x: -x[0])[:n]]

"""Cambios hechos a mano en el editor: subtítulos corregidos, velocidad por trozo y efectos puestos a tu gusto.
La vista previa y el render usan estas mismas cuentas, para que lo que ves sea lo que sale."""
from __future__ import annotations

import hashlib
from pathlib import Path

from .config import cache_dir
from .ganchos import hook_pieces
from .media import run_ffmpeg
from .transcribe import Word

SPEEDS = (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0)
ZOOM_AMOUNT, ZOOM_RELEASE = 0.13, 0.7          # como effects.zoom_expr


# ---------------------------------------------------------------- subtítulos
def word_key(w) -> str:
    return getattr(w, "key", None) or f"{w.start:.2f}"


def apply_words(words, fixes: dict | None) -> list:
    """Las palabras con tus correcciones (texto vacío = palabra quitada). Cada una recuerda cuál era (`key`)."""
    fixes = fixes or {}
    out = []
    for w in words:
        k = f"{w.start:.2f}"
        n = Word(w.start, w.end, fixes.get(k, w.text), getattr(w, "prob", 1.0))
        n.key = k
        out.append(n)
    return out


def visible_words(words) -> list:
    return [w for w in words if w.text.strip()]


# ---------------------------------------------------------------- velocidad y trozos
def piece_speed(s: float, e: float, speeds) -> float:
    mid = (s + e) / 2
    for a, b, f in speeds or []:
        if a <= mid <= b:
            return float(f)
    return 1.0


def set_speed(speeds, s: float, e: float, f: float) -> list:
    """Pone la velocidad `f` al tramo [s, e] del directo (lo que hubiera ahí se recorta)."""
    out = []
    for a, b, g in speeds or []:
        if a < s - 0.01:
            out.append([a, min(b, s), g])
        if b > e + 0.01:
            out.append([max(a, e), b, g])
    if abs(f - 1.0) > 0.01:
        out.append([s, e, f])
    return sorted(out)


def clip_pieces(meta: dict) -> list[dict]:
    """El clip tal como se ve: primero el gancho y luego sus trozos. `off` = dónde empieza dentro del clip y
    `dur` = cuánto dura ahí (con su velocidad)."""
    keep = meta.get("keep") or [[meta["start"], meta["end"]]]
    hook = meta.get("gancho") if meta.get("open_hook") else None
    pieces = hook_pieces(tuple(hook), [tuple(k) for k in keep]) if hook else []
    items, off = [], 0.0
    for kind, part in (("hook", pieces), ("main", keep)):
        for n, (s, e) in enumerate(part):
            sp = float(meta.get("hook_speed") or 1.0) if kind == "hook" else piece_speed(s, e, meta.get("speeds"))
            d = (float(e) - float(s)) / sp
            items.append({"kind": kind, "n": n, "s": float(s), "e": float(e), "sp": sp, "off": off, "dur": d})
            off += d
    return items


def clip_time(items: list[dict], src: float, where: str | None = None) -> float | None:
    """En qué segundo del clip se ve el segundo `src` del directo (la primera vez, o en el gancho/clip pedido)."""
    for it in items:
        if (where is None or it["kind"] == where) and it["s"] - 0.02 <= src <= it["e"] + 0.02:
            return it["off"] + min(max(0.0, src - it["s"]), it["e"] - it["s"]) / it["sp"]
    return None


# ---------------------------------------------------------------- efectos
def place_fx(entries: list[dict], items: list[dict]) -> list[tuple[float, float, int]]:
    """Efectos (en segundos del directo) → (segundo del clip, duración, cuál es). Sin `where` suenan en el gancho
    y en su sitio; «start» = al arrancar el clip."""
    out = []
    for i, e in enumerate(entries or []):
        where = e.get("where")
        if where == "start":
            out.append((0.0, 0.0, i))
            continue
        d = float(e.get("d") or 0.0)
        for it in items:
            if where and it["kind"] != where:
                continue
            if d:
                a, b = max(e["t"], it["s"]), min(e["t"] + d, it["e"])
                if b - a > 0.02:
                    out.append((it["off"] + (a - it["s"]) / it["sp"], (b - a) / it["sp"], i))
            elif it["s"] <= e["t"] < it["e"]:
                out.append((it["off"] + (e["t"] - it["s"]) / it["sp"], 0.0, i))
    return sorted(out)


def zoom_factor(t: float, times: list[float]) -> float:
    return 1 + ZOOM_AMOUNT * sum(max(0.0, 1 - (t - z) / ZOOM_RELEASE) for z in times if t >= z)


def zoom_view(t: float, placed: list, entries: list) -> tuple[float, float, float]:
    """(factor, centro x, centro y) del zoom en `t`, como en el render: cada zoom con su forma (la aprendida de tus
    clips si la tiene; si no, la de siempre). `placed` = place_fx(entries, …)."""
    from .effects import zoom_at
    items = []
    for at, _, i in placed:
        e = entries[i] if 0 <= i < len(entries) else {}
        sp = {k: e[k] for k in ("amount", "attack", "hold", "release", "cx", "cy") if k in e} or None
        items.append((at, sp))
    return zoom_at(t, items)


def preview_wav(path: str, off: float = 0.0, dur: float = 0.0) -> str:
    """El sonido (o su trozo) como .wav para oírlo en la vista previa."""
    key = hashlib.md5(f"{path}|{off:.3f}|{dur:.3f}|{Path(path).stat().st_mtime_ns}".encode()).hexdigest()[:16]
    out = cache_dir() / f"sfx_{key}.wav"
    if not out.exists():
        cut = ["-ss", f"{off:.3f}", "-t", f"{dur:.3f}"] if dur else []
        run_ffmpeg([*cut, "-i", str(path), "-vn", "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", str(out)],
                   timeout=60)
    return str(out)

"""Tu evolución como editor: cuánto cuenta cada clip según su fecha y cómo han cambiado tus clips por etapas."""
from __future__ import annotations

import collections
import time

import numpy as np

_MONTHS = "ene feb mar abr may jun jul ago sep oct nov dic".split()
MIN_SPAN_DAYS = 30     # con menos diferencia entre clips no hay evolución que medir


def recency_weights(dates: list[float]) -> np.ndarray:
    """Peso 0..1 de cada clip según su fecha (segundos): tu forma de editar de ahora manda;
    lo antiguo sigue aportando (temas, jerga), pero poco."""
    d = np.asarray(dates, dtype=np.float64) / 86400
    if len(d) == 0 or d.max() - d.min() < MIN_SPAN_DAYS:
        return np.ones(len(d), dtype=np.float32)
    half = float(np.clip((d.max() - d.min()) / 3, 45, 120))    # cada «media vida» hacia atrás vale la mitad
    ref = float(np.percentile(d, 98))                          # un archivo suelto muy nuevo no descoloca todo
    return np.clip(0.5 ** ((ref - d) / half), 0.08, 1.0).astype(np.float32)


def current_count(weights: np.ndarray, minimum: int = 40) -> int:
    """Cuántos de los clips más recientes forman tu «etapa actual» (de ellos sale el aspecto visual)."""
    return max(int((np.asarray(weights) >= 0.5).sum()), min(minimum, len(weights)))


def wmean_std(values: list[float], weights: np.ndarray) -> tuple[float, float]:
    v = np.asarray(values, dtype=np.float64)
    m = float(np.average(v, weights=weights))
    return m, float(np.sqrt(np.average((v - m) ** 2, weights=weights)))


def _month(ts: float) -> str:
    t = time.localtime(ts)
    return f"{_MONTHS[t.tm_mon - 1]} {t.tm_year}"


def _shape(size: tuple[int, int]) -> str:
    w, h = size
    for ratio, name in ((9 / 16, "9:16"), (4 / 5, "4:5"), (3 / 4, "3:4"), (1.0, "1:1"), (16 / 9, "16:9")):
        if abs(w / max(1, h) - ratio) < 0.04:
            return name
    return f"{w}x{h}"


def stages(records: list[dict]) -> list[dict]:
    """Resume cada etapa (tus carpetas/volúmenes; si solo hay una, tres tramos de fechas), de antigua a nueva.
    records: {"date", "folder", "dur", "wps", "cuts", "title", "size", "ident"}."""
    from .identity import summarize

    if len(records) < 20 or max(r["date"] for r in records) - min(r["date"] for r in records) < MIN_SPAN_DAYS * 86400:
        return []
    groups: dict[str, list[dict]] = collections.defaultdict(list)
    for r in records:
        groups[r["folder"]].append(r)
    groups = {k: v for k, v in groups.items() if len(v) >= 10}
    if len(groups) < 2:
        ordered = sorted(records, key=lambda r: r["date"])
        n = len(ordered) // 3
        groups = {"Primera etapa": ordered[:n], "Etapa media": ordered[n:2 * n], "Etapa actual": ordered[2 * n:]}
    out = []
    for name, rs in sorted(groups.items(), key=lambda kv: np.median([r["date"] for r in kv[1]])):
        idents = [r["ident"] for r in rs if r["ident"]]
        vis = summarize(idents) if idents else {}
        out.append({
            "name": name, "n": len(rs),
            "from": min(r["date"] for r in rs), "to": max(r["date"] for r in rs),
            "dur": float(np.median([r["dur"] for r in rs])),
            "cuts": float(np.mean([r["cuts"] for r in rs])),
            "wps": float(np.mean([r["wps"] for r in rs])),
            "title_words": float(np.mean([len(r["title"].split()) for r in rs])),
            "subs": float(vis.get("sub_clip_share", 0.0)),
            "shape": _shape(collections.Counter(r["size"] for r in rs).most_common(1)[0][0]),
        })
    return out


def describe(evolution: list[dict]) -> list[str]:
    """Líneas para el resumen del estilo."""
    if len(evolution) < 2:
        return []
    lines = ["📈 Cómo has evolucionado (de antes a ahora; lo más reciente es lo que más pesa):"]
    for s in evolution:
        when = _month(s["from"])
        if _month(s["to"]) != when:
            when += f" a {_month(s['to'])}"
        lines.append(f"• {s['name']} ({when}, {s['n']} clips): {s['dur']:.0f}s · {s['cuts']:.1f} cortes/min · "
                     f"{s['wps']:.1f} palabras/s · títulos de {s['title_words']:.0f} palabras · "
                     f"subtítulos en {s['subs']:.0%} · {s['shape']}")
    return lines

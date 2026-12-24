"""Volver a poner un directo que ya no está donde estaba (lo moviste, lo borraste y lo recuperaste, otro disco…).

Cada clip guarda TODO lo que se le hizo (inicio y fin, cortes, gancho, subtítulos corregidos, zooms, sonidos, textos,
formato…) en su resumen; lo único que se pierde es dónde está el directo. Aquí se cambia esa ruta en los clips de
«Mis clips», en los de revisión y en el historial, y si es el mismo archivo (mismo tamaño y fecha) se reutiliza lo que
Chispa ya había analizado de él (transcripción, audio, análisis visual): así no hay que volver a analizarlo."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

from . import historial, review
from .config import cache_dir
from .media import file_key
from .naming import side_existing


def _norm(p: str) -> str:
    return historial._norm(p) if p else ""


def _key_as_if(old_path: str, new_path: str) -> str:
    """La clave de caché que tenía el directo cuando estaba en `old_path` (si es el mismo archivo)."""
    st = os.stat(new_path)
    return hashlib.sha1(f"{os.path.abspath(old_path)}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:16]


def alias_cache(old: str, new: str) -> int:
    """Lo que Chispa ya analizó del directo en su sitio de antes sirve también en el nuevo (enlace, sin copiar
    gigas). Devuelve cuántos archivos de análisis encontró (-1 = es la misma ruta de antes)."""
    ok, nk = _key_as_if(old, new), file_key(new)
    if ok == nk:
        return -1
    cd, n = cache_dir(), 0
    for f in [*cd.glob(f"{ok}.*"), *cd.glob(f"proxy_{ok}_*")]:
        if ".tmp" in f.name:
            continue
        t = f.with_name(f.name.replace(ok, nk, 1))
        try:
            if not t.exists():
                try:
                    os.link(f, t)
                except OSError:
                    shutil.copy2(f, t)
            n += 1
        except OSError:
            pass
    return n


def update_refs(old: str, new: str, resumenes: list[Path]) -> int:
    """Cambia la ruta del directo en los clips hechos, los de revisión y el historial. Devuelve cuántos clips."""
    ko, n = _norm(old), 0
    for f in resumenes:
        try:
            metas = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        changed = False
        for m in metas if isinstance(metas, list) else []:
            if _norm(m.get("source", "")) != ko:
                continue
            m["source"] = new
            changed = True
            n += 1
            try:      # los datos de al lado del clip (los que lee el editor al volver a renderizar)
                sj = side_existing(Path(m["file"]), ".json")
                if sj is not None:
                    d = json.loads(sj.read_text(encoding="utf-8"))
                    if isinstance(d, dict) and _norm(d.get("source", "")) == ko:
                        d["source"] = new
                        sj.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
        if changed:
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(metas, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(f)
    # clips en revisión de ese directo
    try:
        with review._LOCK:
            for pf in review.review_dir().glob("*/proyecto.json"):
                try:
                    p = json.loads(pf.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                hit = _norm(p.get("video", "")) == ko
                for c in p.get("clips", []):
                    if _norm(c.get("source", "")) == ko:
                        c["source"] = new
                        hit = True
                if hit:
                    if _norm(p.get("video", "")) == ko:
                        p["video"] = new
                    review._write(pf, p)
    except Exception:  # noqa: BLE001
        pass
    # historial (para que «ya procesado» lo siga reconociendo)
    try:
        with historial._LOCK:
            datos = historial.cargar()
            hit = False
            for e in datos:
                if _norm(e.get("video", "")) == ko:
                    e["video"] = new
                    hit = True
            if hit:
                historial._guardar(datos)
    except Exception:  # noqa: BLE001
        pass
    return n

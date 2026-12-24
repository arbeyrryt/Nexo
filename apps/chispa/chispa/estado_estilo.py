"""Qué ha aprendido ya cada estilo guardado y qué le falta: títulos, sonidos y zooms, clip por clip.

Sirve para que «Mis estilos guardados» diga «✔ aprendido de todos tus clips» o «faltan 25 clips por aprender» y para que
los botones solo se activen cuando hay algo pendiente (sin tener que reaprender lo que ya sabe)."""
from __future__ import annotations

from pathlib import Path

from .config import cache_dir


def _fuera(f: Path, out_dir: Path | None) -> bool:
    if out_dir is None:
        return False
    try:
        return f.resolve().is_relative_to(out_dir)
    except Exception:  # noqa: BLE001
        return False


def estado(prof, settings) -> dict:
    """{"total": clips del estilo,
        "titulos": (aprendidos, a aprender), "sonidos": (aprendidos, a aprender) o None si no hay carpeta de sonidos,
        "zooms": (aprendidos, a aprender)}"""
    from .style import ZOOM_MAX_CLIPS, _clean_title
    from .titulos_ctx import LIMITE, archivos_del_estilo, clave_archivo

    out_dir = Path(settings.output_dir).resolve() if getattr(settings, "output_dir", "") else None
    files = []
    for f in archivos_del_estilo(prof):
        try:
            if f.exists() and not _fuera(f, out_dir):
                files.append((f.stat().st_mtime, f))
        except OSError:
            continue
    files = [f for _, f in sorted(files, key=lambda x: -x[0])]
    res = {"total": len(files), "titulos": (0, 0), "sonidos": None, "zooms": (0, 0)}

    # títulos: los clips con un título que se pueda estudiar (2 palabras o más), hasta el límite
    sabidos = {str(x.get("titulo", "")).strip().lower() for x in (prof.title_lessons or [])}
    objetivo = []
    for f in files:
        t = _clean_title(f.stem)
        if len(t) > 3 and len(t.split()) >= 2:
            objetivo.append(t.strip().lower())
        if LIMITE and len(objetivo) >= LIMITE:
            break
    res["titulos"] = (sum(1 for t in objetivo if t in sabidos), len(objetivo))

    # zooms: los más recientes
    zfiles = files[:ZOOM_MAX_CLIPS] if ZOOM_MAX_CLIPS else files
    zc = set((prof.zoom or {}).get("claves") or [])
    res["zooms"] = (sum(1 for f in zfiles if clave_archivo(f) in zc), len(zfiles))
    z = prof.zoom or {}
    res["zooms_con"] = int(round(float(z.get("share", 0.0)) * int(z.get("n_clips", 0))))     # clips donde haces zoom
    res["zooms_n"] = sum(k.get("n", 0) for k in (z.get("kinds") or {}).values())

    # sonidos: todos los clips, si hay carpeta con tus efectos de sonido
    lib = getattr(settings, "sound_library", "")
    if lib and Path(lib).is_dir():
        sfx = prof.sfx or {}
        sc = set(sfx.get("claves") or [])
        hechos = 0
        if sc:
            hechos = sum(1 for f in files if clave_archivo(f) in sc)
        elif sfx.get("sig"):          # estilo de antes: se sabe por lo que quedó escuchado de cada clip
            from .media import file_key
            for f in files:
                if (cache_dir() / f"{file_key(str(f))}.sfx{sfx['sig']}.json").exists():
                    hechos += 1
        res["sonidos"] = (hechos, len(files))
    return res


def falta(par) -> int:
    return 0 if not par else max(0, par[1] - par[0])

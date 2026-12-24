"""Historial de trabajos de Chispa: qué videos se procesaron, con qué preset, cuánto tardó cada etapa y cuántos clips
se aprobaron o rechazaron. Se guarda en datos\\historial.json. También la bandeja compartida de Nexo.

Todo va protegido: si algo falla aquí, Chispa sigue funcionando igual que antes."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from .config import VIDEO_EXTS, data_dir
from .naming import summaries_in, summary_folder

_LOCK = threading.RLock()
ETAPAS = (("audio", "Audio"), ("voz", "Transcripción"), ("analisis", "Análisis"), ("render", "Render"))


def _file() -> Path:
    return data_dir() / "historial.json"


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def cargar() -> list[dict]:
    try:
        d = json.loads(_file().read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:  # noqa: BLE001
        return []


def _guardar(datos: list[dict]) -> None:
    f = _file()
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(datos, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, f)


def preset_de(settings) -> str:
    """El nombre con el que se agrupa en la tabla de comparación."""
    base = getattr(settings, "create_config", "") or "Manual"
    tag = getattr(settings, "label_tag", "") or ""
    return f"{base} [{tag}]" if tag else base


def registrar(video: str, settings, timing: dict, clips: list | None, out_dir: str = "", ok: bool = True) -> None:
    """Apunta una pasada de un video. `timing` trae los segundos de cada etapa (ver pipeline.run)."""
    try:
        clips = clips or []
        draft = bool(clips) and bool(clips[0].get("draft"))
        n = len(clips)
        e = {"video": str(video), "nombre": Path(video).stem, "preset": preset_de(settings),
             "estilo": getattr(settings, "active_profile", "") or "", "t": time.time(), "ok": bool(ok),
             "total": round(float(timing.get("total", 0.0)), 1),
             "etapas": {k: round(float(timing.get("etapas", {}).get(k, 0.0)), 1) for k, _ in ETAPAS},
             "clips": n, "revision": draft,
             "aprobados": 0 if draft else n, "rechazados": 0,
             "proyecto": (clips[0].get("project", "") if draft else ""),
             "carpeta": str((clips[0].get("out_dir") if draft else Path(clips[0]["file"]).parent) if clips else out_dir)}
        with _LOCK:
            datos = cargar()
            datos.append(e)
            _guardar(datos[-3000:])
    except Exception:  # noqa: BLE001
        pass


def contar(clip_id: str, campo: str) -> None:
    """Un clip en revisión se aprobó (se renderizó) o se rechazó: suma al historial de su tanda."""
    try:
        pid = str(clip_id).split("/")[0]
        if not pid:
            return
        with _LOCK:
            datos = cargar()
            for e in reversed(datos):
                if e.get("proyecto") == pid:
                    e[campo] = int(e.get(campo, 0)) + 1
                    _guardar(datos)
                    return
    except Exception:  # noqa: BLE001
        pass


def fmt(s: float) -> str:
    s = max(0, int(round(s)))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def linea_etapas(timing: dict) -> str:
    et = timing.get("etapas", {})
    return " · ".join(f"{nombre} {fmt(et.get(k, 0))}" for k, nombre in ETAPAS) + f" · total {fmt(timing.get('total', 0))}"


def comparar() -> list[dict]:
    """Una fila por preset: videos, clips, aprobados, rechazados, pendientes y tiempos."""
    filas: dict[str, dict] = {}
    for e in cargar():
        f = filas.setdefault(e.get("preset", "Manual"), {"preset": e.get("preset", "Manual"), "videos": 0, "clips": 0,
                                                         "aprobados": 0, "rechazados": 0, "tiempo": 0.0})
        f["videos"] += 1
        f["clips"] += int(e.get("clips", 0))
        f["aprobados"] += int(e.get("aprobados", 0))
        f["rechazados"] += int(e.get("rechazados", 0))
        f["tiempo"] += float(e.get("total", 0.0))
    for f in filas.values():
        f["pendientes"] = max(0, f["clips"] - f["aprobados"] - f["rechazados"])
        f["medio"] = f["tiempo"] / f["videos"] if f["videos"] else 0.0
    return sorted(filas.values(), key=lambda f: f["preset"].lower())


def procesados(output_dir: str = "") -> dict[str, dict]:
    """Videos ya procesados -> {ruta normalizada: {video, nombre, t, clips, carpeta, presets}}. Junta el historial con los
    resúmenes (resumen.json) que ya hay en la carpeta de salida, para contar también lo hecho antes de este historial."""
    out: dict[str, dict] = {}
    for e in cargar():
        k = _norm(e.get("video", ""))
        d = out.setdefault(k, {"video": e.get("video", ""), "nombre": e.get("nombre", ""), "t": 0.0, "clips": 0,
                               "carpeta": "", "presets": []})
        d["clips"] += int(e.get("clips", 0))
        if e.get("t", 0) >= d["t"]:
            d["t"] = e.get("t", 0)
            d["carpeta"] = e.get("carpeta", "") or d["carpeta"]
        if e.get("preset") and e["preset"] not in d["presets"]:
            d["presets"].append(e["preset"])
    try:
        o = Path(output_dir) if output_dir else None
        if o and o.exists():
            for f in summaries_in(o):
                try:
                    metas = json.loads(f.read_text(encoding="utf-8"))
                    src = metas[0].get("source", "")
                except Exception:  # noqa: BLE001
                    continue
                if not src:
                    continue
                k = _norm(src)
                if k in out:
                    continue          # ya está por el historial
                folder = summary_folder(f)
                out[k] = {"video": src, "nombre": Path(src).stem, "t": f.stat().st_mtime, "clips": len(metas),
                          "carpeta": str(folder), "presets": []}
    except Exception:  # noqa: BLE001
        pass
    return out


def ya_procesado(ruta: str, mapa: dict | None = None) -> bool:
    mapa = procesados() if mapa is None else mapa
    return _norm(ruta) in mapa


# ------------------------------------------------------------------ bandeja compartida de Nexo
def _items(app: str, nombre: str) -> list[dict]:
    import nexo_estado
    d = nexo_estado.cargar(app, nombre, {}) or {}
    items = d.get("items", []) if isinstance(d, dict) else []
    return [i for i in items if isinstance(i, dict) and i.get("ruta")]


def leer_bandeja_chispa() -> list[dict]:
    """Lo que otra app dejó para Chispa: [{ruta, de, t}] (sin consumir todavía)."""
    try:
        return _items("bandeja", "chispa")
    except Exception:  # noqa: BLE001
        return []


def consumir_bandeja_chispa(rutas: list[str]) -> None:
    """Quita de la bandeja lo ya consumido (lo que otra app haya añadido mientras tanto se queda)."""
    try:
        import nexo_estado
        quitar = {_norm(r) for r in rutas}
        with _LOCK:
            resto = [i for i in _items("bandeja", "chispa") if _norm(i["ruta"]) not in quitar]
            if resto:
                nexo_estado.guardar("bandeja", "chispa", {"items": resto})
            else:
                nexo_estado.borrar("bandeja", "chispa")
    except Exception:  # noqa: BLE001
        pass


def es_video(ruta: str) -> bool:
    return Path(ruta).suffix.lower() in VIDEO_EXTS

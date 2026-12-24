"""Precalentado: mientras la IA trabaja en un video (la tarjeta gráfica ocupada con la voz, la IA y el render), se prepara
el SIGUIENTE video de la cola con lo que solo necesita disco y procesador: sacar su audio y analizar su imagen. Los dos
resultados se guardan en la caché de siempre, así que cuando le toca, el video arranca ya con eso hecho."""
from __future__ import annotations

import threading
from pathlib import Path

_HILOS: dict[str, threading.Thread] = {}
_LOCK = threading.Lock()


def _key(video: str) -> str:
    return str(Path(video).resolve()).lower()


def _preparar(video: str, faces: bool, use_gpu: bool, parar: threading.Event | None, log) -> None:
    try:
        from .media import extract_audio, probe
        from .pipeline import _cached_visual, _visual_cache

        if parar is not None and parar.is_set():
            return
        info = probe(video)
        if info.duration <= 0:
            return
        extract_audio(video, None, info.duration)
        if parar is not None and parar.is_set():
            return
        if not (_visual_cache(video, True).exists() or (not faces and _visual_cache(video, False).exists())):
            _cached_visual(video, info.duration, None, faces, None, use_gpu)
        log(f"⏩ Ya dejé preparado el audio y la imagen de «{Path(video).stem}» para cuando le toque")
    except Exception as e:  # noqa: BLE001 - el precalentado nunca debe tumbar el trabajo
        try:
            log(f"ℹ️ No pude precalentar «{Path(video).stem}» ({e}); se preparará cuando le toque")
        except Exception:  # noqa: BLE001
            pass


def empezar(video: str, faces: bool, use_gpu: bool, parar: threading.Event | None = None, log=print) -> None:
    """Prepara `video` en segundo plano (una sola vez por video)."""
    k = _key(video)
    with _LOCK:
        t = _HILOS.get(k)
        if t is not None:
            return
        t = threading.Thread(target=_preparar, args=(video, faces, use_gpu, parar, log), daemon=True, name="precalentar")
        _HILOS[k] = t
    t.start()


def esperar(video: str) -> None:
    """Si ese video se está precalentando, espera a que termine (para no hacer lo mismo dos veces a la vez)."""
    with _LOCK:
        t = _HILOS.get(_key(video))
    if t is not None and t.is_alive():
        t.join()
    with _LOCK:
        _HILOS.pop(_key(video), None)

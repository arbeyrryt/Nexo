"""Prepara EN SEGUNDO PLANO lo que el editor necesita de cada clip (la copia ligera del video, las miniaturas de la
línea de tiempo, si tu logo ya viene en el directo, dónde está tu cámara, lo que dices…), para que al pulsar
«✏️ Editar» en «Mis clips» se abra al instante.

- Un solo hilo, despacio y sin estorbar: se aparta mientras Chispa crea clips o entrena, y en cuanto abres un clip
  que todavía no estaba listo (la tarjeta gráfica es para ti; lo que se cortó se repite después).
- Solo prepara clips cuyo directo ya está analizado (lo que dices y la imagen): nunca lanza un trabajo pesado.
- Todo lo preparado se guarda en disco: sirve también después de cerrar y volver a abrir Chispa."""
from __future__ import annotations

import threading
import time
from collections import OrderedDict

_LOCK = threading.Lock()
_COLA: "OrderedDict[str, tuple]" = OrderedDict()
_HECHOS: set[str] = set()
_EV = threading.Event()
_HILO: dict = {"t": None}
_OCUPADO: dict = {"fn": lambda: False}
_ESTADO = {"haciendo": "", "hechos": 0}
MAX_COLA = 300


def ocupado_si(fn) -> None:
    """`fn()` → True mientras haya que dejar libre el PC (creando clips, entrenando…)."""
    _OCUPADO["fn"] = fn


def _id(m: dict) -> str:
    return "|".join(str(m.get(k)) for k in ("source", "start", "end", "keep", "gancho", "profile", "game",
                                            "layout_req", "whisper_model", "language", "cfg"))


def pedir(metas, settings, primero: bool = False, limite: int = 60) -> int:
    """Pone clips en la cola. `primero` = delante de lo que hubiera (lo más probable que abras ahora).
    Devuelve cuántos entraron."""
    nuevos = []
    for m in list(metas or [])[:max(0, limite)]:
        if not isinstance(m, dict) or not m.get("source"):
            continue
        k = _id(m)
        if k in _HECHOS:
            continue
        nuevos.append((k, dict(m)))
    if not nuevos:
        return 0
    with _LOCK:
        if primero:
            for k, m in reversed(nuevos):
                _COLA[k] = (m, settings)
                _COLA.move_to_end(k, last=False)
        else:
            for k, m in nuevos:
                if k not in _COLA:
                    _COLA[k] = (m, settings)
        while len(_COLA) > MAX_COLA:
            _COLA.popitem(last=True)
    _arrancar()
    _EV.set()
    return len(nuevos)


def olvidar() -> None:
    """Vacía la cola (p. ej. al limpiar la caché)."""
    with _LOCK:
        _COLA.clear()
        _HECHOS.clear()


def pendientes() -> int:
    with _LOCK:
        return len(_COLA)


def _arrancar() -> None:
    with _LOCK:
        t = _HILO["t"]
        if t is not None and t.is_alive():
            return
        t = threading.Thread(target=_bucle, name="calentar", daemon=True)
        _HILO["t"] = t
    t.start()


def _bajar_prioridad() -> None:
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.SetThreadPriority(k32.GetCurrentThread(), -1)        # THREAD_PRIORITY_BELOW_NORMAL
    except Exception:  # noqa: BLE001
        pass


def _esperar_libre() -> None:
    from . import review
    while True:
        try:
            busy = bool(_OCUPADO["fn"]()) or review.foreground_busy()
        except Exception:  # noqa: BLE001
            busy = False
        if not busy:
            return
        time.sleep(1.0)


def _bucle() -> None:
    from . import review
    _bajar_prioridad()
    while True:
        _EV.wait(60)
        _EV.clear()
        while True:
            _esperar_libre()
            review._BG_STOP.clear()
            if review.foreground_busy():
                continue
            with _LOCK:
                if not _COLA:
                    break
                k, (m, s) = _COLA.popitem(last=False)
            _ESTADO["haciendo"] = m.get("title", "")
            try:
                ss = review.settings_for(m, s) if m.get("cfg") else s
                if review.can_prepare(m, ss):
                    review.load_data(m, ss, log=lambda *_: None, background=True)
                _HECHOS.add(k)
                _ESTADO["hechos"] += 1
            except review.Apartado:
                with _LOCK:      # abriste un clip: este se repite cuando termine
                    _COLA[k] = (m, s)
                    _COLA.move_to_end(k, last=False)
                time.sleep(0.5)
            except Exception:  # noqa: BLE001
                _HECHOS.add(k)          # lo que falla no se reintenta en bucle (al abrirlo se verá el porqué)
            finally:
                _ESTADO["haciendo"] = ""

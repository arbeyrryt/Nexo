"""Piezas comunes de la interfaz: hilos de trabajo y helpers de maquetación."""
from __future__ import annotations

import threading
import time
import traceback

from PySide6.QtCore import QObject, QThread, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget


def _anotar(tipo: str, mensaje):
    """Al registro de Nexo (nexo_registro), si está."""
    try:
        import nexo_registro
        nexo_registro.anotar(tipo, mensaje)
    except Exception:
        pass


class Control(threading.Event):
    """El «cancelar» del trabajo, con pausa y «saltar este video».

    El proceso pregunta a menudo `is_set()` (en cada avance de la barra, entre clips, mientras transcribe o
    renderiza). Mientras está en pausa, esa pregunta espera: el trabajo se queda quieto donde está y sigue al
    reanudar. «Saltar» hace que el video actual se corte como si se cancelara, pero solo ese."""

    def __init__(self):
        super().__init__()
        self.paused = threading.Event()
        self.skip = threading.Event()

    def stopped(self) -> bool:
        """¿Se canceló TODO (no solo saltar el video)?"""
        return super().is_set()

    def is_set(self) -> bool:
        while self.paused.is_set() and not super().is_set() and not self.skip.is_set():
            time.sleep(0.25)
            try:      # que la IA no se apague sola mientras esperas (la pausa no cuenta como «sin usar»)
                from .. import llm
                if llm.LocalLLM._inst is not None:
                    llm.LocalLLM._inst.last_used = time.time()
            except Exception:  # noqa: BLE001
                pass
        return super().is_set() or self.skip.is_set()

    def set(self) -> None:
        self.paused.clear()
        super().set()


class Worker(QObject):
    progress = Signal(float, str)
    log = Signal(str)
    clip = Signal(dict)
    result = Signal(object)
    peek = Signal(str, object)
    finished = Signal(bool, str)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.cancel = Control()

    def run(self):
        _keep_awake(True)      # un entrenamiento con miles de clips dura horas: que Windows no se duerma
        try:
            out = self.fn(self)
            self.result.emit(out)
            self.finished.emit(True, "")
        except Exception as e:  # noqa: BLE001
            from ..pipeline import Cancelled
            if isinstance(e, Cancelled):
                self.finished.emit(False, "Cancelado")
            else:
                self.log.emit(traceback.format_exc())
                self.finished.emit(False, str(e))
        finally:
            _keep_awake(False)


def _keep_awake(on: bool):
    """Evita que el PC entre en suspensión mientras este hilo trabaja (la pantalla sí puede apagarse)."""
    try:
        import ctypes
        import sys
        if sys.platform == "win32":
            ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except Exception:  # noqa: BLE001
        pass


class Relay(QObject):
    """Vive en el hilo de la interfaz y re-emite las señales del Worker.

    En PySide6 una lambda conectada a una señal de un objeto que vive en otro hilo se ejecuta EN ESE HILO,
    así que tocar la interfaz desde ella provoca cierres aleatorios (crash en Qt6Gui). Conectando las señales
    del Worker a las de este relé (que vive en el hilo principal) la conexión es en cola y todo lo que se
    conecte aquí corre en el hilo de la interfaz."""
    progress = Signal(float, str)
    log = Signal(str)
    clip = Signal(dict)
    result = Signal(object)
    peek = Signal(str, object)
    finished = Signal(bool, str)

    def __init__(self, cancel: threading.Event):
        super().__init__()
        self.cancel = cancel


_ALIVE: set = set()   # mantiene vivos los hilos hasta que terminan


def start_worker(owner, fn) -> tuple[QThread, Relay]:
    th = QThread(owner)
    wk = Worker(fn)
    relay = Relay(wk.cancel)          # creado aquí, en el hilo de la interfaz
    relay.log.connect(lambda t: _anotar("CHISPA", t))
    relay.finished.connect(lambda ok, msg: _anotar("TAREA", "terminó bien" if ok else f"NO terminó: {msg}"))
    wk.moveToThread(th)
    for name in ("progress", "log", "clip", "result", "peek", "finished"):
        getattr(wk, name).connect(getattr(relay, name))   # señal→señal en cola hacia el hilo principal
    th.started.connect(wk.run)
    wk.finished.connect(th.quit)
    trio = (th, wk, relay)
    _ALIVE.add(trio)
    relay.finished.connect(lambda *_: QTimer.singleShot(5000, lambda: _ALIVE.discard(trio)))
    return th, relay


def card(*widgets, layout="v", margins=18, spacing=10) -> QFrame:
    f = QFrame(); f.setObjectName("card")
    lay = QVBoxLayout(f) if layout == "v" else QHBoxLayout(f)
    lay.setContentsMargins(margins, margins, margins, margins); lay.setSpacing(spacing)
    for w in widgets:
        if isinstance(w, QWidget):
            lay.addWidget(w)
        else:
            lay.addLayout(w)
    return f


def label(text: str, obj: str = "", wrap=False) -> QLabel:
    lb = QLabel(text)
    if obj:
        lb.setObjectName(obj)
    lb.setWordWrap(wrap)
    return lb


def fmt_t(s: float) -> str:
    s = max(0, int(s)); return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


LAYOUTS = [("mio", "🎨 Mi formato (como mis clips)"), ("auto", "Automático de Chispa (detecta)"), ("cara", "Seguir mi cara"), ("split", "Facecam arriba + juego abajo"),
           ("desenfoque", "Vídeo con fondo desenfocado")]
PERF_MODES = [
    ("maximo", "⚡ Máxima velocidad", "Usa TODO tu PC: todos los núcleos con prioridad alta, la IA a tope, transcripción "
                                      "por lotes grandes y 4 clips montándose a la vez. Para cuando no usas el PC."),
    ("equilibrado", "⚖️ Equilibrado", "Usa 2/3 de los núcleos con prioridad baja y 2 clips a la vez: rápido, pero el PC "
                                      "sigue fluido para navegar o ver vídeos."),
    ("ligero", "🌙 Ligero", "Solo 1/4 de los núcleos (los de eficiencia), prioridad mínima, un clip cada vez y la IA "
                           "deja 3 GB libres en la tarjeta gráfica: para jugar o estar en directo. Tarda bastante más."),
]
LOGOS = [("poner", "🏷️ Poner mi logo (si el vídeo no lo trae)"), ("no", "🚫 No poner logo")]
SUB_STYLES = [("mio", "Mi estilo (aprendido de mis clips)"), ("karaoke", "Animados palabra a palabra"),
              ("palabra", "Una palabra cada vez"), ("limpio", "Simples"), ("ninguno", "Sin subtítulos")]

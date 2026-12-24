"""Paneles de solo lectura de Nexo: «Avisos y errores» y «Espacio».

- avisos(): lee los registros por app (NEXO\\datos\\logs\\<app>\\*.log, ver nexo_registro) y junta lo que fallo.
- Espacio: cuanto ocupan cachés, clips, modelos y videos crudos. Se calcula en un hilo y NUNCA borra ni modifica nada.

Nada de aqui rompe a Nexo: cada funcion va protegida y devuelve algo vacio si algo falla.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import nexo_rutas

NEXO = nexo_rutas.RAIZ
LOGS = Path(os.environ["NEXO_LOGS"]) if os.environ.get("NEXO_LOGS") else NEXO / "datos" / "logs"
APPS_DIR = NEXO / "apps"
NOMBRES = {"nexo": "Nexo", "chispa": "Chispa", "selector": "Encuadre", "crisalida": "Crisálida", "grabadora": "Grabadora"}

_LINEA = re.compile(r"^(\d\d):(\d\d):(\d\d)\.\d{3} (\S+)\s*(.*)$")
_NOMBRE_LOG = re.compile(r"^(\d{4})-(\d\d)-(\d\d)_(\d\d)-(\d\d)-(\d\d)_(\d+)\.log$")
_GRAVE = re.compile(r"error|exception|traceback|fatal|critical|no se pudo", re.I)


# ------------------------------------------------------------------------------------------------ avisos
def _vivo(pid: int) -> bool:
    """¿Sigue vivo el proceso? (si no se puede saber, se asume que si, para no dar falsas alarmas)."""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return ctypes.get_last_error() == 5       # 5 = sin permiso (existe); 87 = no existe
        try:
            codigo = ctypes.c_ulong()
            if k32.GetExitCodeProcess(h, ctypes.byref(codigo)):
                return codigo.value == 259
            return True
        finally:
            k32.CloseHandle(h)
    except Exception:
        return True


def _leer_log(ruta: Path, app: str):
    """-> (eventos, tiene_fin, inicio). evento = (datetime, nivel, mensaje, detalle)."""
    m = _NOMBRE_LOG.match(ruta.name)
    if not m:
        return [], True, None
    a, mes, d, hh, mm, ss, _pid = (int(x) for x in m.groups())
    inicio = datetime(a, mes, d, hh, mm, ss)
    eventos, fin, previo, ult = [], False, inicio, None
    with open(ruta, "r", encoding="utf-8", errors="replace") as f:
        for linea in f:
            linea = linea.rstrip("\n")
            r = _LINEA.match(linea)
            if not r:
                if ult is not None and linea[:1] in (" ", "\t") and len(ult[3]) < 12:
                    ult[3].append(linea.strip()[:300])
                continue
            ult = None
            h, mi, s, tag, msg = int(r[1]), int(r[2]), int(r[3]), r[4], r[5]
            t = datetime(inicio.year, inicio.month, inicio.day, h, mi, s)
            while t < previo - timedelta(hours=1):          # paso la medianoche
                t += timedelta(days=1)
            previo = max(previo, t)
            if tag == "FIN":
                fin = True
                continue
            nivel = None
            if tag == "ERROR":
                nivel = "error"
            elif tag == "CONSOLA" and _GRAVE.search(msg):
                nivel = "aviso"
            elif tag == "NEXO":
                c = re.search(r"termin\w+ con c\w+ (0x[0-9A-Fa-f]+)", msg)
                if c and int(c[1], 16) != 0:
                    nivel = "error" if "caída" in msg or "caida" in msg else "aviso"
            if nivel:
                ult = [t, nivel, msg[:400], []]
                eventos.append(ult)
    return eventos, fin, inicio


def avisos(dias: int = 7, max_archivos: int = 12) -> list[dict]:
    """Lo que fallo en las apps en los ultimos `dias`, agrupado (lo repetido sale una vez con «veces»).
    -> [{app, nombre, nivel (error|aviso), mensaje, detalle, veces, ultima, primera, archivo}], lo mas nuevo primero."""
    grupos: dict = {}
    try:
        limite = datetime.now() - timedelta(days=dias)
        carpetas = [p for p in LOGS.iterdir() if p.is_dir()] if LOGS.exists() else []
    except Exception:
        return []
    for carpeta in carpetas:
        app = carpeta.name
        try:
            archivos = sorted((p for p in carpeta.glob("*.log") if _NOMBRE_LOG.match(p.name)), key=lambda p: p.name)
            archivos = archivos[-max_archivos:]
        except Exception:
            continue
        for i, ruta in enumerate(archivos):
            try:
                if datetime.fromtimestamp(ruta.stat().st_mtime) < limite:
                    continue
                eventos, fin, inicio = _leer_log(ruta, app)
                if not fin:
                    pid = int(_NOMBRE_LOG.match(ruta.name)[7])
                    if not _vivo(pid):
                        t = datetime.fromtimestamp(ruta.stat().st_mtime)
                        eventos.append([t, "aviso", "Se cerró de golpe (sin cierre normal)", []])
                for t, nivel, msg, det in eventos:
                    if t < limite:
                        continue
                    clave = (app, nivel, re.sub(r"\d+", "#", msg)[:160])
                    g = grupos.get(clave)
                    if g is None:
                        g = grupos[clave] = dict(app=app, nombre=NOMBRES.get(app, app), nivel=nivel, mensaje=msg,
                                                 detalle=det, veces=0, ultima=t, primera=t, archivo=ruta.name)
                    g["veces"] += 1
                    if t >= g["ultima"]:
                        g["ultima"], g["mensaje"], g["detalle"], g["archivo"] = t, msg, det, ruta.name
                    g["primera"] = min(g["primera"], t)
            except Exception:
                continue
    lista = sorted(grupos.values(), key=lambda g: g["ultima"], reverse=True)
    for g in lista:
        g["ultima"] = g["ultima"].strftime("%Y-%m-%d %H:%M:%S")
        g["primera"] = g["primera"].strftime("%Y-%m-%d %H:%M:%S")
    return lista


# ------------------------------------------------------------------------------------------------ espacio
def tam_carpeta(ruta, parar=None):
    """(bytes, archivos) de una carpeta, sin seguir enlaces ni accesos directos de carpeta. Solo lee."""
    total = n = 0
    pila = [str(ruta)]
    while pila:
        if parar is not None and parar.is_set():
            break
        d = pila.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            if getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:   # enlace de carpeta
                                continue
                            pila.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                            n += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total, n


def _carpeta_clips() -> Path:
    """Donde guarda Chispa sus clips (lo puesto en sus ajustes; si no, la carpeta de siempre)."""
    try:
        aj = json.loads((nexo_rutas.DATOS / "chispa" / "ajustes.json").read_text(encoding="utf-8"))
        if aj.get("output_dir"):
            return Path(aj["output_dir"])
    except Exception:
        pass
    return Path.home() / "Videos" / "Chispa"


def _definicion():
    """[(id, nombre, descripcion, [(etiqueta, ruta)])]. Cada ruta se cuenta una sola vez."""
    d = nexo_rutas.DATOS
    caches = [("Chispa · caché", d / "chispa" / "cache"), ("Encuadre · caché", d / "encuadre" / "cache"),
              ("Encuadre · temporales", Path(tempfile.gettempdir()) / "nexo_encuadre_datos")]
    return [("caches", "Cachés", "Archivos que las apps pueden volver a crear", caches),
            ("clips", "Clips", "Lo que Chispa ya generó", [("Clips de Chispa", _carpeta_clips())]),
            ("modelos", "Componentes", "La IA y lo demás que se descargó", [("Carpeta IA", nexo_rutas.IA)])]


class Espacio:
    """Calcula en un hilo. `estado()` se puede pedir en cualquier momento (muestra lo que lleva)."""

    def __init__(self):
        self._l = threading.RLock()
        self._parar = threading.Event()
        self._hilo = None
        self._res = dict(estado="nada", categorias=[], t=0.0, segundos=0.0)

    def iniciar(self) -> bool:
        """Empieza a calcular (si ya esta calculando no hace nada). -> True si arranco uno nuevo."""
        with self._l:
            if self._hilo and self._hilo.is_alive():
                return False
            self._parar = threading.Event()
            try:
                cats = [dict(id=i, nombre=n, desc=d, bytes=0, archivos=0, listo=False,
                             items=[dict(nombre=e, ruta=str(r), bytes=0, archivos=0, existe=None) for e, r in lista])
                        for i, n, d, lista in _definicion()]
            except Exception:
                cats = []
            self._res = dict(estado="calculando", categorias=cats, t=time.time(), segundos=0.0)
            self._hilo = threading.Thread(target=self._calcular, args=(self._res, self._parar), daemon=True)
            self._hilo.start()
            return True

    def _calcular(self, res, parar):
        t0 = time.time()
        try:
            for cat in res["categorias"]:
                for it in cat["items"]:
                    if parar.is_set():
                        return
                    existe = os.path.isdir(it["ruta"])
                    if existe:
                        b, n = tam_carpeta(it["ruta"], parar)
                        with self._l:
                            it["bytes"], it["archivos"] = b, n
                    with self._l:
                        it["existe"] = existe
                        cat["bytes"] = sum(x["bytes"] for x in cat["items"])
                        cat["archivos"] = sum(x["archivos"] for x in cat["items"])
                with self._l:
                    cat["listo"] = True
        except Exception:
            pass
        finally:
            with self._l:
                res["segundos"] = round(time.time() - t0, 1)
                res["estado"] = "listo" if not parar.is_set() else "parado"

    def estado(self) -> dict:
        with self._l:
            return json.loads(json.dumps(self._res))

    def parar(self):
        self._parar.set()


ESPACIO = Espacio()

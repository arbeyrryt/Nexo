"""Registro común de las apps de Nexo: qué se hizo, qué falló y cómo se cerró cada app.

Cada arranque crea NEXO\\datos\\logs\\<app>\\AAAA-MM-DD_HH-MM-SS_<pid>.log (se guardan los últimos 40 por app).
Si un archivo no termina en «FIN», la app se cerró de golpe (mira también el log de Nexo, que anota el código).
No se guarda lo que escribes en las cajas de texto; contraseñas, llaves y tokens se tapan.

Nada de aquí puede romper una app: todo va protegido y en silencio.
"""
from __future__ import annotations

import atexit
import faulthandler
import inspect
import json
import logging
import os
import platform
import re
import subprocess
import sys
import threading
import time
import traceback
import types
from pathlib import Path

MAX_ARCHIVOS, MAX_BYTES = 40, 8_000_000

_f = None
_candado = threading.RLock()
_ultimo = ["", 0]            # (mensaje, repeticiones) para no llenar el archivo con lo mismo
_frenos: dict = {}           # clave -> [inicio de la ventana, escritas, omitidas]
_terminado = False
_mudo = threading.local()   # para no anotar dos veces un error que Python además imprime
RUTA = ""

_SECRETOS = [
    (re.compile(r"(?i)((?:password|passwd|token|secret|secreto|clave|contrase\w+|api[_-]?key|app_secreto|"
                r"authorization|cookie|llave)\w*[\"']?\s*[:=]\s*[\"']?)(?:Bearer\s+)?[^\s\"',&}\]]+"), r"\1***"),
    (re.compile(r"(?i)([?&](?:code|access_token|refresh_token|key|sig|signature|state)=)[^&\s\"']+"), r"\1***"),
    (re.compile(r"\b(?:ya29\.|EAA|sk-|ghp_|hf_)[\w.\-]{12,}"), "***"),
]


def carpeta_logs() -> Path:
    if os.environ.get("NEXO_LOGS"):
        return Path(os.environ["NEXO_LOGS"])
    base = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve()
    for p in base.parents:
        if (p / "nexo.pyw").exists():
            return p / "datos" / "logs"
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Nexo" / "logs"


def tapar(texto: str) -> str:
    for rx, rep in _SECRETOS:
        texto = rx.sub(rep, texto)
    return texto


def _escribir(linea: str):
    try:
        _f.write(linea + "\n")
        _f.flush()
    except Exception:
        pass


def anotar(tipo: str, mensaje, clave: str | None = None, cada: int = 20):
    """Una línea en el registro. Con `clave`, como mucho `cada` líneas por minuto de ese tipo de cosa."""
    if _f is None:
        return
    try:
        ahora = time.strftime("%H:%M:%S.") + "%03d" % (int(time.time() * 1000) % 1000)
        texto = tapar(str(mensaje)).rstrip()
        if len(texto) > 6000:
            texto = texto[:3000] + " […] " + texto[-3000:]
        with _candado:
            if clave:
                v = _frenos.setdefault(clave, [time.time(), 0, 0])
                if time.time() - v[0] > 60:
                    if v[2]:
                        _escribir(f"{ahora} NOTA    ({v[2]} líneas parecidas omitidas: {clave[:80]})")
                    v[:] = [time.time(), 0, 0]
                if v[1] >= cada:
                    v[2] += 1
                    return
                v[1] += 1
            cuerpo = f"{tipo:<7} {texto}"
            if cuerpo == _ultimo[0]:
                _ultimo[1] += 1
                return
            if _ultimo[1]:
                _escribir(f"{ahora} NOTA    (lo anterior se repitió {_ultimo[1]} veces más)")
            _ultimo[:] = [cuerpo, 0]
            if _f.tell() > MAX_BYTES and tipo not in ("ERROR", "FIN"):
                return
            _escribir(f"{ahora} {cuerpo}".replace("\n", "\n              "))
    except Exception:
        pass


def error(donde: str, exc_info=None):
    anotar("ERROR", f"{donde}\n" + "".join(traceback.format_exception(*(exc_info or sys.exc_info()))))


def _sin_repetir(f, *args):
    _mudo.si = True
    try:
        f(*args)
    finally:
        _mudo.si = False


def fin(motivo: str = "cierre normal"):
    global _terminado
    if _f is not None and not _terminado:
        _terminado = True
        for clave, v in _frenos.items():
            if v[2]:
                anotar("NOTA", f"({v[2]} líneas parecidas omitidas: {clave[:80]})")
        anotar("FIN", motivo)


class _Copia:
    """Lo que la app imprime (stdout/stderr) va también al registro. En las .exe sin consola no había nada."""

    def __init__(self, original, tipo):
        self._o, self._tipo, self._resto = original, tipo, ""

    def write(self, s):
        try:
            if self._o is not None:
                self._o.write(s)
        except Exception:
            pass
        try:
            s = s.decode("utf-8", "replace") if isinstance(s, bytes) else str(s)
            if getattr(_mudo, "si", False):
                return len(s)
            partes = (self._resto + s).split("\n")
            self._resto = partes.pop()[-2000:]
            for linea in partes:
                linea = linea.split("\r")[-1].strip()
                if linea:
                    progreso = re.search(r"\d+%\|| it/s|s/it", linea)
                    anotar(self._tipo, linea, clave="progreso" if progreso else self._tipo, cada=5 if progreso else 300)
        except Exception:
            pass
        return len(s)

    def flush(self):
        try:
            if self._o is not None:
                self._o.flush()
        except Exception:
            pass

    def isatty(self):
        return False

    @property
    def encoding(self):
        return getattr(self._o, "encoding", None) or "utf-8"

    def __getattr__(self, nombre):
        if self._o is None:
            raise AttributeError(nombre)
        return getattr(self._o, nombre)


class _Manejador(logging.Handler):
    def emit(self, r):
        try:
            anotar("ERROR" if r.levelno >= logging.ERROR else "AVISO", f"[{r.name}] {self.format(r)}", clave="log:" + r.name)
        except Exception:
            pass


def _vigilar_procesos():
    """Qué programas lanza la app (ffmpeg, la IA…) y cuáles terminan mal."""
    Popen = subprocess.Popen
    init0, wait0, poll0 = Popen.__init__, Popen.wait, Popen.poll

    def nombre(p):
        a = getattr(p, "args", "")
        return Path(str(a[0] if isinstance(a, (list, tuple)) else a).strip('"')).name[:60]

    def fin_de(p, codigo):
        if codigo not in (None, 0) and not getattr(p, "_nexo_fin", False):
            p._nexo_fin = True
            anotar("PROCESO", f"{nombre(p)} (pid {p.pid}) terminó con código {codigo}", clave="mal:" + nombre(p))

    def __init__(self, *args, **kw):
        try:
            init0(self, *args, **kw)
        except Exception as e:
            anotar("ERROR", f"No se pudo lanzar {args[0] if args else kw.get('args')}: {e}")
            raise
        try:
            a = self.args
            linea = subprocess.list2cmdline([str(x) for x in a]) if isinstance(a, (list, tuple)) else str(a)
            anotar("PROCESO", f"lanza (pid {self.pid}): {linea[:900]}", clave="lanza:" + nombre(self), cada=15)
        except Exception:
            pass

    def wait(self, *a, **kw):
        r = wait0(self, *a, **kw)
        fin_de(self, r)
        return r

    def poll(self):
        r = poll0(self)
        fin_de(self, r)
        return r

    Popen.__init__, Popen.wait, Popen.poll = __init__, wait, poll


def _fecha(ruta):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(ruta)))
    except OSError:
        return "?"


def iniciar(app: str, version: str = ""):
    """Se llama una vez, lo antes posible en el arranque de cada app."""
    global _f, RUTA
    if _f is not None:
        return
    try:
        d = carpeta_logs() / app
        d.mkdir(parents=True, exist_ok=True)
        for viejo in sorted(d.glob("*.log"))[:-(MAX_ARCHIVOS - 1)]:
            try:
                viejo.unlink()
            except OSError:
                pass
        ruta = d / f"{time.strftime('%Y-%m-%d_%H-%M-%S')}_{os.getpid()}.log"
        _f = open(ruta, "a", encoding="utf-8", errors="replace")
        RUTA = str(ruta)
        exe = sys.executable if getattr(sys, "frozen", False) else (sys.argv[0] or __file__)
        anotar("INICIO", f"{app} {version} · {time.strftime('%Y-%m-%d')} · pid {os.getpid()} (padre {os.getppid()}) · "
                         f"Windows {platform.version()} · Python {platform.python_version()}\n{exe} (del {_fecha(exe)})\nargumentos: {sys.argv[1:]}")
        try:
            faulthandler.enable(file=_f, all_threads=True)        # caídas nativas (DLL, GPU…)
        except Exception:
            pass

        previo, previo_hilo, previo_raro = sys.excepthook, threading.excepthook, sys.unraisablehook

        def gancho(t, v, tb):
            error("Error sin capturar", (t, v, tb))
            _sin_repetir(previo, t, v, tb)

        def gancho_hilo(a):
            if a.exc_type is not SystemExit:
                error(f"Error en el hilo {getattr(a.thread, 'name', '?')}", (a.exc_type, a.exc_value, a.exc_traceback))
            _sin_repetir(previo_hilo, a)

        def gancho_raro(a):
            anotar("AVISO", f"Error al limpiar: {a.exc_type.__name__}: {a.exc_value}", clave="raro")
            previo_raro(a)

        sys.excepthook, threading.excepthook, sys.unraisablehook = gancho, gancho_hilo, gancho_raro
        sys.stdout = _Copia(sys.stdout, "SALIDA")
        sys.stderr = _Copia(sys.stderr, "CONSOLA")
        raiz = logging.getLogger()
        raiz.addHandler(_Manejador(level=logging.WARNING))
        _vigilar_procesos()
        atexit.register(fin)
        salir0 = os._exit

        def salir(codigo):
            fin("cierre normal" if codigo == 0 else f"salida con código {codigo}")
            salir0(codigo)

        os._exit = salir
    except Exception:
        pass


# --------------------------------------------------------------------------------------------------- tkinter
def vigilar_tk():
    """Clics en botones, ventanas de aviso y errores que tkinter normalmente se traga."""
    try:
        import tkinter as tk
        from tkinter import messagebox

        def clic(e):
            try:
                w, texto = e.widget, ""
                for _ in range(5):
                    if w is None or isinstance(w, str):
                        break
                    try:
                        texto = str(w.cget("text")).strip()
                    except Exception:
                        texto = ""
                    if texto:
                        break
                    w = w.master
                clase = type(w if texto else e.widget).__name__
                if texto:
                    estado = ""
                    if "Check" in clase or "Switch" in clase:
                        estado = f" [antes del clic: {w.get()}]" if hasattr(w, "get") else ""
                    anotar("CLIC", f"«{texto[:80]}» ({clase}){estado}")
            except Exception:
                pass

        init0 = tk.Tk.__init__

        def __init__(self, *a, **kw):
            init0(self, *a, **kw)
            try:
                tk.Misc.bind_all(self, "<ButtonRelease-1>", clic, add="+")
            except Exception:
                pass

        tk.Tk.__init__ = __init__
        informe0 = tk.Tk.report_callback_exception

        def informe(self, t, v, tb):
            error("Error al pulsar algo en la ventana", (t, v, tb))
            _sin_repetir(informe0, self, t, v, tb)

        tk.Tk.report_callback_exception = informe

        def envolver(nombre):
            f0 = getattr(messagebox, nombre)

            def f(title=None, message=None, **kw):
                anotar("AVISO", f"cuadro «{title}»: {message}")
                r = f0(title, message, **kw)
                if nombre.startswith("ask"):
                    anotar("CLIC", f"respuesta al cuadro «{title}»: {r}")
                return r

            setattr(messagebox, nombre, f)

        for n in ("showinfo", "showwarning", "showerror", "askyesno", "askokcancel", "askquestion",
                  "askretrycancel", "askyesnocancel"):
            envolver(n)
    except Exception:
        error("vigilar_tk")


# --------------------------------------------------------------------------------------------------- Qt
def vigilar_qt(app):
    """Clics, listas elegidas, ventanas de aviso y avisos internos de Qt (PySide6)."""
    try:
        from PySide6.QtCore import QEvent, QObject, QtMsgType, qInstallMessageHandler
        from PySide6.QtWidgets import QAbstractButton, QComboBox, QDialog, QMessageBox

        class Filtro(QObject):
            def eventFilter(self, obj, ev):
                try:
                    t = ev.type()
                    if t == QEvent.MouseButtonRelease and isinstance(obj, QAbstractButton) and obj.isEnabled():
                        marca = f" [antes del clic: {'marcado' if obj.isChecked() else 'sin marcar'}]" if obj.isCheckable() else ""
                        anotar("CLIC", f"«{obj.text()[:80]}»{marca}")
                    elif t == QEvent.Show and isinstance(obj, QMessageBox):
                        anotar("AVISO", f"cuadro «{obj.windowTitle()}»: {obj.text()} {obj.informativeText()}")
                    elif t == QEvent.Show and isinstance(obj, QDialog):
                        anotar("VENTANA", f"se abre «{obj.windowTitle() or type(obj).__name__}»")
                    elif t == QEvent.Polish and isinstance(obj, QComboBox) and not obj.property("nexo"):
                        obj.setProperty("nexo", True)
                        obj.activated.connect(lambda i, c=obj: anotar("ELIGE", f"«{c.itemText(i)[:80]}» en una lista"))
                except Exception:
                    pass
                return False

        app._nexo_filtro = Filtro(app)
        app.installEventFilter(app._nexo_filtro)

        def mensaje(tipo, _ctx, texto):
            if tipo != QtMsgType.QtDebugMsg:
                anotar("ERROR" if tipo in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg) else "AVISO",
                       f"[Qt] {texto}", clave="qt")

        qInstallMessageHandler(mensaje)
    except Exception:
        error("vigilar_qt")


# --------------------------------------------------------------------------------------------------- pywebview
_JS = r"""(function(){if(!window.__nexoQ){var q=window.__nexoQ=[];var p=function(c,m){if(q.length<300)q.push([c,String(m).slice(0,900)])};
addEventListener('error',function(e){p('ERROR',(e.message||'error')+' @ '+(e.filename||'').split('/').pop()+':'+e.lineno)},true);
addEventListener('unhandledrejection',function(e){p('ERROR','promesa sin atender: '+(e.reason&&e.reason.stack||e.reason))});
['error','warn'].forEach(function(n){var o=console[n];console[n]=function(){var a=[].slice.call(arguments);
p(n=='error'?'ERROR':'AVISO','consola: '+a.map(function(x){try{return x&&x.stack||(typeof x=='object'?JSON.stringify(x):x)}catch(_){return x}}).join(' '));o.apply(console,a)}});
addEventListener('click',function(e){var t=e.target.closest&&(e.target.closest('button,a,[role=button],select,label,input')||e.target.closest('[onclick],li,div'));if(!t)return;
if(t.tagName=='SELECT'||(t.tagName=='INPUT'&&!/button|submit|checkbox|radio/.test(t.type)))return;
var s=String((t.innerText||t.value||t.title||t.id||'')).trim().replace(/\s+/g,' ').slice(0,80);if(t.type=='checkbox'||t.type=='radio')s=(t.id||t.name||s)+' ['+(t.checked?'marcado':'sin marcar')+']';
if(s)p('CLIC','«'+s+'»')},true);
addEventListener('change',function(e){var t=e.target;if(t.tagName=='SELECT')p('ELIGE',(t.id||t.name||'lista')+' = '+((t.selectedOptions[0]||{}).text||''))},true);
var al=window.alert;window.alert=function(m){p('AVISO','cuadro: '+m);return al.apply(window,arguments)};}
return JSON.stringify(window.__nexoQ.splice(0))})()"""


def _leer_pagina(ventana):
    try:
        ventana.events.loaded.wait(120)
        fallos = 0
        while fallos < 5:
            try:
                r = ventana.evaluate_js(_JS)
                for tipo, msg in json.loads(r or "[]"):
                    anotar(tipo, msg, clave="pagina:" + tipo, cada=120)
                fallos = 0
            except Exception:
                fallos += 1
            time.sleep(1.5)
    except Exception:
        pass


def _envolver_api(api):
    """Anota cada orden que la interfaz le pide al programa, y los errores que devuelve."""
    vistos: dict = {}
    for nombre in dir(api):
        if nombre.startswith("_"):
            continue
        f = getattr(api, nombre, None)
        if not inspect.ismethod(f):
            continue

        def crear(f, nombre):
            def envuelta(_self, *a, **kw):
                args = ", ".join(repr(x)[:160] for x in a)
                if time.time() - vistos.get((nombre, args), 0) > 30:        # las consultas repetidas, solo una vez
                    vistos[(nombre, args)] = time.time()
                    anotar("ORDEN", f"{nombre}({args[:500]})", clave="orden:" + nombre, cada=40)
                try:
                    r = f(*a, **kw)
                except Exception:
                    error(f"Falló la orden {nombre}")
                    raise
                if isinstance(r, dict) and r.get("error"):
                    anotar("ERROR", f"{nombre} devolvió: {r['error']}", clave="resp:" + nombre)
                return r

            envuelta.__name__ = nombre
            envuelta.__signature__ = inspect.signature(f.__func__)
            return types.MethodType(envuelta, api)

        try:
            setattr(api, nombre, crear(f, nombre))
        except Exception:
            pass


def vigilar_webview():
    """Se llama antes de webview.create_window."""
    try:
        import webview
        crear0 = webview.create_window

        def create_window(title, *a, **kw):
            api = kw.get("js_api")
            if api is not None:
                _envolver_api(api)
            ventana = crear0(title, *a, **kw)
            try:
                anotar("VENTANA", f"se abre «{title}»")
                ventana.events.closed += lambda: anotar("VENTANA", f"se cierra «{title}»")
                dialogo0 = ventana.create_file_dialog

                def create_file_dialog(*da, **dk):
                    r = dialogo0(*da, **dk)
                    anotar("ELIGE", f"en el cuadro de archivos: {str(r)[:600]}")
                    return r

                ventana.create_file_dialog = create_file_dialog
                threading.Thread(target=_leer_pagina, args=(ventana,), daemon=True, name="registro").start()
            except Exception:
                error("vigilar_webview")
            return ventana

        webview.create_window = create_window
    except Exception:
        error("vigilar_webview")

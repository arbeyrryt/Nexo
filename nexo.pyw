"""NEXO: 4 apps para creadores en un solo programa.

Cada app se abre EXACTAMENTE como antes (el mismo .exe / el mismo arranque que usabas desde el escritorio) y su
ventana se acomoda dentro de Nexo, en una pestaña. Nexo no modifica nada de las apps: solo coloca sus ventanas.
Al cerrar Nexo, cada app se cierra de forma normal (como si pulsaras su X); si alguna no quiere cerrarse
(por ejemplo, porque te pregunta si guardar), se queda abierta como ventana normal.
"""
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from ctypes import wintypes as W
from pathlib import Path

CONGELADA = getattr(sys, "frozen", False)
AQUI = Path(sys.executable if CONGELADA else __file__).resolve().parent
sys.path += [str(AQUI / "comun"), str(AQUI / "apps" / "encuadre")]
import nexo_rutas
import nexo_descargas
import webview
DATOS = AQUI / "datos"
DATOS.mkdir(exist_ok=True)
REGISTRO = DATOS / "registro.txt"
try:   # registro detallado de cada sesión en datos\logs\nexo (nexo_registro)
    import nexo_registro
    nexo_registro.iniciar("nexo")
except Exception:
    nexo_registro = None
try:   # estado común (apps que estaban abiertas, por si Nexo se cierra de golpe: se va la luz, se apaga la compu...)
    import nexo_estado
except Exception:
    nexo_estado = None
try:   # paneles de solo lectura: «Avisos y errores» y «Espacio»
    import nexo_panel
except Exception:
    nexo_panel = None
INCRUSTADAS = DATOS / "incrustadas.json"   # por si Nexo se cerrara de golpe: para devolver las ventanas a la normalidad

try:
    if REGISTRO.exists() and REGISTRO.stat().st_size > 1_000_000:
        REGISTRO.unlink()
except OSError:
    pass


def log(*a):
    if nexo_registro:
        nexo_registro.anotar("NEXO", " ".join(str(x) for x in a))
    try:
        with open(REGISTRO, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a) + "\n")
    except OSError:
        pass


# Nexo trabaja en pixeles reales de la pantalla (necesario para colocar las ventanas de las apps al milimetro)
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    pass
try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Nexo.Apps")
except Exception:
    pass

# ----------------------------------------------------------------------------------------------- las 4 apps
def _p(app, nombre):
    return str(AQUI / "apps" / app / (nombre + ".exe"))


APPS = [
    dict(id="chispa", nombre="Chispa", desc="Clips automáticos con IA a partir de tus grabaciones", color="#ff8a1f",
         exe=_p("chispa", "Chispa"), bandeja=True),
    dict(id="selector", nombre="Encuadre", desc="Elige y genera miniaturas, títulos y descripciones",
         color="#ff5c8a", exe=_p("encuadre", "Encuadre")),
    dict(id="crisalida", nombre="Crisálida", desc="Cambia el formato de tus videos", color="#2ec5ff",
         exe=_p("crisalida", "Crisalida")),
    dict(id="grabadora", nombre="Grabadora", desc="Graba el audio de tu PC (música, videos, juegos…)", color="#ff4d5e",
         exe=_p("grabadora", "Grabadora"), titulo="Grabadora"),
]
APP = {a["id"]: a for a in APPS}

# ----------------------------------------------------------------------------------------------- Win32
u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
LONG_PTR = ctypes.c_ssize_t
WNDENUMPROC = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
WINEVENTPROC = ctypes.WINFUNCTYPE(None, W.HANDLE, W.DWORD, W.HWND, W.LONG, W.LONG, W.DWORD, W.DWORD)

u32.GetWindowLongPtrW.restype = LONG_PTR
u32.GetWindowLongPtrW.argtypes = [W.HWND, ctypes.c_int]
u32.SetWindowLongPtrW.restype = LONG_PTR
u32.SetWindowLongPtrW.argtypes = [W.HWND, ctypes.c_int, LONG_PTR]
u32.EnumWindows.argtypes = [WNDENUMPROC, W.LPARAM]
u32.GetWindowThreadProcessId.argtypes = [W.HWND, ctypes.POINTER(W.DWORD)]
u32.GetWindowThreadProcessId.restype = W.DWORD
u32.GetWindow.argtypes = [W.HWND, ctypes.c_uint]
u32.GetWindow.restype = W.HWND
u32.GetAncestor.argtypes = [W.HWND, ctypes.c_uint]
u32.GetAncestor.restype = W.HWND
u32.SetWindowPos.argtypes = [W.HWND, W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
u32.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
u32.PostMessageW.argtypes = [W.HWND, ctypes.c_uint, W.WPARAM, W.LPARAM]
u32.SendMessageW.argtypes = [W.HWND, ctypes.c_uint, W.WPARAM, W.LPARAM]
u32.SendMessageW.restype = LONG_PTR
for _f in ("IsWindow", "IsWindowVisible", "IsIconic", "IsZoomed", "SetForegroundWindow", "BringWindowToTop"):
    getattr(u32, _f).argtypes = [W.HWND]
u32.GetWindowTextW.argtypes = [W.HWND, W.LPWSTR, ctypes.c_int]
u32.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, ctypes.c_int]
u32.GetWindowRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
u32.GetClientRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
u32.ClientToScreen.argtypes = [W.HWND, ctypes.POINTER(W.POINT)]
u32.SetWinEventHook.restype = W.HANDLE
u32.SetWinEventHook.argtypes = [W.DWORD, W.DWORD, W.HMODULE, WINEVENTPROC, W.DWORD, W.DWORD, W.DWORD]
u32.LoadImageW.restype = W.HANDLE
u32.LoadImageW.argtypes = [W.HINSTANCE, W.LPCWSTR, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
k32.OpenProcess.restype = W.HANDLE
k32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
k32.CloseHandle.argtypes = [W.HANDLE]
k32.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD)]
k32.CreateToolhelp32Snapshot.restype = W.HANDLE
k32.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
k32.GetProcessTimes.argtypes = [W.HANDLE] + [ctypes.POINTER(W.FILETIME)] * 4

GWL_STYLE, GWL_EXSTYLE, GWLP_HWNDPARENT = -16, -20, -8
WS_POPUP, WS_CHILD, WS_CAPTION, WS_THICKFRAME = 0x80000000, 0x40000000, 0x00C00000, 0x00040000
WS_SYSMENU, WS_MINIMIZEBOX, WS_MAXIMIZEBOX, WS_MAXIMIZE, WS_MINIMIZE = 0x80000, 0x20000, 0x10000, 0x01000000, 0x20000000
WS_EX_TOOLWINDOW, WS_EX_APPWINDOW, WS_EX_DLGMODALFRAME = 0x80, 0x40000, 0x1
WS_EX_WINDOWEDGE, WS_EX_CLIENTEDGE, WS_EX_STATICEDGE, WS_EX_NOACTIVATE = 0x100, 0x200, 0x20000, 0x08000000
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x1, 0x2, 0x4, 0x10, 0x20
SWP_SHOWWINDOW, SWP_NOOWNERZORDER, SWP_ASYNCWINDOWPOS = 0x40, 0x200, 0x4000
SW_HIDE, SW_SHOW, SW_RESTORE, SW_SHOWNA = 0, 5, 9, 8
GW_OWNER, GA_ROOTOWNER = 4, 3
WM_CLOSE, WM_SETICON = 0x10, 0x80
QUITAR_ESTILO = WS_CAPTION | WS_THICKFRAME | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_MAXIMIZE | WS_MINIMIZE
QUITAR_EXT = WS_EX_APPWINDOW | WS_EX_DLGMODALFRAME | WS_EX_WINDOWEDGE | WS_EX_CLIENTEDGE | WS_EX_STATICEDGE


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", W.DWORD), ("cntUsage", W.DWORD), ("th32ProcessID", W.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", W.DWORD), ("cntThreads", W.DWORD),
                ("th32ParentProcessID", W.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", W.DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


k32.Process32FirstW.argtypes = [W.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
k32.Process32NextW.argtypes = [W.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]


def estilo(h):
    return u32.GetWindowLongPtrW(h, GWL_STYLE) & 0xFFFFFFFF


def ext(h):
    return u32.GetWindowLongPtrW(h, GWL_EXSTYLE) & 0xFFFFFFFF


def dueno(h):
    return u32.GetWindow(h, GW_OWNER) or 0


def pid_de(h):
    p = W.DWORD()
    u32.GetWindowThreadProcessId(h, ctypes.byref(p))
    return p.value


def texto(h):
    b = ctypes.create_unicode_buffer(256)
    u32.GetWindowTextW(h, b, 256)
    return b.value


def clase(h):
    b = ctypes.create_unicode_buffer(256)
    u32.GetClassNameW(h, b, 256)
    return b.value


def rect(h):
    r = W.RECT()
    u32.GetWindowRect(h, ctypes.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def ventanas():
    """Todas las ventanas principales del escritorio, en orden (de arriba a abajo)."""
    res = []

    def cb(h, _):
        res.append(h)
        return True
    u32.EnumWindows(WNDENUMPROC(cb), 0)
    return res


def procesos():
    """{pid: (pid_padre, nombre)} de todos los procesos."""
    tabla = {}
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == W.HANDLE(-1).value:
        return tabla
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            tabla[e.th32ProcessID] = (e.th32ParentProcessID, e.szExeFile)
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return tabla


def ruta_proceso(pid):
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return ""
    try:
        b = ctypes.create_unicode_buffer(1024)
        n = W.DWORD(1024)
        return b.value if k32.QueryFullProcessImageNameW(h, 0, b, ctypes.byref(n)) else ""
    finally:
        k32.CloseHandle(h)


_CREADO = {}      # (pid, exe) -> cuándo arrancó el proceso (0 = no se sabe)
_RUTAS = {}       # (pid, exe) -> ruta completa de su .exe


def creado(pid, nombre=""):
    k = (pid, nombre)
    if k not in _CREADO:
        if len(_CREADO) > 4000:
            _CREADO.clear()
        v = 0
        h = k32.OpenProcess(0x1000, False, pid)
        if h:
            try:
                c, e, kk, u = W.FILETIME(), W.FILETIME(), W.FILETIME(), W.FILETIME()
                if k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kk), ctypes.byref(u)):
                    v = (c.dwHighDateTime << 32) | c.dwLowDateTime
            finally:
                k32.CloseHandle(h)
        _CREADO[k] = v
    return _CREADO[k]


def ruta_de(pid, tabla=None):
    k = (pid, (tabla or {}).get(pid, (0, ""))[1])
    if k not in _RUTAS:
        if len(_RUTAS) > 4000:
            _RUTAS.clear()
        _RUTAS[k] = ruta_proceso(pid).lower()
    return _RUTAS[k]


def familia(raices, tabla):
    """Los procesos raiz (los que siguen vivos) y todos sus descendientes.
    Windows reutiliza los números de proceso: un programa que no tiene nada que ver (Discord…) puede «tener de padre»
    un número que ahora es de una app de Nexo. Por eso un hijo solo cuenta si arrancó DESPUÉS que su padre."""
    hijos = {}
    for pid, (padre, _) in tabla.items():
        if pid != padre:
            hijos.setdefault(padre, []).append(pid)
    vistos, pila = set(), [p for p in raices if p in tabla]
    while pila:
        p = pila.pop()
        if p in vistos:
            continue
        vistos.add(p)
        tp = creado(p, tabla[p][1])
        for c in hijos.get(p, []):
            tc = creado(c, tabla[c][1])
            if tp and tc and tc < tp:
                continue          # «hijo» más viejo que su padre: número reutilizado, no es de esta app
            pila.append(c)
    return vistos


def es_de_la_app(s, pid, h_principal, tabla, extra_pids):
    """¿Esta ventana es de la app (un diálogo suyo) o de otro programa que la app abrió (VLC, el navegador,
    Discord…)? Solo las suyas se quedan pegadas a Nexo; las de otros programas son ventanas normales."""
    if pid in extra_pids:
        return True
    r = ruta_de(pid, tabla)
    if not r:
        return False
    principal = ruta_de(pid_de(h_principal), tabla) if h_principal else ""
    if principal and r == principal:
        return True
    for base in (s.app.get("cwd"), str(AQUI)):
        if base and r.startswith(str(base).lower().rstrip("\\") + "\\"):
            return True
    return False


# ----------------------------------------------------------------------------------------------- sesiones
class Sesion:
    def __init__(self, app):
        self.app = app
        self.id = app["id"]
        self.raices = set()          # procesos de la app (para encontrar su ventana)
        self.raices_extra = set()    # procesos aparte que pueden abrir diálogos de la app
        self.hwnd = None
        self.orig = None             # (estilo, estilo extendido) originales de la ventana
        self.estado = "abriendo"     # abriendo · lista · bandeja · error
        self.mensaje = ""
        self.t0 = time.time()
        self.t_incrustada = 0.0
        self.extras = {}             # ventanas secundarias (dialogos) -> estilo original no se toca, solo dueno
        self.extras_ocultas = set()
        self.cerrando = 0.0
        self.sin_ventana_desde = 0.0
        self.esperada = False        # Nexo la mostro y deberia verse
        self.t_mostrada = 0.0


HUB = 0
VENTANA = None                       # ventana de pywebview
SESIONES = {}                        # id -> Sesion (en orden de apertura)
ACTIVA = None                        # id de la pestaña visible (None = inicio)
CANDADO = threading.RLock()
BARRA = {"css": 46, "dpr": 1.0}
SALIENDO = False
PREGUNTANDO = None                   # app escondida mientras se pregunta «¿Cerrar Nexo?» (para devolverla si cancelas)
TRANSICION_MIN = 1.15                # segundos minimos de la animacion de entrada


def guardar_incrustadas():
    try:
        datos = [dict(hwnd=s.hwnd, pid=pid_de(s.hwnd), estilo=s.orig[0], ext=s.orig[1])
                 for s in SESIONES.values() if s.hwnd and s.orig]
        INCRUSTADAS.write_text(json.dumps(datos), encoding="utf-8")
    except Exception:
        pass
    guardar_abiertas()


def guardar_abiertas():
    """Que apps estan abiertas ahora: si Nexo se cierra de golpe, la proxima vez se vuelven a abrir (y cada una recupera su cola)."""
    try:
        if nexo_estado and not SALIENDO:
            nexo_estado.guardar("nexo", "apps_abiertas", [s.id for s in SESIONES.values() if s.estado != "error"])
    except Exception:
        pass


VISTA_CONGELADA = False      # mientras Nexo se cierra no se cambia la «última vista» guardada


def guardar_vista(v):
    """Recuerda la última pestaña/app que estabas viendo («inicio», «avisos», «espacio» o el id de una app)."""
    try:
        if nexo_estado and not SALIENDO and not VISTA_CONGELADA:
            nexo_estado.guardar("nexo", "ultima_vista", v or "inicio")
    except Exception:
        pass


def vista_guardada():
    try:
        return (nexo_estado.cargar("nexo", "ultima_vista", "inicio") if nexo_estado else "inicio") or "inicio"
    except Exception:
        return "inicio"


def restaurar_vista(v):
    """Al arrancar, vuelve a la app que estabas viendo (los paneles Avisos/Espacio los muestra la interfaz)."""
    try:
        if not nexo_estado or os.environ.get("NEXO_PRUEBAS") == "1":
            return
        if v in ("avisos", "espacio"):
            if ACTIVA:                      # se reabrieron apps tras un cierre de golpe: aun asi vuelves al panel
                inicio()
            guardar_vista(v)
            return
        if v not in APP:
            return
        if v in SESIONES:
            if ACTIVA != v:
                mostrar(v, 260)
            return
        log("vuelvo a abrir la última app que tenías:", v)
        abrir(v)
    except Exception:
        log("no pude restaurar la última vista:", traceback.format_exc())


def arranque_apps():
    v = vista_guardada()      # antes de reabrir nada (reabrir cambia la «ultima vista»)
    reabrir_apps()
    restaurar_vista(v)


def reabrir_apps():
    """Si la vez anterior Nexo no se cerro de forma ordenada, vuelve a abrir las apps que estaban abiertas."""
    try:
        if not nexo_estado:
            return
        antes = nexo_estado.cargar("nexo", "apps_abiertas", []) or []
        nexo_estado.borrar("nexo", "apps_abiertas")
        ids = [i for i in antes if i in APP and i not in SESIONES]
        if not ids:
            return
        log("Nexo se cerro de golpe la vez anterior: vuelvo a abrir", ", ".join(ids))
        time.sleep(1.5)
        for i in ids:
            abrir(i)
            time.sleep(3)
    except Exception:
        log("no pude reabrir las apps:", traceback.format_exc())


def recuperar_huerfanas():
    """Si Nexo se cerro de golpe la ultima vez, devuelve esas ventanas a la normalidad."""
    try:
        datos = json.loads(INCRUSTADAS.read_text(encoding="utf-8"))
    except Exception:
        return
    for d in datos:
        h = d.get("hwnd")
        if h and u32.IsWindow(h) and pid_de(h) == d.get("pid"):
            log("recuperando ventana huerfana", h, texto(h))
            u32.SetWindowLongPtrW(h, GWLP_HWNDPARENT, 0)
            u32.SetWindowLongPtrW(h, GWL_STYLE, d["estilo"])
            u32.SetWindowLongPtrW(h, GWL_EXSTYLE, d["ext"])
            u32.SetWindowPos(h, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED)
            u32.ShowWindow(h, SW_SHOW)
    try:
        INCRUSTADAS.unlink()
    except OSError:
        pass


def area():
    """Rectangulo (pantalla, pixeles reales) donde van las apps: todo Nexo menos la barra de pestañas."""
    r = W.RECT()
    u32.GetClientRect(HUB, ctypes.byref(r))
    p = W.POINT(0, 0)
    u32.ClientToScreen(HUB, ctypes.byref(p))
    arriba = int(round(BARRA["css"] * BARRA["dpr"]))
    return p.x, p.y + arriba, max(200, r.right), max(150, r.bottom - arriba)


def es_candidata(h, permitir_oculta=False):
    if not u32.IsWindow(h):
        return False
    if not permitir_oculta and not u32.IsWindowVisible(h):
        return False
    if ext(h) & WS_EX_TOOLWINDOW or estilo(h) & WS_CHILD:
        return False
    d = dueno(h)
    if d and d != HUB:
        return False
    if clase(h) in ("ConsoleWindowClass", "IME", "MSCTFIME UI", "tooltips_class32", "PseudoConsoleWindow"):
        return False
    _, _, w, hh = rect(h)
    return w >= 360 and hh >= 260


def buscar_principal(s, tabla, lista=None, permitir_oculta=False):
    pids = familia(s.raices, tabla)
    if not pids:
        return None
    mejor, area_mejor = None, 0
    for h in (lista or ventanas()):
        if pid_de(h) in pids and es_candidata(h, permitir_oculta):
            if permitir_oculta and not texto(h):
                continue
            _, _, w, hh = rect(h)
            if w * hh > area_mejor:
                mejor, area_mejor = h, w * hh
    return mejor


def incrustar(s, h):
    """Quita el marco a la ventana de la app y la pone (oculta) encima del area de Nexo."""
    if u32.IsIconic(h) or u32.IsZoomed(h):
        u32.ShowWindow(h, SW_RESTORE)
    st, ex = estilo(h), ext(h)
    if s.hwnd != h or s.orig is None:
        s.orig = (st, ex)
    s.hwnd = h
    u32.ShowWindow(h, SW_HIDE)
    u32.SetWindowLongPtrW(h, GWL_STYLE, (st & ~QUITAR_ESTILO) | WS_POPUP)
    u32.SetWindowLongPtrW(h, GWL_EXSTYLE, ex & ~QUITAR_EXT)
    u32.SetWindowLongPtrW(h, GWLP_HWNDPARENT, HUB)
    x, y, w, hh = area()
    u32.SetWindowPos(h, 0, x, y, w, hh, SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
    s.t_incrustada = time.time()
    guardar_incrustadas()
    log("incrustada", s.id, h, repr(texto(h)), clase(h))


def ajustar_estilo(h):
    """Algunas apps vuelven a poner su marco (al restaurarse, etc.): se lo volvemos a quitar."""
    st, ex = estilo(h), ext(h)
    cambio = False
    if st & QUITAR_ESTILO or not st & WS_POPUP:
        u32.SetWindowLongPtrW(h, GWL_STYLE, (st & ~QUITAR_ESTILO) | WS_POPUP)
        cambio = True
    if ex & QUITAR_EXT:
        u32.SetWindowLongPtrW(h, GWL_EXSTYLE, ex & ~QUITAR_EXT)
        cambio = True
    if dueno(h) != HUB:
        u32.SetWindowLongPtrW(h, GWLP_HWNDPARENT, HUB)
        cambio = True
    return cambio


def colocar(s, forzar_marco=False):
    if not s.hwnd or not HUB or u32.IsIconic(HUB):
        return
    x, y, w, hh = area()
    if (x, y, w, hh) != rect(s.hwnd) or forzar_marco:
        u32.SetWindowPos(s.hwnd, 0, x, y, w, hh,
                         SWP_NOZORDER | SWP_NOACTIVATE | (SWP_FRAMECHANGED if forzar_marco else 0))


def mostrar_ventana(s, enfocar=True):
    h = s.hwnd
    if not h:
        return
    ajustar_estilo(h)
    colocar(s, True)
    s.esperada, s.t_mostrada = True, time.time()
    u32.ShowWindow(h, SW_SHOW)
    for e in list(s.extras_ocultas):
        if u32.IsWindow(e):
            u32.ShowWindow(e, SW_SHOWNA)
    s.extras_ocultas.clear()
    if enfocar:
        u32.SetForegroundWindow(h)
    threading.Thread(target=empujon, args=(s, h), daemon=True).start()


def empujon(s, h):
    """Las apps web (WebView2) que arrancaron ocultas a veces no se redibujan hasta cambiar de tamaño:
    las 'empujamos' 1 pixel y las devolvemos a su sitio."""
    for espera in (0.15, 0.8):
        time.sleep(espera)
        with CANDADO:
            if ACTIVA != s.id or s.hwnd != h or not u32.IsWindowVisible(h):
                return
            x, y, w, hh = area()
            u32.SetWindowPos(h, 0, x, y, w - 1, hh, SWP_NOZORDER | SWP_NOACTIVATE)
            u32.SetWindowPos(h, 0, x, y, w, hh, SWP_NOZORDER | SWP_NOACTIVATE)


def ocultar_ventana(s):
    s.esperada = False
    if s.hwnd and u32.IsWindow(s.hwnd):
        u32.ShowWindow(s.hwnd, SW_HIDE)
    for e in list(s.extras):
        if u32.IsWindow(e) and u32.IsWindowVisible(e):
            u32.ShowWindow(e, SW_HIDE)
            s.extras_ocultas.add(e)


def liberar(s, mostrar=True):
    """Devuelve la ventana de la app a como estaba (con su marco, ventana normal e independiente)."""
    h = s.hwnd
    if not h or not u32.IsWindow(h) or not s.orig:
        return
    visible = mostrar and (u32.IsWindowVisible(h) or s.estado != "bandeja")
    u32.SetWindowLongPtrW(h, GWLP_HWNDPARENT, 0)
    u32.SetWindowLongPtrW(h, GWL_STYLE, s.orig[0] & ~(WS_MAXIMIZE | WS_MINIMIZE))
    u32.SetWindowLongPtrW(h, GWL_EXSTYLE, s.orig[1])
    x, y, w, hh = area()
    u32.SetWindowPos(h, 0, x + 40, y + 40, max(900, w - 80), max(600, hh - 80), SWP_NOZORDER | SWP_FRAMECHANGED)
    for e in list(s.extras):
        if u32.IsWindow(e):
            u32.SetWindowLongPtrW(e, GWLP_HWNDPARENT, 0)
    if visible:
        u32.ShowWindow(h, SW_SHOW)
        for e in s.extras_ocultas:
            if u32.IsWindow(e):
                u32.ShowWindow(e, SW_SHOWNA)
    log("liberada", s.id, h)


# ----------------------------------------------------------------------------------------------- por qué se cierra algo
VIGILADOS = {}        # pid -> (identificador, nombre, app, es_principal)
COLGADAS = set()      # ventanas que ahora mismo no responden
CODIGOS = {0: "cierre normal", 1: "salió con error (o la cerraron a la fuerza)", 0xC0000005: "caída: acceso a memoria no válido",
           0xC0000409: "caída: fallo interno grave (aborto)", 0xC000013A: "la interrumpieron", 0xC0000374: "caída: memoria dañada",
           0xC00000FD: "caída: desbordamiento de pila", 0xC0000017: "sin memoria", 0xC000012D: "sin memoria (límite de Windows)",
           0xC0000135: "falta una DLL", 0x40010004: "cerrada por el sistema (apagado o depurador)", 0xE0434352: "caída de .NET",
           0xE06D7363: "caída: excepción de C++"}
k32.GetExitCodeProcess.argtypes = [W.HANDLE, ctypes.POINTER(W.DWORD)]
k32.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
u32.IsHungAppWindow.argtypes = [W.HWND]


def revisar_procesos(tabla):
    """Recuerda los procesos de cada app y anota con qué código terminó cada uno."""
    with CANDADO:
        for s in SESIONES.values():
            principales = set(s.raices) | ({pid_de(s.hwnd)} if s.hwnd else set())
            for pid in familia(s.raices, tabla) | principales:
                if pid in VIGILADOS:
                    if pid in principales and not VIGILADOS[pid][3]:
                        VIGILADOS[pid] = VIGILADOS[pid][:3] + (True,)
                    continue
                h = k32.OpenProcess(0x1000 | 0x100000, False, pid)
                if h:
                    VIGILADOS[pid] = (h, tabla.get(pid, (0, "?"))[1], s.id, pid in principales)
            if s.hwnd:
                colgada = bool(u32.IsHungAppWindow(s.hwnd))
                if colgada != (s.id in COLGADAS):
                    (COLGADAS.add if colgada else COLGADAS.discard)(s.id)
                    log(s.id, "DEJÓ DE RESPONDER" if colgada else "volvió a responder")
    for pid, (h, nombre, app_id, principal) in list(VIGILADOS.items()):
        if k32.WaitForSingleObject(h, 0) != 0:
            continue
        c = W.DWORD()
        k32.GetExitCodeProcess(h, ctypes.byref(c))
        k32.CloseHandle(h)
        del VIGILADOS[pid]
        if principal or 0xC0000000 <= c.value < 0xD0000000 or (c.value in CODIGOS and c.value > 1):
            log("%s: %s (pid %d) terminó con código 0x%X — %s" % (app_id, nombre, pid, c.value,
                CODIGOS.get(c.value, "caída" if c.value >= 0xC0000000 else "ver el registro de la app")))


# ----------------------------------------------------------------------------------------------- avisos a la interfaz
def estado_ui():
    with CANDADO:
        return dict(activa=ACTIVA, sesiones=[dict(id=s.id, estado=s.estado, mensaje=s.mensaje)
                                              for s in SESIONES.values()])


def avisar_ui():
    if VENTANA is None or SALIENDO:
        return
    try:
        VENTANA.evaluate_js("window.nexo && nexo.actualizar(%s)" % json.dumps(estado_ui()))
    except Exception:
        pass


# ----------------------------------------------------------------------------------------------- abrir apps
def ya_abierta(app):
    """Si la app ya estaba abierta fuera de Nexo, la adoptamos en vez de abrir otra copia."""
    tabla = procesos()
    if app.get("exe"):
        objetivo = os.path.normcase(os.path.abspath(app["exe"]))
        nombre = os.path.basename(app["exe"]).lower()
        pids = [pid for pid, (_, n) in tabla.items() if n.lower() == nombre
                and os.path.normcase(ruta_proceso(pid)) == objetivo]
        # quedarnos con los de mas arriba (el padre de una app de un solo archivo, p. ej. el Selector)
        return {p for p in pids if tabla[p][0] not in pids}
    if app.get("titulo"):
        for h in ventanas():
            if texto(h) == app["titulo"] and es_candidata(h, True) and dueno(h) != HUB:
                return {pid_de(h)}
    return set()


def lanzar(s):
    app = s.app
    try:
        if not next(c for c in nexo_descargas.estado()["items"] if c["id"] == "basico")["listo"]:
            raise RuntimeError("Falta FFmpeg: pulsa «Componentes» arriba a la derecha y descarga lo que falta.")
        previos = ya_abierta(app)
        if previos:
            s.raices |= previos
            log("adoptando", s.id, previos)
            return
        cmd = app.get("cmd") or [app["exe"]]
        if not os.path.exists(cmd[0]):
            raise FileNotFoundError("No encuentro %s" % cmd[0])
        cwd = app.get("cwd") or os.path.dirname(cmd[0])
        p = subprocess.Popen(cmd, cwd=cwd)
        s.raices.add(p.pid)
        log("lanzada", s.id, p.pid, cmd)
    except Exception as e:
        s.estado, s.mensaje = "error", str(e)
        log("error al abrir", s.id, traceback.format_exc())
        avisar_ui()


def vigilar_apertura(s):
    """Mientras dura la animacion de entrada buscamos la ventana muy seguido para que no 'salte' fuera de Nexo."""
    while not SALIENDO and s.estado == "abriendo" and SESIONES.get(s.id) is s:
        with CANDADO:
            tabla = procesos()
            if s.hwnd is None:
                h = buscar_principal(s, tabla)
                if h:
                    incrustar(s, h)
            elif not u32.IsWindow(s.hwnd):
                s.hwnd, s.orig = None, None
            elif u32.IsWindowVisible(s.hwnd) and time.time() - s.t0 < TRANSICION_MIN:
                u32.ShowWindow(s.hwnd, SW_HIDE)     # la app se mostro sola antes de tiempo
            if s.hwnd and time.time() - s.t0 >= TRANSICION_MIN and time.time() - s.t_incrustada > 0.25:
                s.estado = "lista"
                if ACTIVA == s.id:
                    mostrar_ventana(s)
                else:
                    ocultar_ventana(s)
                avisar_ui()
                return
            if not familia(s.raices, tabla) and time.time() - s.t0 > 3:
                s.estado, s.mensaje = "error", "La app se cerró al arrancar."
                log(s.id, "se cerró al arrancar")
                avisar_ui()
                return
            if time.time() - s.t0 > 25 and not s.mensaje:
                s.mensaje = "Sigue abriendo… las apps con IA pueden tardar un poco."
                avisar_ui()
        time.sleep(0.03)


def abrir(app_id):
    global ACTIVA
    log("abrir", app_id)
    with CANDADO:
        if app_id in SESIONES and SESIONES[app_id].estado != "error":
            return mostrar(app_id, 0)
        SESIONES.pop(app_id, None)
        if ACTIVA and ACTIVA in SESIONES:
            ocultar_ventana(SESIONES[ACTIVA])
        s = Sesion(APP[app_id])
        SESIONES[app_id] = s
        ACTIVA = app_id
    avisar_ui()
    guardar_abiertas()
    guardar_vista(app_id)
    lanzar(s)
    if s.estado == "abriendo":
        threading.Thread(target=vigilar_apertura, args=(s,), daemon=True).start()
    return True


def mostrar(app_id, retardo_ms=260):
    global ACTIVA
    with CANDADO:
        s = SESIONES.get(app_id)
        if not s:
            return False
        if ACTIVA != app_id:
            log("pestaña", app_id)
        if ACTIVA and ACTIVA != app_id and ACTIVA in SESIONES:
            ocultar_ventana(SESIONES[ACTIVA])
        ACTIVA = app_id
    avisar_ui()
    guardar_vista(app_id)
    if retardo_ms:
        time.sleep(retardo_ms / 1000)
    with CANDADO:
        if ACTIVA == app_id and s.estado == "lista":
            mostrar_ventana(s)
    return True


def inicio():
    global ACTIVA
    with CANDADO:
        if ACTIVA and ACTIVA in SESIONES:
            ocultar_ventana(SESIONES[ACTIVA])
        ACTIVA = None
    avisar_ui()
    guardar_vista("inicio")
    return True


def cerrar(app_id):
    """Cierra la app como si pulsaras su X (ella decide si pregunta algo antes)."""
    global ACTIVA
    with CANDADO:
        s = SESIONES.get(app_id)
        if not s:
            return False
        if s.estado in ("error", "abriendo") and not s.hwnd:
            SESIONES.pop(app_id, None)
            if ACTIVA == app_id:
                ACTIVA = None
                guardar_vista("inicio")
            avisar_ui()
            return True
        if s.hwnd and u32.IsWindow(s.hwnd):
            if ACTIVA != app_id:                 # que se vea por si pregunta algo (guardar, etc.)
                mostrar(app_id, 0)
            s.cerrando = time.time()
            log("pediste cerrar", app_id)
            u32.PostMessageW(s.hwnd, WM_CLOSE, 0, 0)
    return True


def quitar_sesion(s, motivo):
    global ACTIVA
    SESIONES.pop(s.id, None)
    if ACTIVA == s.id:
        ACTIVA = None
        guardar_vista("inicio")
    guardar_incrustadas()
    log("pestaña cerrada", s.id, motivo)


# ----------------------------------------------------------------------------------------------- vigilancia continua
def vigilar():
    while not SALIENDO:
        try:
            cambio = False
            revisar_procesos(procesos())
            with CANDADO:
                if HUB and SESIONES:
                    tabla = procesos()
                    lista = ventanas()
                    hub_min = u32.IsIconic(HUB)
                    for s in list(SESIONES.values()):
                        if s.estado in ("abriendo", "error"):
                            continue
                        vivos = familia(s.raices, tabla)
                        h = s.hwnd
                        if h and not u32.IsWindow(h):
                            s.hwnd = h = None
                            s.orig = None
                        if h is None:
                            nueva = buscar_principal(s, tabla, lista)
                            if nueva:
                                incrustar(s, nueva)
                                if s.estado == "bandeja":
                                    s.estado = "lista"
                                if ACTIVA == s.id:
                                    mostrar_ventana(s, enfocar=False)
                                cambio = True
                                continue
                            if s.cerrando or not vivos:
                                quitar_sesion(s, "la app se cerró")
                                cambio = True
                                continue
                            if not s.sin_ventana_desde:
                                s.sin_ventana_desde = time.time()
                            elif time.time() - s.sin_ventana_desde > 4 and s.estado != "bandeja":
                                s.estado = "bandeja"        # sigue viva pero sin ventana (bandeja, segundo plano)
                                cambio = True
                            continue
                        s.sin_ventana_desde = 0.0
                        if s.cerrando and time.time() - s.cerrando > 2:
                            s.cerrando = 0.0
                        if hub_min:
                            continue
                        visible = u32.IsWindowVisible(h)
                        if s.estado == "bandeja":
                            if visible:                       # la app volvio a mostrarse sola (p. ej. desde la bandeja)
                                s.estado = "lista"
                                if ACTIVA and ACTIVA != s.id and ACTIVA in SESIONES:
                                    ocultar_ventana(SESIONES[ACTIVA])
                                globals()["ACTIVA"] = s.id
                                mostrar_ventana(s)
                                cambio = True
                            continue
                        if ACTIVA == s.id:
                            if not visible:
                                if not s.esperada:
                                    continue                       # Nexo esta a punto de mostrarla
                                if time.time() - max(s.t_incrustada, s.t_mostrada) < 4:
                                    u32.ShowWindow(h, SW_SHOWNA)    # parpadeos normales al arrancar
                                else:
                                    s.estado = "bandeja"           # la app se escondio sola (sigue trabajando)
                                    cambio = True
                                continue
                            if ajustar_estilo(h):
                                colocar(s, True)
                            else:
                                colocar(s)
                        elif visible:
                            u32.ShowWindow(h, SW_HIDE)              # no es su pestaña: que no se vea
                        # dialogos y ventanas secundarias: que queden por encima de Nexo
                        extra_pids = familia(s.raices_extra, tabla)
                        pids = vivos | extra_pids
                        for v in lista:
                            if v == h or v in s.extras or not u32.IsWindowVisible(v) or pid_de(v) not in pids:
                                continue
                            if ext(v) & WS_EX_TOOLWINDOW and not texto(v):
                                continue
                            if not es_de_la_app(s, pid_de(v), h, tabla, extra_pids):
                                continue                       # otro programa (VLC, Discord…): no se toca
                            raiz = u32.GetAncestor(v, GA_ROOTOWNER) or v
                            if raiz in (h, HUB) or dueno(raiz) in (h, HUB):
                                continue
                            u32.SetWindowLongPtrW(raiz, GWLP_HWNDPARENT, HUB)
                            s.extras[raiz] = True
                            log(s.id, "abrió una ventana:", repr(texto(raiz)))
                        for v in list(s.extras):
                            if not u32.IsWindow(v):
                                s.extras.pop(v, None)
                                s.extras_ocultas.discard(v)
            if cambio:
                avisar_ui()
        except Exception:
            log("vigilar:", traceback.format_exc())
        time.sleep(0.15)


def recolocar_activa():
    """Se llama muchas veces por segundo mientras arrastras Nexo: no espera al candado de la vigilancia (si no, la app
    se queda atrás y se ve «suelta») ni a que la app conteste (SWP_ASYNCWINDOWPOS)."""
    s = SESIONES.get(ACTIVA) if ACTIVA else None
    h = s.hwnd if s else None
    if not (s and s.estado == "lista" and h and u32.IsWindow(h) and u32.IsWindowVisible(h)) or u32.IsIconic(HUB):
        return
    x, y, w, hh = area()
    if (x, y, w, hh) != rect(h):
        u32.SetWindowPos(h, 0, x, y, w, hh, SWP_NOZORDER | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS)


def gancho_movimiento():
    """Cuando Nexo se mueve o cambia de tamaño, la app visible lo sigue al instante."""
    def cb(_hook, evento, h, id_obj, _child, _hilo, _t):
        if h == HUB and id_obj == 0:
            recolocar_activa()
    proc = WINEVENTPROC(cb)
    gancho_movimiento.proc = proc
    u32.SetWinEventHook(0x800B, 0x800B, None, proc, os.getpid(), 0, 0)   # EVENT_OBJECT_LOCATIONCHANGE
    msg = W.MSG()
    while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        u32.TranslateMessage(ctypes.byref(msg))
        u32.DispatchMessageW(ctypes.byref(msg))


# ----------------------------------------------------------------------------------------------- salir
def salir_ordenado():
    """Cierra cada app como si pulsaras su X; las que no se cierran quedan como ventanas normales."""
    global SALIENDO, VISTA_CONGELADA
    VISTA_CONGELADA = True            # lo que estabas viendo antes de cerrar es lo que se recuerda
    log("cerrando Nexo")
    revisar_procesos(procesos())
    with CANDADO:
        sesiones = list(SESIONES.values())
        enviadas = []
        for s in sesiones:
            if s.hwnd and u32.IsWindow(s.hwnd) and s.estado != "bandeja":
                u32.PostMessageW(s.hwnd, WM_CLOSE, 0, 0)
                enviadas.append(s)
    limite = time.time() + 5
    while time.time() < limite and any(u32.IsWindow(s.hwnd) for s in enviadas):
        time.sleep(0.2)
    revisar_procesos(procesos())
    SALIENDO = True
    with CANDADO:
        for s in sesiones:
            # las que siguen abiertas quedan como ventana normal (p. ej. te preguntan algo antes de cerrar);
            # las que se van a la bandeja al cerrarlas (Chispa vigilando) se quedan en la bandeja, como siempre
            seguir_oculta = s.estado == "bandeja" or (s.app.get("bandeja") and s in enviadas)
            liberar(s, mostrar=not seguir_oculta)
    try:
        INCRUSTADAS.unlink()
    except OSError:
        pass
    try:
        if nexo_estado:
            nexo_estado.borrar("nexo", "apps_abiertas")      # cierre ordenado: la proxima vez no hay nada que reabrir
    except Exception:
        pass


class Api:
    def apps(self):
        return [dict(id=a["id"], nombre=a["nombre"], desc=a["desc"], color=a["color"]) for a in APPS]

    def estado(self):
        return estado_ui()

    # --- componentes que se descargan la primera vez ---
    def componentes(self):
        return nexo_descargas.estado()

    def descargar(self, ids):
        nexo_descargas.TRABAJO.empezar(ids)
        return nexo_descargas.estado()

    def carpeta_ia(self):
        """Deja elegir dónde se guarda lo que se descarga."""
        if nexo_descargas.TRABAJO.activo:
            return nexo_descargas.estado()
        r = VENTANA.create_file_dialog(webview.FileDialog.FOLDER)
        if r:
            try:
                nexo_rutas.elegir_ia(r[0] if isinstance(r, (list, tuple)) else r)
            except OSError as e:
                return dict(nexo_descargas.estado(), error="No puedo escribir en esa carpeta (%s)." % e)
        return nexo_descargas.estado()

    def pausar_descarga(self):
        nexo_descargas.TRABAJO.cancelado = True
        return True

    def abrir(self, app_id):
        return abrir(app_id)

    def mostrar(self, app_id, retardo_ms=260):
        return mostrar(app_id, retardo_ms)

    def inicio(self):
        return inicio()

    def cerrar(self, app_id):
        return cerrar(app_id)

    # --- paneles de solo lectura (no borran ni cambian nada) ---
    def avisos(self, dias=7):
        try:
            return nexo_panel.avisos(int(dias)) if nexo_panel else []
        except Exception:
            log("avisos:", traceback.format_exc())
            return []

    def espacio_iniciar(self):
        try:
            return bool(nexo_panel and nexo_panel.ESPACIO.iniciar())
        except Exception:
            log("espacio:", traceback.format_exc())
            return False

    def espacio_estado(self):
        try:
            return nexo_panel.ESPACIO.estado() if nexo_panel else {"estado": "nada", "categorias": []}
        except Exception:
            return {"estado": "nada", "categorias": []}

    def abrir_registros(self):
        try:
            os.startfile(str(nexo_panel.LOGS if nexo_panel else DATOS / "logs"))
            return True
        except Exception:
            return False

    def vista(self, v=None):
        """La interfaz avisa de la vista actual (inicio / avisos / espacio) para recordarla; sin argumento, devuelve la guardada."""
        if v is None:
            return vista_guardada()
        if v in ("inicio", "avisos", "espacio"):
            guardar_vista(v)
        return True

    def barra(self, alto_css, dpr):
        BARRA["css"], BARRA["dpr"] = float(alto_css), float(dpr)
        recolocar_activa()
        return True

    def salir(self):
        threading.Thread(target=_salir_y_cerrar, daemon=True).start()
        return True

    def no_salir(self):
        """Cancelaste «¿Cerrar Nexo?»: la app que estabas viendo vuelve a su sitio."""
        global PREGUNTANDO
        with CANDADO:
            app_id, PREGUNTANDO = PREGUNTANDO, None
        if app_id and app_id == ACTIVA:
            mostrar(app_id, 0)
        return True


def _salir_y_cerrar():
    salir_ordenado()
    VENTANA._nexo_puede_cerrar = True
    try:
        VENTANA.destroy()
    except Exception:
        os._exit(0)


def al_cerrar():
    """La X de Nexo: si hay apps abiertas, primero preguntamos en la interfaz."""
    if getattr(VENTANA, "_nexo_puede_cerrar", False):
        return True
    if not SESIONES:
        globals()["SALIENDO"] = True
        return True
    threading.Thread(target=_preguntar_salir, daemon=True).start()
    return False


def _preguntar_salir():
    """El aviso «¿Cerrar Nexo?» está en la interfaz de Nexo, DEBAJO de la app abierta: hay que esconderla
    mientras preguntamos, o el aviso no se ve y parece que Nexo no se cierra."""
    global PREGUNTANDO
    with CANDADO:
        s = SESIONES.get(ACTIVA) if ACTIVA else None
        if s and s.hwnd and u32.IsWindow(s.hwnd) and u32.IsWindowVisible(s.hwnd):
            ocultar_ventana(s)
            PREGUNTANDO = s.id
    VENTANA.evaluate_js("nexo.preguntarSalir()")


def poner_icono(h):
    ico = str(AQUI / "nexo.ico")
    grande = u32.LoadImageW(None, ico, 1, 256, 256, 0x10)
    peque = u32.LoadImageW(None, ico, 1, 32, 32, 0x10)
    if grande:
        u32.SendMessageW(h, WM_SETICON, 1, grande)
    if peque:
        u32.SendMessageW(h, WM_SETICON, 0, peque)


def modo_pruebas():
    """Solo si NEXO_PRUEBAS=1: ordenes por archivo (datos/orden.txt) y estado en datos/estado.json, para probar Nexo."""
    orden, salida = DATOS / "orden.txt", DATOS / "estado.json"
    while not SALIENDO:
        try:
            if orden.exists():
                linea = orden.read_text(encoding="utf-8").strip()
                orden.unlink()
                cmd, _, arg = linea.partition(" ")
                log("PRUEBA orden:", linea)
                if cmd == "abrir":
                    threading.Thread(target=abrir, args=(arg,), daemon=True).start()
                    VENTANA.evaluate_js("document.getElementById('inicio').classList.add('oculto');"
                                        "transicion(%s,false)" % json.dumps(arg))
                elif cmd == "mostrar":
                    VENTANA.evaluate_js("irA(%s)" % json.dumps(arg))
                elif cmd == "inicio":
                    inicio()
                elif cmd == "cerrar":
                    cerrar(arg)
                elif cmd == "salir":
                    VENTANA.evaluate_js("nexo.preguntarSalir()")
                    threading.Thread(target=_salir_y_cerrar, daemon=True).start()
                elif cmd == "x":              # como pulsar la X de Nexo
                    u32.PostMessageW(HUB, WM_CLOSE, 0, 0)
                elif cmd == "pulsar":         # pulsar un botón de la interfaz por su id (p. ej. salir-no)
                    VENTANA.evaluate_js("document.getElementById(%s).click()" % json.dumps(arg))
            with CANDADO:
                info = dict(hub=HUB, area=list(area()) if HUB else None, activa=ACTIVA, sesiones=[
                    dict(id=s.id, estado=s.estado, hwnd=s.hwnd, mensaje=s.mensaje,
                         visible=bool(s.hwnd and u32.IsWindowVisible(s.hwnd)),
                         rect=list(rect(s.hwnd)) if s.hwnd and u32.IsWindow(s.hwnd) else None,
                         dueno=dueno(s.hwnd) if s.hwnd and u32.IsWindow(s.hwnd) else None,
                         estilo=hex(estilo(s.hwnd)) if s.hwnd and u32.IsWindow(s.hwnd) else None,
                         titulo=texto(s.hwnd) if s.hwnd and u32.IsWindow(s.hwnd) else None,
                         extras=len(s.extras)) for s in SESIONES.values()])
            salida.write_text(json.dumps(info, indent=1), encoding="utf-8")
        except Exception:
            log("pruebas:", traceback.format_exc())
        time.sleep(0.3)


def al_iniciar():
    global HUB
    for _ in range(200):
        for h in ventanas():
            if pid_de(h) == os.getpid() and texto(h) == "Nexo" and u32.IsWindowVisible(h):
                HUB = h
                break
        if HUB:
            break
        time.sleep(0.05)
    log("Nexo iniciado, ventana", HUB)
    if HUB:
        poner_icono(HUB)
    recuperar_huerfanas()
    threading.Thread(target=arranque_apps, daemon=True).start()
    threading.Thread(target=gancho_movimiento, daemon=True).start()
    threading.Thread(target=vigilar, daemon=True).start()
    if os.environ.get("NEXO_PRUEBAS") == "1":
        threading.Thread(target=modo_pruebas, daemon=True).start()


_MUTEX_UNICO = None


def unica_instancia():
    """True si este es el único Nexo abierto. Si ya hay otro, trae su ventana al frente, avisa y devuelve False."""
    global _MUTEX_UNICO
    if os.environ.get("NEXO_PRUEBAS") == "1":
        return True
    try:
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, W.BOOL, W.LPCWSTR]
        k32.CreateMutexW.restype = W.HANDLE
        _MUTEX_UNICO = k32.CreateMutexW(None, False, "Local\\Nexo_Publico_Unica_Instancia")
        if ctypes.get_last_error() != 183:      # ERROR_ALREADY_EXISTS
            return True
    except Exception:
        return True                             # si algo falla al comprobar, mejor abrir que no abrir
    try:
        u32.FindWindowW.argtypes = [W.LPCWSTR, W.LPCWSTR]
        u32.FindWindowW.restype = W.HWND
        h = u32.FindWindowW(None, "Nexo")
        if h:
            if u32.IsIconic(h):
                u32.ShowWindow(h, 9)            # SW_RESTORE
            u32.SetForegroundWindow(h)
    except Exception:
        pass
    try:
        u32.MessageBoxW(None, "Nexo ya está abierto.\n\nUsa la ventana que ya tienes abierta.", "Nexo", 0x40 | 0x40000)
    except Exception:
        pass
    return False


def main():
    global VENTANA
    if not unica_instancia():
        os._exit(0)
    import webview
    import ia_local  # noqa: F401
    if nexo_registro:
        nexo_registro.vigilar_webview()
    VENTANA = webview.create_window("Nexo", str(AQUI / "ui" / "index.html"), js_api=Api(), width=1600, height=960,
                                    min_size=(1240, 820), background_color="#0b0b10", maximized=True)
    VENTANA.events.closing += al_cerrar
    try:
        webview.start(al_iniciar, http_server=True, private_mode=False, storage_path=str(DATOS / "web"))
    finally:
        if not SALIENDO:          # cierre inesperado: no dejar ninguna ventana de app "atrapada"
            with CANDADO:
                for s in list(SESIONES.values()):
                    liberar(s, mostrar=True)
        log("Nexo cerrado")
    os._exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("fallo general:", traceback.format_exc())
        raise

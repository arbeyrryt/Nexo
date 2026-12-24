"""Grabadora de audio de la PC (lo que suena en tus bocinas/audífonos), en caliente, con su recortador.

- Graba con WASAPI loopback (PyAudioWPatch) a un WAV y ves la onda en vivo mientras graba; al parar se convierte
  al formato elegido con ffmpeg y la grabación aparece en «Tus grabaciones».
- Cada grabación (o cualquier audio que arrastres) se abre con su onda: arrastras sobre ella lo que SE QUEDA y la
  guardas recortada y/o en otro formato (MP3, FLAC, WAV, M4A, OGG, OPUS). El original no se toca, salvo que marques
  «Reemplazar el original» (entonces el original va a la papelera de reciclaje)."""
from __future__ import annotations

import nexo_rutas  # noqa: F401  (carpetas de Nexo)
import ctypes
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import tkinter as tk
import traceback
import wave
from ctypes import wintypes
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog

try:   # registro de Nexo: qué se hizo, errores y cómo se cerró (NEXO\datos\logs)
    import sys as _s
    _s.path += [str(p / "comun") for p in Path(__file__).resolve().parents if (p / "comun" / "nexo_registro.py").exists()]
    import nexo_registro
    nexo_registro.iniciar("grabadora")
    nexo_registro.vigilar_tk()
except Exception:
    nexo_registro = None

import customtkinter as ctk
import numpy as np

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    _DND = True
except Exception:  # sin arrastrar y soltar la app sigue funcionando
    _DND = False

try:
    import winsound
except ImportError:
    winsound = None

AQUI = Path(__file__).resolve().parent
import nexo_rutas
CONFIG = nexo_rutas.DATOS / "grabadora" / "config.json"
SALIDA_POR_DEFECTO = Path.home() / "Music" / "Grabadora de Nexo"
BG, CARD, CARD2, HOV = "#14131c", "#1c1b27", "#262536", "#33324a"
FG, MUT = "#f0eff8", "#9b9aae"
AC, AC_H, AC_TXT = "#3ddc84", "#2fbf72", "#0c1a12"
ROJO, ROJO_H = "#ff4d5e", "#ff7080"
AMAR = "#ffd24d"
EXTRA_FG = "#9fdcff"          # audios que arrastraste (no están en la carpeta de grabaciones)
NOFLASH = 0x08000000
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

AUDIO_EXTS = (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aiff", ".aif")
VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".webm", ".avi")
FORMATOS = {                       # nombre: (extensión, códec de ffmpeg)
    "MP3 (320 kbps)": (".mp3", ["-c:a", "libmp3lame", "-b:a", "320k"]),
    "MP3 (192 kbps)": (".mp3", ["-c:a", "libmp3lame", "-b:a", "192k"]),
    "FLAC (sin pérdida)": (".flac", ["-c:a", "flac"]),
    "WAV": (".wav", ["-c:a", "pcm_s16le"]),
    "M4A (AAC 256 kbps)": (".m4a", ["-c:a", "aac", "-b:a", "256k"]),
    "OGG (Vorbis)": (".ogg", ["-c:a", "libvorbis", "-q:a", "6"]),
    "OPUS (160 kbps)": (".opus", ["-c:a", "libopus", "-b:a", "160k"]),
}
IGUAL = "Igual que el original"
POR_EXT = {}
for _n, (_e, _c) in FORMATOS.items():
    POR_EXT.setdefault(_e, _c)

RATE = 8000                 # para dibujar basta con muy poco
VENT = 160                  # 20 ms por pico
PASO = VENT / RATE
UMBRAL = 150                # ~ -47 dBFS: por debajo es «silencio»
SIL_MIN = 0.25              # segundos seguidos para marcar un silencio


def anotar(tipo, msg):
    if nexo_registro:
        try:
            nexo_registro.anotar(tipo, msg)
        except Exception:
            pass


def cargar():
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def guardar(d):
    try:
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def fmt_t(s: float) -> str:
    s = max(0.0, s)
    m, r = divmod(s, 60)
    return "%d:%04.1f" % (m, r) if m < 60 else "%d:%02d:%04.1f" % (m // 60, m % 60, r)


def parse_t(txt: str) -> float | None:
    txt = (txt or "").strip().replace(",", ".")
    try:
        if ":" in txt:
            v = 0.0
            for x in txt.split(":"):
                v = v * 60 + float(x)
            return v
        return float(txt)
    except ValueError:
        return None


def norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def nombre_libre(p: Path) -> Path:
    if not p.exists():
        return p
    n = 2
    while True:
        q = p.with_name("%s (%d)%s" % (p.stem, n, p.suffix))
        if not q.exists():
            return q
        n += 1


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]


def a_papelera(ruta: Path) -> bool:
    """Manda un archivo a la papelera de reciclaje (se puede recuperar)."""
    for intento in range(3):
        try:
            op = _SHFILEOPSTRUCTW(None, 3, str(Path(ruta).resolve()) + "\0", None, 0x40 | 0x10 | 0x4 | 0x400, False,
                                  None, None)
            r = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
            if r == 0 and not op.fAnyOperationsAborted and not Path(ruta).exists():
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def ffmpeg(cmd: list[str]) -> tuple[bool, str]:
    r = subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *cmd],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NOFLASH)
    return r.returncode == 0, ((r.stderr or "").strip().splitlines() or ["error"])[-1][:200]


# ================================================================================================ grabar
class Grabadora:
    def __init__(self):
        import pyaudiowpatch as pa
        self.pa = pa
        self.p = pa.PyAudio()
        self.parar = threading.Event()
        self.hilo = None
        self.nivel = 0.0
        self.t0 = 0.0
        self.err = ""
        self.archivo = None
        self.picos: list[float] = []      # un pico (0..1) por cada trocito leído, para la onda en vivo
        self.trozo = 2048 / 48000

    def dispositivos(self):
        """Salidas (bocinas/audífonos) que se pueden grabar: [(nombre, indice)]."""
        return [(d["name"], d["index"]) for d in self.p.get_loopback_device_info_generator()]

    def por_defecto(self):
        try:
            return self.p.get_default_wasapi_loopback()["name"]
        except Exception:
            return ""

    def empezar(self, indice, ruta_wav):
        self.parar.clear()
        self.err, self.nivel, self.archivo = "", 0.0, ruta_wav
        d = self.p.get_device_info_by_index(indice)
        ch, rate = int(d["maxInputChannels"]) or 2, int(d["defaultSampleRate"])
        self.picos = []
        self.trozo = 2048 / rate
        self.hilo = threading.Thread(target=self._grabar, args=(indice, ch, rate, ruta_wav), daemon=True)
        self.t0 = time.time()
        self.hilo.start()

    def _grabar(self, indice, ch, rate, ruta):
        pa = self.pa
        try:
            st = self.p.open(format=pa.paInt16, channels=ch, rate=rate, input=True, input_device_index=indice,
                             frames_per_buffer=2048)
            with wave.open(str(ruta), "wb") as w:
                w.setnchannels(ch)
                w.setsampwidth(2)
                w.setframerate(rate)
                while not self.parar.is_set():
                    try:
                        data = st.read(2048, exception_on_overflow=False)
                    except Exception:
                        break
                    w.writeframes(data)
                    a = np.frombuffer(data, dtype=np.int16)
                    self.nivel = float(np.abs(a.astype(np.int32)).max()) / 32768.0 if a.size else 0.0
                    self.picos.append(self.nivel)
            st.stop_stream()
            st.close()
        except Exception as e:  # noqa: BLE001
            self.err = str(e)

    def detener(self):
        self.parar.set()
        if self.hilo:
            self.hilo.join(timeout=5)


# ================================================================================================ un sonido
class Sonido:
    def __init__(self, ruta: Path):
        self.ruta = Path(ruta)
        self.dur = 0.0
        self.picos = np.zeros(0, dtype=np.int32)    # un pico (0..32768) cada VENT muestras
        self.silencios: list[tuple[float, float]] = []
        self.ini = 0.0
        self.fin = 0.0
        self.listo = False
        self.error = ""
        self.hilo: threading.Thread | None = None

    def cargar(self):
        try:
            r = subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(self.ruta), "-vn",
                                "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1"], capture_output=True,
                               creationflags=NOFLASH)
            a = np.frombuffer(r.stdout[: len(r.stdout) // 2 * 2], dtype=np.int16)
            if not a.size:
                raise RuntimeError("no encontré audio en ese archivo")
            self.dur = a.size / RATE
            n = -(-a.size // VENT)
            pad = np.zeros(n * VENT, dtype=np.int32)
            pad[: a.size] = np.abs(a.astype(np.int32))
            self.picos = pad.reshape(n, VENT).max(axis=1)
            q = np.concatenate(([0], (self.picos < UMBRAL).astype(np.int8), [0]))
            d = np.diff(q)
            for i0, i1 in zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)):
                if (i1 - i0) * PASO >= SIL_MIN:
                    self.silencios.append((i0 * PASO, min(i1 * PASO, self.dur)))
            self.ini, self.fin = 0.0, self.dur
            self.listo = True
        except Exception as e:  # noqa: BLE001
            self.error = str(e)

    def entero(self) -> bool:
        return self.ini <= 0.01 and self.fin >= self.dur - 0.01


# ================================================================================================ recortador
class Editor(ctk.CTkFrame):
    """La onda de la grabación elegida: arrastras lo que se queda, lo escuchas y lo guardas (recortado y/o en otro
    formato)."""

    def __init__(self, master, app):
        super().__init__(master, fg_color=CARD, corner_radius=14)
        self.app = app
        self.act: Sonido | None = None
        self.varios: list[Path] = []
        self.v0, self.v1 = 0.0, 1.0           # tramo visible (segundos)
        self.cabeza = 0.0
        self.drag = None
        self.sonando = False
        self.t_play = None
        self._gen = 0
        self._tmp_n = 0
        self.guardando = False
        self._ui()

    # ---------------------------------------------------------------- interfaz
    def _ui(self):
        F = self.app.F
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        top = ctk.CTkFrame(self, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        self.tit = ctk.CTkLabel(top, text="Elige una grabación de la lista", font=F(13, True), text_color=FG, anchor="w")
        self.tit.pack(side="left", fill="x", expand=True)
        mk = lambda parent, txt, cmd, w=34: ctk.CTkButton(parent, text=txt, width=w, command=cmd, fg_color=CARD2,
                                                          hover_color=HOV, text_color=FG, font=F(12))
        mk(top, "Ver todo", self._ver_todo, 80).pack(side="right")
        mk(top, "↺ Sin recorte", self._todo, 104).pack(side="right", padx=6)

        self.cv = tk.Canvas(self, bg=CARD2, highlightthickness=0, cursor="crosshair", height=170)
        self.cv.grid(row=1, column=0, sticky="nsew", padx=12)
        self.cv.bind("<Configure>", lambda e: self._dibujar())
        self.cv.bind("<ButtonPress-1>", self._press)
        self.cv.bind("<B1-Motion>", self._mueve)
        self.cv.bind("<ButtonRelease-1>", self._suelta)
        self.cv.bind("<Double-Button-1>", lambda e: self._todo())
        self.cv.bind("<MouseWheel>", self._rueda)
        self.cv.bind("<Motion>", self._cursor)
        self.info = ctk.CTkLabel(self, text="Arrastra sobre la onda para elegir lo que SE QUEDA · arrastra las líneas "
                                            "amarillas para ajustar · clic = poner el cursor · rueda = acercar/alejar "
                                            "(Mayús + rueda = mover) · doble clic = todo · rojo = silencio",
                                 font=F(11), text_color=MUT, anchor="w", justify="left", wraplength=760)
        self.info.grid(row=2, column=0, sticky="ew", padx=14, pady=(4, 6))

        ctl = ctk.CTkFrame(self, fg_color="transparent")
        ctl.grid(row=3, column=0, sticky="ew", padx=12)
        ctk.CTkLabel(ctl, text="Empieza en", font=F(12), text_color=MUT).pack(side="left", padx=(2, 4))
        self.e_ini = ctk.CTkEntry(ctl, width=78, fg_color=CARD2, border_color=HOV, text_color=FG)
        self.e_ini.pack(side="left")
        mk(ctl, "−0,1", lambda: self._ajusta("ini", -.1)).pack(side="left", padx=(4, 2))
        mk(ctl, "+0,1", lambda: self._ajusta("ini", .1)).pack(side="left")
        ctk.CTkLabel(ctl, text="Termina en", font=F(12), text_color=MUT).pack(side="left", padx=(14, 4))
        self.e_fin = ctk.CTkEntry(ctl, width=78, fg_color=CARD2, border_color=HOV, text_color=FG)
        self.e_fin.pack(side="left")
        mk(ctl, "−0,1", lambda: self._ajusta("fin", -.1)).pack(side="left", padx=(4, 2))
        mk(ctl, "+0,1", lambda: self._ajusta("fin", .1)).pack(side="left")
        for e in (self.e_ini, self.e_fin):
            e.bind("<Return>", lambda ev: self._de_cajas())
            e.bind("<FocusOut>", lambda ev: self._de_cajas())
        ctl2 = ctk.CTkFrame(self, fg_color="transparent")
        ctl2.grid(row=4, column=0, sticky="ew", padx=12, pady=(6, 0))
        self.dur_lbl = ctk.CTkLabel(ctl2, text="", font=F(12, True), text_color=FG)
        self.dur_lbl.pack(side="left", padx=(2, 12))
        mk(ctl2, "✂ Quitar silencio de las puntas", self._puntas, 210).pack(side="right")

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=5, column=0, sticky="ew", padx=12, pady=(10, 0))
        self.b_play = ctk.CTkButton(bar, text="▶ Escuchar", command=self._play, fg_color=CARD2, hover_color=HOV,
                                    text_color=FG, font=F(13, True), width=120)
        self.b_play.pack(side="left")
        ctk.CTkLabel(bar, text="Formato", font=F(12), text_color=MUT).pack(side="left", padx=(12, 4))
        fm = self.app.cfg.get("formato_editar")
        self.fmt = ctk.CTkOptionMenu(bar, values=[IGUAL, *FORMATOS], width=180, dynamic_resizing=False,
                                     fg_color=CARD2, button_color=CARD2, button_hover_color=HOV, text_color=FG,
                                     dropdown_fg_color=CARD2, dropdown_text_color=FG, dropdown_hover_color=HOV,
                                     command=lambda v: (self._act_boton(), self.app.guardar_cfg()))
        self.fmt.set(fm if fm in FORMATOS or fm == IGUAL else IGUAL)
        self.fmt.pack(side="left")
        self.b_guardar = ctk.CTkButton(bar, text="💾 Guardar", command=self.guardar, fg_color=AC, hover_color=AC_H,
                                       text_color=AC_TXT, text_color_disabled="#3e5a48", font=F(13, True), width=210)
        self.b_guardar.pack(side="right")
        self.reemplazar = tk.BooleanVar(value=False)
        self.chk = ctk.CTkCheckBox(self, text="Reemplazar el original (el original va a la papelera de reciclaje)",
                                   variable=self.reemplazar, font=F(12), text_color=MUT, fg_color=AC, hover_color=AC_H,
                                   border_color=HOV, checkmark_color=AC_TXT)
        self.chk.grid(row=6, column=0, sticky="w", padx=14, pady=(8, 0))
        self.estado = ctk.CTkLabel(self, text="", font=F(12), text_color=MUT, anchor="w", justify="left", wraplength=760)
        self.estado.grid(row=7, column=0, sticky="ew", padx=14, pady=(4, 10))
        self.bind("<Configure>", self._ajustar_textos)
        self._act_boton()

    def _ajustar_textos(self, e):
        try:
            k = self._get_widget_scaling()
        except Exception:
            k = 1.0
        w = max(300, (e.width - 40) / (k or 1.0))
        self.estado.configure(wraplength=w)
        self.info.configure(wraplength=w)

    def aviso(self, txt):
        self.estado.configure(text=txt)

    # ---------------------------------------------------------------- qué se ve
    def mostrar(self, rutas: list[Path], principal: Path | None):
        """Lo elegido en la lista: una grabación (se ve su onda) o varias (se convierten enteras)."""
        nuevo = self.app.sonido(principal) if principal is not None else None
        if nuevo is not self.act or len(rutas) != len(self.varios):
            self.parar()
        self.varios = list(rutas)
        self.act = nuevo
        if self.act is not None and self.act.listo and (self.v1 > self.act.dur + 1e-6 or self.v1 - self.v0 <= 0
                                                        or getattr(self, "_visto", None) is not self.act):
            self.v0, self.v1 = 0.0, self.act.dur
            self.cabeza = self.act.ini
        self._visto = self.act if self.act is not None and self.act.listo else None
        self._titulo()
        self._cajas()
        self._dibujar()

    def _titulo(self):
        s = self.act
        if len(self.varios) > 1:
            self.tit.configure(text="%d archivos seleccionados" % len(self.varios))
        elif s is None:
            self.tit.configure(text="Elige una grabación de la lista")
        elif not s.listo:
            self.tit.configure(text=s.ruta.name + ("  —  ⚠ " + s.error if s.error else "  —  leyendo…"))
        else:
            try:
                mb = "%.1f MB" % (s.ruta.stat().st_size / 1048576)
            except OSError:
                mb = ""
            self.tit.configure(text="%s   ·   %s   ·   %s   ·   %s" % (s.ruta.name, fmt_t(s.dur),
                                                                    s.ruta.suffix.lstrip(".").upper(), mb))

    def cargado(self, s: Sonido):
        if s is self.act:
            if s.listo:
                self.v0, self.v1 = 0.0, s.dur
                self.cabeza = s.ini
                self._visto = s
            self._titulo()
            self._cajas()
            self._dibujar()

    # ---------------------------------------------------------------- dibujo
    def _x(self, t):
        w = max(1, self.cv.winfo_width())
        return (t - self.v0) / max(1e-6, self.v1 - self.v0) * w

    def _t(self, x):
        w = max(1, self.cv.winfo_width())
        return self.v0 + x / w * (self.v1 - self.v0)

    def _dibujar(self):
        cv = self.cv
        cv.delete("all")
        w, h = cv.winfo_width(), cv.winfo_height()
        if w < 20 or h < 20:
            return
        s = self.act
        if len(self.varios) > 1:
            cv.create_text(w // 2, h // 2, fill=MUT, font=("Segoe UI", 13), justify="center",
                           text="%d archivos seleccionados\n\nElige el formato y pulsa «Convertir»: se convierten "
                                "enteros.\n(Para recortar, elige solo uno.)" % len(self.varios))
            return
        if s is None or not s.listo:
            txt = ("Graba algo o arrastra aquí un audio\npara ver su onda, recortarlo o cambiarle el formato"
                   if s is None else ("⚠ " + s.error if s.error else "Leyendo el sonido…"))
            cv.create_text(w // 2, h // 2, text=txt, fill=MUT, font=("Segoe UI", 13), justify="center")
            return
        top, bot = 22, h - 6
        mid = (top + bot) / 2
        for a, b in s.silencios:
            if b < self.v0 or a > self.v1:
                continue
            cv.create_rectangle(self._x(a), top, self._x(b), bot, fill="#3a1d24", outline="")
        xi, xf = self._x(s.ini), self._x(s.fin)
        cv.create_rectangle(max(0, xi), top, min(w, xf), bot, fill="#17321f", outline="")
        cv.create_line(0, mid, w, mid, fill="#3a3950")
        # onda: el pico más alto de cada columna de píxeles
        n = len(s.picos)
        ts = self.v0 + np.arange(w + 1) / w * (self.v1 - self.v0)
        ed = np.clip((ts / PASO).astype(np.int64), 0, n - 1)
        vals = np.maximum.reduceat(s.picos, ed)[:-1] if n else np.zeros(w)
        vivos = (ts[:-1] / PASO) < n
        alto = (bot - top) / 2 - 2
        for px in range(w):
            if not vivos[px]:
                break
            pk = int(vals[px])
            hh = min(alto, pk / 32768 * alto * 1.05)
            en = s.ini <= ts[px] <= s.fin
            col = ("#3ddc84" if en else "#6a6f7c") if pk >= UMBRAL else "#444955"
            cv.create_line(px, mid - hh, px, mid + hh + 1, fill=col)
        # regla de tiempo
        span = self.v1 - self.v0
        paso_t = next((x for x in (.05, .1, .2, .5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1800) if span / x <= 12), 3600)
        t = int(self.v0 / paso_t) * paso_t
        while t <= self.v1:
            x = self._x(t)
            cv.create_line(x, 14, x, top, fill=MUT)
            cv.create_text(x + 3, 8, text=fmt_t(t), anchor="w", fill=MUT, font=("Segoe UI", 8))
            t += paso_t
        for t in (s.ini, s.fin):
            x = self._x(t)
            if -10 <= x <= w + 10:
                cv.create_line(x, top, x, bot, fill=AMAR, width=3)
                cv.create_rectangle(x - 5, top - 2, x + 5, top + 12, fill=AMAR, outline="")
        x = self._x(self.cabeza)
        cv.create_line(x, top, x, bot, fill="white", width=1, tags="cabeza")
        self._top_bot = (top, bot)

    def _mover_cabeza(self):
        if not self.cv.find_withtag("cabeza"):
            return
        top, bot = getattr(self, "_top_bot", (22, self.cv.winfo_height() - 6))
        x = self._x(self.cabeza)
        self.cv.coords("cabeza", x, top, x, bot)

    def _cursor(self, e):
        s = self.act
        if not s or not s.listo or len(self.varios) > 1:
            return
        near = min(abs(e.x - self._x(s.ini)), abs(e.x - self._x(s.fin))) <= 8
        self.cv.configure(cursor="sb_h_double_arrow" if near else "crosshair")

    # ---------------------------------------------------------------- ratón
    def _ok(self):
        return self.act is not None and self.act.listo and len(self.varios) <= 1

    def _press(self, e):
        if not self._ok():
            return
        s = self.act
        self.parar()
        di, df = abs(e.x - self._x(s.ini)), abs(e.x - self._x(s.fin))
        if min(di, df) <= 9:
            self.drag = ("ini" if di <= df else "fin", None)
        else:
            t = min(max(self._t(e.x), 0), s.dur)
            self.drag = ("nuevo", t)
            self.cabeza = t
        self._dibujar()

    def _mueve(self, e):
        if not self._ok() or not self.drag:
            return
        s = self.act
        t = min(max(self._t(e.x), 0), s.dur)
        k, t0 = self.drag
        if k == "ini":
            s.ini = min(t, s.fin - .05)
        elif k == "fin":
            s.fin = max(t, s.ini + .05)
        else:
            if abs(t - t0) < .05 and abs(e.x - self._x(t0)) < 4:
                return                      # un clic sin arrastrar solo pone el cursor
            s.ini, s.fin = min(t0, t), max(t0, t)
            if s.fin - s.ini < .05:
                s.fin = min(s.dur, s.ini + .05)
        self._cajas()
        self._dibujar()

    def _suelta(self, e):
        self.drag = None

    def _rueda(self, e):
        if not self._ok():
            return
        s = self.act
        span = self.v1 - self.v0
        if e.state & 0x1:          # Mayús: mover
            d = -span * .15 if e.delta > 0 else span * .15
            self.v0, self.v1 = self.v0 + d, self.v1 + d
        else:
            f = .75 if e.delta > 0 else 1.33
            c = self._t(e.x)
            ns = min(max(span * f, min(1.0, s.dur)), s.dur)
            r = (c - self.v0) / span if span else 0
            self.v0, self.v1 = c - ns * r, c - ns * r + ns
        if self.v0 < 0:
            self.v0, self.v1 = 0, self.v1 - self.v0
        if self.v1 > s.dur:
            self.v0, self.v1 = max(0, self.v0 - (self.v1 - s.dur)), s.dur
        self._dibujar()

    def _ver_todo(self):
        if self._ok():
            self.v0, self.v1 = 0.0, self.act.dur
            self._dibujar()

    def _todo(self):
        if self._ok():
            self.act.ini, self.act.fin = 0.0, self.act.dur
            self._cajas()
            self._dibujar()

    # ---------------------------------------------------------------- tiempos
    def _cajas(self):
        s = self.act
        for e in (self.e_ini, self.e_fin):
            e.delete(0, "end")
        if s is not None and s.listo and len(self.varios) <= 1:
            self.e_ini.insert(0, "%.2f" % s.ini)
            self.e_fin.insert(0, "%.2f" % s.fin)
            q = s.fin - s.ini
            self.dur_lbl.configure(text="Queda: %s  (quita %s)" % (fmt_t(q), fmt_t(s.dur - q)))
        else:
            self.dur_lbl.configure(text="")
        self._act_boton()

    def _de_cajas(self):
        if not self._ok():
            return
        s = self.act
        a, b = parse_t(self.e_ini.get()), parse_t(self.e_fin.get())
        if a is not None:
            s.ini = min(max(a, 0), s.fin - .05)
        if b is not None:
            s.fin = max(min(b, s.dur), s.ini + .05)
        self._cajas()
        self._dibujar()

    def _ajusta(self, cual, d):
        if not self._ok():
            return
        s = self.act
        self.parar()
        if cual == "ini":
            s.ini = min(max(s.ini + d, 0), s.fin - .05)
        else:
            s.fin = max(min(s.fin + d, s.dur), s.ini + .05)
        self._cajas()
        self._dibujar()

    def _puntas(self):
        """Pone el inicio justo donde empieza el sonido y el final donde termina."""
        if not self._ok():
            return
        s = self.act
        fuerte = np.flatnonzero(s.picos >= UMBRAL)
        if not fuerte.size:
            self.aviso("Todo es silencio: no hay puntas que quitar.")
            return
        s.ini = max(0.0, fuerte[0] * PASO - 0.05)
        s.fin = min(s.dur, (fuerte[-1] + 1) * PASO + 0.05)
        self._cajas()
        self._dibujar()
        self.aviso("Quité el silencio del principio y del final. Escúchalo y guarda.")

    # ---------------------------------------------------------------- escuchar
    def _play(self):
        if not self._ok():
            return
        if self.sonando:
            self.parar()
            return
        if self.app.grabando:
            self.aviso("Mientras grabas no lo reproduzco: se metería en la grabación.")
            return
        if winsound is None:
            self.aviso("No puedo reproducir sonidos en este equipo.")
            return
        s = self.act
        a = self.cabeza if s.ini <= self.cabeza < s.fin - 0.1 else s.ini
        b, ruta = s.fin, s.ruta
        self.b_play.configure(text="Preparando…", state="disabled")
        self._gen += 1
        gen = self._gen
        self._tmp_n = (self._tmp_n + 1) % 2
        tmp = Path(tempfile.gettempdir()) / ("grabadora_prev_%d_%d.wav" % (os.getpid(), self._tmp_n))

        def prep():
            try:
                ok, _ = ffmpeg(["-ss", "%.3f" % a, "-t", "%.3f" % (b - a), "-i", str(ruta), "-vn", "-ac", "2",
                                "-ar", "44100", str(tmp)])
                ok = ok and tmp.exists() and tmp.stat().st_size > 100
            except Exception:
                ok = False
            self.app.q.put(lambda: self._suena(ok, tmp, a, b, gen))

        threading.Thread(target=prep, daemon=True).start()

    def _suena(self, ok, tmp, a, b, gen):
        self.b_play.configure(state="normal", text="▶ Escuchar")
        if gen != self._gen:
            return
        if not ok:
            self.aviso("No pude preparar el sonido para escucharlo.")
            return
        try:
            winsound.PlaySound(str(tmp), winsound.SND_FILENAME | winsound.SND_ASYNC)
        except Exception as e:  # noqa: BLE001
            self.aviso("No pude reproducir: %s" % e)
            return
        self.sonando = True
        self.t_play = (time.time(), a, b)
        self.b_play.configure(text="■ Parar")

    def parar(self):
        self._gen += 1
        if self.sonando and winsound is not None:
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass
        self.sonando = False
        self.t_play = None
        try:
            self.b_play.configure(text="▶ Escuchar", state="normal")
        except Exception:
            pass

    def tic(self):
        if self.sonando and self.t_play and self.act:
            t0, a, b = self.t_play
            pos = a + time.time() - t0
            if pos >= b:
                self.parar()
                self.cabeza = a
            else:
                self.cabeza = pos
                if not (self.v0 <= pos <= self.v1):            # que el cursor no se salga de lo que ves
                    span = self.v1 - self.v0
                    self.v0 = max(0.0, min(pos - span * 0.1, self.act.dur - span))
                    self.v1 = self.v0 + span
                    self._dibujar()
            self._mover_cabeza()

    # ---------------------------------------------------------------- guardar / convertir
    def _act_boton(self):
        try:
            modo = self.fmt.get()
        except Exception:
            return
        corto = modo.split(" ")[0]
        s, n = self.act, len(self.varios)
        reemp_ok = True
        if self.guardando:
            txt, ok = "Guardando…", False
        elif n > 1:
            ok = modo != IGUAL
            txt = "🔄 Convertir %d a %s" % (n, corto) if ok else "Elige el formato para convertirlos"
            reemp_ok = all(p.suffix.lower() in AUDIO_EXTS for p in self.varios)
        elif s is not None and s.listo:
            rec, conv = not s.entero(), modo != IGUAL
            ok = rec or conv
            txt = ("💾 Guardar recorte en %s" % corto if rec and conv else "💾 Guardar recorte" if rec
                   else "🔄 Convertir a %s" % corto if conv else "💾 Guardar")
            reemp_ok = s.ruta.suffix.lower() in AUDIO_EXTS
        else:
            txt, ok = "💾 Guardar", False
        self.b_guardar.configure(text=txt, state="normal" if ok else "disabled")
        if not reemp_ok:
            self.reemplazar.set(False)
        self.chk.configure(state="normal" if reemp_ok else "disabled")

    def guardar(self):
        if self.guardando:
            return
        if len(self.varios) > 1:
            return self._convertir_varios()
        if not self._ok():
            return
        s = self.act
        self.parar()
        self._de_cajas()
        modo = self.fmt.get()
        src = s.ruta
        recorte = not s.entero()
        es_audio = src.suffix.lower() in AUDIO_EXTS
        if modo == IGUAL:
            if not recorte:
                self.aviso("No hay nada que cambiar: arrastra sobre la onda para recortar o elige otro formato.")
                return
            ext, cod = (src.suffix.lower(), ["-c:a", "copy"]) if es_audio else FORMATOS["MP3 (320 kbps)"]
        else:
            ext, cod = FORMATOS[modo]
        reemplazar = bool(self.reemplazar.get()) and es_audio
        if reemplazar and not messagebox.askyesno(
                "Reemplazar el original", "Guardo el resultado y mando «%s» a la papelera de reciclaje.\n"
                                          "¿Sigo?" % src.name, parent=self):
            return
        out = nombre_libre(src.with_name(src.stem + (" (recorte)" if recorte else "") + ext))
        a, b = s.ini, s.fin
        self.guardando = True
        self._act_boton()
        self.aviso("Guardando…")
        anotar("ACCION", "%s %s -> %s%s" % ("Recortar" if recorte else "Convertir", src, out.name,
                                            " (reemplaza)" if reemplazar else ""))

        def trabajo():
            final, quitado = None, None
            try:
                cmd = ["-i", str(src)] + (["-ss", "%.3f" % a, "-to", "%.3f" % b] if recorte else [])
                ok, err = ffmpeg(cmd + ["-vn", "-map", "0:a:0", *cod, "-map_metadata", "0", str(out)])
                if (not ok or not out.exists()) and cod[-1] == "copy" and ext in POR_EXT:
                    ok, err = ffmpeg(cmd + ["-vn", "-map", "0:a:0", *POR_EXT[ext], "-map_metadata", "0", str(out)])
                if not ok or not out.exists():
                    try:
                        out.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise RuntimeError(err)
                final = out
                msg = "✅ Guardado: %s  (%s)" % (out.name, fmt_t(b - a if recorte else s.dur))
                if reemplazar:
                    if a_papelera(src):
                        quitado = src
                        dst = src.with_suffix(ext)
                        if not dst.exists():
                            out.rename(dst)
                            final = dst
                        msg = "✅ Reemplazado: %s  (el original está en la papelera)" % final.name
                    else:
                        msg += "  ·  ⚠ no pude mandar el original a la papelera"
            except Exception as e:  # noqa: BLE001
                msg = "⚠ No pude guardar: %s" % e
            self.app.q.put(lambda: self._guardado(msg, [final] if final else [], [quitado] if quitado else []))

        threading.Thread(target=trabajo, daemon=True).start()

    def _convertir_varios(self):
        modo = self.fmt.get()
        if modo == IGUAL:
            self.aviso("Elige a qué formato quieres convertirlos.")
            return
        ext, cod = FORMATOS[modo]
        rutas = list(self.varios)
        reemplazar = bool(self.reemplazar.get()) and all(p.suffix.lower() in AUDIO_EXTS for p in rutas)
        if reemplazar and not messagebox.askyesno(
                "Reemplazar los originales", "Convierto %d archivos a %s y mando los originales a la papelera de "
                                             "reciclaje.\n¿Sigo?" % (len(rutas), modo), parent=self):
            return
        self.parar()
        self.guardando = True
        self._act_boton()
        anotar("ACCION", "Convertir %d archivos a %s%s" % (len(rutas), modo, " (reemplaza)" if reemplazar else ""))

        def trabajo():
            hechos, quitados, fallos = [], [], []
            for i, src in enumerate(rutas, 1):
                self.app.q.put(lambda i=i, src=src: self.aviso("Convirtiendo %d/%d: %s" % (i, len(rutas), src.name)))
                out = nombre_libre(src.with_suffix(ext))
                ok, err = ffmpeg(["-i", str(src), "-vn", "-map", "0:a:0", *cod, "-map_metadata", "0", str(out)])
                if not ok or not out.exists():
                    try:
                        out.unlink(missing_ok=True)
                    except OSError:
                        pass
                    fallos.append("%s: %s" % (src.name, err))
                    continue
                final = out
                if reemplazar and a_papelera(src):
                    quitados.append(src)
                    dst = src.with_suffix(ext)
                    if not dst.exists():
                        out.rename(dst)
                        final = dst
                hechos.append(final)
            msg = "✅ Convertí %d a %s" % (len(hechos), modo.split(" ")[0])
            if quitados:
                msg += " (originales en la papelera)"
            if fallos:
                msg += "  ·  ⚠ %d fallaron: %s" % (len(fallos), "; ".join(fallos[:3]))
            self.app.q.put(lambda: self._guardado(msg, hechos, quitados))

        threading.Thread(target=trabajo, daemon=True).start()

    def _guardado(self, msg, nuevos: list[Path], quitados: list[Path]):
        self.guardando = False
        self.aviso(msg)
        self.app.archivos_cambiados(nuevos, quitados)
        self._act_boton()


# ================================================================================================ ventana
_Base = (ctk.CTk, TkinterDnD.DnDWrapper) if _DND else (ctk.CTk,)


class App(*_Base):
    def __init__(self):
        super().__init__()
        self.dnd_ok = False
        if _DND:
            try:
                self.TkdndVersion = TkinterDnD._require(self)
                self.dnd_ok = True
            except Exception:
                self.dnd_ok = False
        self.title("Grabadora")
        self.geometry("1120x800")
        self.minsize(920, 700)
        self.configure(fg_color=BG)
        self.cfg = cargar()
        self.q: queue.Queue = queue.Queue()
        try:
            self.rec = Grabadora()
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Grabadora", "No pude iniciar la captura de audio:\n%s" % e)
            raise SystemExit
        self.grabando = False
        self.convirtiendo = False
        self.tiempo_ini = 0.0
        self.ultimo = None
        self.base = None
        self.wav = None
        self.rutas: list[Path] = []
        self.extras: list[Path] = [Path(p) for p in self.cfg.get("extras", []) if Path(p).is_file()]
        self.cache: dict[str, Sonido] = {}
        self._ui()
        self.protocol("WM_DELETE_WINDOW", self.cerrar)
        self.bind("<space>", self._espacio)
        self.refrescar_lista()
        self.after(70, self.tic)

    def F(self, size, bold=False):
        return ctk.CTkFont(family="Segoe UI", size=size, weight="bold" if bold else "normal")

    # ---------------------------------------------------------------- interfaz
    def _ui(self):
        F = self.F
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        cab = ctk.CTkFrame(self, fg_color="transparent")
        cab.grid(row=0, column=0, sticky="ew", padx=20, pady=(12, 6))
        ctk.CTkLabel(cab, text="🎙 Grabadora de audio de la PC", font=F(18, True), text_color=FG).pack(side="left")
        ctk.CTkLabel(cab, text="   Graba lo que suena en tus bocinas o audífonos (no tu micrófono) · recorta y cambia "
                               "el formato de tus audios", font=F(11), text_color=MUT).pack(side="left")

        g = ctk.CTkFrame(self, fg_color=CARD, corner_radius=14)
        g.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 8))
        g.grid_columnconfigure(1, weight=1)
        menu = dict(fg_color=CARD2, button_color=CARD2, button_hover_color=HOV, text_color=FG, dropdown_fg_color=CARD2,
                    dropdown_text_color=FG, dropdown_hover_color=HOV, dynamic_resizing=False)
        f1 = ctk.CTkFrame(g, fg_color="transparent")
        f1.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(12, 4))
        ctk.CTkLabel(f1, text="Salida a grabar", font=F(12), text_color=MUT).pack(side="left", padx=(0, 6))
        self.devs = self.rec.dispositivos()
        nombres = [n for n, _ in self.devs]
        self.dev = ctk.CTkOptionMenu(f1, values=nombres or ["(no hay salidas de audio)"], width=360, **menu)
        pre = self.cfg.get("dispositivo") if self.cfg.get("dispositivo") in nombres else self.rec.por_defecto()
        self.dev.set(pre if pre in nombres else (nombres[0] if nombres else "(no hay salidas de audio)"))
        self.dev.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(f1, text="Guardar como", font=F(12), text_color=MUT).pack(side="left", padx=(16, 6))
        self.fmt = ctk.CTkOptionMenu(f1, values=list(FORMATOS), width=190, command=lambda v: self.guardar_cfg(), **menu)
        self.fmt.set(self.cfg.get("formato") if self.cfg.get("formato") in FORMATOS else "MP3 (320 kbps)")
        self.fmt.pack(side="left")

        f2 = ctk.CTkFrame(g, fg_color="transparent")
        f2.grid(row=1, column=0, columnspan=2, sticky="ew", padx=14, pady=(2, 8))
        self.carpeta = tk.StringVar(value=self.cfg.get("carpeta") or str(SALIDA_POR_DEFECTO))
        ctk.CTkLabel(f2, text="Carpeta", font=F(12), text_color=MUT).pack(side="left", padx=(0, 6))
        ctk.CTkLabel(f2, textvariable=self.carpeta, font=F(12), text_color=FG, anchor="w").pack(side="left", fill="x",
                                                                                               expand=True)
        b = dict(fg_color=CARD2, hover_color=HOV, text_color=FG, font=F(12))
        ctk.CTkButton(f2, text="📁 Abrir carpeta", command=self.abrir_carpeta, width=130, **b).pack(side="right")
        ctk.CTkButton(f2, text="Cambiar…", command=self.cambiar_carpeta, width=90, **b).pack(side="right", padx=6)

        f3 = ctk.CTkFrame(g, fg_color="transparent")
        f3.grid(row=2, column=0, columnspan=2, sticky="ew", padx=14, pady=(2, 8))
        self.boton = ctk.CTkButton(f3, text="●  GRABAR", command=self.alternar, fg_color=ROJO, hover_color=ROJO_H,
                                   text_color="white", font=F(16, True), width=230, height=46)
        self.boton.pack(side="left")
        self.reloj = ctk.CTkLabel(f3, text="00:00", font=F(30, True), text_color=FG, width=150)
        self.reloj.pack(side="left", padx=14)
        self.nivel = ctk.CTkProgressBar(f3, height=10, progress_color=AC, fg_color=CARD2)
        self.nivel.set(0)
        self.nivel.pack(side="left", fill="x", expand=True, padx=(0, 4))
        # debajo de grabar: la onda en vivo de lo que se va grabando
        self.vivo = tk.Canvas(g, bg=CARD2, highlightthickness=0, height=120)
        self.vivo.grid(row=3, column=0, columnspan=2, sticky="nsew", padx=14, pady=(0, 6))
        self.vivo.bind("<Configure>", lambda e: self._dibujar_vivo())
        self.estado = ctk.CTkLabel(g, text="Listo. Pulsa GRABAR (o la barra espaciadora) y reproduce lo que quieras grabar.",
                                   font=F(12), text_color=MUT, anchor="w")
        self.estado.grid(row=4, column=0, columnspan=2, sticky="ew", padx=16, pady=(0, 8))

        abajo = ctk.CTkFrame(self, fg_color="transparent")
        abajo.grid(row=2, column=0, sticky="nsew", padx=16, pady=(0, 14))
        abajo.grid_columnconfigure(1, weight=1)
        abajo.grid_rowconfigure(0, weight=1)
        lst = ctk.CTkFrame(abajo, fg_color=CARD, corner_radius=14, width=300)
        lst.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        lst.grid_propagate(False)
        lst.grid_columnconfigure(0, weight=1)
        lst.grid_columnconfigure(1, weight=1)
        lst.grid_rowconfigure(2, weight=1)
        ctk.CTkLabel(lst, text="🎧 Tus grabaciones", font=F(13, True), text_color=FG).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=14, pady=(12, 4))
        ctk.CTkButton(lst, text="＋  Añadir audios", command=self.pedir, fg_color=AC, hover_color=AC_H,
                      text_color=AC_TXT, font=F(13, True)).grid(row=1, column=0, columnspan=2, sticky="ew", padx=12,
                                                                 pady=(0, 8))
        caja = tk.Frame(lst, bg=CARD2)
        caja.grid(row=2, column=0, columnspan=2, sticky="nsew", padx=12, pady=(0, 8))
        caja.grid_columnconfigure(0, weight=1)
        caja.grid_rowconfigure(0, weight=1)
        self.lista = tk.Listbox(caja, bg=CARD2, fg=FG, selectbackground="#2f6f4b", selectforeground="white",
                                highlightthickness=0, bd=0, activestyle="none", font=("Segoe UI", 10),
                                selectmode="extended", exportselection=False)
        self.lista.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)
        sb = ctk.CTkScrollbar(caja, command=self.lista.yview, fg_color=CARD2, button_color=HOV,
                              button_hover_color="#4a4966")
        sb.grid(row=0, column=1, sticky="ns")
        self.lista.configure(yscrollcommand=sb.set)
        self.lista.bind("<<ListboxSelect>>", lambda e: self._sel_cambio())
        self.lista.bind("<Delete>", lambda e: self.eliminar())
        self.lista.bind("<F2>", lambda e: self.renombrar())
        self.vacia = ctk.CTkLabel(caja, text="Aún no hay grabaciones.\n\nGraba algo o arrastra aquí\naudios para "
                                             "recortarlos\no cambiarles el formato.", font=F(12), text_color=MUT,
                                  fg_color=CARD2)
        bb = dict(fg_color=CARD2, hover_color=HOV, text_color=FG, font=F(12), height=30)
        ctk.CTkButton(lst, text="✏ Renombrar", command=self.renombrar, **bb).grid(row=3, column=0, sticky="ew",
                                                                                padx=(12, 3), pady=(0, 6))
        ctk.CTkButton(lst, text="📂 Ver en carpeta", command=self.ver_en_carpeta, **bb).grid(row=3, column=1, sticky="ew",
                                                                                           padx=(3, 12), pady=(0, 6))
        ctk.CTkButton(lst, text="✕ Quitar de la lista", command=self.quitar, **bb).grid(row=4, column=0, sticky="ew",
                                                                                      padx=(12, 3), pady=(0, 12))
        ctk.CTkButton(lst, text="🗑 Eliminar", command=self.eliminar, fg_color="#3a1d24", hover_color="#5a2633",
                      text_color="#ffb3bd", font=F(12), height=30).grid(row=4, column=1, sticky="ew", padx=(3, 12),
                                                                         pady=(0, 12))
        self.editor = Editor(abajo, self)
        self.editor.grid(row=0, column=1, sticky="nsew")

        if self.dnd_ok:
            for w in (self, self.lista, self.vacia, self.editor.cv, self.vivo):
                try:
                    w.drop_target_register(DND_FILES)
                    w.dnd_bind("<<Drop>>", self._soltar)
                except Exception:
                    pass

    # ---------------------------------------------------------------- ajustes y carpeta
    def guardar_cfg(self):
        d = dict(self.cfg)
        d.update({"dispositivo": self.dev.get(), "formato": self.fmt.get(), "carpeta": self.carpeta.get(),
                  "formato_editar": self.editor.fmt.get() if hasattr(self, "editor") else d.get("formato_editar", IGUAL),
                  "extras": [str(p) for p in self.extras]})
        self.cfg = d
        guardar(d)

    def cambiar_carpeta(self):
        d = filedialog.askdirectory(initialdir=self.carpeta.get(), parent=self)
        if d:
            self.carpeta.set(d)
            self.guardar_cfg()
            self.refrescar_lista()

    def abrir_carpeta(self):
        c = Path(self.carpeta.get())
        c.mkdir(parents=True, exist_ok=True)
        if self.ultimo and Path(self.ultimo).exists():
            subprocess.Popen(["explorer", "/select,", str(self.ultimo)])
        else:
            os.startfile(str(c))

    # ---------------------------------------------------------------- lista de grabaciones
    def sonido(self, ruta: Path) -> Sonido:
        k = norm(ruta)
        s = self.cache.get(k)
        if s is None:
            s = self.cache[k] = Sonido(ruta)

            def cargar_sonido():
                s.cargar()
                self.q.put(lambda: (self.editor.cargado(s), self._marcar(s)))

            s.hilo = threading.Thread(target=cargar_sonido, daemon=True)
            s.hilo.start()
        return s

    def soltar(self, rutas):
        """Antes de borrar o renombrar: que nadie tenga el archivo abierto (leyendo su onda o sonando)."""
        self.editor.parar()
        for p in rutas:
            s = self.cache.get(norm(p))
            if s is not None and s.hilo is not None and s.hilo.is_alive():
                self.configure(cursor="watch")
                self.update_idletasks()
                s.hilo.join(timeout=30)
                self.configure(cursor="")

    def _marcar(self, s: Sonido):
        for i, p in enumerate(self.rutas):
            if norm(p) == norm(s.ruta):
                self.lista.delete(i)
                self.lista.insert(i, self._etiqueta(p))
                self._color(i, p)
                if p in getattr(self, "_sel", []):
                    self.lista.selection_set(i)
                break

    def _en_carpeta(self, p: Path) -> bool:
        try:
            return norm(Path(p).parent) == norm(self.carpeta.get())
        except Exception:
            return False

    def _etiqueta(self, p: Path) -> str:
        s = self.cache.get(norm(p))
        dur = "   ·  %s" % fmt_t(s.dur).split(".")[0] if s is not None and s.listo else ""
        return ("🎙 " if self._en_carpeta(p) else "🎵 ") + p.name + dur

    def _color(self, i, p):
        if not self._en_carpeta(p):
            self.lista.itemconfig(i, fg=EXTRA_FG)

    def refrescar_lista(self, seleccionar: list[Path] | None = None):
        c = Path(self.carpeta.get())
        en_carpeta = []
        try:
            if c.is_dir():
                en_carpeta = sorted((p for p in c.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS),
                                    key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            pass
        vistos = {norm(p) for p in en_carpeta}
        extras = []
        for p in self.extras:
            if p.is_file() and norm(p) not in vistos:
                vistos.add(norm(p))
                extras.append(p)
        self.extras = extras
        antes = seleccionar if seleccionar is not None else getattr(self, "_sel", [])
        quiero = {norm(p) for p in antes}
        self.rutas = en_carpeta + extras
        self.lista.delete(0, "end")
        primero = None
        for i, p in enumerate(self.rutas):
            self.lista.insert("end", self._etiqueta(p))
            self._color(i, p)
            if norm(p) in quiero:
                self.lista.selection_set(i)
                primero = i if primero is None else primero
        if primero is not None:
            self.lista.see(primero)
            self.lista.activate(primero)
        if self.rutas:
            self.vacia.place_forget()
        else:
            self.vacia.place(relx=0.5, rely=0.5, anchor="center")
        vivos = {norm(p) for p in self.rutas}
        for k in [k for k in self.cache if k not in vivos]:
            del self.cache[k]
        self._sel_cambio()

    def _seleccion(self) -> list[Path]:
        return [self.rutas[i] for i in self.lista.curselection() if i < len(self.rutas)]

    def _sel_cambio(self):
        sel = self._seleccion()
        self._sel = sel
        principal = None
        if sel:
            try:
                act = self.rutas[self.lista.index("active")]
                principal = act if act in sel else sel[0]
            except Exception:
                principal = sel[0]
            if len(sel) == 1:
                principal = sel[0]
        self.editor.mostrar(sel, principal)

    def pedir(self):
        tipos = [("Audios y videos", " ".join("*" + e for e in AUDIO_EXTS + VIDEO_EXTS)), ("Todos", "*.*")]
        r = filedialog.askopenfilenames(parent=self, title="Añadir audios", filetypes=tipos)
        if r:
            self.añadir(list(r))

    def _soltar(self, event):
        try:
            rutas = list(self.tk.splitlist(event.data))
        except Exception:
            return
        self.añadir(rutas)

    def añadir(self, rutas):
        nuevos = []
        for r in rutas:
            p = Path(r)
            if p.is_dir():
                for raiz, _d, nombres in os.walk(p):
                    nuevos += [Path(raiz) / n for n in sorted(nombres) if Path(n).suffix.lower() in AUDIO_EXTS]
            elif p.is_file() and p.suffix.lower() in AUDIO_EXTS + VIDEO_EXTS:
                nuevos.append(p)
        if not nuevos:
            self.editor.aviso("Eso no parece un audio (o un video con audio).")
            return
        conocidos = {norm(x) for x in self.rutas}
        for p in nuevos:
            if norm(p) not in conocidos and not self._en_carpeta(p):
                self.extras.append(p)
                conocidos.add(norm(p))
        self.guardar_cfg()
        self.refrescar_lista(seleccionar=nuevos[:1] if len(nuevos) == 1 else nuevos)
        anotar("ACCION", "Añadir %d audio(s): %s" % (len(nuevos), ", ".join(str(p) for p in nuevos[:10])))

    def archivos_cambiados(self, nuevos: list[Path], quitados: list[Path]):
        """Tras guardar/convertir: lo nuevo aparece (y queda elegido), lo que fue a la papelera desaparece."""
        for p in quitados:
            self.cache.pop(norm(p), None)
            self.extras = [x for x in self.extras if norm(x) != norm(p)]
        for p in nuevos:
            self.cache.pop(norm(p), None)
            if not self._en_carpeta(p) and all(norm(x) != norm(p) for x in self.extras):
                self.extras.append(p)
        self.guardar_cfg()
        self.refrescar_lista(seleccionar=nuevos or None)
        if nuevos:
            self.ultimo = nuevos[0]

    def renombrar(self):
        sel = self._seleccion()
        if len(sel) != 1:
            self.editor.aviso("Elige una sola grabación para renombrarla.")
            return
        p = sel[0]
        if self.grabando and self.wav and norm(p) == norm(self.wav):
            return
        nuevo = simpledialog.askstring("Renombrar", "Nuevo nombre:", initialvalue=p.stem, parent=self)
        if not nuevo or not nuevo.strip() or nuevo.strip() == p.stem:
            return
        nuevo = nuevo.strip()
        if any(c in nuevo for c in '\\/:*?"<>|'):
            messagebox.showwarning("Renombrar", 'El nombre no puede llevar \\ / : * ? " < > |', parent=self)
            return
        dst = p.with_name(nuevo + p.suffix)
        if dst.exists() and norm(dst) != norm(p):
            messagebox.showwarning("Renombrar", "Ya hay un archivo con ese nombre.", parent=self)
            return
        self.soltar([p])
        try:
            p.rename(dst)
        except OSError as e:
            messagebox.showerror("Renombrar", "No pude renombrarlo:\n%s" % e, parent=self)
            return
        s = self.cache.pop(norm(p), None)
        if s is not None:
            s.ruta = dst
            self.cache[norm(dst)] = s
        self.extras = [dst if norm(x) == norm(p) else x for x in self.extras]
        if self.ultimo and norm(self.ultimo) == norm(p):
            self.ultimo = dst
        self.guardar_cfg()
        anotar("ACCION", "Renombrar %s -> %s" % (p, dst.name))
        self.refrescar_lista(seleccionar=[dst])

    def ver_en_carpeta(self):
        sel = self._seleccion()
        if sel:
            subprocess.Popen(["explorer", "/select,", str(sel[0])])
        else:
            self.abrir_carpeta()

    def quitar(self):
        sel = self._seleccion()
        if not sel:
            return
        de_carpeta = [p for p in sel if self._en_carpeta(p)]
        quitar = {norm(p) for p in sel if not self._en_carpeta(p)}
        self.extras = [x for x in self.extras if norm(x) not in quitar]
        self.guardar_cfg()
        self.refrescar_lista(seleccionar=[])
        if de_carpeta:
            self.editor.aviso("Las grabaciones de tu carpeta siempre salen en la lista: para quitarlas usa 🗑 Eliminar "
                              "(van a la papelera). El archivo no se borra con «Quitar de la lista».")

    def eliminar(self):
        sel = self._seleccion()
        if not sel:
            return
        txt = "«%s»" % sel[0].name if len(sel) == 1 else "%d archivos" % len(sel)
        if not messagebox.askyesno("Eliminar", "¿Mando %s a la papelera de reciclaje?\n(Lo puedes recuperar desde la "
                                               "papelera.)" % txt, parent=self):
            return
        self.soltar(sel)
        fallos = [p for p in sel if not a_papelera(p)]
        hechos = [p for p in sel if p not in fallos]
        anotar("ACCION", "A la papelera: %s" % ", ".join(str(p) for p in hechos))
        self.archivos_cambiados([], hechos)
        self.refrescar_lista(seleccionar=[])
        self.editor.aviso("🗑 %d a la papelera" % len(hechos) + ("  ·  ⚠ no pude con: %s" % ", ".join(p.name for p in fallos)
                                                                if fallos else ""))

    # ---------------------------------------------------------------- grabar
    def _espacio(self, e):
        w = self.focus_get()
        if isinstance(w, (tk.Entry, tk.Text, tk.Spinbox)):
            return
        self.alternar()

    def alternar(self):
        if self.convirtiendo:
            return
        if not self.grabando:
            self.empezar()
        else:
            self.terminar()

    def empezar(self):
        nombre = self.dev.get()
        indice = next((i for n, i in self.devs if n == nombre), None)
        if indice is None:
            messagebox.showwarning("Grabadora", "No hay ninguna salida de audio que grabar.", parent=self)
            return
        c = Path(self.carpeta.get())
        try:
            c.mkdir(parents=True, exist_ok=True)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Grabadora", "No puedo usar esa carpeta:\n%s" % e, parent=self)
            return
        self.guardar_cfg()
        self.editor.parar()
        self.base = "Grabacion " + time.strftime("%Y-%m-%d %H-%M-%S")
        self.wav = c / (self.base + ".wav.tmp")
        self.rec.empezar(indice, self.wav)
        self.grabando = True
        self.tiempo_ini = time.time()
        self.boton.configure(text="■  PARAR", fg_color="#2b2a3a", hover_color="#3a3950")
        self.estado.configure(text="Grabando… (la onda se mueve cuando suena algo). Barra espaciadora = parar.")
        self.dev.configure(state="disabled")
        self.fmt.configure(state="disabled")
        anotar("ACCION", "Grabar: %s -> %s" % (nombre, self.wav))

    def terminar(self):
        self.grabando = False
        self.rec.detener()
        self.boton.configure(text="Guardando…", fg_color="#2b2a3a", state="disabled")
        self.convirtiendo = True
        if self.rec.err:
            self.estado.configure(text="Error al grabar: " + self.rec.err)
        fmt = self.fmt.get()
        threading.Thread(target=self.convertir, args=(fmt,), daemon=True).start()

    def convertir(self, fmt):
        ext, cod = FORMATOS.get(fmt, FORMATOS["MP3 (320 kbps)"])
        wav = Path(self.wav)
        final = wav.with_name(self.base + ext)
        msg = ""
        try:
            if not wav.exists() or wav.stat().st_size < 100:
                raise RuntimeError("no se grabó nada (¿está sonando algo en esa salida?)")
            if ext == ".wav":
                wav.replace(final)
            else:
                ok, _ = ffmpeg(["-f", "wav", "-i", str(wav), *cod, "-metadata", "title=" + self.base, str(final)])
                if not ok or not final.exists():
                    final = wav.with_name(self.base + ".wav")          # sin ffmpeg o fallo: se deja el WAV
                    wav.replace(final)
                    msg = " (no pude convertir; lo dejé en WAV)"
                else:
                    wav.unlink(missing_ok=True)
            self.ultimo = final
            mb = final.stat().st_size / 1048576
            msg = "✅ Guardado: %s (%.1f MB)%s" % (final.name, mb, msg)
        except Exception as e:  # noqa: BLE001
            msg = "⚠ " + str(e)
            final = None
            try:
                wav.unlink(missing_ok=True)
            except Exception:
                pass
        self.q.put(lambda: self.fin(msg, final))

    def fin(self, msg, final):
        self.convirtiendo = False
        self.boton.configure(text="●  GRABAR", fg_color=ROJO, hover_color=ROJO_H, state="normal")
        self.estado.configure(text=msg)
        self.dev.configure(state="normal")
        self.fmt.configure(state="normal")
        self.nivel.set(0)
        anotar("ACCION", "Grabación: %s" % msg)
        if final is not None:
            self.refrescar_lista(seleccionar=[final])

    def _dibujar_vivo(self):
        cv = self.vivo
        cv.delete("all")
        w, h = cv.winfo_width(), cv.winfo_height()
        if w < 40 or h < 40:
            return
        pk = self.rec.picos
        n = len(pk)
        if not n:
            cv.create_text(w / 2, h / 2, fill=MUT, font=("Segoe UI", 11), justify="center",
                           text="Aquí verás la onda del audio mientras grabas" if not self.grabando
                           else "Grabando… aún no suena nada")
            if not self.grabando:
                return
        mapa = 22
        top, bot = 18, h - mapa - 8
        mid = (top + bot) / 2
        alto = (bot - top) / 2
        cv.create_line(6, mid, w - 6, mid, fill="#34334a")
        paso = 4
        cab = max(1, (w - 12) // paso)
        ult = pk[-cab:]
        x0 = 6 if n < cab else w - 6 - len(ult) * paso
        for i, p in enumerate(ult):
            hh = max(1.0, (p ** 0.6) * alto)
            x = x0 + i * paso
            cv.create_rectangle(x, mid - hh, x + paso - 1, mid + hh, outline="",
                                fill=AC if p > 0.01 else "#3b3a4d")
        segs = cab * self.rec.trozo
        cv.create_text(8, 8, anchor="w", fill=MUT, font=("Segoe UI", 8),
                       text=("en vivo · últimos %d s" % segs) if self.grabando else "última grabación · últimos %d s" % segs)
        # toda la grabación, en pequeño
        y0, y1 = h - mapa, h - 4
        cv.create_rectangle(6, y0, w - 6, y1, fill="#1e1d2b", outline="")
        if n:
            arr = np.asarray(pk, dtype=np.float32)
            cols = int(max(1, min(n, (w - 12) // 2)))
            ed = np.linspace(0, n, cols + 1).astype(np.int64)[:-1]
            m = np.maximum.reduceat(arr, ed)
            ym = (y0 + y1) / 2
            dx = (w - 12) / cols
            for i, p in enumerate(m):
                hh = max(0.5, (float(p) ** 0.6) * (y1 - y0) / 2)
                x = 6 + i * dx
                cv.create_line(x, ym - hh, x, ym + hh, fill="#6fcf97" if p > 0.01 else "#3b3a4d")
            if n > cab:                          # lo que se ve arriba, marcado en el mapa
                xa = 6 + (n - cab) / n * (w - 12)
                cv.create_rectangle(xa, y0, w - 6, y1, outline=AMAR)
            t = n * self.rec.trozo
            cv.create_text(w - 8, 8, anchor="e", fill=MUT, font=("Segoe UI", 8),
                           text="toda la grabación abajo · %d:%02d" % (t // 60, t % 60))

    def tic(self):
        try:
            while True:
                try:
                    f = self.q.get_nowait()
                except queue.Empty:
                    break
                try:
                    f()
                except Exception:  # noqa: BLE001
                    anotar("ERROR", traceback.format_exc())
            if self.grabando:
                t = int(time.time() - self.tiempo_ini)
                self.reloj.configure(text="%02d:%02d" % (t // 60, t % 60) if t < 3600 else
                                     "%d:%02d:%02d" % (t // 3600, t % 3600 // 60, t % 60))
                self.nivel.set(min(1.0, self.rec.nivel * 1.4))
                self._dibujar_vivo()
                if self.rec.err:
                    self.terminar()
            self.editor.tic()
        except Exception:  # noqa: BLE001
            anotar("ERROR", traceback.format_exc())
        self.after(70, self.tic)

    # ---------------------------------------------------------------- cerrar
    def cerrar(self):
        if self.grabando:
            if not messagebox.askyesno("Grabadora", "Estás grabando. ¿Parar, guardar y salir?", parent=self):
                return
            self.grabando = False
            self.rec.detener()
            try:
                self.convertir_sync()
            except Exception:
                pass
        self.editor.parar()
        for k in (0, 1):
            try:
                (Path(tempfile.gettempdir()) / ("grabadora_prev_%d_%d.wav" % (os.getpid(), k))).unlink(missing_ok=True)
            except OSError:
                pass
        self.guardar_cfg()
        self.destroy()

    def convertir_sync(self):
        # al cerrar: se guarda lo grabado (WAV) sin esperar a ffmpeg
        wav = Path(self.wav)
        if wav.exists() and wav.stat().st_size > 100:
            wav.replace(wav.with_name(self.base + ".wav"))


def main():
    ctk.set_appearance_mode("dark")
    app = App()
    app.mainloop()
    os._exit(0)


if __name__ == "__main__":
    main()

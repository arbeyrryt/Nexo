"""
Crisálida — convertidor de formatos de video.
Convierte lotes de videos entre H.264, H.265/HEVC, AV1, VP9 y ProRes
conservando exactamente el mismo nombre de archivo, en una carpeta de destino.
Los archivos originales nunca se modifican.
"""
from __future__ import annotations

import nexo_rutas  # noqa: F401  (carpetas de Nexo)
import ctypes
import json
import os
import queue
import shutil
import sys
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

try:   # registro de Nexo: qué se hizo, errores y cómo se cerró (NEXO\datos\logs)
    import sys as _s
    from pathlib import Path as _P
    _s.path += [str(p / "comun") for p in _P(__file__).resolve().parents if (p / "comun" / "nexo_registro.py").exists()]
    import nexo_registro
    nexo_registro.iniciar("crisalida")
    nexo_registro.vigilar_tk()
except Exception:
    nexo_registro = None

try:   # estado y avisos comunes de Nexo (cola guardada, aviso de Windows)
    import sys as _s2
    from pathlib import Path as _P2
    _s2.path += [str(p / "comun") for p in _P2(__file__).resolve().parents
                 if (p / "comun" / "nexo_estado.py").exists()]
    import nexo_estado
except Exception:
    nexo_estado = None

import customtkinter as ctk

import motor
import ventanas
from motor import (AUDIO_MODES, AUDIO_TRACKS, CODECS, CONTAINERS, FPS_LIMITS, HW_VENDORS,
                   QUALITIES, RESOLUTIONS, SORT_MODES, SPEEDS, ConversionCancelled, Converter,
                   Settings)

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    _DND = True
except Exception:  # la app sigue funcionando sin arrastrar y soltar
    _DND = False

APP_NAME = "Crisálida"
APP_TAGLINE = "Convertidor de formatos de video"
import nexo_rutas
_APPDATA = nexo_rutas.DATOS
CONFIG_DIR = _APPDATA / "Crisalida"
CONFIG_FILE = CONFIG_DIR / "config.json"
OLD_CONFIG_FILE = _APPDATA / "ConversorVideo" / "config.json"  # versión anterior
QUEUE_FILE = CONFIG_DIR / "cola.json"   # videos pendientes, para retomar si se interrumpe

ACCENT = "#7C5CFF"
ACCENT_HOVER = "#6A4AE8"
BG = "#121318"
CARD = "#1B1D24"
CARD2 = "#23262F"
TEXT = "#E8E9EE"
MUTED = "#8B8FA3"
OK = "#3DDC97"
WARN = "#FFB547"
ERR = "#FF5C7A"
INFO = "#5CB8FF"

CODEC_LABEL = {
    "h264": "H.264", "hevc": "HEVC", "av1": "AV1", "vp9": "VP9", "vp8": "VP8",
    "prores": "ProRes", "mpeg4": "MPEG-4", "mpeg2video": "MPEG-2", "mpeg1video": "MPEG-1",
    "wmv3": "WMV", "wmv2": "WMV", "vc1": "VC-1", "dnxhd": "DNxHD", "mjpeg": "MJPEG",
    "theora": "Theora", "flv1": "FLV", "h263": "H.263", "msmpeg4v3": "DivX",
}

# Avisos de peso (columna «Estado», solo mientras el video está en espera)
ADV_TEXT = {"heavy": "⚠ Saldría más pesado", "noneed": "No hace falta aligerarlo"}
SKIP_TEXT = "Omitido: no conviene convertirlo"
# Estados de un video que todavía no se ha convertido (se le pueden poner avisos)
IDLE_STATUS = {"En espera", "Cancelado", SKIP_TEXT, *ADV_TEXT.values()}

TRIM_SKIP = "Omitido: el recorte lo deja vacío"
WATCH_INTERVAL_MS = 5000
PARALLEL_CHOICES = ["2 a la vez", "3 a la vez"]

# Perfiles incluidos (el usuario puede guardar los suyos en la pestaña Extras)
BUILTIN_PROFILES = {
    "Peso similar (AV1)": {"codec": "av1", "container": "same", "calidad": QUALITIES[0],
                           "resolucion": RESOLUTIONS[0], "audio": 0, "audio_tracks": 0, "fps": 0},
    "Archivar grabaciones al 25% (AV1)": {"codec": "av1", "container": "same",
                                          "calidad": QUALITIES[5], "porcentaje": 25,
                                          "resolucion": RESOLUTIONS[0], "audio": 0, "fps": 0},
    "Compartir en 1080p (H.264 · MP4)": {"codec": "h264", "container": ".mp4",
                                         "calidad": QUALITIES[3], "resolucion": RESOLUTIONS[3],
                                         "audio": 1, "fps": 0},
    "Preparar para editar": {"codec": "h264intra", "container": ".mov", "accel": "cpu",
                             "calidad": QUALITIES[2], "speed": 2,
                             "resolucion": RESOLUTIONS[0], "audio": 0, "audio_tracks": 0,
                             "fps": 0},
}


def parse_seconds(text: str) -> float:
    """'90', '1:30', '1:02:03' o '1:30,5' -> segundos. Texto vacío = 0. ValueError si no vale."""
    t = text.strip().replace(",", ".")
    if not t:
        return 0.0
    parts = t.split(":")
    if len(parts) > 3:
        raise ValueError(text)
    total = 0.0
    for p in parts:
        v = float(p)
        if not 0 <= v < 1e7:  # también descarta nan e inf
            raise ValueError(text)
        total = total * 60 + v
    return total


ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def keep_awake(on: bool):
    try:
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def fmt_size(n: int) -> str:
    if n <= 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def fmt_time(sec: float) -> str:
    if sec <= 0:
        return "-"
    sec = int(round(sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def resource(name: str) -> Path | None:
    for d in motor._base_dirs():
        p = d / name
        if p.exists():
            return p
    return None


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

        ctk.set_appearance_mode("dark")
        self.title(APP_NAME)
        self.geometry("1440x880")
        self.minsize(1200, 740)
        self.configure(fg_color=BG)
        ico = resource("icono.ico")
        if ico:
            try:
                self.iconbitmap(str(ico))
            except Exception:
                pass

        self.q: queue.Queue = queue.Queue()
        self.items: dict[str, dict] = {}   # iid -> {"path", "info", "status"}
        self.paths: set[str] = set()
        self.pending_probes = 0
        self.probe_pool = ThreadPoolExecutor(max_workers=4)
        self.hw: dict[str, set[str]] = {"h264": set(), "hevc": set(), "av1": set()}
        self.hw_ready = False
        self.worker: threading.Thread | None = None
        self.running = False
        # Conversión: un Converter por video en curso (puede haber varios a la vez)
        self.cancel_flag = threading.Event()
        self.conv_lock = threading.Lock()
        self.active_convs: set[Converter] = set()
        self.current_tmps: set[Path] = set()
        self.paused = False
        self.pause_total = 0.0          # segundos acumulados en pausa
        self.pause_since = 0.0
        self.results: list[dict] = []   # resultado de cada video del lote en curso
        self.run_opts: dict = {}
        self.run_settings = Settings()
        self._cur_text = ""
        self.queue_pending: list[str] = []
        self.queue_cfg: dict = {}
        self.queue_trim: list[str] = ["", ""]
        self._resume_start = False      # tras retomar una sesión, empezar al terminar el análisis
        self.user_cancelled = False
        # Carpeta vigilada
        self.watch_known: set[str] = set()
        self.watch_wait: dict[str, int] = {}
        self.watch_new = 0
        self.watch_job = None
        self._iid_counter = 0
        self.closing = False

        # Estimación del peso: se miden muestras reales en segundo plano
        self.est_cache: dict[tuple, float] = {}     # clave de ajustes -> bitrate de video medido
        self.est_gen = 0                            # cambia cada vez que cambian los ajustes
        self.est_lock = threading.Lock()
        self.est_tasks: list[tuple] = []
        self.est_event = threading.Event()
        self.est_bytes: dict[str, int] = {}         # iid -> bytes estimados
        self.est_flag: dict[str, str] = {}          # iid -> "heavy" | "noneed" | ""
        self._est_refresh_pending = False
        threading.Thread(target=self._est_loop, daemon=True).start()

        self.cfg = self._load_cfg()
        self._fonts()
        self._style_tree()
        self._build()
        self._apply_cfg()

        threading.Thread(target=self._detect_hw, daemon=True).start()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll)
        self.after(900, self._offer_resume)

    # ------------------------------------------------------------------ UI
    def _fonts(self):
        self.f_title = ctk.CTkFont(family="Segoe UI", size=24, weight="bold")
        self.f_sub = ctk.CTkFont(family="Segoe UI", size=13)
        self.f_h = ctk.CTkFont(family="Segoe UI", size=15, weight="bold")
        self.f_lbl = ctk.CTkFont(family="Segoe UI", size=12)
        self.f_btn = ctk.CTkFont(family="Segoe UI", size=13, weight="bold")
        self.f_big = ctk.CTkFont(family="Segoe UI", size=16, weight="bold")

    def _style_tree(self):
        st = ttk.Style(self)
        try:
            st.theme_use("clam")
        except tk.TclError:
            pass
        st.configure("V.Treeview", background=CARD, fieldbackground=CARD, foreground=TEXT,
                     rowheight=32, borderwidth=0, font=("Segoe UI", 10))
        st.map("V.Treeview", background=[("selected", "#3A3360")],
               foreground=[("selected", "#FFFFFF")])
        st.configure("V.Treeview.Heading", background=CARD2, foreground=MUTED, relief="flat",
                     borderwidth=0, font=("Segoe UI Semibold", 10), padding=(8, 6))
        st.map("V.Treeview.Heading", background=[("active", "#2C303B")])
        st.layout("V.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        st.configure("V.Vertical.TScrollbar", background=CARD2, troughcolor=CARD,
                     bordercolor=CARD, arrowcolor=MUTED, gripcount=0)

    def _btn(self, parent, text, cmd, primary=False, width=130, **kw):
        if primary:
            return ctk.CTkButton(parent, text=text, command=cmd, width=width, height=36,
                                 corner_radius=10, fg_color=ACCENT, hover_color=ACCENT_HOVER,
                                 font=self.f_btn, **kw)
        return ctk.CTkButton(parent, text=text, command=cmd, width=width, height=36,
                             corner_radius=10, fg_color=CARD2, hover_color="#2E323D",
                             border_width=1, border_color="#30343F", text_color=TEXT,
                             font=self.f_lbl, **kw)

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # --- Cabecera
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=24, pady=(18, 8))
        head.grid_columnconfigure(1, weight=1)
        logo = None
        png = resource("icono.png")
        if png:
            try:
                from PIL import Image
                self._logo_img = ctk.CTkImage(Image.open(png), size=(50, 50))
                logo = ctk.CTkLabel(head, text="", image=self._logo_img)
            except Exception:
                logo = None
        if logo is None:
            logo = ctk.CTkLabel(head, text="▶", width=46, height=46, corner_radius=12,
                                fg_color=ACCENT, text_color="white",
                                font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"))
        logo.grid(row=0, column=0, rowspan=2, padx=(0, 14))
        ctk.CTkLabel(head, text=APP_NAME, font=self.f_title, text_color=TEXT).grid(
            row=0, column=1, sticky="w")
        ctk.CTkLabel(head, text=f"{APP_TAGLINE}  ·  AV1 · HEVC · H.264 · VP9 · ProRes  —  "
                                "mismo nombre, originales intactos",
                     font=self.f_sub, text_color=MUTED).grid(row=1, column=1, sticky="w")
        self.hw_badge = ctk.CTkLabel(head, text="  Detectando GPU…  ", corner_radius=14,
                                     fg_color=CARD2, text_color=MUTED, font=self.f_lbl, height=30)
        self.hw_badge.grid(row=0, column=2, rowspan=2, sticky="e")

        # --- Cuerpo
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=24, pady=8)
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)

        # Lista de archivos
        left = ctk.CTkFrame(body, fg_color=CARD, corner_radius=16)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(1, weight=1)

        bar = ctk.CTkFrame(left, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 10))
        self.b_add = self._btn(bar, "＋  Añadir videos", self.add_files, primary=True, width=150)
        self.b_add.pack(side="left")
        self.b_addf = self._btn(bar, "📁  Añadir carpeta", self.add_folder, width=150)
        self.b_addf.pack(side="left", padx=8)
        self.b_rem = self._btn(bar, "Quitar selección", self.remove_selected, width=130)
        self.b_rem.pack(side="left")
        self.b_clr = self._btn(bar, "Limpiar lista", self.clear_list, width=110)
        self.b_clr.pack(side="left", padx=8)
        self.b_cmp = self._btn(bar, "🔍  Comparar", self.compare_selected, width=110,
                               state="disabled")
        self.b_cmp.pack(side="left")
        self.count_lbl = ctk.CTkLabel(bar, text="0 videos", text_color=MUTED, font=self.f_lbl)
        self.count_lbl.pack(side="right")

        tree_wrap = tk.Frame(left, bg=CARD, highlightthickness=0)
        tree_wrap.grid(row=1, column=0, sticky="nsew", padx=16, pady=(0, 10))
        tree_wrap.grid_columnconfigure(0, weight=1)
        tree_wrap.grid_rowconfigure(0, weight=1)
        cols = ("name", "fmt", "res", "dur", "size", "est", "status")
        self.tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", style="V.Treeview",
                                 selectmode="extended")
        heads = {"name": "Archivo", "fmt": "Formato actual", "res": "Resolución",
                 "dur": "Duración", "size": "Tamaño", "est": "Peso estimado",
                 "status": "Estado"}
        widths = {"name": 190, "fmt": 110, "res": 150, "dur": 62, "size": 76, "est": 130,
                  "status": 270}
        for c in cols:
            self.tree.heading(c, text=heads[c], anchor="w")
            self.tree.column(c, width=widths[c], anchor="w", stretch=(c in ("name", "status")),
                             minwidth=60)
        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview,
                           style="V.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        for tag, col in (("ok", OK), ("err", ERR), ("warn", WARN), ("work", INFO),
                         ("wait", TEXT), ("muted", MUTED), ("heavy", ERR), ("noneed", WARN)):
            self.tree.tag_configure(tag, foreground=col)
        self.tree.bind("<Delete>", lambda e: self.remove_selected())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._update_cmp_btn())
        self.tree.bind("<Double-1>", self._on_dbl)

        hint = ("Arrastra aquí tus videos o carpetas\no usa «Añadir videos»"
                if self.dnd_ok else "Usa «Añadir videos» o «Añadir carpeta»")
        self.empty_lbl = ctk.CTkLabel(tree_wrap, text="🎬\n\n" + hint, text_color=MUTED,
                                      font=ctk.CTkFont(family="Segoe UI", size=16),
                                      fg_color=CARD)
        self.empty_lbl.place(relx=0.5, rely=0.5, anchor="center")

        if self.dnd_ok:
            for w in (self, self.tree, self.empty_lbl):
                try:
                    w.drop_target_register(DND_FILES)
                    w.dnd_bind("<<Drop>>", self._on_drop)
                except Exception:
                    pass

        # Panel de ajustes
        right_card = ctk.CTkFrame(body, fg_color=CARD, corner_radius=16, width=395)
        right_card.grid(row=0, column=1, sticky="nsew")
        right_card.grid_propagate(False)
        right_card.grid_columnconfigure(0, weight=1)
        right_card.grid_rowconfigure(0, weight=1)
        self.tabs = ctk.CTkTabview(
            right_card, fg_color=CARD, corner_radius=12, text_color=TEXT,
            segmented_button_fg_color=CARD2, segmented_button_selected_color=ACCENT,
            segmented_button_selected_hover_color=ACCENT_HOVER,
            segmented_button_unselected_color=CARD2,
            segmented_button_unselected_hover_color="#2E323D")
        self.tabs.grid(row=0, column=0, sticky="nsew", padx=6, pady=(6, 8))
        self.tab_main = self.tabs.add("Ajustes")
        self.tab_extra = self.tabs.add("⚡ Extras")
        for t in (self.tab_main, self.tab_extra):
            t.grid_columnconfigure(0, weight=1)
            t.grid_rowconfigure(0, weight=1)
        right = ctk.CTkScrollableFrame(self.tab_main, fg_color=CARD, corner_radius=0,
                                       scrollbar_button_color=CARD2,
                                       scrollbar_button_hover_color="#3A3F4B")
        right.grid(row=0, column=0, sticky="nsew")
        right.grid_columnconfigure(0, weight=1)
        self.extras = ctk.CTkScrollableFrame(self.tab_extra, fg_color=CARD, corner_radius=0,
                                             scrollbar_button_color=CARD2,
                                             scrollbar_button_hover_color="#3A3F4B")
        self.extras.grid(row=0, column=0, sticky="nsew")
        self.extras.grid_columnconfigure(0, weight=1)

        self.codec_keys = list(CODECS.keys())
        self.cont_keys = list(CONTAINERS.keys())
        self.v_codec = ctk.StringVar()
        self.v_cont = ctk.StringVar()
        self.v_accel = ctk.StringVar()
        self.v_quality = ctk.StringVar()
        self.v_speed = ctk.StringVar()
        self.v_audio = ctk.StringVar()
        self.v_overwrite = ctk.StringVar()
        self.v_res = ctk.StringVar()

        r = 1
        chg = self._on_codec_change
        self.m_codec = self._option(right, r, "Convertir a (códec de video)",
                                    [CODECS[k] for k in self.codec_keys], self.v_codec,
                                    chg); r += 2
        self.m_cont = self._option(right, r, "Contenedor / extensión",
                                   [CONTAINERS[k] for k in self.cont_keys], self.v_cont,
                                   chg); r += 2
        self.m_res = self._option(right, r, "Resolución", RESOLUTIONS, self.v_res, chg); r += 2
        self.m_quality = self._option(right, r, "Calidad / tamaño", QUALITIES, self.v_quality,
                                      chg); r += 2

        # Deslizador del modo "Reducir a un % del original" (solo visible en ese modo)
        self.v_pct = tk.IntVar(value=60)
        self.pct_frame = ctk.CTkFrame(right, fg_color=CARD2, corner_radius=10)
        self.pct_frame.grid(row=r, column=0, sticky="ew", padx=(14, 8), pady=(8, 0))
        self.pct_frame.grid_columnconfigure(0, weight=1)
        self.pct_lbl = ctk.CTkLabel(self.pct_frame, text="", font=self.f_btn, text_color=TEXT,
                                    anchor="w")
        self.pct_lbl.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 0))
        steps = (motor.PERCENT_MAX - motor.PERCENT_MIN) // motor.PERCENT_STEP
        self.pct_slider = ctk.CTkSlider(self.pct_frame, from_=motor.PERCENT_MIN,
                                        to=motor.PERCENT_MAX, number_of_steps=steps,
                                        command=self._on_pct_change, button_color=ACCENT,
                                        button_hover_color=ACCENT_HOVER,
                                        progress_color=ACCENT, fg_color=BG)
        self.pct_slider.grid(row=1, column=0, sticky="ew", padx=12, pady=(4, 2))
        self.pct_hint = ctk.CTkLabel(self.pct_frame, text="", font=self.f_lbl,
                                     text_color=MUTED, anchor="w", justify="left",
                                     wraplength=265)
        self.pct_hint.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 8))
        self._pct_row = r
        r += 1

        # Meta de tamaño por video (solo visible en ese modo)
        self.v_target = ctk.StringVar(value="8")
        self.target_frame = ctk.CTkFrame(right, fg_color=CARD2, corner_radius=10)
        self.target_frame.grid(row=r, column=0, sticky="ew", padx=(14, 8), pady=(8, 0))
        self.target_frame.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(self.target_frame, text="Cada video pesará:", font=self.f_btn,
                     text_color=TEXT).grid(row=0, column=0, padx=(12, 6), pady=(10, 4))
        self.e_target = ctk.CTkEntry(self.target_frame, textvariable=self.v_target, width=80,
                                     height=30, fg_color=BG, border_color="#30343F",
                                     text_color=TEXT, font=self.f_lbl, justify="center")
        self.e_target.grid(row=0, column=1, sticky="w", pady=(10, 4))
        ctk.CTkLabel(self.target_frame, text="GB", font=self.f_btn, text_color=TEXT).grid(
            row=0, column=2, padx=(6, 12), pady=(10, 4))
        ctk.CTkLabel(self.target_frame, font=self.f_lbl, text_color=MUTED, anchor="w",
                     justify="left", wraplength=265,
                     text="Se aplica a cada video por separado. Si un video ya pesa menos que "
                          "esta meta, saldrá más pesado que el original: no te conviene."
                     ).grid(row=1, column=0, columnspan=3, sticky="ew", padx=12, pady=(0, 8))
        self.v_target.trace_add("write", lambda *_: self._on_target_change())
        r += 1

        self.m_accel = self._option(right, r, "Aceleración",
                                    ["Automático (GPU si hay)", "Solo CPU"], self.v_accel,
                                    chg); r += 2
        self.m_speed = self._option(right, r, "Velocidad", SPEEDS, self.v_speed, chg); r += 2
        self.m_audio = self._option(right, r, "Audio", AUDIO_MODES, self.v_audio, chg); r += 2
        self.v_atracks = ctk.StringVar()
        self.m_atracks = self._option(right, r, "Pistas de audio", AUDIO_TRACKS, self.v_atracks,
                                      chg); r += 2
        self.v_fps = ctk.StringVar()
        self.m_fps = self._option(right, r, "Fotogramas por segundo", FPS_LIMITS, self.v_fps,
                                  chg); r += 2

        # Recorte: segundos que se quitan al inicio y al final de cada video
        ctk.CTkLabel(right, text="Recortar (quita al inicio / al final de cada video)",
                     font=self.f_lbl, text_color=MUTED).grid(row=r, column=0, sticky="w",
                                                              padx=14, pady=(8, 1)); r += 1
        trim = ctk.CTkFrame(right, fg_color="transparent")
        trim.grid(row=r, column=0, sticky="ew", padx=(14, 8)); r += 1
        trim.grid_columnconfigure((1, 3), weight=1)
        self.v_trim_s, self.v_trim_e = ctk.StringVar(), ctk.StringVar()
        ctk.CTkLabel(trim, text="Inicio", font=self.f_lbl, text_color=MUTED).grid(
            row=0, column=0, padx=(0, 6))
        self.e_trim_s = ctk.CTkEntry(trim, textvariable=self.v_trim_s, height=30, width=70,
                                     fg_color=CARD2, border_color="#30343F", text_color=TEXT,
                                     font=self.f_lbl, placeholder_text="0:00")
        self.e_trim_s.grid(row=0, column=1, sticky="ew")
        ctk.CTkLabel(trim, text="Final", font=self.f_lbl, text_color=MUTED).grid(
            row=0, column=2, padx=(10, 6))
        self.e_trim_e = ctk.CTkEntry(trim, textvariable=self.v_trim_e, height=30, width=70,
                                     fg_color=CARD2, border_color="#30343F", text_color=TEXT,
                                     font=self.f_lbl, placeholder_text="0:00")
        self.e_trim_e.grid(row=0, column=3, sticky="ew")
        ctk.CTkLabel(right, text="Ej.: 30 (segundos) o 1:30. Vacío = no recortar.",
                     font=self.f_lbl, text_color=MUTED).grid(row=r, column=0, sticky="w",
                                                              padx=14, pady=(2, 0)); r += 1
        self.v_trim_s.trace_add("write", lambda *_: self._on_trim_change())
        self.v_trim_e.trace_add("write", lambda *_: self._on_trim_change())

        self.m_over = self._option(right, r, "Si el archivo ya existe en destino",
                                   ["Omitirlo", "Sobrescribirlo"], self.v_overwrite); r += 2

        self.v_verify = tk.BooleanVar(value=True)
        self.v_dates = tk.BooleanVar(value=True)
        self.v_notify = tk.BooleanVar(value=True)
        self.checks = []
        for var, txt in ((self.v_verify, "Verificar la calidad al terminar (VMAF)"),
                         (self.v_dates, "Conservar la fecha original del archivo"),
                         (self.v_notify, "Avisarme cuando termine")):
            cb = ctk.CTkCheckBox(right, text=txt, variable=var, font=self.f_lbl,
                                 text_color=TEXT, fg_color=ACCENT, hover_color=ACCENT_HOVER,
                                 checkbox_width=20, checkbox_height=20)
            cb.grid(row=r, column=0, sticky="w", padx=14, pady=(8, 0)); r += 1
            self.checks.append(cb)

        self.note_lbl = ctk.CTkLabel(right, text="", text_color=WARN, font=self.f_lbl,
                                     wraplength=290, justify="left")
        self.note_lbl.grid(row=r, column=0, sticky="w", padx=14, pady=(10, 4)); r += 1

        # Botón para quitar los videos que no conviene convertir (debajo de la lista,
        # aparece solo cuando hay alguno marcado en rojo o amarillo)
        self.b_noneed = ctk.CTkButton(left, text="", command=self.remove_not_worth, height=32,
                                      corner_radius=10, fg_color="#3A2E1A",
                                      hover_color="#4A3A20", text_color=WARN,
                                      font=self.f_lbl)
        self.b_noneed.grid(row=2, column=0, sticky="w", padx=16, pady=(0, 10))
        self.b_noneed.grid_remove()

        # Registro (debajo de la lista)
        self.log = ctk.CTkTextbox(left, fg_color=BG, text_color=MUTED, corner_radius=10,
                                  height=92, font=ctk.CTkFont(family="Consolas", size=11),
                                  wrap="word")
        self.log.grid(row=3, column=0, sticky="ew", padx=16, pady=(0, 16))
        self.log.configure(state="disabled")

        # --- Destino
        dest = ctk.CTkFrame(self, fg_color=CARD, corner_radius=16)
        dest.grid(row=2, column=0, sticky="ew", padx=24, pady=8)
        dest.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(dest, text="Carpeta de destino", font=self.f_h, text_color=TEXT).grid(
            row=0, column=0, padx=(20, 14), pady=14)
        self.v_dest = ctk.StringVar()
        self.e_dest = ctk.CTkEntry(dest, textvariable=self.v_dest, height=36, corner_radius=10,
                                   fg_color=BG, border_color="#30343F", text_color=TEXT,
                                   font=self.f_lbl,
                                   placeholder_text="Elige dónde guardar los videos convertidos")
        self.e_dest.grid(row=0, column=1, sticky="ew", pady=14)
        self.b_dest = self._btn(dest, "Elegir carpeta", self.choose_dest, width=130)
        self.b_dest.grid(row=0, column=2, padx=(10, 0))
        self._btn(dest, "Abrir", self.open_dest, width=80).grid(row=0, column=3, padx=(8, 20))

        # --- Progreso
        prog = ctk.CTkFrame(self, fg_color=CARD, corner_radius=16)
        prog.grid(row=3, column=0, sticky="ew", padx=24, pady=(8, 20))
        prog.grid_columnconfigure(0, weight=1)
        self.cur_lbl = ctk.CTkLabel(prog, text="Listo para convertir", font=self.f_lbl,
                                    text_color=TEXT, anchor="w")
        self.cur_lbl.grid(row=0, column=0, sticky="ew", padx=20, pady=(14, 2))
        self.pb_file = ctk.CTkProgressBar(prog, height=8, corner_radius=4,
                                          progress_color=INFO, fg_color=BG)
        self.pb_file.grid(row=1, column=0, sticky="ew", padx=20)
        self.pb_file.set(0)
        self.tot_lbl = ctk.CTkLabel(prog, text="Total: 0%", font=self.f_lbl,
                                    text_color=MUTED, anchor="w")
        self.tot_lbl.grid(row=2, column=0, sticky="ew", padx=20, pady=(8, 2))
        self.pb_total = ctk.CTkProgressBar(prog, height=12, corner_radius=6,
                                           progress_color=ACCENT, fg_color=BG)
        self.pb_total.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 16))
        self.pb_total.set(0)

        btns = ctk.CTkFrame(prog, fg_color="transparent")
        btns.grid(row=0, column=1, rowspan=4, padx=(0, 20), pady=14)
        self.b_start = ctk.CTkButton(btns, text="▶  Convertir", command=self.start,
                                     width=180, height=48, corner_radius=12, fg_color=ACCENT,
                                     hover_color=ACCENT_HOVER, font=self.f_big)
        self.b_start.pack(pady=(0, 6))
        self.b_pause = ctk.CTkButton(btns, text="⏸  Pausar", command=self.toggle_pause,
                                     width=180, height=30, corner_radius=10, fg_color=CARD2,
                                     hover_color="#2E323D", text_color=TEXT, state="disabled",
                                     font=self.f_lbl)
        self.b_pause.pack(pady=(0, 6))
        self.b_cancel = ctk.CTkButton(btns, text="Cancelar", command=self.cancel, width=180,
                                      height=30, corner_radius=10, fg_color=CARD2,
                                      hover_color="#4A2430", text_color=ERR, state="disabled",
                                      font=self.f_lbl)
        self.b_cancel.pack()
        self._build_extras()

    # ------------------------------------------------------------ Extras
    def _section(self, key: str, row: int, title: str, desc: str, var, command):
        """Tarjeta de la pestaña Extras: interruptor + descripción + cuerpo (visible al activar)."""
        card = ctk.CTkFrame(self.extras, fg_color=CARD2, corner_radius=12)
        card.grid(row=row, column=0, sticky="ew", padx=(6, 10), pady=6)
        card.grid_columnconfigure(0, weight=1)
        sw = ctk.CTkSwitch(card, text=title, variable=var, command=command, font=self.f_btn,
                           text_color=TEXT, progress_color=ACCENT, button_color="#FFFFFF",
                           button_hover_color="#DDDDEE", fg_color="#3A3F4B")
        sw.grid(row=0, column=0, sticky="w", padx=14, pady=(12, 2))
        ctk.CTkLabel(card, text=desc, font=self.f_lbl, text_color=MUTED, wraplength=270,
                     justify="left", anchor="w").grid(row=1, column=0, sticky="ew", padx=14,
                                                      pady=(0, 6))
        body = ctk.CTkFrame(card, fg_color="transparent")
        body.grid(row=2, column=0, sticky="ew", padx=10, pady=(2, 10))
        body.grid_columnconfigure(0, weight=1)
        self._bodies[key] = body
        self._switches.append(sw)
        return body

    def _show_body(self, key: str, on: bool):
        if on:
            self._bodies[key].grid()
        else:
            self._bodies[key].grid_remove()

    def _small_btn(self, parent, text, cmd, row, col=0, **kw):
        b = ctk.CTkButton(parent, text=text, command=cmd, height=30, corner_radius=8,
                          fg_color="#2E323D", hover_color="#3A3F4B", text_color=TEXT,
                          font=self.f_lbl, **kw)
        b.grid(row=row, column=col, sticky="ew", pady=3)
        return b

    def _build_extras(self):
        self._bodies: dict[str, ctk.CTkFrame] = {}
        self._switches: list = []
        ctk.CTkLabel(self.extras, text="Funciones opcionales para ahorrar tiempo.\n"
                                       "Actívalas solo si las necesitas.", font=self.f_lbl,
                     text_color=MUTED, justify="left", anchor="w").grid(
            row=0, column=0, sticky="w", padx=14, pady=(6, 2))
        self.v_ex_prof = tk.BooleanVar(value=False)
        self.v_ex_watch = tk.BooleanVar(value=False)
        self.v_ex_par = tk.BooleanVar(value=False)
        self.v_ex_sort = tk.BooleanVar(value=False)

        # 1) Perfiles guardados
        b = self._section("prof", 1, "Perfiles guardados",
                          "Guarda tus ajustes con un nombre y vuelve a usarlos con un clic.",
                          self.v_ex_prof, self._on_prof_toggle)
        self.v_prof = ctk.StringVar(value="Elige un perfil…")
        self.m_prof = ctk.CTkOptionMenu(b, values=self._prof_names(), variable=self.v_prof,
                                        height=32, corner_radius=10, fg_color=CARD,
                                        button_color="#2E323D", button_hover_color=ACCENT,
                                        text_color=TEXT, dropdown_fg_color=CARD2,
                                        dropdown_hover_color=ACCENT, dropdown_text_color=TEXT,
                                        font=self.f_lbl, dropdown_font=self.f_lbl,
                                        dynamic_resizing=False, command=self._apply_profile_name)
        self.m_prof.grid(row=0, column=0, sticky="ew", pady=3)
        self.b_prof_save = self._small_btn(b, "Guardar los ajustes actuales como perfil…",
                                           self._save_profile, 1)
        self.b_prof_del = self._small_btn(b, "Borrar el perfil elegido", self._delete_profile, 2)

        # 2) Carpeta vigilada
        b = self._section("watch", 2, "Carpeta vigilada",
                          "Convierte solo cualquier video nuevo que aparezca en una carpeta "
                          "(por ejemplo, donde graba OBS). Los que ya estaban se ignoran. "
                          "Necesita carpeta de destino y se convierten todos los nuevos.",
                          self.v_ex_watch, self._on_watch_toggle)
        self.v_watch_dir = ctk.StringVar()
        self.e_watch = ctk.CTkEntry(b, textvariable=self.v_watch_dir, height=30, fg_color=CARD,
                                    border_color="#30343F", text_color=TEXT, font=self.f_lbl,
                                    state="disabled")
        self.e_watch.grid(row=0, column=0, sticky="ew", pady=3)
        self.b_watch_dir = self._small_btn(b, "Elegir carpeta a vigilar", self._choose_watch, 1)
        self.watch_lbl = ctk.CTkLabel(b, text="", font=self.f_lbl, text_color=OK, anchor="w",
                                      justify="left", wraplength=270)
        self.watch_lbl.grid(row=2, column=0, sticky="ew", pady=(2, 0))

        # 3) Varios videos a la vez
        b = self._section("par", 3, "Varios videos a la vez",
                          "Convierte 2 o 3 videos al mismo tiempo. Va mejor con GPU; con CPU "
                          "no suele ahorrar tiempo.", self.v_ex_par, self._on_par_toggle)
        self.v_par = ctk.StringVar(value=PARALLEL_CHOICES[0])
        self.m_par = ctk.CTkOptionMenu(b, values=PARALLEL_CHOICES, variable=self.v_par,
                                       height=32, corner_radius=10, fg_color=CARD,
                                       button_color="#2E323D", button_hover_color=ACCENT,
                                       text_color=TEXT, dropdown_fg_color=CARD2,
                                       dropdown_hover_color=ACCENT, dropdown_text_color=TEXT,
                                       font=self.f_lbl, dropdown_font=self.f_lbl,
                                       dynamic_resizing=False)
        self.m_par.grid(row=0, column=0, sticky="ew", pady=3)

        # 4) Orden de la lista
        b = self._section("sort", 4, "Ordenar la lista",
                          "Ordena los videos y se convierten en ese orden (por ejemplo, "
                          "primero los que más espacio ahorran).",
                          self.v_ex_sort, self._on_sort_toggle)
        self.v_sort = ctk.StringVar(value=SORT_MODES[2])
        self.m_sort = ctk.CTkOptionMenu(b, values=SORT_MODES, variable=self.v_sort, height=32,
                                        corner_radius=10, fg_color=CARD, button_color="#2E323D",
                                        button_hover_color=ACCENT, text_color=TEXT,
                                        dropdown_fg_color=CARD2, dropdown_hover_color=ACCENT,
                                        dropdown_text_color=TEXT, font=self.f_lbl,
                                        dropdown_font=self.f_lbl, dynamic_resizing=False,
                                        command=lambda _v: self._sort_list())
        self.m_sort.grid(row=0, column=0, sticky="ew", pady=3)
        self.b_sort_now = self._small_btn(b, "Ordenar ahora", self._sort_list, 1)
        for k in self._bodies:
            self._show_body(k, False)

    # --- perfiles
    def _prof_names(self) -> list[str]:
        user = sorted(self.cfg.get("perfiles", {}))
        return list(BUILTIN_PROFILES) + user

    def _on_prof_toggle(self):
        self._show_body("prof", self.v_ex_prof.get())

    def _refresh_profile_menu(self, select: str | None = None):
        names = self._prof_names()
        self.m_prof.configure(values=names)
        self.v_prof.set(select if select in names else "Elige un perfil…")

    def _apply_profile_name(self, name: str):
        d = BUILTIN_PROFILES.get(name) or self.cfg.get("perfiles", {}).get(name)
        if not d or self.running:
            return
        self._apply_settings({**self._settings_dict(), **d})
        self._on_codec_change()
        self._log(f"Perfil aplicado: {name}")

    def _save_profile(self):
        dlg = ctk.CTkInputDialog(text="Nombre del perfil:", title="Guardar perfil")
        name = (dlg.get_input() or "").strip()
        if not name:
            return
        if name in BUILTIN_PROFILES:
            messagebox.showinfo(APP_NAME, "Ese nombre lo usa un perfil incluido. Elige otro.")
            return
        self.cfg.setdefault("perfiles", {})[name] = self._settings_dict()
        self._save_cfg()
        self._refresh_profile_menu(name)
        self._log(f"Perfil guardado: {name}")

    def _delete_profile(self):
        name = self.v_prof.get()
        if name in BUILTIN_PROFILES:
            messagebox.showinfo(APP_NAME, "Los perfiles incluidos no se pueden borrar.")
            return
        if name in self.cfg.get("perfiles", {}) and messagebox.askyesno(
                APP_NAME, f"¿Borrar el perfil «{name}»?"):
            del self.cfg["perfiles"][name]
            self._save_cfg()
            self._refresh_profile_menu()

    # --- carpeta vigilada
    def _choose_watch(self):
        d = filedialog.askdirectory(title="Carpeta que quieres vigilar")
        if d:
            self.v_watch_dir.set(os.path.normpath(d))
            if self.v_ex_watch.get():
                self._watch_start()

    def _on_watch_toggle(self):
        on = self.v_ex_watch.get()
        self._show_body("watch", on)
        if not on:
            self._watch_stop()
            return
        d = self.v_watch_dir.get().strip()
        if not d or not Path(d).is_dir():
            d = filedialog.askdirectory(title="Carpeta que quieres vigilar")
            if not d:
                self.v_ex_watch.set(False)
                self._show_body("watch", False)
                return
            self.v_watch_dir.set(os.path.normpath(d))
        self._watch_start()

    def _watch_problem(self) -> str:
        d, dest = self.v_watch_dir.get().strip(), self.v_dest.get().strip()
        if not d or not Path(d).is_dir():
            return "La carpeta vigilada no existe."
        if not dest:
            return "Elige primero la carpeta de destino."
        if motor.same_file(Path(d), Path(dest)):
            return "La carpeta de destino no puede ser la misma que la vigilada."
        return ""

    def _watch_start(self):
        prob = self._watch_problem()
        if prob:
            messagebox.showinfo(APP_NAME, prob)
            self.v_ex_watch.set(False)
            self._show_body("watch", False)
            return
        self._watch_stop()
        self.watch_known = set(self._scan_watch(Path(self.v_watch_dir.get())))
        self.watch_wait.clear()
        self.watch_new = 0
        self._watch_label()
        self._log(f"Vigilando «{self.v_watch_dir.get()}»: se convertirán los videos nuevos.")
        self.watch_job = self.after(WATCH_INTERVAL_MS, self._watch_tick)

    def _watch_stop(self):
        if self.watch_job:
            try:
                self.after_cancel(self.watch_job)
            except Exception:
                pass
            self.watch_job = None
        self.watch_lbl.configure(text="")

    def _watch_label(self):
        self.watch_lbl.configure(
            text=f"● Vigilando. Videos nuevos recibidos: {self.watch_new}")

    def _scan_watch(self, d: Path) -> dict[str, int]:
        out: dict[str, int] = {}
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_file() and Path(e.name).suffix.lower() in motor.VIDEO_EXTS \
                            and ".convirtiendo" not in e.name:
                        try:
                            out[os.path.normcase(os.path.abspath(e.path))] = e.stat().st_size
                        except OSError:
                            pass
        except OSError:
            pass
        return out

    def _watch_tick(self):
        self.watch_job = None
        if not self.v_ex_watch.get() or self.closing:
            return
        cur = self._scan_watch(Path(self.v_watch_dir.get()))
        new = []
        for p, size in cur.items():
            if p in self.watch_known:
                continue
            if size > 0 and self.watch_wait.get(p) == size:   # el tamaño ya no cambia: terminó
                new.append(p)
            else:
                self.watch_wait[p] = size
        if new:
            for p in new:
                self.watch_known.add(p)
                self.watch_wait.pop(p, None)
            self.watch_new += len(new)
            self._add_paths([self._real_path(p, cur) for p in new], auto=True)
            self._watch_label()
        if not self.running and self.pending_probes == 0 and self._watch_pending():
            prob = self._watch_problem()
            if prob:
                self._log("Carpeta vigilada: " + prob)
            else:
                self.start(auto=True)
        self.watch_job = self.after(WATCH_INTERVAL_MS, self._watch_tick)

    def _real_path(self, key: str, cur: dict) -> str:
        """La clave está en minúsculas (normcase); recupera la ruta tal como existe."""
        d = Path(self.v_watch_dir.get())
        try:
            for e in os.scandir(d):
                if os.path.normcase(os.path.abspath(e.path)) == key:
                    return e.path
        except OSError:
            pass
        return key

    def _watch_pending(self) -> bool:
        return any(it.get("auto") and not it.get("tried") and it["info"] is not None
                   and it["info"].ok for it in self.items.values())

    # --- varios a la vez / orden
    def _on_par_toggle(self):
        self._show_body("par", self.v_ex_par.get())

    def _workers(self) -> int:
        if not self.v_ex_par.get():
            return 1
        return 3 if self.v_par.get() == PARALLEL_CHOICES[1] else 2

    def _on_sort_toggle(self):
        self._show_body("sort", self.v_ex_sort.get())
        if self.v_ex_sort.get():
            self._sort_list()

    def _sort_list(self):
        if self.running or not self.v_ex_sort.get():
            return
        mode = SORT_MODES.index(self.v_sort.get()) if self.v_sort.get() in SORT_MODES else 0
        ids = list(self.tree.get_children())

        def key(iid):
            it = self.items.get(iid)
            info = it["info"] if it else None
            if info is None or not info.ok:
                return (1, 0, "")
            if mode == 0:
                return (0, 0, info.path.name.lower())
            if mode == 1:
                return (0, -info.size, info.path.name.lower())
            if mode == 2:
                saving = info.size - self.est_bytes.get(iid, info.size)
                return (0, -saving, info.path.name.lower())
            return (0, -info.duration, info.path.name.lower())

        for i, iid in enumerate(sorted(ids, key=key)):
            self.tree.move(iid, "", i)

    def _option(self, parent, row, label, values, var, command=None):
        ctk.CTkLabel(parent, text=label, font=self.f_lbl, text_color=MUTED).grid(
            row=row, column=0, sticky="w", padx=14, pady=(5, 1))
        m = ctk.CTkOptionMenu(parent, values=values, variable=var, height=32, corner_radius=10,
                              fg_color=CARD2, button_color="#2E323D",
                              button_hover_color=ACCENT, text_color=TEXT,
                              dropdown_fg_color=CARD2, dropdown_hover_color=ACCENT,
                              dropdown_text_color=TEXT, font=self.f_lbl,
                              dropdown_font=self.f_lbl, dynamic_resizing=False,
                              command=(lambda _v: command()) if command else None)
        m.grid(row=row + 1, column=0, sticky="ew", padx=(14, 8))
        return m

    # ------------------------------------------------------------ Config
    def _load_cfg(self) -> dict:
        for f in (CONFIG_FILE, OLD_CONFIG_FILE):
            try:
                return json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
        return {}

    def _settings_dict(self) -> dict:
        """Ajustes de conversión que forman parte de un perfil (sin carpetas ni recortes)."""
        s = self.settings()
        return {"codec": s.codec, "container": s.container, "accel": s.accel,
                "calidad": QUALITIES[s.quality], "speed": s.speed, "audio": s.audio,
                "resolucion": RESOLUTIONS[s.resolution], "porcentaje": s.percent,
                "target_gb": s.target_gb, "fps": s.fps_limit, "audio_tracks": s.audio_tracks}

    def _save_cfg(self):
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            data = self._settings_dict()
            data.update({
                "overwrite": self.v_overwrite.get() == "Sobrescribirlo",
                "dest": self.v_dest.get(),
                "verify": bool(self.v_verify.get()), "keep_dates": bool(self.v_dates.get()),
                "notify": bool(self.v_notify.get()),
                "ex_prof": bool(self.v_ex_prof.get()), "ex_watch": bool(self.v_ex_watch.get()),
                "ex_watch_dir": self.v_watch_dir.get(),
                "ex_par": bool(self.v_ex_par.get()), "ex_par_n": self.v_par.get(),
                "ex_sort": bool(self.v_ex_sort.get()), "ex_sort_mode": self.v_sort.get(),
                "perfiles": self.cfg.get("perfiles", {}),
            })
            CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        except Exception:
            pass

    def _apply_cfg(self):
        c = self.cfg
        self._apply_settings(c)
        self.v_overwrite.set("Sobrescribirlo" if c.get("overwrite") else "Omitirlo")
        d = c.get("dest", "")
        if d:
            self.v_dest.set(d)
        self.v_verify.set(bool(c.get("verify", True)))
        self.v_dates.set(bool(c.get("keep_dates", True)))
        self.v_notify.set(bool(c.get("notify", True)))
        # Extras: se recuerdan los interruptores, salvo la carpeta vigilada, que hay que
        # activar a propósito en cada sesión para no convertir sin que el usuario lo espere.
        self.v_ex_prof.set(bool(c.get("ex_prof", False)))
        self._on_prof_toggle()
        self.v_ex_par.set(bool(c.get("ex_par", False)))
        self.v_par.set(c.get("ex_par_n") if c.get("ex_par_n") in PARALLEL_CHOICES
                       else PARALLEL_CHOICES[0])
        self._on_par_toggle()
        self.v_ex_sort.set(bool(c.get("ex_sort", False)))
        self.v_sort.set(c.get("ex_sort_mode") if c.get("ex_sort_mode") in SORT_MODES
                        else SORT_MODES[2])
        self._on_sort_toggle()
        self.v_watch_dir.set(c.get("ex_watch_dir", ""))
        self._on_codec_change()

    def _apply_settings(self, c: dict):
        """Pone en pantalla los ajustes de conversión de un diccionario (config o perfil)."""
        codec = c.get("codec", "hevc")
        self.v_codec.set(CODECS.get(codec, CODECS["hevc"]))
        self.v_cont.set(CONTAINERS.get(c.get("container", "same"), CONTAINERS["same"]))
        self._saved_accel = c.get("accel", "auto")
        self.v_accel.set("Solo CPU" if self._saved_accel == "cpu" else "Automático (GPU si hay)")
        # "calidad" se guarda como texto; por defecto, tamaño similar al original
        cal = c.get("calidad")
        self.v_quality.set(cal if cal in QUALITIES else QUALITIES[0])
        self.v_speed.set(SPEEDS[c.get("speed", 1) if 0 <= c.get("speed", 1) < 3 else 1])
        self.v_audio.set(AUDIO_MODES[c.get("audio", 0) if 0 <= c.get("audio", 0) < 3 else 0])
        res = c.get("resolucion")
        self.v_res.set(res if res in RESOLUTIONS else RESOLUTIONS[0])
        pct = c.get("porcentaje", 60)
        if not isinstance(pct, int) or not motor.PERCENT_MIN <= pct <= motor.PERCENT_MAX:
            pct = 60
        pct -= pct % motor.PERCENT_STEP
        self.v_pct.set(pct)
        self.pct_slider.set(pct)
        tg = c.get("target_gb", 8.0)
        if not isinstance(tg, (int, float)) or not motor.TARGET_GB_MIN <= tg <= motor.TARGET_GB_MAX:
            tg = 8.0
        self.v_target.set(f"{tg:g}")
        fps = c.get("fps", 0)
        self.v_fps.set(FPS_LIMITS[fps if isinstance(fps, int) and 0 <= fps < len(FPS_LIMITS)
                                  else 0])
        at = c.get("audio_tracks", 0)
        self.v_atracks.set(AUDIO_TRACKS[at if isinstance(at, int) and 0 <= at < len(AUDIO_TRACKS)
                                        else 0])

    def _trim_values(self) -> tuple[float, float, bool]:
        """(inicio, final, válido). Si un campo no se entiende, vale 0 y válido=False."""
        vals, ok = [], True
        for var in (self.v_trim_s, self.v_trim_e):
            try:
                vals.append(parse_seconds(var.get()))
            except ValueError:
                vals.append(0.0)
                ok = False
        return vals[0], vals[1], ok

    def _target_value(self) -> tuple[float, bool]:
        try:
            v = float(self.v_target.get().strip().replace(",", "."))
            if motor.TARGET_GB_MIN <= v <= motor.TARGET_GB_MAX:
                return v, True
        except ValueError:
            pass
        return 8.0, False

    def _on_trim_change(self):
        _s, _e, ok = self._trim_values()
        col = "#30343F" if ok else ERR
        self.e_trim_s.configure(border_color=col)
        self.e_trim_e.configure(border_color=col)
        self._schedule_est_refresh()

    def _on_target_change(self):
        _v, ok = self._target_value()
        self.e_target.configure(border_color="#30343F" if ok else ERR)
        self._schedule_est_refresh()

    def settings(self) -> Settings:
        codec = self.codec_keys[[CODECS[k] for k in self.codec_keys].index(self.v_codec.get())]
        cont = self.cont_keys[[CONTAINERS[k] for k in self.cont_keys].index(self.v_cont.get())]
        a = self.v_accel.get()
        accel = "auto"
        if a == "Solo CPU":
            accel = "cpu"
        else:
            for k, v in HW_VENDORS.items():
                if a == v:
                    accel = k
        return Settings(codec=codec, container=cont, accel=accel,
                        quality=QUALITIES.index(self.v_quality.get()),
                        speed=SPEEDS.index(self.v_speed.get()),
                        audio=AUDIO_MODES.index(self.v_audio.get()),
                        overwrite=self.v_overwrite.get() == "Sobrescribirlo",
                        resolution=RESOLUTIONS.index(self.v_res.get()),
                        percent=int(self.v_pct.get()),
                        target_gb=self._target_value()[0],
                        fps_limit=FPS_LIMITS.index(self.v_fps.get()),
                        trim_start=self._trim_values()[0], trim_end=self._trim_values()[1],
                        audio_tracks=AUDIO_TRACKS.index(self.v_atracks.get()))

    def _on_pct_change(self, value):
        v = int(round(float(value) / motor.PERCENT_STEP)) * motor.PERCENT_STEP
        v = min(max(v, motor.PERCENT_MIN), motor.PERCENT_MAX)
        if v != self.v_pct.get():
            self.v_pct.set(v)
            self._update_pct_labels()
            self._schedule_est_refresh()

    def _update_pct_labels(self):
        v = self.v_pct.get()
        self.pct_lbl.configure(text=f"Reducir a: {v}% del tamaño original")
        if v >= 70:
            hint = "Ahorro moderado: la calidad se mantiene muy parecida."
        elif v >= 40:
            hint = "Buen ahorro. En videos grabados con poco bitrate puede notarse algo de pérdida."
        else:
            hint = "Ahorro fuerte: se notará pérdida de calidad, sobre todo en escenas con mucho movimiento."
        self.pct_hint.configure(text=hint)

    def _on_codec_change(self):
        s = self.settings()
        # Deslizador visible solo en el modo de porcentaje
        if s.quality == motor.PERCENT:
            self.pct_frame.grid()
            self._update_pct_labels()
        else:
            self.pct_frame.grid_remove()
        if s.quality == motor.TARGET:
            self.target_frame.grid()
        else:
            self.target_frame.grid_remove()
        notes = []
        if not motor.container_supports(s.container, s.codec):
            notes.append(f"⚠ {CONTAINERS[s.container]} no admite {CODECS[s.codec]}. "
                         f"Elige otro contenedor.")
        if s.container == "same":
            notes.append("Se conserva la extensión original; si no admite el códec elegido, "
                         "se usará .mp4 (o .mov para ProRes).")
        if s.codec == "prores":
            notes.append("ProRes es un formato de edición: siempre pesa mucho más que el "
                         "original, sin importar la calidad elegida.")
        elif s.codec == "h264intra":
            notes.append("Preparar para editar: H.264 con todos los fotogramas clave (fácil de "
                         "decodificar y de recorrer en el editor), audio PCM sin pérdida en "
                         "MOV/MKV (AAC alto en MP4). Mantiene resolución y fps. Pesa bastante "
                         "más que el original; la calidad elegida ajusta cuánto.")
        elif s.quality == motor.SIMILAR:
            notes.append("El peso de cada video saldrá parecido al original "
                         "(entre -20% y +15%).")
        elif s.quality == motor.PERCENT:
            notes.append("Cada video pesará aprox. el porcentaje elegido de su tamaño original, "
                         "sin pasarse.")
        elif s.quality == motor.TARGET:
            notes.append(f"Cada video pesará aprox. {s.target_gb:g} GB, sin pasarse. "
                         "La calidad depende de cuánto dure cada video.")
        else:
            notes.append("Calidad fija: el peso depende del contenido. Revisa la columna "
                         "«Peso estimado» (se mide con fragmentos reales del video).\n"
                         "En rojo: saldría más pesado que el original.\n"
                         "En amarillo: no hace falta aligerarlo, ya tiene el tamaño que "
                         "tendría de todos modos (ahorra menos de 15%).")
        if s.resolution:
            notes.append("La resolución nunca se aumenta: los videos más pequeños se "
                         "quedan como están.")
        if s.fps_limit:
            notes.append("Los videos que ya van a menos fotogramas por segundo no se tocan.")
        if s.codec in ("vp9", "prores", "h264intra"):
            notes.append(f"{CODECS[s.codec]} se codifica por CPU.")
        elif self.hw_ready:
            acc = motor.resolve_accel(s, self.hw)
            notes.append("Se usará: " + (HW_VENDORS[acc] if acc != "cpu" else "CPU"))
        self.note_lbl.configure(text="\n\n".join(notes),
                                text_color=ERR if notes and notes[0].startswith("⚠") else MUTED)
        self._schedule_est_refresh()

    # --------------------------------------------------------- Hardware
    def _detect_hw(self):
        hw = motor.detect_hw_encoders()
        self.q.put(("hw", hw))

    def _hw_done(self, hw):
        self.hw = hw
        self.hw_ready = True
        vendors = []
        for v in HW_VENDORS:
            if any(v in hw[c] for c in hw):
                vendors.append(v)
        opts = ["Automático (GPU si hay)", "Solo CPU"] + [HW_VENDORS[v] for v in vendors]
        self.m_accel.configure(values=opts)
        if self._saved_accel in vendors:
            self.v_accel.set(HW_VENDORS[self._saved_accel])
        if vendors:
            codecs = sorted({CODEC_LABEL.get(c, c) for c in hw if hw[c]})
            self.hw_badge.configure(text=f"  ⚡ {HW_VENDORS[vendors[0]]}: {', '.join(codecs)}  ",
                                    text_color=OK)
            self._log(f"GPU detectada: {', '.join(HW_VENDORS[v] for v in vendors)}")
        else:
            self.hw_badge.configure(text="  CPU (sin GPU compatible)  ", text_color=MUTED)
            self._log("No se detectó codificación por GPU; se usará la CPU.")
        self._on_codec_change()

    # ------------------------------------------------------------ Lista
    def _log(self, msg: str):
        if nexo_registro:
            nexo_registro.anotar("CRISAL", msg)
        self.log.configure(state="normal")
        self.log.insert("end", time.strftime("%H:%M:%S ") + msg + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def add_files(self):
        if self.running:
            return
        exts = " ".join(f"*{e}" for e in sorted(motor.VIDEO_EXTS))
        files = filedialog.askopenfilenames(
            title="Selecciona los videos a convertir",
            filetypes=[("Videos", exts), ("Todos los archivos", "*.*")])
        if files:
            self._add_paths(list(files))

    def add_folder(self):
        if self.running:
            return
        d = filedialog.askdirectory(title="Selecciona una carpeta con videos")
        if d:
            self._add_paths([d])

    def _on_drop(self, event):
        if self.running:
            return
        try:
            paths = list(self.tk.splitlist(event.data))
        except Exception:
            return
        self._add_paths(paths)

    def _add_paths(self, paths: list[str], auto: bool = False):
        files: list[Path] = []
        for p in paths:
            pp = Path(p)
            if pp.is_dir():
                for root, _dirs, names in os.walk(pp):
                    for n in sorted(names):
                        if Path(n).suffix.lower() in motor.VIDEO_EXTS and \
                                ".convirtiendo" not in n:
                            files.append(Path(root) / n)
            elif pp.is_file():
                files.append(pp)
        added = 0
        for f in files:
            key = os.path.normcase(os.path.abspath(f))
            if key in self.paths:
                continue
            self.paths.add(key)
            self._iid_counter += 1
            iid = f"f{self._iid_counter}"
            self.items[iid] = {"path": f, "info": None, "key": key, "auto": auto}
            self.tree.insert("", "end", iid=iid, values=(f.name, "Analizando…", "", "", "", "",
                                                          "Analizando…"), tags=("muted",))
            self.pending_probes += 1
            self.probe_pool.submit(self._probe_job, iid, f)
            added += 1
        if added:
            self._log(f"Añadidos {added} archivo(s).")
        self._refresh_count()

    def _probe_job(self, iid, path):
        try:
            info = motor.probe(path)
        except Exception as e:  # nunca debe romper la app
            info = motor.MediaInfo(path=path, error=str(e))
        self.q.put(("probe", iid, info))

    def _probe_done(self, iid, info):
        self.pending_probes -= 1
        if iid not in self.items:
            return
        self.items[iid]["info"] = info
        if info.ok:
            fmt = CODEC_LABEL.get(info.vcodec, info.vcodec.upper())
            if info.ten_bit:
                fmt += " 10-bit"
            fmt += f"  ({info.path.suffix.lower().lstrip('.')})"
            self.tree.item(iid, values=(info.path.name, fmt, info.resolution,
                                        fmt_time(info.duration), fmt_size(info.size), "",
                                        "En espera"), tags=("wait",))
        else:
            self.tree.item(iid, values=(info.path.name, "-", "-", "-", fmt_size(info.size), "-",
                                        f"No válido: {info.error}"), tags=("err",))
        self._refresh_count()
        self._schedule_est_refresh()
        if self._resume_start and self.pending_probes == 0:
            self._resume_start = False
            self.after(400, self.start)

    # ------------------------------------------------- Peso estimado
    def _est_key(self, info, s: Settings, accel: str) -> tuple:
        return (str(info.path), info.size, s.codec, accel, s.quality, s.speed, s.resolution,
                s.fps_limit, s.trim_start, s.trim_end)

    def _schedule_est_refresh(self):
        """Agrupa varios cambios seguidos en una sola actualización."""
        if not self._est_refresh_pending:
            self._est_refresh_pending = True
            self.after(250, self._refresh_estimates)

    def _refresh_estimates(self):
        self._est_refresh_pending = False
        if not hasattr(self, "tree"):
            return
        s = self.settings()
        self.est_gen += 1
        gen = self.est_gen
        tasks = []
        accel = motor.resolve_accel(s, self.hw) if self.hw_ready else None
        for iid in self.tree.get_children():
            it = self.items.get(iid)
            info = it and it["info"]
            if not info or not info.ok:
                continue
            ow, oh = motor.output_dims(info, s)
            res_txt = info.resolution if (ow, oh) == (info.width, info.height) or \
                (ow, oh) == (info.width - info.width % 2, info.height - info.height % 2) \
                else f"{info.resolution} → {ow}x{oh}"
            self.tree.set(iid, "res", res_txt)
            if motor.trim_problem(info, s):
                self.tree.set(iid, "est", "recorte vacío")
                self.est_bytes.pop(iid, None)
                self._apply_advice(iid, "")
                continue
            if accel is None:
                self.tree.set(iid, "est", "calculando…")
                self._apply_advice(iid, "")
                continue
            sampled = None
            if motor.needs_sample(info, s):
                sampled = self.est_cache.get(self._est_key(info, s, accel))
                if sampled is None:
                    tasks.append((gen, iid, info, s, accel))
            self._show_estimate(iid, info, s, sampled)
        with self.est_lock:
            self.est_tasks = tasks
        if tasks:
            self.est_event.set()
        self._refresh_count()

    def _show_estimate(self, iid, info, s: Settings, sampled):
        ext, _ = motor.output_extension(info.path, s)
        b, measured = motor.estimate_bytes(info, s, ext, sampled)
        self.est_bytes[iid] = b
        pct = f" ({b / info.size * 100:.0f}%)" if info.size else ""
        txt = f"≈ {fmt_size(b)}{pct}" if measured else f"midiendo… ≈ {fmt_size(b)}"
        if self.tree.exists(iid):
            self.tree.set(iid, "est", txt)
        self._apply_advice(iid, motor.size_advice(info, s, b, measured))

    def _apply_advice(self, iid, flag: str):
        """Marca la fila en rojo/amarillo según el aviso. Solo toca filas en espera,
        nunca las que ya se convirtieron, fallaron o están en cola."""
        self.est_flag[iid] = flag
        if not self.tree.exists(iid):
            return
        cur = self.tree.set(iid, "status")
        if cur not in IDLE_STATUS:
            return
        if flag:
            self.tree.set(iid, "status", ADV_TEXT[flag])
            self.tree.item(iid, tags=(flag,))
        elif cur in ADV_TEXT.values() or cur == SKIP_TEXT:
            self.tree.set(iid, "status", "En espera")
            self.tree.item(iid, tags=("wait",))

    def _flagged(self) -> list[str]:
        """Videos en espera que no conviene convertir (más pesados o sin ahorro real)."""
        return [iid for iid in self.tree.get_children()
                if self.est_flag.get(iid) and self.tree.set(iid, "status") in IDLE_STATUS]

    def remove_not_worth(self):
        if self.running:
            return
        flagged = self._flagged()
        for iid in flagged:
            it = self.items.pop(iid, None)
            if it:
                self.paths.discard(it["key"])
            self.est_bytes.pop(iid, None)
            self.est_flag.pop(iid, None)
            self.tree.delete(iid)
        if flagged:
            self._log(f"Quitados {len(flagged)} video(s) que no conviene convertir "
                      f"(saldrían más pesados o casi no ahorran espacio).")
        self._refresh_count()

    def _est_loop(self):
        """Hilo de fondo: mide el peso real codificando fragmentos cortos de cada video."""
        while True:
            self.est_event.wait()
            with self.est_lock:
                if not self.est_tasks:
                    self.est_event.clear()
                    continue
                task = self.est_tasks.pop(0)
            gen, iid, info, s, accel = task
            while self.running and not self.closing:
                time.sleep(0.5)  # no competir con la conversión
            if self.closing:
                return
            if gen != self.est_gen:
                continue
            key = self._est_key(info, s, accel)
            if key in self.est_cache:
                self.q.put(("est", gen, iid, key, self.est_cache[key]))
                continue
            try:
                bps = motor.sample_video_bps(
                    info, s, accel,
                    should_stop=lambda: gen != self.est_gen or self.running or self.closing)
            except Exception:
                bps = None
            if bps:
                self.q.put(("est", gen, iid, key, bps))

    def _est_done(self, gen, iid, key, bps):
        self.est_cache[key] = bps
        if gen != self.est_gen or iid not in self.items:
            return
        info = self.items[iid]["info"]
        if info and info.ok:
            self._show_estimate(iid, info, self.settings(), bps)
            self._refresh_count()

    def _refresh_count(self):
        n = len(self.items)
        txt = f"{n} video{'s' if n != 1 else ''}"
        src = sum(it["info"].size for it in self.items.values()
                  if it["info"] is not None and it["info"].ok)
        est = sum(b for iid, b in self.est_bytes.items() if iid in self.items)
        if src and est:
            txt += f"   ·   {fmt_size(src)}  →  ≈ {fmt_size(est)}"
        self.count_lbl.configure(text=txt)
        if n:
            self.empty_lbl.place_forget()
        else:
            self.empty_lbl.place(relx=0.5, rely=0.5, anchor="center")
        k = len(self._flagged()) if n else 0
        if k and not self.running:
            self.b_noneed.configure(
                text=f"  ✕  Quitar de la lista los {k} que no conviene convertir  "
                if k > 1 else "  ✕  Quitar de la lista el que no conviene convertir  ")
            self.b_noneed.grid()
        else:
            self.b_noneed.grid_remove()

    def remove_selected(self):
        if self.running:
            return
        for iid in self.tree.selection():
            it = self.items.pop(iid, None)
            if it:
                self.paths.discard(it["key"])
            self.est_bytes.pop(iid, None)
            self.est_flag.pop(iid, None)
            self.tree.delete(iid)
        self._refresh_count()

    def clear_list(self):
        if self.running:
            return
        self.tree.delete(*self.tree.get_children())
        self.items.clear()
        self.paths.clear()
        self.est_bytes.clear()
        self.est_flag.clear()
        with self.est_lock:
            self.est_tasks = []
        self._refresh_count()
        self.pb_total.set(0)
        self.pb_file.set(0)
        self.cur_lbl.configure(text="Listo para convertir")
        self.tot_lbl.configure(text="Total: 0%")

    def choose_dest(self):
        d = filedialog.askdirectory(title="Carpeta donde se guardarán los videos convertidos")
        if d:
            self.v_dest.set(os.path.normpath(d))
            self._save_cfg()

    def open_dest(self):
        d = self.v_dest.get().strip()
        if d and Path(d).is_dir():
            os.startfile(d)

    def _set_status(self, iid, text, tag):
        if iid in self.items and self.tree.exists(iid):
            self.tree.set(iid, "status", text)
            self.tree.item(iid, tags=(tag,))

    # --------------------------------------------------------- Comparar
    def _update_cmp_btn(self):
        sel = self.tree.selection()
        ok = False
        if len(sel) == 1:
            out = self.items.get(sel[0], {}).get("out")
            ok = bool(out) and Path(out).exists()
        self.b_cmp.configure(state="normal" if ok else "disabled")

    def _on_dbl(self, event):
        iid = self.tree.identify_row(event.y)
        if iid and self.items.get(iid, {}).get("out"):
            self.tree.selection_set(iid)
            self.compare_selected()

    def compare_selected(self):
        sel = self.tree.selection()
        if len(sel) != 1:
            return
        it = self.items.get(sel[0])
        out = it and it.get("out")
        if not out or not Path(out).exists():
            messagebox.showinfo(APP_NAME, "Este video todavía no se ha convertido.\n"
                                          "Selecciona uno que diga «✓ Listo».")
            return
        pal = dict(BG=BG, CARD=CARD, CARD2=CARD2, TEXT=TEXT, MUTED=MUTED, ACCENT=ACCENT,
                   ACCENT_HOVER=ACCENT_HOVER, OK=OK, WARN=WARN, ERR=ERR)
        try:
            ventanas.Comparador(self, pal, it["info"], Path(out), it.get("cs") or self.settings(),
                                it.get("vmaf"))
        except Exception as e:
            messagebox.showerror(APP_NAME, f"No se pudo abrir la comparación:\n{e}")

    # ------------------------------------------------ Cola persistente
    def _queue_write(self):
        try:
            if not self.queue_pending:
                self._queue_clear()
                return
            data = {"v": 1, "dest": self.v_dest.get(), "cfg": self.queue_cfg,
                    "trim": self.queue_trim, "pending": self.queue_pending}
            if nexo_estado and nexo_estado.guardar("crisalida", "cola", data):
                return
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)   # respaldo si nexo_estado falla
            QUEUE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _queue_clear(self):
        if nexo_estado:
            nexo_estado.borrar("crisalida", "cola")
        try:
            QUEUE_FILE.unlink()
        except OSError:
            pass

    def _queue_load(self):
        data = nexo_estado.cargar("crisalida", "cola") if nexo_estado else None
        if not isinstance(data, dict):
            data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))  # formato anterior
        return data

    def _offer_resume(self):
        """Si la sesión anterior se interrumpió, ofrece retomar los videos pendientes."""
        try:
            data = self._queue_load()
            pend = [p for p in data.get("pending", []) if Path(p).is_file()]
        except Exception:
            return
        if not pend:
            self._queue_clear()
            return
        n = len(pend)
        if not messagebox.askyesno(
                APP_NAME, "La sesión anterior se interrumpió antes de terminar.\n"
                          f"Quedaron {n} video{'s' if n != 1 else ''} sin convertir.\n\n"
                          "¿Retomar donde se quedó?\n"
                          "(Los ya convertidos no se repiten.)"):
            self._queue_clear()
            return
        try:
            self._apply_settings({**self._settings_dict(), **data.get("cfg", {})})
            if data.get("dest"):
                self.v_dest.set(data["dest"])
            trim = data.get("trim") or ["", ""]
            self.v_trim_s.set(str(trim[0]))
            self.v_trim_e.set(str(trim[1]))
            self._on_codec_change()
        except Exception:
            pass
        self._resume_start = True
        self._log(f"Retomando la sesión anterior: {n} video(s) pendientes.")
        self._add_paths(pend)

    # ------------------------------------------------------- Conversión
    def _msg(self, auto: bool, fn, text: str):
        """Muestra un aviso; en modo automático (carpeta vigilada) solo lo anota en el registro."""
        if auto:
            self._log("Carpeta vigilada: " + text.replace("\n", " "))
        else:
            fn(APP_NAME, text)

    def start(self, auto: bool = False):
        if self.running:
            return
        if not self.items:
            self._msg(auto, messagebox.showinfo, "Primero añade los videos que quieres convertir.")
            return
        if self.pending_probes > 0:
            if not auto:
                messagebox.showinfo(APP_NAME, "Espera un momento: aún se están analizando "
                                              "algunos videos.")
            return
        dest_s = self.v_dest.get().strip()
        if not dest_s:
            self._msg(auto, messagebox.showwarning, "Elige la carpeta de destino.")
            return
        dest = Path(dest_s)
        try:
            dest.mkdir(parents=True, exist_ok=True)
            test = dest / f".prueba_escritura_{os.getpid()}"
            test.write_bytes(b"")
            test.unlink()
        except Exception as e:
            self._msg(auto, messagebox.showerror,
                      f"No se puede escribir en la carpeta de destino:\n{e}")
            return
        s = self.settings()
        if not self._trim_values()[2]:
            self._msg(auto, messagebox.showwarning,
                      "No se entiende el recorte. Usa segundos (30) o minutos:segundos (1:30).")
            return
        if s.quality == motor.TARGET and not self._target_value()[1]:
            self._msg(auto, messagebox.showwarning,
                      "La meta de tamaño no es válida. Escribe un número de GB, por ejemplo 8 "
                      f"(entre {motor.TARGET_GB_MIN:g} y {motor.TARGET_GB_MAX:g}).")
            return
        if not motor.container_supports(s.container, s.codec):
            self._msg(auto, messagebox.showwarning,
                      f"{CONTAINERS[s.container]} no admite {CODECS[s.codec]}. "
                      f"Cambia el contenedor.")
            return
        if not self.hw_ready and s.accel != "cpu":
            if not auto:
                messagebox.showinfo(APP_NAME, "Un segundo: se está comprobando la GPU.")
            return

        self._sort_list()   # si el orden está activado, se convierte en ese orden

        # Videos que no conviene convertir (rojo / amarillo): preguntar qué hacer con ellos
        flagged = set() if auto else set(self._flagged())
        skip_flagged = False
        if flagged:
            heavy = sum(1 for i in flagged if self.est_flag.get(i) == "heavy")
            noneed = len(flagged) - heavy
            parts = []
            if heavy:
                parts.append(f"• {heavy} saldría(n) más pesado(s) que el original")
            if noneed:
                parts.append(f"• {noneed} casi no ahorra(n) espacio: no hace falta aligerarlos")
            ans = messagebox.askyesnocancel(
                APP_NAME, f"Hay {len(flagged)} video(s) que no conviene convertir con estos "
                          f"ajustes:\n\n" + "\n".join(parts) +
                          "\n\n¿Omitirlos?\n\n"
                          "Sí = convertir solo los demás\n"
                          "No = convertirlos todos de todas formas\n"
                          "Cancelar = no empezar")
            if ans is None:
                return
            skip_flagged = bool(ans)

        # Planificación: nombres de salida, duplicados y protección de originales
        jobs, used = [], {}
        self.results = []

        def skip(iid, info, text, tag="warn", log=""):
            self._set_status(iid, text, tag)
            self.results.append({"name": info.path.name, "state": "skip",
                                 "msg": text.replace("Omitido: ", "")})
            if log:
                self._log(log)

        for iid in self.tree.get_children():
            it = self.items[iid]
            info = it["info"]
            if info is None or not info.ok:
                continue
            if auto:
                if not it.get("auto") or it.get("tried"):
                    continue
                it["tried"] = True
            if skip_flagged and iid in flagged:
                skip(iid, info, SKIP_TEXT)
                continue
            if motor.trim_problem(info, s):
                skip(iid, info, TRIM_SKIP, log=f"[{info.path.name}] el recorte pedido deja el "
                                               f"video sin contenido (dura {fmt_time(info.duration)}).")
                continue
            ext, note = motor.output_extension(info.path, s)
            final = dest / (info.path.stem + ext)
            fkey = os.path.normcase(str(final))
            if motor.same_file(final, info.path):
                skip(iid, info, "Omitido: el destino es el propio original",
                     log=f"[{info.path.name}] omitido: destino y original son el mismo "
                         f"archivo. Elige otra carpeta o contenedor.")
                continue
            if fkey in used:
                skip(iid, info, "Omitido: nombre repetido en la lista",
                     log=f"[{info.path.name}] omitido: otro video de la lista ya genera "
                         f"«{final.name}».")
                continue
            used[fkey] = iid
            if final.exists() and not s.overwrite:
                skip(iid, info, "Omitido: ya existe en destino")
                continue
            jobs.append((iid, info, final, note))
            self._set_status(iid, "En cola", "wait")

        if not jobs:
            self._msg(auto, messagebox.showinfo, "No hay videos pendientes de convertir.\n"
                                                 "Revisa la columna «Estado».")
            return

        # Espacio libre en disco (estimado + 10% de margen)
        need = 0
        for iid, info, final, _note in jobs:
            b = self.est_bytes.get(iid)
            if b is None:
                b, _ = motor.estimate_bytes(info, s, final.suffix)
            need += b
        try:
            free = shutil.disk_usage(dest).free
            if need * 1.1 > free:
                if auto:
                    self._log(f"Carpeta vigilada: no hay espacio suficiente en el destino "
                              f"(necesario ≈ {fmt_size(int(need * 1.1))}, libre {fmt_size(free)}).")
                    for iid, *_ in jobs:
                        self._set_status(iid, "En espera", "wait")
                    return
                if not messagebox.askyesno(
                        APP_NAME, f"Puede que no haya espacio suficiente en el disco de destino.\n\n"
                                  f"Necesario (aprox.): {fmt_size(int(need * 1.1))}\n"
                                  f"Libre: {fmt_size(free)}\n\n¿Continuar de todas formas?"):
                    for iid, *_ in jobs:
                        self._set_status(iid, "En espera", "wait")
                    for iid in flagged:
                        if self.tree.exists(iid) and self.tree.set(iid, "status") == SKIP_TEXT:
                            self._set_status(iid, "En espera", "wait")
                    self._schedule_est_refresh()  # vuelve a mostrar los avisos
                    return
        except OSError:
            pass

        self._save_cfg()
        opts = {"verify": bool(self.v_verify.get()), "dates": bool(self.v_dates.get()),
                "notify": bool(self.v_notify.get()), "workers": self._workers(),
                "auto": auto, "dest": str(dest)}
        self.run_opts = opts
        self.run_settings = s
        self.running = True
        self.user_cancelled = False
        self.cancel_flag.clear()
        self.paused = False
        self.pause_total = 0.0
        self.pb_total.set(0)
        # Cola persistente: si la app se cierra o el equipo se apaga, se puede retomar
        if not auto:
            self.queue_cfg = {**self._settings_dict(), "overwrite": s.overwrite}
            self.queue_trim = [self.v_trim_s.get(), self.v_trim_e.get()]
            self.queue_pending = [str(j[1].path) for j in jobs]
            self._queue_write()
        self._lock_ui(True)
        keep_awake(True)
        w = opts["workers"]
        self._log(f"Iniciando {len(jobs)} conversión(es) a {CODECS[s.codec]}"
                  + (f", {w} a la vez." if w > 1 else "."))
        self.worker = threading.Thread(target=self._work, args=(jobs, s, opts), daemon=True)
        self.worker.start()

    def _lock_ui(self, lock: bool):
        st = "disabled" if lock else "normal"
        for w in (self.b_add, self.b_addf, self.b_rem, self.b_clr, self.b_dest, self.m_codec,
                  self.m_cont, self.m_res, self.m_accel, self.m_quality, self.m_speed,
                  self.m_audio, self.m_over, self.e_dest, self.pct_slider, self.m_atracks,
                  self.m_fps, self.e_trim_s, self.e_trim_e, self.e_target, self.m_prof,
                  self.b_prof_save, self.b_prof_del, self.m_par, self.m_sort, self.b_sort_now,
                  self.b_watch_dir, *self.checks, self._switches[0], self._switches[2],
                  self._switches[3]):
            w.configure(state=st)
        self.b_start.configure(state=st, text="Convirtiendo…" if lock else "▶  Convertir")
        self.b_cancel.configure(state="normal" if lock else "disabled")
        self.b_pause.configure(state="normal" if lock else "disabled", text="⏸  Pausar")
        if lock:
            self.b_noneed.grid_remove()
        else:
            self._refresh_count()

    def toggle_pause(self):
        if not self.running or self.cancel_flag.is_set():
            return
        self.paused = not self.paused
        with self.conv_lock:
            for c in self.active_convs:
                c.pause(self.paused)
        if self.paused:
            self.pause_since = time.time()
            self.b_pause.configure(text="▶  Reanudar")
            self.cur_lbl.configure(text="⏸  En pausa — pulsa «Reanudar» para continuar")
        else:
            self.pause_total += time.time() - self.pause_since
            self.b_pause.configure(text="⏸  Pausar")
            self.cur_lbl.configure(text=self._cur_text)

    def _work(self, jobs, s: Settings, opts: dict):
        if nexo_registro:
            nexo_registro.anotar("ACCION", f"Convertir {len(jobs)} video(s): " + ", ".join(str(j[1].path) for j in jobs[:30]))
            nexo_registro.anotar("AJUSTES", f"{s} · {opts}")
        eff = {j[0]: max(motor.effective_duration(j[1], s) or j[1].duration, 1.0) for j in jobs}
        total_dur = sum(eff.values())
        lock = threading.Lock()
        state = {"done": 0.0, "ok": 0, "fail": 0, "n": 0}
        inflight: dict[str, float] = {}
        total_n = len(jobs)
        t0 = time.time()

        order = {j[0]: k for k, j in enumerate(jobs)}

        def do_job(job):
            iid, info, final, note = job
            if self.cancel_flag.is_set():
                return
            # Mientras este video se convierte, el siguiente de la cola se va leyendo al caché
            nxt = order.get(iid, -1) + max(opts["workers"], 1)
            if 0 <= nxt < len(jobs):
                threading.Thread(target=self._prewarm, args=(jobs[nxt][1].path,),
                                 daemon=True).start()
            with lock:
                state["n"] += 1
                n = state["n"]
            conv = Converter()
            with self.conv_lock:
                self.active_convs.add(conv)
                conv.pause(self.paused)
            if self.cancel_flag.is_set():
                conv.cancel()
            try:
                self._convert_one(conv, n, total_n, iid, info, final, note, s, opts, eff[iid],
                                  total_dur, lock, state, inflight, t0)
            except Exception as e:  # un video con problemas nunca debe detener el lote
                with lock:
                    state["fail"] += 1
                self.q.put(("status", iid, "✗ Error (ver registro)", "err"))
                self.q.put(("log", f"[{info.path.name}] ERROR inesperado: {e}"))
                self.q.put(("result", iid, {"state": "fail", "name": info.path.name,
                                            "src": info.size, "msg": str(e),
                                            "path": str(info.path)}))
            finally:
                with self.conv_lock:
                    self.active_convs.discard(conv)

        with ThreadPoolExecutor(max_workers=max(opts["workers"], 1)) as ex:
            list(ex.map(do_job, jobs))
        self.q.put(("finished", state["ok"], state["fail"], self.cancel_flag.is_set(),
                    time.time() - t0))

    def _prewarm(self, path, mb: int = 48):
        """Lee los primeros y últimos MB del archivo para que queden en el caché del sistema
        (así, al llegarle el turno, el disco no frena el arranque). Nunca falla."""
        try:
            chunk = 1024 * 1024
            with open(path, "rb", buffering=0) as f:
                size = os.fstat(f.fileno()).st_size
                for start in (0, max(size - mb * chunk, mb * chunk)):
                    if start >= size:
                        continue
                    f.seek(start)
                    for _ in range(mb):
                        if self.cancel_flag.is_set() or self.closing or not f.read(chunk):
                            return
        except Exception:
            pass

    def _convert_one(self, conv, n, total_n, iid, info, final, note, s, opts, dur, total_dur,
                     lock, state, inflight, t0):
        if note:
            self.q.put(("log", f"[{info.path.name}] {note}"))
        accel = motor.resolve_accel(s, self.hw)
        attempts = [accel] if accel == "cpu" else [accel, "cpu"]
        success, last_err, cancelled = False, "", False
        t_job = time.time()
        ed = motor.effective_duration(info, s)
        for att in attempts:
            tmp = motor.temp_path_for(final)
            with lock:
                self.current_tmps.add(tmp)
            motor.safe_remove(tmp)
            cmd, notes = motor.build_command(info, s, att, final.suffix, tmp)
            for nt in notes:
                self.q.put(("log", f"[{info.path.name}] {nt}"))
            label = "CPU" if att == "cpu" else HW_VENDORS[att].split(" (")[0]
            self.q.put(("status", iid, f"Convirtiendo ({label}) 0%", "work"))
            self.q.put(("current", f"[{n}/{total_n}] {info.path.name}  →  {final.name}"))

            def prog(frac, speed, _iid=iid, _label=label):
                with lock:
                    inflight[_iid] = frac
                    done = state["done"] + sum(inflight[k] * self._eff_of(k) for k in inflight)
                overall = min(done / total_dur, 1.0)
                self.q.put(("progress", _iid, frac, overall, speed, _label, t0))

            try:
                code, err = conv.run(cmd, ed, prog)
            except ConversionCancelled:
                motor.safe_remove(tmp)
                with lock:
                    self.current_tmps.discard(tmp)
                    inflight.pop(iid, None)
                self.q.put(("status", iid, "Cancelado", "warn"))
                cancelled = True
                break
            except Exception as e:
                code, err = -1, str(e)

            if code == 0 and tmp.exists() and tmp.stat().st_size > 0:
                try:
                    os.replace(tmp, final)
                    success = True
                except OSError as e:
                    last_err = f"No se pudo guardar el archivo final: {e}"
                    motor.safe_remove(tmp)
                with lock:
                    self.current_tmps.discard(tmp)
                break
            motor.safe_remove(tmp)
            with lock:
                self.current_tmps.discard(tmp)
            last_err = (err.strip().splitlines() or ["Error desconocido"])[-1]
            if att != "cpu":
                self.q.put(("log", f"[{info.path.name}] La GPU falló ({last_err}). "
                                   f"Reintentando con CPU…"))
        if cancelled:
            return
        with lock:
            inflight.pop(iid, None)
            state["done"] += dur
        if not success:
            with lock:
                state["fail"] += 1
            self.q.put(("status", iid, "✗ Error (ver registro)", "err"))
            self.q.put(("log", f"[{info.path.name}] ERROR: {last_err}"))
            self.q.put(("result", iid, {"state": "fail", "name": info.path.name,
                                        "src": info.size, "msg": last_err,
                                        "path": str(info.path)}))
            return
        with lock:
            state["ok"] += 1
        try:
            sz = final.stat().st_size
        except OSError:
            sz = 0
        if opts["dates"]:
            motor.copy_times(info.path, final)
        vmaf = None
        if opts["verify"] and sz and not self.cancel_flag.is_set():
            self.q.put(("status", iid, "Verificando calidad…", "work"))
            try:
                vmaf = motor.measure_vmaf(info, s, final, self.cancel_flag.is_set)
            except Exception:
                vmaf = None
        pct = (sz / info.size * 100) if info.size else 0
        base = f"{fmt_size(sz)} ({pct:.0f}%)"
        if vmaf is None:
            text, tag = f"✓ Listo · {base}", "ok"
        elif vmaf >= motor.VMAF_WARN:
            text, tag = f"✓ Listo · {base} · calidad {vmaf:.0f}", "ok"
        else:
            text, tag = f"⚠ Listo · {base} · calidad baja ({vmaf:.0f})", "warn"
            self.q.put(("log", f"[{info.path.name}] la calidad medida es baja ({vmaf:.0f}/100). "
                               f"Prueba con más calidad o un tamaño mayor."))
        self.q.put(("status", iid, text, tag))
        self.q.put(("result", iid, {"state": "ok", "name": info.path.name, "src": info.size,
                                    "out": sz, "secs": time.time() - t_job, "vmaf": vmaf,
                                    "path": str(info.path), "final": str(final), "s": s}))

    def _eff_of(self, iid: str) -> float:
        it = self.items.get(iid)
        if not it or not it["info"]:
            return 1.0
        s = self.run_settings
        return max(motor.effective_duration(it["info"], s) or it["info"].duration, 1.0)

    def _on_result(self, iid, r: dict):
        self.results.append({k: v for k, v in r.items() if k not in ("s", "final")})
        if r["state"] == "ok":
            it = self.items.get(iid)
            if it:
                it["out"], it["vmaf"], it["cs"], it["done"] = r["final"], r["vmaf"], r["s"], True
        try:
            self.queue_pending.remove(r["path"])
        except ValueError:
            pass
        if not self.run_opts.get("auto"):
            self._queue_write()
        self._update_cmp_btn()

    def cancel(self):
        if self.running and messagebox.askyesno(APP_NAME, "¿Cancelar la conversión en curso?\n"
                                                          "El archivo a medio convertir se "
                                                          "borrará. Los ya terminados se "
                                                          "conservan."):
            self._cancel_all()
            self.user_cancelled = True
            self.b_cancel.configure(state="disabled")
            self.b_pause.configure(state="disabled")
            self.cur_lbl.configure(text="Cancelando…")

    def _cancel_all(self):
        self.cancel_flag.set()
        with self.conv_lock:
            for c in list(self.active_convs):
                c.cancel()

    def _notify(self, title: str, body: str):
        """Sonido, parpadeo en la barra de tareas y notificación de Windows (si se puede)."""
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass
        try:
            class FLASHWINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("hwnd", ctypes.c_void_p),
                            ("dwFlags", ctypes.c_uint), ("uCount", ctypes.c_uint),
                            ("dwTimeout", ctypes.c_uint)]
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id()) or self.winfo_id()
            fi = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x0F, 5, 0)
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(fi))
        except Exception:
            pass
        if nexo_estado:
            try:
                # Aviso de Windows solo si no se está mirando la ventana
                mirando = self.state() != "iconic" and self.focus_displayof() is not None
            except Exception:
                mirando = False
            if not mirando:
                nexo_estado.aviso(title, body)
            return
        try:
            import base64
            import subprocess
            esc = lambda t: t.replace("'", "''")
            ps = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
                "ContentType = WindowsRuntime] | Out-Null;"
                "[Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, "
                "ContentType = WindowsRuntime] | Out-Null;"
                "$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
                "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
                "$n = $x.GetElementsByTagName('text');"
                f"$n.Item(0).AppendChild($x.CreateTextNode('{esc(title)}')) | Out-Null;"
                f"$n.Item(1).AppendChild($x.CreateTextNode('{esc(body)}')) | Out-Null;"
                "$t = [Windows.UI.Notifications.ToastNotification]::new($x);"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
                "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'"
                ").Show($t)")
            enc = base64.b64encode(ps.encode("utf-16-le")).decode()
            subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive",
                              "-WindowStyle", "Hidden", "-EncodedCommand", enc],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=motor.CREATE_NO_WINDOW)
        except Exception:
            pass

    def _finished(self, ok, fail, cancelled, elapsed):
        self.running = False
        keep_awake(False)
        self.paused = False
        self._lock_ui(False)
        auto = self.run_opts.get("auto", False)
        if cancelled:
            for iid in self.tree.get_children():
                if self.tree.set(iid, "status") == "En cola":
                    self._set_status(iid, "Cancelado", "warn")
        if not cancelled or self.user_cancelled:
            self.queue_pending = []
            self._queue_clear()
        self.pb_file.set(0)
        self._schedule_est_refresh()  # reanudar mediciones pendientes
        msg = f"{ok} convertido(s)" + (f", {fail} con error" if fail else "") + \
              (" — cancelado" if cancelled else "") + f"  ·  {fmt_time(elapsed)}"
        self.cur_lbl.configure(text=msg)
        if not cancelled:
            self.pb_total.set(1)
            self.tot_lbl.configure(text="Total: 100%")
        self._log("Terminado: " + msg)
        self._update_cmp_btn()
        if self.run_opts.get("notify"):
            self._notify(APP_NAME, f"Terminó: {msg}")
        if not auto and (ok or fail) and not self.closing:
            ventanas.ResumenFinal(self, dict(BG=BG, CARD=CARD, CARD2=CARD2, TEXT=TEXT,
                                             MUTED=MUTED, ACCENT=ACCENT,
                                             ACCENT_HOVER=ACCENT_HOVER, OK=OK, WARN=WARN,
                                             ERR=ERR),
                                  list(self.results), elapsed, self.run_opts.get("dest", ""),
                                  cancelled)

    # --------------------------------------------------------- Bucle UI
    def _poll(self):
        try:
            last_prog = None
            for _ in range(500):
                ev = self.q.get_nowait()
                kind = ev[0]
                if kind == "progress":
                    last_prog = ev
                    continue
                if last_prog:  # aplicar el progreso pendiente antes que cualquier otro evento
                    self._apply_progress(last_prog)
                    last_prog = None
                if kind == "probe":
                    self._probe_done(ev[1], ev[2])
                elif kind == "hw":
                    self._hw_done(ev[1])
                elif kind == "status":
                    self._set_status(ev[1], ev[2], ev[3])
                elif kind == "log":
                    self._log(ev[1])
                elif kind == "current":
                    self._cur_text = ev[1]
                    if not self.paused:
                        self.cur_lbl.configure(text=ev[1])
                    self.pb_file.set(0)
                elif kind == "result":
                    self._on_result(ev[1], ev[2])
                elif kind == "finished":
                    self._finished(*ev[1:])
                elif kind == "est":
                    self._est_done(*ev[1:])
        except queue.Empty:
            pass
        if last_prog:
            self._apply_progress(last_prog)
        self.after(120, self._poll)

    def _apply_progress(self, ev):
        if self.running:
            _, iid, frac, overall, speed, label, t0 = ev
            self.pb_file.set(frac)
            self.pb_total.set(overall)
            sp = f"  ·  {speed}" if speed and speed != "N/A" else ""
            self._set_status(iid, f"Convirtiendo ({label}) {frac * 100:.0f}%{sp}", "work")
            now = time.time()
            el = now - t0 - self.pause_total - (now - self.pause_since if self.paused else 0)
            el = max(el, 0.0)
            eta = (el / overall - el) if overall > 0.01 else 0
            self.tot_lbl.configure(text=f"Total: {overall * 100:.1f}%   ·   transcurrido "
                                        f"{fmt_time(el)}   ·   restante aprox. {fmt_time(eta)}")

    def _on_close(self):
        was_running = self.running
        if was_running and not messagebox.askyesno(APP_NAME, "Hay una conversión en curso.\n"
                                                             "¿Cancelarla y salir?"):
            return
        self.closing = True
        self._watch_stop()
        self.est_gen += 1          # detiene cualquier medición en curso
        self.est_event.set()
        if was_running:
            self._cancel_all()     # la cola pendiente queda guardada para retomarla
            if self.worker:
                self.worker.join(timeout=8)
            for tmp in list(self.current_tmps):
                motor.safe_remove(tmp)
            keep_awake(False)
        self._save_cfg()
        self.probe_pool.shutdown(wait=False, cancel_futures=True)
        self.destroy()


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Crisalida.App")
    except Exception:
        pass
    app = App()
    if len(sys.argv) > 1:
        app.after(300, lambda: app._add_paths(sys.argv[1:]))
    app.mainloop()


if __name__ == "__main__":
    main()

"""Rutas, ajustes persistentes y constantes de Chispa."""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

APP_NAME = "Chispa"
APP_TAGLINE = "Clips virales en piloto automático"
VERSION = "0.1.0-piloto"


def app_root() -> Path:
    """Carpeta de la app (funciona también empaquetada con PyInstaller)."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


def project_root() -> Path:
    """Carpeta del proyecto (la que contiene main.py y chispa\\).

    Empaquetada, el .exe vive en dist\\Chispa\\, así que se busca hacia arriba;
    si no aparece (exe copiado a otro sitio), se usa la carpeta del .exe."""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        for d in (exe_dir, *exe_dir.parents):
            if (d / "main.py").is_file() and (d / "chispa" / "config.py").is_file():
                return d
        return exe_dir
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    """Ajustes, perfiles, modelos y caché: en la carpeta «datos» del proyecto
    (no en %APPDATA%, para no llenar el disco C:). CHISPA_DATA permite cambiarla."""
    override = os.environ.get("CHISPA_DATA")
    base = Path(override) if override else project_root() / "datos"
    base.mkdir(parents=True, exist_ok=True)
    return base


def cache_dir() -> Path:
    d = data_dir() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def models_dir() -> Path:
    d = data_dir() / "models"
    d.mkdir(parents=True, exist_ok=True)
    return d


def profiles_dir() -> Path:
    d = data_dir() / "perfiles"
    d.mkdir(parents=True, exist_ok=True)
    return d


def profile_file(path: str | None) -> str | None:
    """Un archivo de un estilo (tu logo, tu cierre) aunque la carpeta de Chispa se haya movido de sitio:
    los estilos guardan la ruta completa, así que si ya no existe se busca con el mismo nombre en «perfiles»."""
    if not path or Path(path).exists():
        return path
    moved = profiles_dir() / Path(path).name
    return str(moved) if moved.exists() else path


SETTINGS_FILE = data_dir() / "ajustes.json"


@dataclass
class Settings:
    output_dir: str = str(Path.home() / "Videos" / "Chispa")
    whisper_model: str = "large-v3-turbo"   # tiny / base / small / medium / large-v3 / large-v3-turbo
    language: str = "es"                    # "auto" para detectar
    use_gpu: bool = True
    clips_min: int = 10
    clips_max: int = 20
    min_duration: float = 20.0
    max_duration: float = 59.0
    mode: str = "estilo"                    # "estilo" (aprende de mis clips) | "improvisar" (viral libre)
    layout: str = "mio"                     # mio | auto | cara | desenfoque | split
    subtitles: bool = True
    subtitle_style: str = "mio"             # mio | karaoke | palabra | limpio | ninguno
    hook_title: bool = True
    active_profile: str = ""                # nombre del perfil de estilo entrenado
    extra_keywords: list[str] = field(default_factory=list)
    games: list = field(default_factory=list)   # tus juegos (vacío = lista de serie de games.py)
    force_game: str = ""                    # juego elegido a mano para esta tanda (vacío = detectarlo)
    label_tag: str = ""                     # marca en el nombre de la carpeta (al comparar estilos)
    llm_model: str = "qwen36"               # IA grande a usar: qwen36
    use_llm: bool = True                   # IA local de contexto y títulos (si está descargada)
    train_max_clips: int = 300              # clips más recientes a analizar a fondo al entrenar
    watch_enabled: bool = False             # modo vigilante
    watch_folder: str = ""
    watch_processed: list[str] = field(default_factory=list)
    detect_faces: bool = True               # analizar caras (para seguirte y encontrar tu facecam)
    auto_count: bool = False                # nº de clips idóneo: lo decide Chispa
    all_situations: bool = False            # un clip por cada situación que encuentre la IA (excluye el idóneo)
    all_min_note: float = 6.0               # «Todas las situaciones»: solo las de esta nota o más (0 = todas)
    score_range: str = ""                   # «Todas las situaciones»: solo los clips con estos puntos ★ (p. ej. «85» o «60-69»)
    combine_situations: bool = False        # juntar situaciones seguidas del mismo contexto en un clip más largo
    auto_duration: bool = False             # duración idónea: la decide Chispa
    perf_mode: str = "equilibrado"          # maximo | equilibrado | ligero
    show_visualizer: bool = True            # panel que enseña lo que está haciendo
    squeeze: float = 0.22                   # «Mi formato»: cuánto se estrechan los lados (como en CapCut)
    add_logo: bool = True                   # «Mi formato»: poner tu logo aprendido (si el directo no lo trae ya)
    jump_cuts: bool = False                 # «Cortes como los míos»: quitar silencios y trozos aburridos como tú
    cut_lookahead: float = 10.0             # antes de cortar un silencio, mirar estos segundos por si se viene algo
    open_hook: bool = False                 # «Empezar con gancho»: lo mejor del clip al principio (3-5 s), como tú
    censor: bool = False                    # censurar groserías (pitido + media palabra tapada)
    zoom_fx: bool = False                   # zoom de golpe en los momentos fuertes
    sound_fx: bool = False                  # efectos de sonido virales
    narrator: bool = False                  # «🎙️ Narrador como el mío»: una voz aparte que comenta el clip (narrador.py)
    sound_library: str = ""                 # carpeta con TUS efectos de sonido (para aprender cuándo los pones)
    create_config: str = ""                 # configuración guardada elegida en «Crear clips» ("" = a mano)
    no_review: bool = False                 # «Sin revisión»: renderizar directo (apagado = revisar antes)

    @classmethod
    def load(cls) -> "Settings":
        if SETTINGS_FILE.exists():
            try:
                raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
                return cls(**known)
            except Exception:
                pass
        return cls()

    def save(self) -> None:
        SETTINGS_FILE.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False), encoding="utf-8")


# ------------------------------------------------------------------ configuraciones guardadas de «Crear clips»
CONFIGS_FILE = data_dir() / "configuraciones.json"
# lo que guarda una configuración: todo lo que eliges en «Crear clips»
CONFIG_KEYS = ("mode", "clips_min", "clips_max", "min_duration", "max_duration", "layout", "subtitles",
               "subtitle_style", "hook_title", "active_profile", "use_llm", "detect_faces", "auto_count",
               "all_situations", "all_min_note", "score_range", "combine_situations", "auto_duration", "perf_mode", "squeeze",
               "add_logo", "jump_cuts", "open_hook", "censor", "zoom_fx", "sound_fx", "no_review", "narrator")


def load_configs() -> dict:
    try:
        data = json.loads(CONFIGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_configs(data: dict) -> None:
    CONFIGS_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".flv", ".webm", ".ts", ".m4v"}

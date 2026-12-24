"""
Motor de conversión de video de Crisálida.
Usa FFmpeg/FFprobe incluidos dentro de la propia aplicación (carpeta "bin").
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

VIDEO_EXTS = {
    ".mp4", ".m4v", ".mkv", ".mov", ".avi", ".wmv", ".flv", ".webm", ".ts",
    ".m2ts", ".mts", ".mpg", ".mpeg", ".3gp", ".3g2", ".ogv", ".vob", ".mxf",
    ".divx", ".f4v", ".asf", ".rm", ".rmvb", ".dv", ".y4m", ".hevc", ".h264",
    ".h265", ".264", ".265", ".ivf", ".obu",
}


# --------------------------------------------------------------------------
# Localización de los binarios incluidos
# --------------------------------------------------------------------------
def _base_dirs() -> list[Path]:
    dirs = []
    if getattr(sys, "_MEIPASS", None):
        dirs.append(Path(sys._MEIPASS))
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).parent)
    dirs.append(Path(__file__).resolve().parent)
    return dirs


def find_binary(name: str) -> str:
    for d in _base_dirs():
        p = d / "bin" / f"{name}.exe"
        if p.is_file():
            return str(p)
    import nexo_rutas  # noqa: F401  (añade el FFmpeg descargado al PATH)
    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError("Falta FFmpeg: abre Nexo y pulsa Componentes para descargarlo.")


FFMPEG = find_binary("ffmpeg")
FFPROBE = find_binary("ffprobe")


def _run(args: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL,
    )


# --------------------------------------------------------------------------
# Definición de formatos
# --------------------------------------------------------------------------
CODECS = {
    "h264": "H.264 (AVC)",
    "hevc": "H.265 (HEVC)",
    "av1": "AV1",
    "vp9": "VP9",
    "prores": "ProRes 422 (edición)",
    "h264intra": "H.264 intra-frame (para editar)",
}

CONTAINERS = {
    "same": "Igual que el original",
    ".mp4": "MP4",
    ".mkv": "MKV",
    ".mov": "MOV",
    ".webm": "WEBM",
}

# Qué códecs de video admite cada contenedor de salida (combinaciones seguras)
CONTAINER_VIDEO = {
    ".mp4": {"h264", "hevc", "av1", "vp9", "h264intra"},
    ".m4v": {"h264", "hevc", "av1"},
    ".mov": {"h264", "hevc", "prores", "h264intra"},
    ".mkv": {"h264", "hevc", "av1", "vp9", "prores", "h264intra"},
    ".webm": {"av1", "vp9"},
    ".ts": {"h264", "hevc"},
    ".m2ts": {"h264", "hevc"},
    ".mts": {"h264", "hevc"},
}

MUXER = {
    ".mp4": "mp4", ".m4v": "mp4", ".mov": "mov", ".mkv": "matroska",
    ".webm": "webm", ".ts": "mpegts", ".m2ts": "mpegts", ".mts": "mpegts",
}

# Audio que se puede copiar sin recodificar en cada contenedor
CONTAINER_AUDIO_COPY = {
    ".mp4": {"aac", "mp3", "ac3", "eac3", "alac"},
    ".m4v": {"aac", "mp3", "ac3", "eac3", "alac"},
    ".mov": {"aac", "mp3", "ac3", "eac3", "alac", "pcm_s16le", "pcm_s24le",
             "pcm_s16be", "pcm_s24be", "pcm_f32le"},
    ".mkv": None,  # None = admite todo
    ".webm": {"opus", "vorbis"},
    ".ts": {"aac", "mp3", "ac3", "eac3", "mp2"},
    ".m2ts": {"aac", "mp3", "ac3", "eac3", "mp2"},
    ".mts": {"aac", "mp3", "ac3", "eac3", "mp2"},
}

TEXT_SUBS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
IMAGE_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}

QUALITIES = ["Tamaño similar al original", "Sin pérdida visible (pesa más)",
             "Calidad alta", "Equilibrada", "Archivo pequeño",
             "Reducir a un % del original", "Meta de tamaño por video (GB)"]
SIMILAR = 0
PERCENT = 5
TARGET = 6
RATE_GOAL = (PERCENT, TARGET)  # modos en los que el peso final se fija de antemano
TARGET_GB_MIN, TARGET_GB_MAX = 0.05, 500.0
QUALITY_MODES = (1, 2, 3, 4)   # modos de calidad fija (el peso depende del contenido)

# Límite de fotogramas por segundo (solo se baja, nunca se sube)
FPS_LIMITS = ["Original (sin cambios)", "Máximo 60 fps", "Máximo 30 fps", "Máximo 24 fps"]
FPS_VALUES = [0, 60, 30, 24]
# Qué pistas de audio conservar
AUDIO_TRACKS = ["Conservar todas las pistas", "Solo la primera pista", "Quitar el audio"]
# Orden de la lista
SORT_MODES = ["Nombre (A-Z)", "Tamaño (mayor primero)", "Ahorro estimado (mayor primero)",
              "Duración (más larga primero)"]
# Por debajo de esta puntuación VMAF el video se marca como de calidad dudosa
VMAF_WARN = 90.0
PERCENT_MIN, PERCENT_MAX, PERCENT_STEP = 10, 100, 5
# Avisos: si el peso estimado queda a partir de este % del original, no vale la pena aligerarlo
NO_NEED_RATIO = 0.85
SPEEDS = ["Lenta (mejor compresión)", "Normal", "Rápida"]
AUDIO_MODES = ["Copiar original (si es compatible)", "Convertir a AAC", "Convertir a Opus"]

# Resoluciones de salida: se aplican al lado corto del video (sirve para horizontal y vertical).
# Nunca se aumenta la resolución.
RESOLUTIONS = ["Original (sin cambios)", "4K · 2160p", "2K · 1440p", "Full HD · 1080p",
               "HD · 720p", "SD · 480p"]
RES_SHORT = [0, 2160, 1440, 1080, 720, 480]

# Eficiencia relativa de compresión (bits necesarios para la misma calidad, H.264 = 1)
EFFICIENCY = {"h264": 1.0, "hevc": 0.65, "av1": 0.5, "vp9": 0.65, "vp8": 1.1,
              "mpeg4": 1.4, "msmpeg4v3": 1.5, "mpeg2video": 2.0, "mpeg1video": 2.2,
              "wmv3": 1.3, "vc1": 1.3, "h263": 1.6, "flv1": 1.6, "prores": 6.0,
              "h264intra": 5.0}
# Códecs de edición: peso fijo por píxel, sin modos de bitrate ni aceleración por GPU
EDIT_CODECS = ("prores", "h264intra")
# H.264 intra-frame: bits por píxel aproximados y CRF por nivel de calidad
INTRA_BPP = [1.6, 1.2, 0.85, 0.55]
INTRA_CRF = [12, 14, 17, 21]
# Margen permitido respecto al peso original en modo "Tamaño similar"
SIZE_MIN, SIZE_MAX = 0.80, 1.15
MIN_BITRATE = 300_000

# Valores CRF / CQ (índice 1..4 de QUALITIES -> 0..3 aquí). Calibrados con VMAF.
Q_TABLE = {
    ("h264", "cpu"): [16, 19, 23, 27],
    ("hevc", "cpu"): [18, 22, 26, 30],
    ("av1", "cpu"): [22, 28, 34, 40],
    ("vp9", "cpu"): [24, 31, 36, 42],
    ("h264", "gpu"): [18, 23, 27, 31],
    ("hevc", "gpu"): [20, 25, 29, 33],
    ("av1", "gpu"): [24, 29, 34, 38],
}
# Bits por píxel aproximados (equivalente AV1) para la estimación inicial antes de medir
HEUR_BPP_AV1 = [0.30, 0.18, 0.10, 0.06]
# ProRes: bits por píxel por perfil (HQ, HQ, 422, LT)
PRORES_BPP = [3.54, 3.54, 2.36, 1.64]

HW_VENDORS = {
    "nvenc": "GPU NVIDIA (NVENC)",
    "qsv": "GPU Intel (Quick Sync)",
    "amf": "GPU AMD (AMF)",
}


def detect_hw_encoders() -> dict[str, set[str]]:
    """Prueba realmente cada codificador por hardware. Devuelve {codec: {vendors}}."""
    found: dict[str, set[str]] = {"h264": set(), "hevc": set(), "av1": set()}
    for vendor in HW_VENDORS:
        for codec in ("h264", "hevc", "av1"):
            enc = f"{codec}_{vendor}"
            try:
                r = _run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                          "-i", "color=black:s=256x256:d=0.2", "-c:v", enc,
                          "-f", "null", "-"], timeout=25)
                if r.returncode == 0:
                    found[codec].add(vendor)
            except Exception:
                pass
    return found


# --------------------------------------------------------------------------
# Análisis de archivos
# --------------------------------------------------------------------------
@dataclass
class MediaInfo:
    path: Path
    ok: bool = False
    error: str = ""
    duration: float = 0.0
    vcodec: str = ""
    width: int = 0       # dimensiones tal como se ven (ya considerando rotación)
    height: int = 0
    pix_fmt: str = ""
    fps: str = ""
    video_index: int = -1
    audio: list[dict] = field(default_factory=list)
    subs: list[dict] = field(default_factory=list)
    attachments: int = 0
    size: int = 0
    vbitrate: int = 0  # bitrate de la pista de video (bps)

    @property
    def ten_bit(self) -> bool:
        p = self.pix_fmt
        return any(x in p for x in ("10", "12", "16")) or p in ("p010le", "p016le")

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}" if self.width else "-"

    @property
    def fps_value(self) -> float:
        try:
            n, _, d = self.fps.partition("/")
            v = float(n) / float(d or 1)
            return v if 1 <= v <= 1000 else 30.0
        except (ValueError, ZeroDivisionError):
            return 30.0


def _int(x) -> int:
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return 0


def _measure_audio_bitrates(info: MediaInfo, seconds: int = 60):
    """Mide el bitrate real de las pistas de audio que no lo indican, leyendo sus paquetes."""
    try:
        r = _run([FFPROBE, "-v", "error", "-select_streams", "a",
                  "-show_entries", "packet=stream_index,size,pts_time",
                  "-read_intervals", f"%+{seconds}", "-print_format", "json",
                  str(info.path)], timeout=60)
        packets = json.loads(r.stdout or "{}").get("packets", [])
    except Exception:
        return
    acc: dict[int, list] = {}
    for p in packets:
        try:
            idx, size, t = int(p["stream_index"]), int(p["size"]), float(p["pts_time"])
        except (KeyError, TypeError, ValueError):
            continue
        a = acc.setdefault(idx, [0, t, t, 0])  # bytes, t_min, t_max, paquetes
        a[0] += size
        a[1] = min(a[1], t)
        a[2] = max(a[2], t)
        a[3] += 1
    for st in info.audio:
        a = acc.get(st["index"])
        if st["bitrate"] <= 0 and a and a[3] > 10 and a[2] > a[1]:
            span = (a[2] - a[1]) * a[3] / (a[3] - 1)  # incluye la duración del último paquete
            st["bitrate"] = int(a[0] * 8 / span)


def probe(path: Path) -> MediaInfo:
    info = MediaInfo(path=path)
    try:
        info.size = path.stat().st_size
    except OSError:
        pass
    try:
        r = _run([FFPROBE, "-v", "error", "-print_format", "json",
                  "-show_format", "-show_streams", str(path)], timeout=60)
    except subprocess.TimeoutExpired:
        info.error = "No se pudo analizar (tiempo agotado)"
        return info
    if r.returncode != 0:
        info.error = (r.stderr.strip().splitlines() or ["Archivo no válido"])[-1]
        return info
    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        info.error = "Respuesta de análisis no válida"
        return info

    streams = data.get("streams", [])
    vstream = None
    for s in streams:
        if (s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
                and _int(s.get("width")) > 0):
            vstream = s
            break
    if vstream is None:
        info.error = "No contiene pista de video"
        return info

    info.video_index = int(vstream["index"])
    info.vcodec = vstream.get("codec_name", "?")
    info.width = _int(vstream.get("width"))
    info.height = _int(vstream.get("height"))
    info.pix_fmt = vstream.get("pix_fmt", "") or ""
    info.fps = vstream.get("avg_frame_rate", "") or vstream.get("r_frame_rate", "")
    if info.fps in ("0/0", ""):
        info.fps = vstream.get("r_frame_rate", "30/1")

    # Rotación (videos de celular): FFmpeg gira el video al convertir,
    # así que se usan las dimensiones tal como se ven.
    rot = 0
    for sd in vstream.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = _int(sd.get("rotation"))
    if not rot:
        rot = _int((vstream.get("tags") or {}).get("rotate"))
    if abs(rot) % 180 == 90:
        info.width, info.height = info.height, info.width

    for s in streams:
        t = s.get("codec_type")
        if t == "audio":
            info.audio.append({"index": int(s["index"]), "codec": s.get("codec_name", ""),
                               "channels": _int(s.get("channels")) or 2,
                               "bitrate": _int(s.get("bit_rate"))})
        elif t == "subtitle":
            info.subs.append({"index": int(s["index"]), "codec": s.get("codec_name", "")})
        elif t == "attachment":
            info.attachments += 1

    dur = 0.0
    for cand in (data.get("format", {}).get("duration"), vstream.get("duration")):
        try:
            if cand is not None:
                dur = float(cand)
                if dur > 0:
                    break
        except (TypeError, ValueError):
            pass
    info.duration = max(dur, 0.0)

    # Muchos MKV (OBS, etc.) no indican el bitrate del audio: se mide con el primer minuto
    if any(a["bitrate"] <= 0 for a in info.audio):
        _measure_audio_bitrates(info)

    # Bitrate de la pista de video
    vb = _int(vstream.get("bit_rate"))
    if vb <= 0:
        audio_b = sum(a["bitrate"] or 192_000 for a in info.audio)
        total = _int(data.get("format", {}).get("bit_rate"))
        if total <= 0 and info.duration > 0 and info.size > 0:
            total = int(info.size * 8 / info.duration)
        vb = total - audio_b if total > audio_b else int(total * 0.9)
    info.vbitrate = max(vb, 0)
    info.ok = True
    return info


# --------------------------------------------------------------------------
# Ajustes y cálculos
# --------------------------------------------------------------------------
@dataclass
class Settings:
    codec: str = "hevc"
    container: str = "same"
    accel: str = "auto"          # "auto", "cpu", "nvenc", "qsv", "amf"
    quality: int = 0
    speed: int = 1
    audio: int = 0
    overwrite: bool = False
    resolution: int = 0
    percent: int = 60            # solo para el modo "Reducir a un % del original"
    target_gb: float = 8.0       # solo para el modo "Meta de tamaño por video"
    fps_limit: int = 0           # índice de FPS_LIMITS
    trim_start: float = 0.0      # segundos que se quitan al inicio de cada video
    trim_end: float = 0.0        # segundos que se quitan al final de cada video
    audio_tracks: int = 0        # índice de AUDIO_TRACKS


def effective_duration(info: MediaInfo, s: Settings) -> float:
    """Duración del video ya recortado (la que tendrá el resultado)."""
    if info.duration <= 0:
        return 0.0
    return max(info.duration - max(s.trim_start, 0.0) - max(s.trim_end, 0.0), 0.0)


def trim_problem(info: MediaInfo, s: Settings) -> str:
    """Texto de error si el recorte deja el video sin contenido; '' si todo bien."""
    if (s.trim_start > 0 or s.trim_end > 0) and info.duration > 0 \
            and effective_duration(info, s) < 0.5:
        return "El recorte deja el video sin contenido"
    return ""


def out_fps(info: MediaInfo, s: Settings) -> float:
    """Fotogramas por segundo del resultado (solo se limita hacia abajo)."""
    src = info.fps_value
    lim = FPS_VALUES[s.fps_limit] if 0 <= s.fps_limit < len(FPS_VALUES) else 0
    return float(lim) if lim and src > lim + 0.5 else src


def _fps_factor(info: MediaInfo, s: Settings) -> float:
    return min(out_fps(info, s) / max(info.fps_value, 1.0), 1.0)


def output_dims(info: MediaInfo, s: Settings) -> tuple[int, int]:
    """Dimensiones de salida (pares, sin aumentar nunca la resolución)."""
    w, h = info.width, info.height
    t = RES_SHORT[s.resolution] if 0 <= s.resolution < len(RES_SHORT) else 0
    short = min(w, h)
    if t and short > t:
        f = t / short
        w = int(round(w * f / 2)) * 2
        h = int(round(h * f / 2)) * 2
    else:
        w -= w % 2
        h -= h % 2
    return max(w, 2), max(h, 2)


def _pixel_factor(info: MediaInfo, s: Settings) -> float:
    ow, oh = output_dims(info, s)
    src = max(info.width * info.height, 1)
    return min((ow * oh) / src, 1.0)


def target_bitrate(info: MediaInfo, s: Settings) -> int:
    """Bitrate de video objetivo (bps) para un peso similar al original. 0 = desconocido."""
    if info.vbitrate <= 0:
        return 0
    f = EFFICIENCY.get(s.codec, 1.0) / EFFICIENCY.get(info.vcodec, 1.0)
    f = min(max(f, SIZE_MIN), SIZE_MAX)
    f *= _pixel_factor(info, s) ** 0.75  # menos píxeles -> menos bits
    f *= _fps_factor(info, s) ** 0.7     # menos fotogramas -> menos bits
    return max(int(info.vbitrate * f), MIN_BITRATE)


def percent_bitrate(info: MediaInfo, s: Settings, out_ext: str) -> int:
    """Bitrate de video para cumplir el peso fijado de antemano: el % elegido del original
    o la meta en GB. 0 = no se puede calcular (falta duración o tamaño)."""
    eff = effective_duration(info, s)
    if info.duration <= 0 or eff <= 0:
        return 0
    abps = sum(br for _st, _m, br in _audio_plan(info, s, out_ext))
    if s.quality == TARGET:
        goal_bits = min(max(s.target_gb, TARGET_GB_MIN), TARGET_GB_MAX) * 1024 ** 3 * 8
        total_bps = goal_bits / eff / 1.01  # 1% de contenedor
    else:
        if info.size <= 0:
            return 0
        pct = min(max(s.percent, PERCENT_MIN), PERCENT_MAX) / 100
        total_bps = info.size * 8 * pct / info.duration / 1.01
    return max(int(total_bps - abps), MIN_BITRATE)


def _qi(s: Settings) -> int:
    """Índice 0..3 de la tabla de calidad. Los modos por bitrate usan "Calidad alta" de respaldo."""
    return s.quality - 1 if s.quality in QUALITY_MODES else 1


def quality_cap(info: MediaInfo, s: Settings) -> int:
    """Tope de bitrate en modos de calidad: nunca más datos de los que tiene el original."""
    if info.vbitrate <= 0:
        return 0
    f = max(EFFICIENCY.get(s.codec, 1.0) / EFFICIENCY.get(info.vcodec, 1.0), 1.0) * 1.25
    f *= _pixel_factor(info, s) ** 0.75
    f *= _fps_factor(info, s) ** 0.7
    return max(int(info.vbitrate * f), 2_000_000)


def output_extension(src: Path, settings: Settings) -> tuple[str, str]:
    """Devuelve (extensión, nota). Mantiene la del original si es compatible."""
    codec = settings.codec
    if settings.container == "same":
        ext = src.suffix.lower()
        if codec in CONTAINER_VIDEO.get(ext, set()):
            return src.suffix, ""  # se conserva tal cual (incluidas mayúsculas)
        fb = ".mov" if codec in EDIT_CODECS else ".mp4"
        return fb, f"{src.suffix or 'sin extensión'} no admite {CODECS[codec]}; se guardará como {fb}"
    return settings.container, ""


def container_supports(container: str, codec: str) -> bool:
    if container == "same":
        return True
    return codec in CONTAINER_VIDEO.get(container, set())


def resolve_accel(settings: Settings, hw: dict[str, set[str]]) -> str:
    codec = settings.codec
    avail = hw.get(codec, set())
    if settings.accel == "cpu" or codec in ("vp9", "prores", "h264intra"):
        return "cpu"
    if settings.accel == "auto":
        for v in ("nvenc", "qsv", "amf"):
            if v in avail:
                return v
        return "cpu"
    return settings.accel if settings.accel in avail else "cpu"


# --------------------------------------------------------------------------
# Construcción del comando
# --------------------------------------------------------------------------
def _video_args(info: MediaInfo, s: Settings, accel: str, out_ext: str) -> list[str]:
    codec, sp = s.codec, s.speed
    ten = info.ten_bit
    a: list[str] = []

    # Modos por bitrate: "Tamaño similar" y "Reducir a un %" (calculados del original)
    if s.quality == SIMILAR:
        tb = target_bitrate(info, s)
    elif s.quality in RATE_GOAL:
        tb = percent_bitrate(info, s, out_ext)
    else:
        tb = 0
    # Índice de calidad para modos CRF/CQ (si no se conoce el bitrate, se usa "Calidad alta")
    qi = _qi(s)
    cap = quality_cap(info, s) if not tb else 0

    # En modo % el objetivo es también el techo: medido, así no se pasa del % elegido
    # (con margen de 1.5x NVENC se pasaba ~5-13%).
    ceiling = 1.0 if s.quality in RATE_GOAL else 1.5

    def rate(extra_max=True):
        r = ["-b:v", str(tb)]
        if extra_max:
            r += ["-maxrate", str(int(tb * ceiling)), "-bufsize", str(tb * 2)]
        return r

    def capped():
        return ["-maxrate", str(cap), "-bufsize", str(cap * 2)] if cap else []

    # Escalado (cambio de resolución) y dimensiones pares (requisito de 4:2:0)
    ow, oh = output_dims(info, s)
    vf = []
    if out_fps(info, s) != info.fps_value:
        vf.append(f"fps={FPS_VALUES[s.fps_limit]}")
    if (ow, oh) != (info.width, info.height):
        vf.append(f"scale={ow}:{oh}:flags=lanczos")
    if vf:
        a += ["-vf", ",".join(vf)]

    if accel == "cpu":
        if codec == "h264intra":
            # Todos los fotogramas son clave (GOP 1): se edita y se salta por la línea de
            # tiempo sin esfuerzo. Sin B-frames, 8 bits 4:2:0 (lo decodifica cualquier editor).
            a += ["-c:v", "libx264", "-preset", ["slow", "medium", "veryfast"][sp],
                  "-crf", str(INTRA_CRF[qi]), "-g", "1", "-bf", "0", "-pix_fmt", "yuv420p"]
        elif codec == "h264":
            a += ["-c:v", "libx264", "-preset", ["slow", "medium", "veryfast"][sp]]
            a += rate() if tb else ["-crf", str(Q_TABLE[("h264", "cpu")][qi])] + capped()
            a += ["-pix_fmt", "yuv420p"]
        elif codec == "hevc":
            a += ["-c:v", "libx265", "-preset", ["slow", "medium", "fast"][sp]]
            a += rate() if tb else ["-crf", str(Q_TABLE[("hevc", "cpu")][qi])] + capped()
            a += ["-pix_fmt", "yuv420p10le" if ten else "yuv420p",
                  "-x265-params", "log-level=error"]
        elif codec == "av1":
            a += ["-c:v", "libsvtav1", "-preset", ["5", "8", "10"][sp]]
            a += rate(False) if tb else ["-crf", str(Q_TABLE[("av1", "cpu")][qi])]
            a += ["-pix_fmt", "yuv420p10le" if ten else "yuv420p",
                  "-svtav1-params", "progress=0"]
        elif codec == "vp9":
            a += ["-c:v", "libvpx-vp9"]
            a += rate(False) if tb else ["-b:v", "0", "-crf", str(Q_TABLE[("vp9", "cpu")][qi])]
            a += ["-deadline", "good", "-cpu-used", ["1", "3", "5"][sp],
                  "-row-mt", "1", "-pix_fmt", "yuv420p10le" if ten else "yuv420p"]
        elif codec == "prores":
            # ProRes no usa bitrate: es un formato de edición, siempre pesa mucho más
            a += ["-c:v", "prores_ks", "-profile:v", ["3", "3", "2", "1"][qi],
                  "-vendor", "apl0", "-pix_fmt", "yuv422p10le"]
    else:
        g = Q_TABLE[(codec, "gpu")][qi]
        enc = f"{codec}_{accel}"
        bit10 = ten and codec in ("hevc", "av1")
        if accel == "nvenc":
            a += ["-c:v", enc, "-preset", ["p7", "p5", "p3"][sp], "-tune", "hq", "-rc", "vbr"]
            if tb:
                a += rate()
            else:
                # Importante: sin -maxrate explícito NVENC limita el bitrate por su cuenta
                # (~30 Mbps) y la calidad elegida no se respeta.
                a += ["-cq", str(g), "-b:v", "0"]
                a += capped() if cap else ["-maxrate", "250M", "-bufsize", "500M"]
            a += ["-multipass", "2", "-rc-lookahead", "32", "-spatial-aq", "1",
                  "-pix_fmt", "p010le" if bit10 else "yuv420p"]
            if codec in ("h264", "hevc"):
                a += ["-temporal-aq", "1"]
        elif accel == "qsv":
            a += ["-c:v", enc, "-preset", ["veryslow", "medium", "veryfast"][sp]]
            a += rate() if tb else ["-global_quality", str(g)]
            a += ["-pix_fmt", "p010le" if bit10 else "nv12"]
        elif accel == "amf":
            a += ["-c:v", enc, "-quality", ["quality", "balanced", "speed"][sp]]
            if tb:
                a += ["-rc", "vbr_peak"] + rate()
            else:
                a += ["-rc", "cqp", "-qp_i", str(g), "-qp_p", str(g)]
                if codec in ("h264", "hevc"):
                    a += ["-qp_b", str(g)]
            a += ["-pix_fmt", "p010le" if bit10 else "nv12"]

    if codec == "hevc" and out_ext.lower() in (".mp4", ".m4v", ".mov"):
        a += ["-tag:v", "hvc1"]  # compatibilidad con Apple / Windows
    return a


def _audio_plan(info: MediaInfo, s: Settings, out_ext: str) -> list[tuple[dict, str, int]]:
    """Para cada pista de audio: (pista, 'copy'|'aac'|'opus', bitrate_bps)."""
    ext = out_ext.lower()
    allowed = CONTAINER_AUDIO_COPY.get(ext, {"aac"})
    plan = []
    tracks = info.audio if s.audio_tracks == 0 else info.audio[:1] if s.audio_tracks == 1 else []
    if s.codec == "h264intra":
        # Audio sin pérdida (PCM) donde el contenedor lo permite; si no, AAC alto
        for st in tracks:
            ch = max(st["channels"], 1)
            if ext in (".mov", ".mkv"):
                plan.append((st, "pcm", 48000 * 16 * ch))
            else:
                plan.append((st, "aac", min(128 * ch, 640) * 1000))
        return plan
    for st in tracks:
        codec, ch = st["codec"], max(st["channels"], 1)
        want = s.audio  # 0 copiar, 1 aac, 2 opus
        if ext == ".webm" and want != 2:
            want = 0 if codec in ("opus", "vorbis") and want == 0 else 2
        if want == 0 and (allowed is None or codec in allowed):
            plan.append((st, "copy", st.get("bitrate") or 192_000))
            continue
        if want == 2 and ext in (".ts", ".m2ts", ".mts", ".mov"):
            want = 1  # Opus no es fiable en estos contenedores
        if want == 2:
            plan.append((st, "opus", min(64 * ch + 32, 512) * 1000))
        else:
            plan.append((st, "aac", min(96 * ch, 640) * 1000))
    return plan


def _audio_args(info: MediaInfo, s: Settings, out_ext: str) -> tuple[list[str], list[str]]:
    maps, args = [], []
    for i, (st, mode, br) in enumerate(_audio_plan(info, s, out_ext)):
        maps += ["-map", f"0:{st['index']}"]
        if mode == "copy":
            args += [f"-c:a:{i}", "copy"]
        elif mode == "pcm":
            args += [f"-c:a:{i}", "pcm_s16le"]
        elif mode == "opus":
            args += [f"-c:a:{i}", "libopus", f"-b:a:{i}", f"{br // 1000}k",
                     f"-filter:a:{i}", "aformat=channel_layouts=7.1|5.1|stereo|mono"]
        else:
            args += [f"-c:a:{i}", "aac", f"-b:a:{i}", f"{br // 1000}k"]
    return maps + args, []


def _sub_args(info: MediaInfo, out_ext: str) -> tuple[list[str], list[str]]:
    ext = out_ext.lower()
    maps, args, dropped = [], [], []
    j = 0
    for st in info.subs:
        c = st["codec"]
        target = None
        if ext == ".mkv":
            if c in IMAGE_SUBS or c in ("subrip", "ass", "ssa", "webvtt"):
                target = "copy"
            elif c in TEXT_SUBS:
                target = "srt"
        elif ext in (".mp4", ".m4v", ".mov"):
            if c in TEXT_SUBS:
                target = "mov_text"
        elif ext == ".webm":
            if c in TEXT_SUBS:
                target = "webvtt"
        elif ext in (".ts", ".m2ts", ".mts"):
            if c == "dvb_subtitle":
                target = "copy"
        if target is None:
            dropped.append(c)
            continue
        maps += ["-map", f"0:{st['index']}"]
        args += [f"-c:s:{j}", target]
        j += 1
    notes = [f"Subtítulos no compatibles con {ext} omitidos: {', '.join(dropped)}"] if dropped else []
    return maps + args, notes


def build_command(info: MediaInfo, s: Settings, accel: str, out_ext: str,
                  tmp_path: Path) -> tuple[list[str], list[str]]:
    trimmed = s.trim_start > 0 or s.trim_end > 0
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
           "-progress", "pipe:1", "-nostats"]
    if s.trim_start > 0:
        cmd += ["-ss", f"{s.trim_start:.3f}"]
    cmd += ["-i", str(info.path)]
    if s.trim_end > 0 and info.duration > 0:
        cmd += ["-t", f"{effective_duration(info, s):.3f}"]
    cmd += ["-map", f"0:{info.video_index}"]
    v = _video_args(info, s, accel, out_ext)
    a, notes_a = _audio_args(info, s, out_ext)
    sub, notes_s = _sub_args(info, out_ext)
    notes = []
    t = RES_SHORT[s.resolution] if 0 <= s.resolution < len(RES_SHORT) else 0
    if t and min(info.width, info.height) <= t:
        notes.append(f"Ya es de {info.resolution}; no se aumenta la resolución.")
    cmd += v + a + sub
    ext = out_ext.lower()
    if ext == ".mkv" and info.attachments:
        cmd += ["-map", "0:t?", "-c:t", "copy"]
    # Con recorte los capítulos del original ya no coinciden: se descartan
    cmd += ["-map_metadata", "0", "-map_chapters", "-1" if trimmed else "0",
            "-max_muxing_queue_size", "4096"]
    if ext in (".mp4", ".m4v", ".mov"):
        cmd += ["-movflags", "+faststart"]
    if ext in (".m2ts", ".mts"):
        cmd += ["-mpegts_m2ts_mode", "1"]
    cmd += ["-f", MUXER.get(ext, "mp4"), str(tmp_path)]
    return cmd, notes + notes_a + notes_s


# --------------------------------------------------------------------------
# Estimación del peso final
# --------------------------------------------------------------------------
def needs_sample(info: MediaInfo, s: Settings) -> bool:
    """¿Hace falta medir con muestras reales? (modos de calidad fija)"""
    if s.codec in EDIT_CODECS:
        return False
    if s.quality == SIMILAR and info.vbitrate > 0:
        return False
    if s.quality in RATE_GOAL and percent_bitrate(info, s, ".mkv") > 0:
        return False
    return True


def estimate_bytes(info: MediaInfo, s: Settings, out_ext: str,
                   sampled_vbps: float | None = None) -> tuple[int, bool]:
    """Devuelve (bytes estimados, es_medido). es_medido=False => estimación preliminar."""
    dur = effective_duration(info, s)
    ow, oh = output_dims(info, s)
    fps = out_fps(info, s)
    qi = _qi(s)
    measured = True
    if s.codec == "prores":
        vbps = PRORES_BPP[qi] * ow * oh * fps
    elif s.codec == "h264intra":
        vbps = INTRA_BPP[qi] * ow * oh * fps
    elif s.quality == SIMILAR and info.vbitrate > 0:
        vbps = target_bitrate(info, s)
    elif s.quality in RATE_GOAL and percent_bitrate(info, s, out_ext) > 0:
        vbps = percent_bitrate(info, s, out_ext)
    elif sampled_vbps:
        vbps = sampled_vbps
    else:
        measured = False
        vbps = HEUR_BPP_AV1[qi] * (EFFICIENCY.get(s.codec, 1.0) / 0.5) * ow * oh * fps
        cap = quality_cap(info, s)
        if cap:
            vbps = min(vbps, cap)
    abps = sum(br for _st, _m, br in _audio_plan(info, s, out_ext))
    total = (vbps + abps) * dur / 8 * 1.01  # +1% contenedor
    return int(total), measured


def size_advice(info: MediaInfo, s: Settings, est_bytes: int, measured: bool) -> str:
    """Aviso sobre si conviene convertir para aligerar el video.
    'heavy'  = saldría más pesado que el original.
    'noneed' = casi no ahorra espacio: ya tiene el tamaño que tendría de todos modos.
    ''       = sin aviso.
    Solo aplica a los modos de calidad fija, donde el peso depende del contenido."""
    if not measured or info.size <= 0 or s.quality not in QUALITY_MODES or s.codec in EDIT_CODECS:
        return ""
    # Con recorte se compara contra la parte del original que se conserva
    keep = effective_duration(info, s) / info.duration if info.duration > 0 else 1.0
    r = est_bytes / max(info.size * keep, 1)
    if r > 1.0:
        return "heavy"
    if r >= NO_NEED_RATIO:
        return "noneed"
    return ""


def _maxrate_bps(vargs: list[str]) -> float:
    """Lee el -maxrate de los argumentos de video (0 si no hay)."""
    try:
        v = vargs[vargs.index("-maxrate") + 1]
    except (ValueError, IndexError):
        return 0.0
    mult = {"k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}.get(v[-1:], 1.0)
    try:
        return float(v[:-1] if mult != 1.0 else v) * mult
    except ValueError:
        return 0.0


def sample_video_bps(info: MediaInfo, s: Settings, accel: str, should_stop) -> float | None:
    """Codifica fragmentos cortos repartidos por todo el video con los ajustes reales
    y mide el bitrate resultante (12 x 2 s: error medido ~0-3% frente al resultado real)."""
    dur = effective_duration(info, s)
    if dur <= 0:
        return None
    t0 = max(s.trim_start, 0.0)  # las muestras salen solo de la parte que se conserva
    if dur <= 20:
        segs = [(t0, min(dur, 12.0))]
    else:
        n, L = (12, 2.0) if dur > 60 else (8, 2.0)
        segs = [(t0 + max(dur * (i + 0.5) / n - L / 2, 0), L) for i in range(n)]
    tmp = Path(tempfile.gettempdir()) / f"crisalida_muestra_{os.getpid()}.mkv"
    vargs = _video_args(info, s, accel, ".mkv")
    # En un fragmento corto el búfer del codificador empieza lleno y permite pasar el tope
    # de bitrate; en el video completo eso no ocurre. Se limita cada fragmento al tope real.
    seg_cap = _maxrate_bps(vargs)
    total_bits, total_secs = 0, 0.0
    try:
        for pos, length in segs:
            cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
                   "-ss", f"{pos:.3f}", "-t", f"{length:.3f}", "-i", str(info.path),
                   "-map", f"0:{info.video_index}"] + vargs + \
                  ["-an", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
                   "-f", "matroska", str(tmp)]
            p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
            while p.poll() is None:
                if should_stop():
                    p.kill()
                    p.wait()
                    return None
                time.sleep(0.15)
            if p.returncode != 0 or not tmp.exists():
                return None
            bits = tmp.stat().st_size * 8
            if seg_cap:
                bits = min(bits, seg_cap * length)
            total_bits += bits
            total_secs += length
    finally:
        safe_remove(tmp)
    return total_bits / total_secs if total_secs > 0 else None


def measure_vmaf(info: MediaInfo, s: Settings, out_path: Path, should_stop) -> float | None:
    """Puntuación de calidad VMAF (0-100) del video convertido frente al original.
    Compara 4 fragmentos de 3 s repartidos por el video; >93 = prácticamente igual.
    Devuelve None si no se pudo medir."""
    import re
    eff = effective_duration(info, s)
    if eff <= 0:
        return None
    L = min(3.0, eff)
    n = 4 if eff > 20 else 1
    ow, oh = output_dims(info, s)
    ref = []
    if out_fps(info, s) != info.fps_value:
        ref.append(f"fps={FPS_VALUES[s.fps_limit]}")
    ref.append(f"scale={ow}:{oh}:flags=bicubic")
    ref += ["format=yuv420p", "setpts=PTS-STARTPTS"]
    graph = (f"[0:{info.video_index}]{','.join(ref)}[r];"
             f"[1:v:0]scale={ow}:{oh}:flags=bicubic,format=yuv420p,setpts=PTS-STARTPTS[d];"
             f"[d][r]libvmaf=n_threads=4")
    scores = []
    for i in range(n):
        pos = max(eff * (i + 0.5) / n - L / 2, 0.0)
        # Segundo entero: así los fotogramas del original y del convertido (con límite de
        # fps) quedan alineados y la comparación no se descuadra un fotograma.
        pos = min(float(round(pos)), max(eff - L, 0.0)) if eff > L + 1 else 0.0
        cmd = [FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "info",
               "-ss", f"{pos + max(s.trim_start, 0.0):.3f}", "-t", f"{L:.3f}", "-i", str(info.path),
               "-ss", f"{pos:.3f}", "-t", f"{L:.3f}", "-i", str(out_path),
               "-an", "-sn", "-filter_complex", graph, "-f", "null", "-"]
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                 stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                 errors="replace", creationflags=CREATE_NO_WINDOW)
        except OSError:
            return None
        chunks: list[str] = []
        th = threading.Thread(target=lambda: chunks.append(p.stderr.read()), daemon=True)
        th.start()
        while p.poll() is None:
            if should_stop():
                p.kill()
                p.wait()
                return None
            time.sleep(0.1)
        th.join(timeout=5)
        m = re.search(r"VMAF score:\s*([0-9.]+)", "".join(chunks))
        if p.returncode != 0 or not m:
            return None
        scores.append(float(m.group(1)))
    return sum(scores) / len(scores) if scores else None


def copy_times(src: Path, dst: Path):
    """Da al archivo convertido las mismas fechas (modificación, acceso y creación) que el original."""
    try:
        st = src.stat()
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        return
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        birth = getattr(st, "st_birthtime", None)
        if birth is None:
            return
        ft = ctypes.c_uint64(int((birth + 11644473600) * 10_000_000))
        k32 = ctypes.windll.kernel32
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.HANDLE]
        k32.SetFileTime.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.LPVOID,
                                    wintypes.LPVOID]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.CreateFileW(str(dst), 0x100, 7, None, 3, 0x80, None)  # FILE_WRITE_ATTRIBUTES
        if h is None or h == wintypes.HANDLE(-1).value:
            return
        try:
            k32.SetFileTime(h, ctypes.byref(ft), None, None)
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass


def _nt_suspend(proc: subprocess.Popen, suspend: bool) -> bool:
    """Pausa / reanuda un proceso (solo Windows)."""
    if os.name != "nt" or proc is None or proc.poll() is not None:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        h = k32.OpenProcess(0x0800, False, proc.pid)  # PROCESS_SUSPEND_RESUME
        if not h:
            return False
        try:
            fn = ctypes.windll.ntdll.NtSuspendProcess if suspend else ctypes.windll.ntdll.NtResumeProcess
            fn.argtypes = [wintypes.HANDLE]
            return fn(h) == 0
        finally:
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle(h)
    except Exception:
        return False


# --------------------------------------------------------------------------
# Ejecución
# --------------------------------------------------------------------------
class ConversionCancelled(Exception):
    pass


class Converter:
    def __init__(self):
        self._proc: subprocess.Popen | None = None
        self._cancel = threading.Event()
        self._paused = False

    def cancel(self):
        self._cancel.set()
        p = self._proc
        if p and p.poll() is None:
            try:
                p.kill()
            except Exception:
                pass

    def reset(self):
        self._cancel.clear()

    def pause(self, on: bool) -> bool:
        """Pausa o reanuda la conversión en curso (el proceso queda congelado).
        Si aún no ha empezado, arrancará ya pausada."""
        self._paused = on
        return _nt_suspend(self._proc, on)

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def run(self, cmd: list[str], duration: float, on_progress) -> tuple[int, str]:
        """Ejecuta ffmpeg. on_progress(fraccion 0..1, velocidad_str). Devuelve (código, error)."""
        if self._cancel.is_set():
            raise ConversionCancelled()
        err_lines: deque[str] = deque(maxlen=40)
        self._proc = proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=CREATE_NO_WINDOW,
        )
        if self._paused:
            _nt_suspend(proc, True)

        def _read_err():
            for line in proc.stderr:
                line = line.strip()
                if line:
                    err_lines.append(line)

        t = threading.Thread(target=_read_err, daemon=True)
        t.start()
        speed = ""
        for line in proc.stdout:
            key, _, val = line.strip().partition("=")
            if key == "out_time_us" or key == "out_time_ms":
                try:
                    secs = int(val) / 1_000_000
                    if duration > 0:
                        on_progress(min(max(secs / duration, 0.0), 1.0), speed)
                except ValueError:
                    pass
            elif key == "speed":
                speed = val.strip()
            elif key == "progress" and val == "end":
                on_progress(1.0, speed)
        proc.wait()
        t.join(timeout=5)
        self._proc = None
        if self._cancel.is_set():
            raise ConversionCancelled()
        return proc.returncode, "\n".join(err_lines)


def temp_path_for(final: Path) -> Path:
    return final.with_name(f"{final.stem}.convirtiendo{final.suffix or '.tmp'}")


def safe_remove(p: Path):
    try:
        if p.exists():
            p.unlink()
    except OSError:
        pass


def same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
    except Exception:
        return False

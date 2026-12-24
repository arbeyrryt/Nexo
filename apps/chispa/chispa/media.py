"""Utilidades multimedia: localizar ffmpeg empaquetado, sondear vídeos y extraer audio."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import threading
import time
import wave
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

import nexo_rutas
from typing import Callable

import numpy as np

from .config import app_root, cache_dir

NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # evita que se abra una consola en Windows
BELOW_NORMAL = 0x00004000 if os.name == "nt" else 0

# ---------------------------------------------------------------- modo de rendimiento
# render_jobs: clips que se renderizan a la vez
# threads: hilos de ffmpeg (0 = todos) · whisper_batch: lotes de la transcripción (0 = sin lotes)
# cpu_share: parte de los núcleos que puede usar Chispa (y todo lo que lanza: ffmpeg, la IA, Whisper).
#   Se cogen los ÚLTIMOS núcleos lógicos: en los Intel de 12ª+ generación son los núcleos de eficiencia,
#   y los juegos se quedan con los de rendimiento.
# priority: clase de prioridad de Windows · llm_*: cómo trabaja la IA grande (hilos, sondeo, VRAM que deja libre)
NORMAL, ABOVE_NORMAL, IDLE = 0x20, 0x8000, 0x40
PERF_PRESETS = {
    "maximo": {"render_jobs": 4, "priority": ABOVE_NORMAL, "threads": 0, "whisper_batch": 16, "cpu_share": 1.0,
               "llm_threads": 0, "llm_poll": 50, "llm_vram_free": 1024, "llm_prio": 1, "nvenc_preset": "p4"},
    "equilibrado": {"render_jobs": 2, "priority": BELOW_NORMAL, "threads": 0, "whisper_batch": 8, "cpu_share": 0.67,
                    "llm_threads": 8, "llm_poll": 0, "llm_vram_free": 1536, "llm_prio": 0, "nvenc_preset": "p5"},
    "ligero": {"render_jobs": 1, "priority": IDLE, "threads": 2, "whisper_batch": 0, "cpu_share": 0.25,
               "llm_threads": 4, "llm_poll": 0, "llm_vram_free": 3072, "llm_prio": 0, "nvenc_preset": "p5"},
}
_PERF = dict(PERF_PRESETS["equilibrado"], name="equilibrado")
_GPU = {"on": True}


def _affinity_mask(share: float) -> int:
    n = os.cpu_count() or 1
    k = max(2, min(n, round(n * share)))
    return ((1 << k) - 1) << (n - k)          # los k últimos núcleos lógicos


def set_performance(mode: str, use_gpu: bool = True) -> None:
    """Aplica el modo de rendimiento a Chispa y a todo lo que lance a partir de ahora (Windows hereda la
    afinidad de núcleos a los procesos hijos; la prioridad se pasa al crearlos)."""
    mode = mode if mode in PERF_PRESETS else "equilibrado"
    _PERF.clear(); _PERF.update(PERF_PRESETS[mode]); _PERF["name"] = mode
    _GPU["on"] = bool(use_gpu)
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            # en 64 bits hay que declarar los tipos: si no, el «handle» se corta a 32 bits y Windows lo ignora
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
            me = k32.GetCurrentProcess()
            k32.SetPriorityClass(me, _PERF["priority"])
            k32.SetProcessAffinityMask(me, _affinity_mask(_PERF["cpu_share"]))
        except Exception:
            pass


def perf_name() -> str:
    return _PERF.get("name", "equilibrado")


def cpu_threads() -> int:
    """Núcleos lógicos que este modo deja usar a Chispa."""
    return max(2, round((os.cpu_count() or 1) * _PERF["cpu_share"]))


def perf(key: str):
    return _PERF[key]


def hw_decode_args() -> list[str]:
    """Decodificación por la tarjeta gráfica (NVDEC): AV1/HEVC/H.264 de 1440p 4-5 veces más rápido."""
    if not _GPU["on"]:
        return []
    if not nexo_rutas.NVIDIA:
        return ["-hwaccel", "d3d11va"]   # AMD: si un formato no se puede, ffmpeg sigue con el procesador
    return ["-hwaccel", "cuda"] if _cuda_ok() else []


@lru_cache(maxsize=1)
def _cuda_ok() -> bool:
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-init_hw_device", "cuda", "-f", "lavfi",
                        "-i", "color=c=black:s=64x64:d=0.1", "-f", "null", "-"],
                       capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=30)
    return r.returncode == 0


_JOB = {"h": None}


def tie_to_app(proc: subprocess.Popen) -> None:
    """Ata un proceso hijo a Chispa (Job Object de Windows): si Chispa se cierra o se cae, Windows lo cierra
    también. Así nunca queda la IA ocupando memoria de la tarjeta gráfica en segundo plano."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if _JOB["h"] is None:
            class IO(ctypes.Structure):
                _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class EXT(ctypes.Structure):
                _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]

            k32.CreateJobObjectW.restype = wintypes.HANDLE
            h = k32.CreateJobObjectW(None, None)
            info = EXT()
            info.Basic.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            k32.SetInformationJobObject(wintypes.HANDLE(h), 9, ctypes.byref(info), ctypes.sizeof(info))
            _JOB["h"] = h
        k32.AssignProcessToJobObject(wintypes.HANDLE(_JOB["h"]), wintypes.HANDLE(int(proc._handle)))
    except Exception:
        pass


def _flags() -> int:
    """Flags para lanzar procesos hijos con la prioridad del modo de rendimiento."""
    return NO_WINDOW | (_PERF.get("priority", NORMAL) if os.name == "nt" else 0)


@lru_cache(maxsize=1)
def ffmpeg_exe() -> str:
    """Prioridad: ffmpeg incluido en la app (bin/) -> el que trae imageio-ffmpeg -> PATH."""
    bundled = app_root() / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if bundled.exists():
        return str(bundled)
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise RuntimeError("No se encontró ffmpeg. Reinstala Chispa.")


@lru_cache(maxsize=1)
def has_encoder(name: str) -> bool:
    try:
        out = subprocess.run([ffmpeg_exe(), "-hide_banner", "-encoders"], capture_output=True, text=True,
                             creationflags=NO_WINDOW, timeout=20).stdout
        return name in out
    except Exception:
        return False


@lru_cache(maxsize=8)
def nvenc_works() -> bool:
    """Comprueba de verdad que NVENC codifica (tener el encoder listado no basta)."""
    if not has_encoder("h264_nvenc"):
        return False
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=black:s=256x256:d=0.2", "-c:v", "h264_nvenc", "-f", "null", "-"],
                       capture_output=True, creationflags=NO_WINDOW)
    return r.returncode == 0


@lru_cache(maxsize=1)
def amf_works() -> bool:
    """Codificador de las tarjetas AMD."""
    if not has_encoder("h264_amf"):
        return False
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=black:s=256x256:d=0.2", "-c:v", "h264_amf", "-f", "null", "-"],
                       capture_output=True, creationflags=NO_WINDOW)
    return r.returncode == 0


_NVML: dict = {}



def vram_total_mb() -> float | None:
    """Memoria total de la tarjeta gráfica NVIDIA, en MB (None si no se puede saber)."""
    m = _vram()
    return m.total / 2 ** 20 if m is not None else None


def ram_disponible_gb() -> float | None:
    """RAM que Windows puede dar ahora mismo (libre + caché que se puede soltar), en GB."""
    try:
        import ctypes
        from ctypes import wintypes

        class _MS(ctypes.Structure):
            _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                        *[(n, ctypes.c_ulonglong) for n in ("total", "avail", "tpf", "apf", "tv", "av", "aev")]]
        m = _MS()
        m.dwLength = ctypes.sizeof(m)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return None
        return m.avail / 2 ** 30
    except Exception:  # noqa: BLE001
        return None


def _vram():
    try:
        if "lib" not in _NVML:
            import ctypes

            class _Mem(ctypes.Structure):
                _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]
            _NVML["lib"], _NVML["mem"] = None, _Mem
            lib = ctypes.WinDLL("nvml.dll")
            lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
            lib.nvmlDeviceGetMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Mem)]
            h = ctypes.c_void_p()
            if lib.nvmlInit_v2() == 0 and lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(h)) == 0:
                _NVML["lib"], _NVML["h"] = lib, h
        lib = _NVML.get("lib")
        if lib is None:
            return None
        import ctypes
        m = _NVML["mem"]()
        if lib.nvmlDeviceGetMemoryInfo(_NVML["h"], ctypes.byref(m)) != 0:
            return None
        return m
    except Exception:  # noqa: BLE001
        return None


def _ff(args: list[str], timeout: float | None, cwd: str | None = None, text: bool = False):
    """Ejecuta ffmpeg sin consola, sin leer el teclado (-nostdin) y con tiempo máximo:
    un archivo raro nunca puede dejar la app colgada."""
    cmd = [ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", *args]
    try:
        return subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, cwd=cwd, timeout=timeout,
                              creationflags=_flags(), **({"text": True, "encoding": "utf-8", "errors": "replace"} if text else {}))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, b"" if not text else "", "tiempo agotado" if text else b"timeout")


def run_ffmpeg(args: list[str], cwd: str | None = None, timeout: float | None = None,
               progress: Callable[[float], None] | None = None, total: float = 0.0) -> None:
    """Ejecuta ffmpeg. Con `progress` informa de 0..1 según el tiempo ya codificado (de `total` segundos)."""
    if progress is None or total <= 0:
        r = _ff(["-y", *args], timeout, cwd=cwd, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg falló:\n{(r.stderr or '')[-2000:]}")
        return
    cmd = [ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-progress", "pipe:1", "-nostats", *args]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, cwd=cwd,
                         creationflags=_flags(), text=True, encoding="utf-8", errors="replace")
    tie_to_app(p)
    err: list[str] = []
    t_err = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
    t_err.start()
    t0 = time.time()
    try:
        for line in p.stdout:
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    us = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                progress(min(1.0, max(0.0, us / 1e6 / total)))   # puede lanzar Cancelled
            if timeout and time.time() - t0 > timeout:
                p.kill()
                break
    except BaseException:
        p.kill(); p.wait()
        raise
    p.wait()
    t_err.join(timeout=5)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg falló:\n{(''.join(err))[-2000:]}")


def _grab_pyav(path: str, times: list[float], width: int) -> list[bytes | None]:
    """Todos los fotogramas abriendo el video UNA vez (PyAV, con dav1d para AV1): 3-10 veces más rápido que lanzar un
    ffmpeg por fotograma (cada uno arrancaba la tarjeta gráfica). None donde no hubo fotograma."""
    import av
    import cv2

    res: list[bytes | None] = [None] * len(times)
    with av.open(path) as c:
        vs = next(s for s in c.streams if s.type == "video")
        vs.thread_type = "AUTO"
        tb = float(vs.time_base)
        t0 = float(vs.start_time * vs.time_base) if vs.start_time else 0.0
        dur = (c.duration or 0) / 1_000_000
        for i in sorted(range(len(times)), key=lambda k: times[k]):
            t = max(0.0, float(times[i]))
            if dur and t > dur + 0.5:
                continue
            c.seek(int((t + t0) / tb), stream=vs, backward=True)
            got = None
            for fr in c.decode(vs):
                got = fr
                if fr.time is not None and fr.time >= t + t0 - 0.01:
                    break
            if got is None:
                continue
            if getattr(got, "rotation", 0):          # video girado (de móvil): que lo haga ffmpeg, que lo endereza
                raise RuntimeError("girado")
            h = max(2, int(round(got.height * width / max(1, got.width) / 2)) * 2)
            img = got.to_ndarray(width=width, height=h, format="bgr24")
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
            if ok:
                res[i] = buf.tobytes()
    return res


def grab_frames(path: str, times: list[float], width: int = 512) -> list[bytes]:
    """Fotogramas JPEG (en memoria) en los segundos indicados, para que la IA 'vea' el clip."""
    if not times:
        return []
    try:
        got = _grab_pyav(path, list(times), width)
        if all(g is not None for g in got):
            return got
        times = [t for t, g in zip(times, got) if g is None]       # los que faltan, con ffmpeg
        out = [g for g in got if g is not None]
    except Exception:  # noqa: BLE001
        out = []
    for t in times:
        for hw in ([hw_decode_args(), []] if hw_decode_args() else [[]]):
            r = _ff([*hw, "-ss", f"{max(0, t):.2f}", "-i", path, "-frames:v", "1", "-vf", f"scale={width}:-2",
                     "-q:v", "4", "-f", "image2pipe", "-vcodec", "mjpeg", "-"], timeout=30)
            if r.returncode == 0 and r.stdout:
                out.append(r.stdout)
                break
    return out


def grab_gray(path: str, sseof: float, w: int = 18, h: int = 32) -> np.ndarray | None:
    """Miniatura en gris de un fotograma contado desde el final (para detectar tu cierre/outro).
    Usa PyAV (decodificador AV1 dav1d, mucho más rápido que el libaom de ffmpeg); ffmpeg de respaldo."""
    try:
        import av

        with av.open(path) as c:
            vs = c.streams.video[0]
            vs.thread_type = "AUTO"
            dur = (c.duration or 0) / 1_000_000
            target = max(0.0, dur - sseof)
            c.seek(int(target / vs.time_base), stream=vs, backward=True)
            last = None
            for fr in c.decode(vs):
                last = fr
                if fr.time is not None and fr.time >= target - 0.01:
                    break
            if last is not None:
                return last.to_ndarray(width=w, height=h, format="gray").astype(np.float32)
    except Exception:
        pass
    r = _ff(["-sseof", f"-{sseof:.2f}", "-i", path, "-an", "-frames:v", "1", "-vf", f"scale={w}:{h},format=gray",
             "-f", "rawvideo", "-"], timeout=20)
    if r.returncode != 0 or len(r.stdout) < w * h:
        return None
    return np.frombuffer(r.stdout[:w * h], dtype=np.uint8).reshape(h, w).astype(np.float32)


@dataclass
class VideoInfo:
    path: str
    duration: float
    width: int
    height: int
    fps: float

    @property
    def is_vertical(self) -> bool:
        return self.height > self.width

    @property
    def aspect(self) -> float:
        return self.width / max(1, self.height)


_PROBES: dict = {}
_PROBES_LOCK = threading.Lock()


def probe(path: str) -> VideoInfo:
    """Duración, tamaño y fps (se recuerda mientras el archivo no cambie: se pregunta muchísimas veces)."""
    try:
        st = os.stat(path)
        k = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    except OSError:
        k = None
    if k is not None:
        with _PROBES_LOCK:
            hit = _PROBES.get(k)
        if hit is not None:
            return replace(hit, path=path)
    info = _probe(path)
    if k is not None and info.duration > 0:
        with _PROBES_LOCK:
            if len(_PROBES) > 4000:
                _PROBES.clear()
            _PROBES[k] = info
    return info


def _probe(path: str) -> VideoInfo:
    import av

    with av.open(path) as c:
        v = next((s for s in c.streams if s.type == "video"), None)
        if c.duration:
            dur = c.duration / 1_000_000
        elif v is not None and v.duration and v.time_base:
            dur = float(v.duration * v.time_base)
        else:
            dur = 0.0
        if v is None:
            return VideoInfo(path, dur, 0, 0, 0)
        fps = float(v.average_rate) if v.average_rate else 30.0
        return VideoInfo(path, dur, v.codec_context.width, v.codec_context.height, fps)


def _memo_file(kind: str, parts) -> Path:
    h = hashlib.sha1(repr(parts).encode("utf-8", "replace")).hexdigest()[:20]
    d = cache_dir() / "memo"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{kind}_{h}.json"


def memo_get(kind: str, parts):
    """Un resultado pequeño ya calculado (en disco: sobrevive a cerrar Chispa). `_MISS` si no está."""
    import json

    try:
        return json.loads(_memo_file(kind, parts).read_text(encoding="utf-8"))["v"]
    except Exception:  # noqa: BLE001
        return _MISS


def memo_set(kind: str, parts, value) -> None:
    import json

    try:
        f = _memo_file(kind, parts)
        tmp = f.with_suffix(f".{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"v": value, "parts": repr(parts)[:300]}), encoding="utf-8")
        tmp.replace(f)
    except Exception:  # noqa: BLE001
        pass


_MISS = object()


def file_key(path: str) -> str:
    st = os.stat(path)
    h = hashlib.sha1(f"{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()
    return h[:16]


def extract_audio(path: str, progress: Callable[[float], None] | None = None, total: float = 0.0) -> str:
    """Audio 16 kHz mono en caché (lo usan Whisper y el análisis de energía)."""
    out = cache_dir() / f"{file_key(path)}.wav"
    if not out.exists() or out.stat().st_size < 1000:
        tmp = out.with_suffix(".tmp.wav")
        run_ffmpeg(["-i", path, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(tmp)],
                   progress=progress, total=total)
        tmp.replace(out)
    return str(out)


def load_wav_mmap(wav_path: str) -> tuple[np.ndarray, int]:
    """Lee el WAV como memmap int16 sin cargarlo entero en RAM."""
    with wave.open(wav_path, "rb") as w:
        sr = w.getframerate()
        n = w.getnframes()
    # Cabecera estándar de 44 bytes que escribe ffmpeg para pcm_s16le; buscamos el chunk 'data' por si acaso.
    with open(wav_path, "rb") as f:
        head = f.read(4096)
    idx = head.find(b"data")
    offset = idx + 8 if idx >= 0 else 44
    data = np.memmap(wav_path, dtype=np.int16, mode="r", offset=offset, shape=(n,))
    return data, sr

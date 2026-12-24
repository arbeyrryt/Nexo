"""Señales por segundo del vídeo: energía de audio, picos, cambios de escena y posición de caras."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import numpy as np

from .media import load_wav_mmap


def audio_energy(wav_path: str, hop: float = 0.5) -> tuple[np.ndarray, float]:
    """RMS en dB cada `hop` segundos, normalizado a z-score robusto."""
    data, sr = load_wav_mmap(wav_path)
    step = int(sr * hop)
    n = len(data) // step
    rms = np.empty(n, dtype=np.float32)
    chunk = 2000  # bloques de ventanas para no cargar 3 h de audio de golpe
    for i in range(0, n, chunk):
        j = min(n, i + chunk)
        block = np.asarray(data[i * step: j * step], dtype=np.float32).reshape(j - i, step) / 32768.0
        rms[i:j] = np.sqrt((block ** 2).mean(axis=1) + 1e-10)
    db = 20 * np.log10(rms + 1e-6)
    return robust_z(db), hop


def action_track(wav_path: str, hop: float = 0.5) -> np.ndarray:
    """«Acción» del juego cada `hop` s: golpes secos en los agudos (disparos, explosiones, impactos).

    La voz tiene poca energía por encima de 3 kHz y sube despacio; un disparo es un salto brusco en esa banda.
    Contamos esos saltos (frames de 16 ms que superan en 9 dB a los anteriores) y lo suavizamos a ~3 s.
    Así un tiroteo sin hablar ya no cuenta como «silencio aburrido»."""
    data, sr = load_wav_mmap(wav_path)
    fl = int(sr * 0.016)
    nfft = 1 << (fl - 1).bit_length()
    freqs = np.fft.rfftfreq(nfft, 1 / sr)
    band = (freqs >= 3000) & (freqs <= sr / 2 - 200)
    win = np.hanning(fl).astype(np.float32)
    n = len(data) // fl
    hi = np.empty(n, dtype=np.float32)
    chunk = 20000
    for i in range(0, n, chunk):
        j = min(n, i + chunk)
        block = np.asarray(data[i * fl: j * fl], dtype=np.float32).reshape(j - i, fl) / 32768.0
        spec = np.abs(np.fft.rfft(block * win, nfft, axis=1)) ** 2
        hi[i:j] = 10 * np.log10(spec[:, band].sum(axis=1) + 1e-10)
    # salto respecto a lo que sonaba justo antes (máximo de los 6 frames previos ≈ 0,1 s)
    prev = np.full(n, -200.0, dtype=np.float32)
    for k in range(2, 8):
        prev[k:] = np.maximum(prev[k:], hi[:-k])
    loud = hi > np.percentile(hi, 55)
    onset = ((hi - prev) > 9.0) & loud
    per = max(1, int(round(hop / 0.016)))
    m = n // per
    counts = onset[: m * per].reshape(m, per).sum(axis=1).astype(np.float32)
    lvl = hi[: m * per].reshape(m, per).max(axis=1)
    lvl = np.clip((lvl - np.percentile(lvl, 50)) / 12.0, 0, 2)
    act = smooth(counts * (0.5 + lvl), max(1, int(3.0 / hop)))
    return (act / (np.percentile(act, 95) + 1e-6)).astype(np.float32)


def robust_z(x: np.ndarray) -> np.ndarray:
    med = np.median(x)
    mad = np.median(np.abs(x - med)) * 1.4826 + 1e-6
    return ((x - med) / mad).astype(np.float32)


def smooth(x: np.ndarray, win: int) -> np.ndarray:
    if win <= 1 or len(x) == 0:
        return x
    k = np.ones(win, dtype=np.float32) / win
    return np.convolve(x, k, mode="same")


class FaceFinder:
    """Detector de caras YuNet (red neuronal, detecta caras pequeñas, de perfil y con poca luz).
    Si faltara el modelo, usa el clásico Haar de OpenCV."""

    def __init__(self, score: float = 0.6):
        import cv2

        from .config import app_root

        self.cv2 = cv2
        model = app_root() / "assets" / "models" / "face_detection_yunet_2023mar.onnx"
        self.yunet = None
        self.size = None
        if model.exists() and hasattr(cv2, "FaceDetectorYN"):
            try:
                self.yunet = cv2.FaceDetectorYN.create(str(model), "", (320, 320), score, 0.3, 50)
            except Exception:
                self.yunet = None
        self.haar = None if self.yunet else cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml")

    def detect(self, img: np.ndarray) -> list[tuple[float, float, float, float]]:
        """Devuelve cajas (x, y, w, h) en píxeles de `img`."""
        h, w = img.shape[:2]
        if self.yunet is not None:
            if self.size != (w, h):
                self.yunet.setInputSize((w, h)); self.size = (w, h)
            _, faces = self.yunet.detect(img)
            return [] if faces is None else [tuple(map(float, f[:4])) for f in faces]
        gray = self.cv2.cvtColor(img, self.cv2.COLOR_BGR2GRAY)
        return [tuple(map(float, f)) for f in self.haar.detectMultiScale(gray, 1.15, 5, minSize=(14, 14))]

    def largest(self, img: np.ndarray):
        faces = self.detect(img)
        if not faces:
            return None
        x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
        H, W = img.shape[:2]
        return (x + w / 2) / W, (y + h / 2) / H, w / W


@dataclass
class VisualTrack:
    times: np.ndarray        # segundos
    scene_diff: np.ndarray   # diferencia entre fotogramas consecutivos (0..1)
    face_cx: np.ndarray      # centro X de la cara principal normalizado (nan si no hay)
    face_cy: np.ndarray
    face_w: np.ndarray       # ancho relativo de la cara (0..1)


def keyframe_spacing(path: str, probe_seconds: float = 90.0) -> float:
    """Separación típica entre fotogramas clave (OBS suele ponerlos cada 2-4 s). Lee solo cabeceras: instantáneo."""
    import av

    kf: list[float] = []
    try:
        with av.open(path) as c:
            vs = c.streams.video[0]
            for pk in c.demux(vs):
                if pk.pts is None:
                    continue
                t = float(pk.pts * vs.time_base)
                if pk.is_keyframe:
                    kf.append(t)
                if t > probe_seconds or len(kf) > 60:
                    break
    except Exception:
        return 1e9
    return float(np.median(np.diff(kf))) if len(kf) >= 3 else 1e9


class _Analyzer:
    """Mide cambio de escena y cara en cada fotograma muestreado (y se lo enseña al visualizador)."""

    def __init__(self, detect_faces: bool, peek=None):
        import cv2

        self.cv2 = cv2
        self.finder = FaceFinder() if detect_faces else None
        self.prev_hist = None
        self.peek = peek
        self.last_peek = 0.0
        self.times, self.diffs, self.fx, self.fy, self.fw = [], [], [], [], []

    def add(self, t: float, big: np.ndarray) -> None:
        import time

        cv2 = self.cv2
        img = cv2.resize(big, (320, max(2, int(320 * big.shape[0] / big.shape[1]))), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        hist = cv2.calcHist([hsv], [0, 1], None, [16, 16], [0, 180, 0, 256])
        cv2.normalize(hist, hist)
        d = 0.0 if self.prev_hist is None else float(cv2.compareHist(self.prev_hist, hist, cv2.HISTCMP_BHATTACHARYYA))
        self.prev_hist = hist
        cx = cy = w_rel = np.nan
        box = None
        if self.finder is not None:
            box = self.finder.largest(big)
            if box is not None:
                cx, cy, w_rel = box
        self.times.append(t); self.diffs.append(d); self.fx.append(cx); self.fy.append(cy); self.fw.append(w_rel)
        now = time.time()
        if self.peek and now - self.last_peek > 0.25:
            self.last_peek = now
            self.peek("fotograma", {"img": cv2.cvtColor(img, cv2.COLOR_BGR2RGB), "t": t,
                                    "cara": None if box is None else (float(cx), float(cy), float(w_rel)),
                                    "escena": d})

    def track(self) -> VisualTrack:
        order = np.argsort(self.times, kind="stable")
        arr = lambda v, dt=None: np.array(v, dtype=dt)[order] if len(v) else np.array([], dtype=dt)  # noqa: E731
        return VisualTrack(arr(self.times, np.float64), arr(self.diffs, np.float32),
                           arr(self.fx, np.float64), arr(self.fy, np.float64), arr(self.fw, np.float64))


def visual_track(path: str, duration: float, step: float = 1.0,
                 progress: Callable[[float], None] | None = None,
                 detect_faces: bool = True, method: str = "auto", peek=None,
                 use_gpu: bool = True) -> VisualTrack:
    """Muestrea fotogramas a baja resolución para medir acción y localizar tu cara.

    method:
      - "auto": si el vídeo tiene fotogramas clave cada ≤ 6 s (grabaciones de OBS) decodifica SOLO esos: un
        directo de 3 h se analiza en segundos. Si no, usa la tarjeta gráfica (NVDEC) a 1 fotograma/`step`.
      - "seek": salta a cada `step` segundos (lo que usa el entrenamiento con clips cortos).
    """
    an = _Analyzer(detect_faces, peek)
    if method == "auto":
        if keyframe_spacing(path) <= 6.0:
            _track_keyframes(path, duration, an, progress)
            if len(an.times) >= max(3, duration / 8):
                return an.track()
            an = _Analyzer(detect_faces, peek)
        if use_gpu:
            try:
                _track_ffmpeg(path, duration, step, an, progress)
                if len(an.times) >= max(3, duration / step * 0.5):
                    return an.track()
            except Exception:
                pass
            an = _Analyzer(detect_faces, peek)
    _track_seek(path, duration, step, an, progress)
    return an.track()


def _track_keyframes(path, duration, an: _Analyzer, progress) -> None:
    import av

    with av.open(path) as c:
        vs = c.streams.video[0]
        vs.thread_type = "AUTO"
        vs.codec_context.skip_frame = "NONKEY"
        for fr in c.decode(vs):
            if fr.time is None:
                continue
            big = fr.to_ndarray(width=480, height=int(480 * fr.height / max(1, fr.width)) // 2 * 2, format="bgr24")
            an.add(float(fr.time), big)
            if progress and duration:
                progress(min(1.0, fr.time / duration))


def _track_ffmpeg(path, duration, step, an: _Analyzer, progress) -> None:
    import subprocess

    from .media import _flags, ffmpeg_exe, hw_decode_args, perf, probe, tie_to_app

    info = probe(path)
    w, h = 480, int(480 * info.height / max(1, info.width)) // 2 * 2
    thr = ["-threads", str(perf("threads"))] if perf("threads") else []
    cmd = [ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", *hw_decode_args(), *thr, "-i", path, "-an",
           "-vf", f"fps=1/{step:g},scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                         creationflags=_flags())
    tie_to_app(p)
    size = w * h * 3
    k = 0
    try:
        while True:
            buf = p.stdout.read(size)
            if len(buf) < size:
                break
            t = k * step
            an.add(t, np.frombuffer(buf, np.uint8).reshape(h, w, 3))
            k += 1
            if progress and duration:
                progress(min(1.0, t / duration))
    finally:
        p.kill()
        p.wait()


def _track_seek(path, duration, step, an: _Analyzer, progress) -> None:
    import av

    next_t = 0.0
    with av.open(path) as c:
        vs = c.streams.video[0]
        vs.thread_type = "AUTO"
        # Saltamos con seek para no decodificar cada fotograma.
        while next_t < duration:
            try:
                c.seek(int(next_t / vs.time_base), stream=vs, any_frame=False, backward=True)
            except Exception:
                break
            frame = None
            for fr in c.decode(vs):
                if fr.time is None or fr.time >= next_t - 0.05:
                    frame = fr
                    break
            if frame is None:
                break
            big = frame.to_ndarray(width=480, height=int(480 * frame.height / max(1, frame.width)) // 2 * 2, format="bgr24")
            an.add(next_t, big)
            next_t += step
            if progress and duration:
                progress(min(1.0, next_t / duration))


def window(track_t: np.ndarray, values: np.ndarray, a: float, b: float) -> np.ndarray:
    if len(track_t) == 0:
        return values[:0]
    i, j = np.searchsorted(track_t, [a, b])
    return values[i:j]

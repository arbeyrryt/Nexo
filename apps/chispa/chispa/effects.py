"""Efectos para los clips: zoom de golpe en los momentos fuertes y efectos de sonido «virales».

Los sonidos de serie los fabrica Chispa (síntesis propia, sin derechos de autor). Si quieres usar los tuyos, mete
archivos .wav/.mp3 en  datos\\sonidos\\impacto  (golpes en momentos fuertes) y
datos\\sonidos\\inicio  (arranque del clip), dentro de la carpeta del proyecto: Chispa elegirá entre ellos al azar."""
from __future__ import annotations

import random
import wave
from pathlib import Path

import numpy as np

from .config import data_dir

SR = 48000
KINDS = ("impacto", "inicio")
AUDIO_EXTS = {".wav", ".mp3", ".ogg", ".m4a", ".flac"}


def sounds_dir() -> Path:
    d = data_dir() / "sonidos"
    for k in KINDS:
        (d / k).mkdir(parents=True, exist_ok=True)
    readme = d / "LEEME.txt"
    if not readme.exists():
        readme.write_text("Pon aquí tus propios efectos de sonido (.wav, .mp3, .ogg, .m4a):\n"
                          "  impacto\\  -> suenan en los momentos fuertes (gritos, disparos), junto al zoom\n"
                          "  inicio\\   -> suena al arrancar el clip\n"
                          "Si una carpeta está vacía, Chispa usa sus sonidos de serie.\n", encoding="utf-8")
    return d


def _write_wav(path: Path, x: np.ndarray) -> None:
    x = np.clip(x, -1, 1)
    st = (np.stack([x, x], axis=1) * 32767 * 0.9).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(SR); w.writeframes(st.tobytes())


def _env(n: int, attack: float, decay: float) -> np.ndarray:
    t = np.arange(n) / SR
    return np.minimum(1, t / max(attack, 1e-4)) * np.exp(-t / decay)


def _builtin() -> dict[str, list[Path]]:
    """Genera (una vez) los sonidos de serie: «boom» grave, golpe seco y «whoosh» de entrada."""
    d = data_dir() / "sonidos_serie"
    d.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)
    files = {"impacto": [d / "boom.wav", d / "golpe.wav"], "inicio": [d / "whoosh.wav"]}
    if not files["impacto"][0].exists():   # boom grave que baja de tono (tipo «vine boom»)
        n = int(SR * 1.6); t = np.arange(n) / SR
        f = 95 * np.exp(-t * 1.8) + 38
        ph = 2 * np.pi * np.cumsum(f) / SR
        x = (np.sin(ph) + 0.35 * np.sin(2 * ph) + 0.12 * np.sin(3 * ph)) * _env(n, 0.004, 0.45)
        click = rng.standard_normal(n) * _env(n, 0.0005, 0.012) * 0.6
        _write_wav(files["impacto"][0], np.tanh(1.8 * (x + click)) * 0.95)
    if not files["impacto"][1].exists():   # golpe seco
        n = int(SR * 0.7); t = np.arange(n) / SR
        body = np.sin(2 * np.pi * (70 * np.exp(-t * 6) + 45) * t) * _env(n, 0.002, 0.16)
        noise = np.convolve(rng.standard_normal(n), np.ones(12) / 12, "same") * _env(n, 0.001, 0.05)
        _write_wav(files["impacto"][1], np.tanh(2.2 * (body + 0.8 * noise)) * 0.9)
    if not files["inicio"][0].exists():    # whoosh: ruido filtrado que sube y baja
        n = int(SR * 0.9); t = np.arange(n) / SR
        noise = rng.standard_normal(n)
        out = np.zeros(n); y = 0.0
        cut = 0.02 + 0.25 * np.sin(np.pi * t / t[-1]) ** 2       # filtro paso bajo que se abre y se cierra
        for i in range(n):
            y += cut[i] * (noise[i] - y); out[i] = y
        out *= np.sin(np.pi * t / t[-1]) ** 1.5
        _write_wav(files["inicio"][0], out / (np.abs(out).max() + 1e-9) * 0.8)
    return files


def pick_sound(kind: str, rnd: random.Random) -> Path | None:
    mine = [p for p in (sounds_dir() / kind).iterdir() if p.suffix.lower() in AUDIO_EXTS]
    pool = mine or _builtin().get(kind, [])
    return rnd.choice(pool) if pool else None


def strong_moments(energy: np.ndarray, hop: float, a: float, b: float, max_n: int = 4,
                   min_gap: float = 4.0, thr: float = 2.0) -> list[float]:
    """Momentos fuertes (picos de volumen: gritos, disparos) dentro del clip, en segundos desde su inicio."""
    i0, i1 = int(a / hop), int(b / hop)
    seg = energy[i0:i1]
    if len(seg) < 3:
        return []
    cands = [k for k in range(1, len(seg) - 1) if seg[k] >= thr and seg[k] >= seg[k - 1] and seg[k] >= seg[k + 1]]
    cands.sort(key=lambda k: seg[k], reverse=True)
    out: list[float] = []
    for k in cands:
        t = k * hop
        if t < 0.8 or t > (b - a) - 1.0:
            continue
        if all(abs(t - o) >= min_gap for o in out):
            out.append(t)
        if len(out) >= max_n:
            break
    return sorted(out)


def zoom_expr(moments: list[float], amount: float = 0.13, release: float = 0.7) -> str:
    """Factor de zoom en función del tiempo «t» (scale eval=frame): golpe instantáneo y vuelta suave."""
    terms = [f"gte(t,{t:.2f})*max(0,1-(t-{t:.2f})/{release})" for t in moments]
    return "1+" + f"{amount}*(" + "+".join(terms) + ")" if terms else "1"


# La forma de un zoom (aprendida de tus clips, ver zooms.py): cuánto amplía, cuánto tarda en entrar (0 = de golpe),
# cuánto se queda, cuánto tarda en salir (0 = sale de golpe) y hacia dónde (el punto que no se mueve, 0..1).
DEFAULT_SPEC = {"amount": 0.13, "attack": 0.0, "hold": 0.0, "release": 0.7, "cx": 0.5, "cy": 0.5}


def _spec(s: dict | None) -> dict:
    out = dict(DEFAULT_SPEC)
    for k in DEFAULT_SPEC:
        if s and s.get(k) is not None:
            try:
                out[k] = float(s[k])
            except (TypeError, ValueError):
                pass
    out["amount"] = min(0.8, max(0.0, out["amount"]))
    for k in ("attack", "hold", "release"):
        out[k] = min(8.0, max(0.0, out[k]))
    out["cx"], out["cy"] = min(1.0, max(0.0, out["cx"])), min(1.0, max(0.0, out["cy"]))
    return out


def zoom_shape(t: float, t0: float, spec: dict | None) -> float:
    """0..1: cuánto está metido este zoom en el segundo `t` (lo mismo que hace el render, para la vista previa)."""
    s = _spec(spec)
    if t < t0:
        return 0.0
    a, h, r = s["attack"], s["hold"], s["release"]
    k = min(1.0, (t - t0) / a) if a > 0 else 1.0
    t1 = t0 + a + h
    if t <= t1:
        return k
    return k * max(0.0, 1 - (t - t1) / r) if r > 0 else 0.0


def zoom_at(t: float, items) -> tuple[float, float, float]:
    """(factor, centro x, centro y) en `t` con los zooms [(t0, spec)]."""
    z, cx, cy, w = 1.0, 0.0, 0.0, 0.0
    for t0, spec in items:
        f = zoom_shape(t, t0, spec)
        if f > 0:
            s = _spec(spec)
            z += s["amount"] * f
            cx += s["cx"] * f; cy += s["cy"] * f; w += f
    return min(z, 1.8), (cx / w if w else 0.5), (cy / w if w else 0.5)


def zoom_items_expr(items) -> tuple[str, str, str]:
    """Los zooms [(t0, spec)] → (factor, centro x, centro y) como expresiones de ffmpeg en función de «t»."""
    if not items:
        return "1", "0.5", "0.5"
    zs, act = [], []
    for t0, spec in items:
        s = _spec(spec)
        a, h, r = s["attack"], s["hold"], s["release"]
        t1 = t0 + a + h
        k = f"min(1,(t-{t0:.3f})/{a:.3f})" if a > 0 else "1"
        tail = f"(lte(t,{t1:.3f})+gt(t,{t1:.3f})*max(0,1-(t-{t1:.3f})/{r:.3f}))" if r > 0 else f"lte(t,{t1:.3f})"
        f = f"gte(t,{t0:.3f})*{k}*{tail}"
        zs.append(f"{s['amount']:.4f}*{f}")
        if abs(s["cx"] - 0.5) > 0.01 or abs(s["cy"] - 0.5) > 0.01:
            act.append((f"between(t,{t0:.3f},{t1 + r:.3f})", s["cx"], s["cy"]))
    z = "min(1.8,1+" + "+".join(zs) + ")"
    if not act:
        return z, "0.5", "0.5"
    cx = "0.5+" + "+".join(f"{c - 0.5:.3f}*{w}" for w, c, _ in act)
    cy = "0.5+" + "+".join(f"{c - 0.5:.3f}*{w}" for w, _, c in act)
    return z, f"min(1,max(0,{cx}))", f"min(1,max(0,{cy}))"

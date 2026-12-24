"""Render final 1080x1920: reencuadre (cara / desenfoque / split facecam+juego), subtítulos y audio normalizado."""
from __future__ import annotations

import os
import shutil
import tempfile
from functools import lru_cache
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .config import app_root, profile_file
from .edits import piece_speed, place_fx
from .effects import zoom_items_expr
from .media import VideoInfo, amf_works, hw_decode_args, nvenc_works, perf, run_ffmpeg
from .signals import VisualTrack
from .subtitles import H, W, Look, build_ass

CAM_H = 608            # alto de la franja de facecam en el layout split
GAME_H = H - CAM_H


def _face_samples(vis: VisualTrack | None, a: float, b: float):
    if vis is None or not len(vis.times):
        return np.array([]), np.array([]), np.array([]), np.array([])
    i, j = np.searchsorted(vis.times, [a, b])
    return vis.times[i:j] - a, vis.face_cx[i:j], vis.face_cy[i:j], vis.face_w[i:j]


def choose_layout(requested: str, info: VideoInfo, vis: VisualTrack | None, a: float, b: float,
                  src: str | None = None) -> str:
    if requested == "lleno":
        return "lleno"
    if info.is_vertical:
        return "vertical"
    _, cx, cy, fw = _face_samples(vis, a, b)
    if requested in ("cara", "desenfoque", "split"):
        if requested == "split" and _facecam_box(info, vis, a, b, src) is None:
            # sin cara localizada (o análisis de caras apagado) no sé dónde está tu facecam
            return "cara" if len(cx) and not np.isnan(cx).all() else "desenfoque"
        return requested
    ratio = float((~np.isnan(cx)).mean()) if len(cx) else 0.0
    if ratio < 0.3:
        return "desenfoque"
    mcx, mw = float(np.nanmedian(cx)), float(np.nanmedian(fw))
    if mw < 0.12 and (mcx < 0.33 or mcx > 0.67):
        return "split"          # cara pequeña en una esquina = facecam sobre gameplay
    return "cara"


@lru_cache(maxsize=8)
def _webcam_rect(src: str, duration: float, cx: float, cy: float, fw: float):
    """El recuadro de tu cámara cuando está en una esquina del juego, en fracciones del vídeo: (x0, y0, x1, y1).
    El juego se mueve y el borde del recuadro está siempre en el mismo sitio; como las cámaras son 16:9 o 4:3,
    basta con que uno de los dos bordes se vea bien. None si no se encuentra. Se guarda en disco: se busca una vez."""
    from .media import _MISS, file_key, memo_get, memo_set

    try:
        parts = ("webcam1", file_key(src), round(duration, 1), round(cx, 4), round(cy, 4), round(fw, 4))
    except OSError:
        parts = None
    if parts is not None:
        hit = memo_get("webcam", parts)
        if hit is not _MISS:
            return tuple(hit) if hit else None
    rect = _webcam_rect_calc(src, duration, cx, cy, fw)
    if parts is not None:
        memo_set("webcam", parts, list(rect) if rect else None)
    return rect


def _webcam_rect_calc(src: str, duration: float, cx: float, cy: float, fw: float):
    from .media import grab_frames

    import cv2

    frames = grab_frames(src, [duration * (k + 0.5) / 32 for k in range(32)], width=640)
    gray = [cv2.imdecode(np.frombuffer(f, np.uint8), cv2.IMREAD_GRAYSCALE) for f in frames]
    gray = [g.astype(np.int16) for g in gray if g is not None]
    if len(gray) < 12:
        return None
    # lo ponemos todo como si la cámara estuviera arriba a la izquierda
    right, bottom = cx > 0.5, cy > 0.5
    if right:
        gray, cx = [g[:, ::-1] for g in gray], 1.0 - cx
    if bottom:
        gray, cy = [g[::-1] for g in gray], 1.0 - cy
    h, w = gray[0].shape
    dx = np.mean([np.abs(np.diff(g, axis=1)) > 10 for g in gray], axis=0) > 0.5
    dy = np.mean([np.abs(np.diff(g, axis=0)) > 10 for g in gray], axis=0) > 0.5
    px, py, pw = int(cx * w), int(cy * h), max(6, int(fw * w))
    best, rect = 0.7, None
    for x1 in range(px + pw, min(w // 2, px + 7 * pw)):
        for ratio in (16 / 9, 4 / 3):
            for y1 in range(int(x1 / ratio) - 1, int(x1 / ratio) + 2):
                if not (py + pw // 2 < y1 < h // 2):
                    continue
                side, base = float(dx[:y1, x1 - 1].mean()), float(dy[y1 - 1, :x1].mean())
                if min(side, base) > 0.15 and side + base > best:
                    best, rect = side + base, (x1, y1)
    if rect is None:
        return None
    x0, y0, x1, y1 = 0.0, 0.0, rect[0] / w, rect[1] / h
    if right:
        x0, x1 = 1.0 - x1, 1.0
    if bottom:
        y0, y1 = 1.0 - y1, 1.0
    return x0, y0, x1, y1


@lru_cache(maxsize=16)
def logo_in_source(src: str, duration: float, logo_path: str) -> bool:
    """¿Tu logo ya viene grabado en el directo (p. ej. puesto en OBS)? Se busca en 12 fotogramas repartidos,
    a varios tamaños. Si sale en buena parte de ellos, el clip ya lo trae y no se pone otro encima.
    La respuesta se guarda en disco (por directo y logo): se busca una sola vez."""
    from .media import _MISS, file_key, memo_get, memo_set

    try:
        st = os.stat(logo_path)
        parts = ("logo1", file_key(src), round(duration, 1), os.path.abspath(logo_path).lower(), st.st_size,
                 int(st.st_mtime))
    except OSError:
        parts = None
    if parts is not None:
        hit = memo_get("logo", parts)
        if hit is not _MISS:
            return bool(hit)
    found = _logo_in_source_calc(src, duration, logo_path)
    if parts is not None:
        memo_set("logo", parts, bool(found))
    return found


def _logo_in_source_calc(src: str, duration: float, logo_path: str) -> bool:
    import cv2

    from .media import grab_frames

    try:
        tpl = cv2.imdecode(np.fromfile(logo_path, np.uint8), cv2.IMREAD_UNCHANGED)
    except Exception:  # noqa: BLE001
        return False
    if tpl is None or tpl.ndim != 3 or tpl.shape[2] != 4:
        return False
    ys, xs = np.where(tpl[:, :, 3] > 128)
    if len(ys) < 50:
        return False
    tpl = tpl[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    gray_t = cv2.cvtColor(np.ascontiguousarray(tpl[:, :, :3]), cv2.COLOR_BGR2GRAY)
    mask = np.where(tpl[:, :, 3] > 128, 255, 0).astype(np.uint8)
    W0 = 960
    frames = grab_frames(src, [duration * (k + 0.5) / 12 for k in range(12)], width=W0)

    def one(f):
        """El mejor parecido con tu logo en un fotograma (None si no se pudo leer). Cada fotograma, en su hilo."""
        img = cv2.imdecode(np.frombuffer(f, np.uint8), cv2.IMREAD_GRAYSCALE)
        if img is None:
            return None
        best = (0.0, 0, 0)
        for wpx in np.geomspace(W0 * 0.03, W0 * 0.18, 18):     # ancho del logo en el directo
            k = wpx / gray_t.shape[1]
            t = cv2.resize(gray_t, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
            m = cv2.resize(mask, (t.shape[1], t.shape[0]), interpolation=cv2.INTER_NEAREST)
            if t.shape[0] < 6 or t.shape[0] >= img.shape[0] or t.shape[1] >= img.shape[1] or m.std() == 0:
                continue
            r = cv2.matchTemplate(img, t, cv2.TM_CCOEFF_NORMED, mask=m)
            r = np.nan_to_num(r, nan=0.0, posinf=0.0, neginf=0.0)
            _, score, _, (x, y) = cv2.minMaxLoc(r)
            if score > best[0]:
                best = (float(score), x + t.shape[1] // 2, y + t.shape[0] // 2)
        return best

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="logo") as ex:
        bests = list(ex.map(one, frames))
    seen = sum(b is not None for b in bests)
    found = [b[1:] for b in bests if b is not None and b[0] >= 0.66]
    # un logo de OBS está SIEMPRE en el mismo sitio; los parecidos casuales salen cada vez en otro lado
    agree = max((sum(abs(q[0] - p[0]) <= 6 and abs(q[1] - p[1]) <= 6 for q in found) for p in found), default=0)
    return seen >= 6 and agree >= max(4, 0.4 * seen)


def find_webcam(src: str, info: VideoInfo, vis) -> tuple | None:
    """El recuadro de tu cámara en todo el directo (None si no está en una esquina)."""
    if vis is None or not len(vis.times):
        return None
    seen = ~np.isnan(vis.face_cx)
    if not seen.any():
        return None
    return _webcam_rect(src, round(info.duration, 1), float(np.median(vis.face_cx[seen])),
                        float(np.median(vis.face_cy[seen])), float(np.median(vis.face_w[seen])))


def _facecam_box(info: VideoInfo, vis, a, b, src: str | None = None):
    # se busca una vez con todo el directo: el juego cambia, el borde de tu cámara no. Si se encontró, vale
    # para todos los clips, aunque en ese rato no se te vea bien la cara (te agachas, te giras, mucha luz…)
    rect = find_webcam(src, info, vis) if src else None
    if rect is None:
        _, cx, cy, fw = _face_samples(vis, a, b)
        ok = ~np.isnan(cx)
        if not len(ok) or ok.mean() < 0.3:
            return None
        mcx, mcy, mw = float(np.nanmedian(cx)), float(np.nanmedian(cy)), float(np.nanmedian(fw))
        if mw > 0.2:
            return None
    if rect is not None:      # el recuadro entero, como lo pones tú (recortado solo a la proporción de la franja)
        rx, ry = rect[0] * info.width, rect[1] * info.height
        rw, rh = (rect[2] - rect[0]) * info.width, (rect[3] - rect[1]) * info.height
        bw = min(rw, rh * W / CAM_H)
        bh = bw * CAM_H / W
        x, y = rx + (rw - bw) / 2, ry + (rh - bh) / 2
        return int(x) // 2 * 2, int(y) // 2 * 2, int(bw) // 2 * 2, int(bh) // 2 * 2
    bw = min(info.width, mw * info.width * 3.4)
    bh = bw * CAM_H / W
    x = np.clip(mcx * info.width - bw / 2, 0, info.width - bw)
    y = np.clip(mcy * info.height - bh * 0.45, 0, info.height - bh)
    return int(x) // 2 * 2, int(y) // 2 * 2, int(bw) // 2 * 2, int(bh) // 2 * 2


def _follow_expr(info: VideoInfo, vis, a: float, b: float, crop_w: int) -> str:
    """Expresión de ffmpeg para que el recorte siga suavemente a la cara."""
    t, cx, _, _ = _face_samples(vis, a, b)
    max_x = info.width - crop_w
    if not len(t) or np.isnan(cx).all():
        return str(max_x // 2)
    cx = cx.copy()
    fill = float(np.nanmedian(cx))
    last = fill
    for k in range(len(cx)):           # rellena huecos con la última posición conocida
        if np.isnan(cx[k]):
            cx[k] = last
        else:
            last = cx[k]
    dt0 = float(np.median(np.diff(t))) if len(t) > 1 else 1.0
    win = 5 if dt0 <= 1.5 else 3           # suavizado de ~5 s sea cual sea el muestreo
    if len(cx) >= win:
        cx = np.convolve(np.pad(cx, win // 2, mode="edge"), np.ones(win) / win, mode="valid")
    xs = np.clip(cx * info.width - crop_w / 2, 0, max_x)
    if np.std(xs) < info.width * 0.03:
        return str(int(np.median(xs)) // 2 * 2)
    # puntos de control cada ~2 s (o cada muestra si el análisis fue más espaciado) y movimiento lineal entre ellos
    dt = float(np.median(np.diff(t))) if len(t) > 1 else 2.0
    k = max(1, int(round(2.0 / max(dt, 1e-3))))
    keys = [(float(tt), float(xx)) for tt, xx in zip(t[::k], xs[::k])]
    expr = f"{keys[-1][1]:.0f}"
    for (t0, x0), (t1, x1) in reversed(list(zip(keys[:-1], keys[1:]))):
        expr = f"if(lt(t,{t1:.2f}),{x0:.0f}+({x1:.0f}-{x0:.0f})*(t-{t0:.2f})/{max(0.01, t1 - t0):.2f},{expr})"
    return f"'{expr}'"


def split_boxes(info: VideoInfo, vis, a, b, src: str | None = None, cam_box=None, game_box=None) -> tuple:
    """Qué parte del directo va arriba (tu cámara) y cuál abajo (el juego): ((x, y, w, h), (x, y, w, h)) en
    píxeles. `cam_box`/`game_box` = lo que ajustaste a mano (fracciones del vídeo); sin eso, lo automático."""
    def manual(box, ratio):
        x, y, w = box[0] * info.width, box[1] * info.height, box[2] * info.width
        w = max(16.0, min(w, info.width, info.height * ratio))
        h = w / ratio
        x, y = min(max(0.0, x), info.width - w), min(max(0.0, y), info.height - h)
        return int(x) // 2 * 2, int(y) // 2 * 2, int(w) // 2 * 2, int(h) // 2 * 2

    if cam_box:
        cam = manual(cam_box, W / CAM_H)
    else:
        cam = _facecam_box(info, vis, a, b, src)
        if cam is None:                       # sin cara localizada: arriba a la izquierda, para que la muevas
            cam = manual((0.02, 0.02, 0.25), W / CAM_H)
    if game_box:
        game = manual(game_box, W / GAME_H)
    else:
        gw = min(int(info.height * W / GAME_H) // 2 * 2, info.width)
        game = (info.width - gw) // 2, 0, gw, info.height
    return cam, game


def video_filter(layout: str, info: VideoInfo, vis, a: float, b: float, src: str | None = None,
                 follow=None, cam_box=None, game_box=None) -> str:
    if layout == "vertical":
        return f"[0:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=0x1E1A26,setsar=1[v0]"
    if layout == "desenfoque":
        # fondo: se desenfoca a 1/4 de resolución y se amplía (mismo aspecto, ~16 veces menos trabajo)
        return (f"[0:v]split[a][b];[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
                f"gblur=sigma=7,eq=brightness=-0.06:saturation=1.15,scale={W}:{H}:flags=bicubic[bg];"
                f"[b]scale={int(W * 1.18)}:-2,crop={W}:ih[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2-80,setsar=1[v0]")
    if layout == "split":
        (x, y, bw, bh), (gx, gy, gw, gh) = split_boxes(info, vis, a, b, src, cam_box, game_box)
        return (f"[0:v]split[c][g];[c]crop={bw}:{bh}:{x}:{y},scale={W}:{CAM_H}[cam];"
                f"[g]crop={gw}:{gh}:{gx}:{gy},scale={W}:{GAME_H}[game];[cam][game]vstack,setsar=1[v0]")
    # cara: recorte 9:16 que sigue a la cara
    crop_w = int(info.height * 9 / 16) // 2 * 2
    xexpr = _follow_expr(info, follow if follow is not None else vis, a, b, crop_w)
    return f"[0:v]crop={crop_w}:ih:{xexpr}:0,scale={W}:{H},setsar=1[v0]"


def fill_filter(info: VideoInfo, cw: int, ch: int, squeeze: float, pan: float = 0.0) -> str:
    """«Mi formato»: como lo haces en CapCut. El vídeo se amplía hasta llenar el alto del lienzo (sin bandas negras),
    se estrecha de los lados un `squeeze` (≈22 %) para que quepa más imagen, y se recorta al centro."""
    s = min(0.45, max(0.0, squeeze))
    sw = info.width * ch / max(1, info.height) * (1 - s)
    if sw >= cw:
        w2, h2 = int(round(sw / 2)) * 2, ch
    else:   # vídeo estrecho (o vertical): solo lo ampliamos hasta cubrir, sin deformar
        k = max(cw / max(1, info.width), ch / max(1, info.height))
        w2, h2 = int(round(info.width * k / 2)) * 2, int(round(info.height * k / 2)) * 2
    side = max(-1.0, min(1.0, pan))        # -1 = todo a la izquierda, 0 = centrado, 1 = a la derecha
    return (f"[0:v]scale={max(w2, cw)}:{max(h2, ch)}:flags=bicubic,"
            f"crop={cw}:{ch}:(iw-{cw})/2*{1 + side:.3f}:(ih-{ch})/2,setsar=1[v0]")


@dataclass
class Extras:
    """Lo opcional de cada clip: lienzo, logo, censura y efectos."""
    canvas: tuple = (W, H)                    # (ancho, alto) del vídeo final
    squeeze: float = 0.22                     # estrechado de «Mi formato»
    watermark: dict | None = None             # {"path", "x", "y", "w"} relativos al lienzo
    beeps: list = field(default_factory=list)     # [(inicio, fin)] en s dentro del clip → pitido
    zooms: list = field(default_factory=list)     # [t] golpes de zoom
    zoom_specs: list | None = None            # la forma de cada zoom (aprendida, ver zooms.py); None = la de siempre
    sfx: list = field(default_factory=list)       # [(t, ruta, volumen[, desde, duración])] (trozo de un archivo)
    out_size: tuple | None = None             # resolución elegida a mano (None = la del formato)
    pan: float = 0.0                          # «Lleno»: mover el recorte a los lados (-1..1)
    cam_box: list | None = None               # tu cámara ajustada a mano (fracciones): fuerza cámara arriba
    game_box: list | None = None              # la parte del juego ajustada a mano (fracciones)
    manual_fx: dict | None = None             # {"beep"/"zoom"/"sfx": lista puesta a mano} (ver edits.py)
    overlays: list = field(default_factory=list)  # textos y stickers (ver overlays.py)
    narr: list = field(default_factory=list)      # [(t, wav, duración, texto)] tu narrador (ver narrador.py)


NARR_DUCK = 0.22                      # cuánto baja el clip mientras habla tu narrador (-13 dB)
NARR_RMS = -15.0                      # a qué volumen se pone la voz del narrador (dBFS de la voz, como un clip a -14 LUFS)


@lru_cache(maxsize=256)
def _narr_gain(wav: str) -> float:
    """Cuánto subir una frase del narrador para que se oiga tan fuerte como el clip (las voces de Windows salen bajas,
    ~-20 dB): se mide la voz (sin los silencios) y el limitador de después evita que sature."""
    try:
        import wave
        with wave.open(wav) as w:
            raw = w.readframes(w.getnframes())
            width = w.getsampwidth()
        if width != 2:
            return 1.25
        x = np.frombuffer(raw, np.int16).astype(np.float32) / 32768
        n = len(x) // 441
        if n < 4:
            return 1.25
        fr = np.sqrt(np.mean(x[:n * 441].reshape(n, 441) ** 2, axis=1))
        voz = fr[fr > max(1e-4, 0.1 * float(fr.max()))]
        rms = 20 * np.log10(float(np.sqrt(np.mean(voz ** 2))) + 1e-9)
        return float(np.clip(10 ** ((NARR_RMS - rms) / 20), 0.5, 4.0))
    except Exception:  # noqa: BLE001
        return 1.25


def _narr_place(narr: list, dur: float) -> list:
    """Las frases del narrador en el clip ya montado: las ancladas al principio («ini») seguidas desde el arranque,
    las del final («fin») seguidas hasta acabar, y las demás donde caen. [(t, wav, duración, texto)]"""
    ini = [it for it in narr if len(it) > 4 and it[4] == "ini"]
    fin = [it for it in narr if len(it) > 4 and it[4] == "fin"]
    out = [tuple(it[:4]) for it in narr if not (len(it) > 4 and it[4] in ("ini", "fin"))]
    t = 0.0
    for it in ini:
        out.append((t, *it[1:4]))
        t += float(it[2]) + 0.15
    tf = dur - sum(float(it[2]) for it in fin) - 0.15 * max(0, len(fin) - 1) - 0.25
    if fin and tf >= t:             # si no cabe después de lo del principio, el cierre no se pone
        for it in fin:
            out.append((tf, *it[1:4]))
            tf += float(it[2]) + 0.15
    return [(round(min(max(0.0, t), max(0.0, dur - d)), 3), w, d, x) for t, w, d, x in sorted(out, key=lambda q: q[0])
            if Path(w).exists() and t < dur - 0.2]


def _narr_words(narr: list, a: float, words: list) -> list:
    """Los subtítulos con lo que dice el narrador (y sin lo tuyo que suena debajo mientras habla)."""
    from .narrador import palabras
    spans = [(a + t, a + t + d) for t, _, d, _ in narr]
    out = [w for w in words if not any(s - 0.05 < (w.start + w.end) / 2 < e + 0.05 for s, e in spans)]
    for t, _, d, txt in narr:
        out += palabras(txt, a + t, d)
    return sorted(out, key=lambda w: w.start)


def _amix_beeps(beeps: list, dur: float) -> tuple[str, str]:
    cond = "+".join(f"between(t,{x:.3f},{y:.3f})" for x, y in beeps)
    mute = f"[am0]volume='if({cond},0,1)':eval=frame[amm]"
    tone = (f"sine=frequency=1000:sample_rate=48000:duration={dur:.3f},aformat=channel_layouts=stereo,"
            f"volume='if({cond},0.32,0)':eval=frame[beep]")
    return mute + ";" + tone, "[amm][beep]amix=inputs=2:duration=first:normalize=0[am1]"


def _atempo(v: float) -> str:
    parts = []
    while v < 0.5:
        parts.append("atempo=0.5")
        v /= 0.5
    parts.append(f"atempo={v:.4f}")
    return ",".join(parts)


def _cut_graph(tm, fps: float) -> str:
    """Pega los trozos (vídeo y audio en el mismo instante exacto) → [vcut] y [acut]: primero el gancho (entrada 1),
    luego los trozos del clip (entrada 0)."""
    g, pairs, n = [], "", 0
    speedy = any(v != 1.0 for v in tm.sp)
    for inp, pieces, tag in ((1, tm.hook, "h"), (0, tm.rel, "m")):
        if not pieces:
            continue
        k_n = len(pieces)
        g.append(f"[{inp}:v]split={k_n}" + "".join(f"[{tag}vs{k}]" for k in range(k_n)))
        g.append(f"[{inp}:a]asplit={k_n}" + "".join(f"[{tag}as{k}]" for k in range(k_n)))
        for k, (s, e) in enumerate(pieces):
            v = tm.sp[n]
            vx = f",setpts=PTS/{v:.4f}" if v != 1.0 else ""
            vx += f",fps={fps:.3f}" if speedy else ""        # cámara lenta/rápida: fotogramas parejos
            ax = "," + _atempo(v) if v != 1.0 else ""
            g.append(f"[{tag}vs{k}]trim=start={s:.4f}:end={e:.4f},setpts=PTS-STARTPTS{vx}[{tag}vp{k}]")
            g.append(f"[{tag}as{k}]atrim=start={s:.4f}:end={e:.4f},asetpts=PTS-STARTPTS{ax}[{tag}ap{k}]")
            pairs += f"[{tag}vp{k}][{tag}ap{k}]"
            n += 1
    g.append(f"{pairs}concat=n={n}:v=1:a=1[vcut][acut]")
    return ";".join(g)


def _remap_words(words, a: float, b: float, tm) -> list:
    """Las palabras en el tiempo del clip montado (las del gancho salen dos veces: al principio y en su sitio)."""
    from .transcribe import Word

    out = []
    for (s, e, o), v in zip(tm.segs, tm.sp):
        for w in words:
            m = (w.start + w.end) / 2 - a
            if w.end <= a or w.start >= b or not (s <= m <= e):
                continue
            x, y = a + o + (max(s, w.start - a) - s) / v, a + o + (min(e, w.end - a) - s) / v
            n = Word(x, max(y, x + 0.05), w.text, getattr(w, "prob", 1.0))
            n.key = getattr(w, "key", None)
            out.append(n)
    return out


def _remap_vis(vis, a: float, tm):
    if vis is None or not len(vis.times):
        return vis
    rel = vis.times - a
    idx, ts = [], []
    for (s, e, o), v in zip(tm.segs, tm.sp):
        for i in np.flatnonzero((rel >= s) & (rel <= e)):
            idx.append(int(i))
            ts.append(a + o + (rel[i] - s) / v)
    idx = np.array(idx, dtype=int)
    return VisualTrack(np.array(ts, dtype=float), vis.scene_diff[idx], vis.face_cx[idx], vis.face_cy[idx],
                       vis.face_w[idx])


def _hasta_el_corte(zl, tm) -> list:
    """Si tus zooms suelen acabar en un corte («corte con zoom»), en el clip cortado se quedan hasta el siguiente."""
    ends = sorted(o + (e - s) / v for (s, e, o), v in zip(tm.segs, tm.sp))
    out = []
    for x, sp in zl:
        if sp and sp.get("out") == "corte":
            nxt = next((e for e in ends if e > x + 0.15), None)
            if nxt is not None and nxt - x <= max(2.5, 2.5 * float(sp.get("hold", 0.7))):
                sp = dict(sp, hold=max(0.1, nxt - x - float(sp.get("attack", 0.0))), release=0.0)
        out.append(sp)
    return out


def _apply_manual_fx(ex: Extras, tm, a: float, b: float) -> None:
    """Los pitidos, zooms y sonidos que pusiste o moviste en el editor, en segundos del clip."""
    if tm is None:
        items = [{"kind": "main", "s": a, "e": b, "off": 0.0, "sp": 1.0}]
    else:
        items = [{"kind": "hook" if i < len(tm.hook) else "main", "s": a + s, "e": a + e, "off": o, "sp": v}
                 for i, ((s, e, o), v) in enumerate(zip(tm.segs, tm.sp))]
    fx = ex.manual_fx
    if fx.get("beep") is not None:
        ex.beeps = [(t, t + d) for t, d, _ in place_fx(fx["beep"], items)]
    if fx.get("zoom") is not None:
        placed = place_fx(fx["zoom"], items)
        ex.zooms = [t for t, _, _ in placed]
        # la forma de cada zoom (la aprendida, si la tiene): va con él aunque lo muevas
        specs = [{k: fx["zoom"][i][k] for k in ("amount", "attack", "hold", "release", "cx", "cy", "out")
                  if k in fx["zoom"][i]} or None for _, _, i in placed]
        ex.zoom_specs = (_hasta_el_corte(list(zip(ex.zooms, specs)), tm) if tm is not None else specs) \
            if any(specs) else None
    if fx.get("sfx") is not None:
        out = []
        for t, _, i in place_fx(fx["sfx"], items):
            e = fx["sfx"][i]
            if Path(e["file"]).exists():
                out.append((t, e["file"], float(e.get("vol", 0.6)), float(e.get("off", 0.0)),
                            float(e.get("dur", 0.0))))
        ex.sfx = out


def render_clip(src: str, info: VideoInfo, vis, words, a: float, b: float, out_path: str,
                layout: str = "auto", look: Look | None = None, outro: str | None = None,
                progress=None, extras: Extras | None = None, keep: list | None = None,
                hook: list | None = None, speeds: list | None = None, hook_speed: float = 1.0) -> str:
    """`keep` = trozos del directo que se quedan (segundos absolutos dentro de [a, b]), para «Cortes como los
    míos»: el clip sale con esos trozos pegados. None = de `a` a `b` seguido.
    `hook` = trozos del gancho («Empezar con gancho»): se ven al principio y el clip sigue desde `a`."""
    from .cortes import TimeMap

    look = look or Look()
    ex = extras or Extras()
    fps = min(60.0, info.fps or 30.0)
    pieces = keep or [(a, b)]
    sps = [piece_speed(s, e, speeds) for s, e in pieces]
    hsp = float(hook_speed or 1.0) if hook else 1.0
    tm = TimeMap(pieces, a, fps, hook=hook, keep_speeds=sps, hook_speed=hsp) \
        if (keep or hook or any(v != 1.0 for v in sps)) else None
    if tm is not None and not tm.cut:
        tm = None
    lay = choose_layout(layout, info, vis, a, b, src)
    if ex.cam_box and lay != "vertical":
        lay = "split"
    if lay == "lleno":
        cw, ch = (int(ex.canvas[0]) // 2 * 2, int(ex.canvas[1]) // 2 * 2)
        vf = fill_filter(info, cw, ch, ex.squeeze, ex.pan)
    else:
        cw, ch = W, H
        vf = video_filter(lay, info, vis, a, b, src, follow=_remap_vis(vis, a, tm) if tm else None,
                          cam_box=ex.cam_box, game_box=ex.game_box)
    look.set_canvas(int(round(W * ch / cw)))       # subtítulos en coordenadas de 1080 de ancho
    if lay == "split":
        # en split, los subtítulos van en la unión cámara/juego (tú los pones justo encima, sobre tu cámara)
        look.sub_y = CAM_H - 90 if look.font == "Bangers" else CAM_H + 70
    dur = b - a
    if tm is not None:
        # todo lo que va por tiempo (subtítulos, pitidos, zooms, sonidos) pasa al tiempo del clip ya cortado
        words = _remap_words(words, a, b, tm)
        sfx = [(0.0, *it[1:]) for it in ex.sfx if it[0] <= 0.05]        # el de arranque, al arrancar
        sfx += [(x, *it[1:]) for it in ex.sfx if it[0] > 0.05 for x in tm.occ(it[0])]
        zl = sorted(((x, sp) for z, sp in zip(ex.zooms, ex.zoom_specs or [None] * len(ex.zooms))
                     for x in tm.occ(z)), key=lambda q: q[0])
        # el narrador habla una sola vez: al arrancar, o en su sitio (no se repite en el gancho)
        narr = [(0.0 if it[0] <= 0.05 else tm.map(it[0]), *it[1:]) for it in ex.narr]
        # los pitidos, zooms y sonidos se calculan en segundos desde `a`: se pasan al clip montado
        ex = Extras(canvas=ex.canvas, squeeze=ex.squeeze, watermark=ex.watermark, beeps=tm.ranges(ex.beeps),
                    zooms=[x for x, _ in zl], zoom_specs=_hasta_el_corte(zl, tm) if ex.zoom_specs else None,
                    sfx=sorted(sfx, key=lambda x: x[0]), out_size=ex.out_size, pan=ex.pan,
                    manual_fx=ex.manual_fx, overlays=ex.overlays, narr=narr)
        vf = _cut_graph(tm, fps) + ";" + vf.replace("[0:v]", "[vcut]", 1)
        dur = tm.dur
    if ex.manual_fx:
        _apply_manual_fx(ex, tm, a, b)
    if ex.narr:      # tu narrador: dentro del clip, y lo que dice en los subtítulos
        ex.narr = _narr_place(ex.narr, dur)
        words = _narr_words(ex.narr, a, words)
    with tempfile.TemporaryDirectory(prefix="chispa_") as tmp:
        Path(tmp, "subs.ass").write_text(build_ass(words, a, a + dur, look), encoding="utf-8")
        fonts = Path(tmp, "fonts"); fonts.mkdir()
        for ttf in (app_root() / "assets" / "fonts").glob("*.ttf"):
            shutil.copy(ttf, fonts / ttf.name)
        inputs = ["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", src]     # se lee el tramo entero; se pega después
        n_in = 1
        if tm is not None and tm.hook:      # el gancho se lee aparte (son pocos segundos): no hay que guardar en
            he = tm.hs + tm.hook[-1][1]     # memoria todo el clip hasta llegar a él
            inputs += ["-ss", f"{tm.hs:.3f}", "-t", f"{he - tm.hs + 0.1:.3f}", "-i", src]
            n_in = 2
        cur = "v0"
        if ex.zooms:   # los zooms: ampliar fotograma a fotograma y recortar (zoompan era 15 veces más lento y
            # estropeaba la duración del clip). Cada zoom con su forma (la aprendida de tus clips, si la hay).
            z, zx, zy = zoom_items_expr(list(zip(ex.zooms, ex.zoom_specs or [None] * len(ex.zooms))))
            # ojo: «crop» no se entera de que el tamaño cambia en cada fotograma y ampliaba hacia la esquina;
            # por eso se pega la imagen ampliada encima de sí misma, con el punto que no se mueve en su sitio
            zw, zh = f"trunc({cw}*({z})/2)*2", f"trunc({ch}*({z})/2)*2"
            vf += (f";[{cur}]split[zb][zf];[zf]scale=w='{zw}':h='{zh}':eval=frame:flags=bicubic[zs];"
                   f"[zb][zs]overlay=x='({cw}-{zw})*({zx})':y='({ch}-{zh})*({zy})':eval=frame,setsar=1[vz]")
            cur = "vz"
        wm = dict(ex.watermark or {})
        wm_path = profile_file(wm.get("path"))
        # tu logo, donde lo pones tú… salvo que ya venga grabado en el directo (puesto en OBS): no dos logos
        if wm and wm_path and Path(wm_path).exists() and not logo_in_source(src, round(info.duration, 1), wm_path):
            inputs += ["-i", wm_path]
            wpx = max(2, int(wm["w"] * cw) // 2 * 2)
            vf += (f";[{n_in}:v]scale={wpx}:-2,format=rgba[wm];"
                   f"[{cur}][wm]overlay={int(wm['x'] * cw)}:{int(wm['y'] * ch)}:eof_action=repeat[vw]")
            cur = "vw"
            n_in += 1
        vf += f";[{cur}]subtitles=subs.ass:fontsdir=fonts,fps={fps:.3f}[vm]"
        vlast = "vm"
        if ex.overlays:
            from . import overlays as ovl
            for k, item in enumerate(ex.overlays):
                got = ovl.draw(item, cw, ch)
                if got is None:
                    continue
                img, ox, oy = got
                png = str(Path(tmp, f"ov{k}.png"))
                if not img.save(png):
                    continue
                inputs += ["-i", png]
                t0, t1 = float(item.get("a", 0.0)), float(item.get("b", dur))
                vf += (f";[{vlast}][{n_in}:v]overlay={ox}:{oy}:eof_action=repeat:"
                       f"enable='between(t,{t0:.3f},{t1:.3f})'[ov{k}]")
                vlast = f"ov{k}"
                n_in += 1
        # asetpts al final: loudnorm detrás de un concat deja las marcas de tiempo del audio amontonadas
        # (4096, 4097, 4098…) y reproductores como VLC dejan mudos los primeros ~2 s hasta resincronizar
        vf += (f";[{'acut' if tm is not None else '0:a'}]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,"
               "aformat=channel_layouts=stereo,asetpts=N/SR/TB[am0]")
        acur = "am0"
        if ex.beeps:   # groserías: se silencian y suena el pitido
            pre, mix = _amix_beeps(ex.beeps, dur)
            vf += ";" + pre + ";" + mix
            acur = "am1"
        if ex.narr:     # mientras habla tu narrador, el clip baja
            cond = "+".join(f"between(t,{t:.3f},{t + d:.3f})" for t, _, d, _ in ex.narr)
            vf += f";[{acur}]volume='if({cond},{NARR_DUCK},1)':eval=frame[amd]"
            labels = []
            for k, (t, w, d, _) in enumerate(ex.narr):
                inputs += ["-i", str(w)]
                ms = int(max(0.0, t) * 1000)
                vf += (f";[{n_in}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                       f"volume={_narr_gain(str(w)):.3f},alimiter=limit=0.89:level=false:latency=true,adelay={ms}|{ms}[nr{k}]")
                labels.append(f"[nr{k}]")
                n_in += 1
            vf += f";[amd]{''.join(labels)}amix=inputs={1 + len(labels)}:duration=first:normalize=0[amn]"
            acur = "amn"
        if ex.sfx:
            labels = []
            for k, it in enumerate(ex.sfx):
                t, path, vol = it[:3]
                if len(it) >= 5 and it[4]:      # un sonido dentro de un archivo con varios (recopilación)
                    inputs += ["-ss", f"{float(it[3]):.3f}", "-t", f"{float(it[4]):.3f}"]
                inputs += ["-i", str(path)]
                ms = int(max(0.0, t) * 1000)
                vf += (f";[{n_in}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                       f"adelay={ms}|{ms},volume={vol:.2f}[sx{k}]")
                labels.append(f"[sx{k}]")
                n_in += 1
            vf += f";[{acur}]{''.join(labels)}amix=inputs={1 + len(labels)}:duration=first:normalize=0[am2]"
            acur = "am2"
        total = dur
        if outro and Path(outro).exists():
            total += _dur(outro)
            # tu tarjeta de cierre, pegada al final en la misma pasada (sin perder calidad)
            inputs += ["-i", outro]
            vf += (f";[{n_in}:v]scale={cw}:{ch}:force_original_aspect_ratio=decrease,pad={cw}:{ch}:(ow-iw)/2:(oh-ih)/2,"
                   f"fps={fps:.3f},setsar=1[vo];[{n_in}:a]aresample=48000,aformat=channel_layouts=stereo[ao];"
                   f"[{vlast}][{acur}][vo][ao]concat=n=2:v=1:a=1[v][aout]")
            n_in += 1
        else:
            vf += f";[{vlast}]null[v];[{acur}]anull[aout]"
        vout = "[v]"
        if ex.out_size and tuple(ex.out_size) != (cw, ch):
            # los formatos con cámara se arman en 9:16 y al final se pasan a tu resolución (sin deformar ni cortar)
            ow, oh = ex.out_size
            vf += (f";[v]scale={ow}:{oh}:force_original_aspect_ratio=decrease:flags=lanczos,"
                   f"pad={ow}:{oh}:(ow-iw)/2:(oh-ih)/2,setsar=1[vfin]")
            vout = "[vfin]"
        enc = (["-c:v", "h264_nvenc", "-preset", perf("nvenc_preset"), "-rc", "vbr", "-cq", "21", "-b:v", "0", "-maxrate", "16M"]
               if nvenc_works() else ["-c:v", "h264_amf", "-quality", "quality", "-rc", "cqp", "-qp_i", "20", "-qp_p", "22"]
               if amf_works() else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"])
        threads = perf("threads")
        thr = ["-threads", str(threads), "-filter_complex_threads", str(max(1, threads // 2))] if threads else []
        out = [*enc, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
               str(Path(out_path).resolve())]
        hw = hw_decode_args()
        try:
            # la tarjeta gráfica decodifica el vídeo original (AV1 1440p: ~4x más rápido que con la CPU)
            run_ffmpeg([*thr, *hw, *inputs, "-filter_complex", vf, "-map", vout, "-map", "[aout]", *out],
                       cwd=tmp, progress=progress, total=total, timeout=1800)
        except RuntimeError:
            if not hw:
                raise
            run_ffmpeg([*thr, *inputs, "-filter_complex", vf, "-map", vout, "-map", "[aout]", *out],
                       cwd=tmp, progress=progress, total=total, timeout=3600)
    return lay


def _dur(path: str) -> float:
    try:
        from .media import probe
        return probe(path).duration
    except Exception:
        return 0.0


def thumbnail(clip_path: str, at: float, out_jpg: str) -> None:
    run_ffmpeg(["-ss", f"{max(0, at):.2f}", "-i", clip_path, "-frames:v", "1", "-vf", "scale=270:-2", "-q:v", "4", out_jpg])

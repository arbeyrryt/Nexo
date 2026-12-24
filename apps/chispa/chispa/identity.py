"""Identidad visual aprendida de tus clips: subtítulos (posición, tamaño, colores, palabra a palabra),
título al inicio y tarjeta de cierre (outro)."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from .config import cache_dir, profiles_dir
from .media import file_key, grab_gray, run_ffmpeg

ANALYSIS_W = 360


def _caption_blobs(img_bgr: np.ndarray) -> list[dict]:
    """Busca 'texto de subtítulo': relleno brillante/saturado rodeado de contorno oscuro."""
    import cv2

    H, W = img_bgr.shape[:2]
    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    dark = (v < 70).astype(np.uint8)
    fill = (((v > 160) & (s > 90)) | ((v > 210) & (s < 40))).astype(np.uint8)
    near_dark = cv2.dilate(dark, np.ones((3, 3), np.uint8), iterations=3)
    cand = fill & near_dark
    # El relleno de una letra toca el contorno por todos lados: conservamos el relleno cercano a contorno
    cand = cv2.morphologyEx(cand, cv2.MORPH_CLOSE, np.ones((3, 7), np.uint8))
    n, lab, stats, cent = cv2.connectedComponentsWithStats(cand, 8)
    out = []
    for i in range(1, n):
        x, y, w, hh, area = stats[i]
        if not (0.022 * H <= hh <= 0.12 * H and 0.06 * W <= w <= 0.95 * W and w > hh * 0.9):
            continue
        dens = area / (w * hh)
        if not 0.25 <= dens <= 0.85:
            continue
        mask = lab[y:y + hh, x:x + w] == i
        px = hsv[y:y + hh, x:x + w][mask]
        fillpx = px[px[:, 2] > 150]
        if len(fillpx) < 10:
            continue
        sat_med, val_med = float(np.median(fillpx[:, 1])), float(np.median(fillpx[:, 2]))
        hue = fillpx[:, 0].astype(np.float32)
        # Letras de subtítulo = color puro y liso (o blanco puro). Las texturas del juego no lo son.
        pure_color = sat_med > 140 and np.percentile(hue, 90) - np.percentile(hue, 10) < 14
        pure_white = sat_med < 40 and val_med > 215
        if not (pure_color or pure_white) or np.std(fillpx[:, 2]) > 32:
            continue
        out.append({"cy": (y + hh / 2) / H, "h": hh / H, "w": w / W, "cx": (x + w / 2) / W,
                    "hue": float(np.median(px[:, 0])), "sat": float(np.median(px[:, 1])), "val": float(np.median(px[:, 2])),
                    "area": int(area)})
    return out


def analyze_clip(path: str) -> dict:
    """Extrae blobs de texto de los fotogramas clave del clip (rápido) + primeros instantes."""
    cache = cache_dir() / f"{file_key(path)}.ident6.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    import av

    def small(fr):
        return fr.to_ndarray(width=ANALYSIS_W, height=int(ANALYSIS_W * fr.height / max(1, fr.width)) // 2 * 2,
                             format="bgr24")

    # 1) rápido: solo fotogramas clave
    samples = []
    with av.open(path) as c:
        dur = (c.duration or 0) / 1_000_000
        vs = c.streams.video[0]
        vs.codec_context.skip_frame = "NONKEY"
        vs.thread_type = "AUTO"
        for fr in c.decode(vs):
            samples.append((float(fr.time or 0), small(fr)))
            if len(samples) >= 80:
                break
    # 2) si el clip tiene muy pocos fotogramas clave (típico de CapCut), lo recorremos
    #    entero saltando los no-referencia y tomamos una muestra cada 1,5 s
    if len(samples) < 4 and dur > 10:
        import time as _time

        samples = []
        t_lim = _time.time() + 20   # nunca más de 20 s por clip
        with av.open(path) as c:
            vs = c.streams.video[0]
            vs.codec_context.skip_frame = "NONREF"
            vs.thread_type = "AUTO"
            next_t = 0.5
            for fr in c.decode(vs):
                t = float(fr.time or 0)
                if t >= next_t:
                    samples.append((t, small(fr)))
                    next_t = t + 1.5
                    if len(samples) >= 80 or _time.time() > t_lim:
                        break
    blobs, early = [], []
    n = 0
    for t, img in samples:
        if (img.max(axis=2) < 35).mean() > 0.6:   # fotograma casi negro (cierre/transición): no cuenta
            continue
        n += 1
        for b in _caption_blobs(img):
            b["t"] = t
            blobs.append(b)
    with av.open(path) as c:  # primeros 1,5 s fotograma a fotograma (aquí suele ir el título)
        vs = c.streams.video[0]
        k = 0
        for fr in c.decode(vs):
            if (fr.time or 0) > 1.5:
                break
            k += 1
            if k % 8:
                continue
            img = fr.to_ndarray(width=ANALYSIS_W, height=int(ANALYSIS_W * fr.height / max(1, fr.width)) // 2 * 2,
                                format="bgr24")
            early += _caption_blobs(img)
    res = {"blobs": blobs, "early": early, "dur": dur, "n_frames": n}
    cache.write_text(json.dumps(res), encoding="utf-8")
    return res


def _hex_from_hsv(h: float, s: float, v: float) -> str:
    import cv2

    bgr = cv2.cvtColor(np.uint8([[[h, s, v]]]), cv2.COLOR_HSV2BGR)[0, 0]
    return "#{:02X}{:02X}{:02X}".format(int(bgr[2]), int(bgr[1]), int(bgr[0]))


def _dynamic_blobs(a: dict) -> list[dict]:
    """Quita lo que no cambia entre fotogramas (marca de agua, logos, HUD): los subtítulos cambian."""
    dur = a.get("dur") or 0
    # fuera los últimos segundos: ahí suele ir la tarjeta de cierre con texto fijo
    blobs = [b for b in a["blobs"] if not dur or b["t"] < dur - 4.0]
    n_frames = a.get("n_frames") or (len({b["t"] for b in blobs}) if blobs else 0)
    if n_frames < 3:
        return blobs
    out = []
    for b in blobs:
        same = sum(1 for o in blobs if abs(o["cy"] - b["cy"]) < 0.015 and abs(o["cx"] - b["cx"]) < 0.03
                   and abs(o["w"] - b["w"]) < 0.025)
        if same <= max(2, 0.4 * n_frames):
            out.append(b)
    return out


def summarize(analyses: list[dict]) -> dict:
    """Combina el análisis de muchos clips en un estilo de subtítulos."""
    vis: dict = {}
    per_clip = [[b for b in _dynamic_blobs(a) if b["cy"] > 0.12] for a in analyses]
    blobs = [b for bl in per_clip for b in bl]
    if len(blobs) < 8:
        return vis
    # cada clip vota una vez por cada franja de altura donde tiene texto cambiante
    votes = np.zeros(40)
    for bl in per_clip:
        for k in {int(min(39, b["cy"] * 40)) for b in bl}:
            votes[k] += 1
    edges = np.linspace(0, 1, 41)
    peak = int(np.argmax(np.convolve(votes, [1, 2, 1], mode="same")))
    y0, y1 = edges[max(0, peak - 1)], edges[min(40, peak + 2)]
    band = [b for b in blobs if y0 <= b["cy"] <= y1]
    clips_with = sum(1 for bl in per_clip if any(y0 <= b["cy"] <= y1 for b in bl))
    vis["sub_clip_share"] = clips_with / max(1, len(analyses))
    if clips_with < max(3, 0.08 * len(analyses)):
        return {}
    vis["sub_y"] = float(np.median([b["cy"] for b in band]))
    vis["sub_h"] = float(np.median([b["h"] for b in band]))
    vis["one_word"] = bool(np.median([b["w"] for b in band]) < 0.42)
    # colores: blanco + tonos saturados por cubetas de matiz
    whites = [b for b in band if b["sat"] < 45]
    colored = [b for b in band if b["sat"] >= 45]
    palette = []
    if len(whites) > 0.12 * len(band):
        palette.append(("#FFFFFF", len(whites)))
    if colored:
        hues = np.array([b["hue"] for b in colored])
        counts, hedges = np.histogram(hues, bins=12, range=(0, 180))
        for i in np.argsort(counts)[::-1]:
            if counts[i] < 0.12 * len(band):
                break
            sel = [b for b in colored if hedges[i] <= b["hue"] < hedges[i + 1]]
            palette.append((_hex_from_hsv(np.median([b["hue"] for b in sel]), max(170, np.median([b["sat"] for b in sel])),
                                          max(230, np.median([b["val"] for b in sel]))), counts[i]))
    palette.sort(key=lambda p: -p[1])
    vis["sub_colors"] = [p[0] for p in palette[:4]] or ["#FFFFFF"]
    # título al principio: texto en la mitad superior durante el primer segundo y medio
    # que NO esté fijo durante el resto del clip (eso sería la marca de agua)
    def early_titles(a):
        fixed = [b for b in a["blobs"] if b not in _dynamic_blobs(a)]
        return [e for e in a["early"] if 0.1 < e["cy"] < min(0.6, y0 - 0.05) and not any(
            abs(e["cy"] - f["cy"]) < 0.02 and abs(e["cx"] - f["cx"]) < 0.04 for f in fixed)]

    per_early = [early_titles(a) for a in analyses]
    early_clips = sum(1 for e in per_early if e)
    vis["title_overlay"] = bool(early_clips > 0.3 * len(analyses))
    if vis["title_overlay"]:
        vis["title_y"] = float(np.median([e["cy"] for es in per_early for e in es]))
    return vis


def _ahash(img: np.ndarray) -> np.ndarray:
    return (img > img.mean()).ravel()


def detect_outro(paths: list[str], profile_name: str, log=print, max_check: int = 40,
                 progress=None, budget: float = 240.0, cancel=None) -> dict:
    """Si muchos clips terminan con el mismo final (tarjeta 'sígueme', logo…), lo recorta y guarda.
    Tiene un presupuesto de tiempo: si se pasa, se rinde sin bloquear el entrenamiento."""
    import random
    import time

    t0 = time.time()

    def check(frac: float, msg: str):
        if cancel is not None and cancel.is_set():
            raise RuntimeError("cancelado")
        if time.time() - t0 > budget:
            raise TimeoutError("la búsqueda del cierre tardó demasiado")
        if progress:
            progress(frac, msg)

    sample = random.Random(1).sample(paths, min(max_check, len(paths)))
    ends = []
    for n, p in enumerate(sample):
        check(0.5 * n / len(sample), f"Buscando tu tarjeta de cierre… revisando finales {n + 1}/{len(sample)}")
        g = grab_gray(p, 1.0)
        if g is not None:
            ends.append((p, g))
    if len(ends) < 4:
        return {}
    hashes = [_ahash(g) for _, g in ends]
    best, members = None, []
    for i, h in enumerate(hashes):
        m = [j for j, h2 in enumerate(hashes) if np.count_nonzero(h != h2) <= 60 and
             np.abs(ends[i][1] - ends[j][1]).mean() < 18]
        if len(m) > len(members):
            best, members = i, m
    if len(members) < max(3, 0.2 * len(ends)):
        return {}
    group = [ends[j][0] for j in members[:4]]
    # ¿Cuánto dura? Para cada pareja de clips retrocedemos desde el final mientras sigan siendo iguales;
    # nos quedamos con la duración más larga en la que coinciden al menos dos clips.
    cache: dict = {}

    def g(p, off):
        k = (p, round(off, 2))
        if k not in cache:
            cache[k] = grab_gray(p, off)
        return cache[k]

    dur, owner = 1.0, group[0]
    pairs = [(i, j) for i in range(len(group)) for j in range(i + 1, len(group))]
    for pn, (i, j) in enumerate(pairs):
        if True:
            check(0.5 + 0.4 * pn / len(pairs), "Buscando tu tarjeta de cierre… midiendo cuánto dura")
            d = 1.0
            for off in np.arange(1.25, 15.0, 0.25):
                check(0.5 + 0.4 * pn / len(pairs), "Buscando tu tarjeta de cierre… midiendo cuánto dura")
                a, b = g(group[i], float(off)), g(group[j], float(off))
                if a is None or b is None or np.abs(a - b).mean() > 12:
                    break
                if a.std() < 10 and b.std() < 10:
                    break    # pantalla en negro (fundido del clip anterior): es igual en todos, pero NO es tu cierre
                d = float(off)
            if d > dur:
                dur, owner = d, group[i]
    if dur < 1.5:
        return {}
    check(0.92, "Guardando tu tarjeta de cierre…")
    out = profiles_dir() / f"{profile_name}_cierre.mp4"
    vf = "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,fps=30,setsar=1"
    try:
        run_ffmpeg(["-sseof", f"-{dur:.2f}", "-i", owner, "-vf", vf, "-af", "aresample=48000", "-ac", "2",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", str(out)], timeout=120)
    except RuntimeError:
        # clip sin pista de audio: generamos silencio para poder pegarlo luego
        run_ffmpeg(["-sseof", f"-{dur:.2f}", "-i", owner, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                    "-map", "0:v", "-map", "1:a", "-shortest", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
                    "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)], timeout=120)
    dur = trim_outro_start(str(out)) or dur
    log(f"🎬 Detecté tu cierre (aparece en {len(members)}/{len(ends)} clips, {dur:.1f}s) y lo guardé.")
    return {"outro_path": str(out), "outro_dur": dur, "outro_share": len(members) / len(ends), "outro_fixed": 2}


def trim_outro_start(path: str, max_lead: float = 6.0) -> float | None:
    """Quita del principio de la tarjeta de cierre lo que NO es tu cierre: el fundido a negro del clip anterior
    (con su voz y sus subtítulos). Corta justo en el primer fotograma en el que aparece la tarjeta.
    Devuelve la duración nueva (None si no hacía falta recortar)."""
    import av

    start = None
    try:
        with av.open(path) as c:
            vs = c.streams.video[0]
            for fr in c.decode(vs):
                t = float(fr.time or 0)
                if t > max_lead:
                    break
                g = fr.to_ndarray(width=36, height=64, format="gray").astype(np.float32)
                if g.std() >= 10:
                    start = t
                    break
            total = float(c.duration or 0) / 1e6 if c.duration else None
    except Exception:  # noqa: BLE001
        return None
    if not start or start < 0.15 or total is None or total - start < 1.0:
        return None
    tmp = path + ".tmp.mp4"
    try:
        run_ffmpeg(["-ss", f"{start:.3f}", "-i", path, "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-af", "afade=t=in:d=0.08", tmp], timeout=120)
        import os
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        return None
    return total - start



# ---------------------------------------------------------------- lienzo y logo («Mi formato»)
def _frame_at(path: str, t: float, width: int | None = None) -> np.ndarray | None:
    """Fotograma BGR en el segundo t (PyAV/dav1d). Con `width`, reducido a ese ancho."""
    try:
        import av

        with av.open(path) as c:
            vs = c.streams.video[0]
            vs.thread_type = "AUTO"
            c.seek(int(t / vs.time_base), stream=vs, backward=True)
            for fr in c.decode(vs):
                if fr.time is None or fr.time >= t - 0.02:
                    if width:
                        h = int(round(fr.height * width / fr.width / 2)) * 2
                        return fr.to_ndarray(width=width, height=h, format="bgr24")
                    return fr.to_ndarray(format="bgr24")
    except Exception:
        return None
    return None


def learn_canvas_and_logo(paths: list[str], profile_name: str, log=print, max_clips: int = 36,
                          cancel=None, skip_top: float = 0.0) -> dict:
    """Aprende de tus clips el tamaño de lienzo (p. ej. 1536x1920 = 4:5) y tu logo/marca de agua fija
    (lo que aparece idéntico en casi todos tus clips), y lo guarda como PNG con transparencia."""
    import collections

    import cv2

    from .media import probe

    sizes = collections.Counter()
    meta = []
    for p in paths[:120]:
        try:
            i = probe(p)
            if i.width and i.height and i.duration > 4:
                sizes[(i.width, i.height)] += 1
                meta.append((p, i))
        except Exception:
            pass
    if not sizes:
        return {}
    (cw, ch), _ = sizes.most_common(1)[0]
    out = {"canvas": [cw, ch]}
    same = [(p, i) for p, i in meta if (i.width, i.height) == (cw, ch)][:max_clips]
    if len(same) < 8:
        return out
    # 1) estadísticas a baja resolución: lo que NO cambia entre clips distintos es el logo
    sw = 384
    small = []
    for p, i in same:
        if cancel is not None and cancel():
            return out
        for frac in (0.25, 0.5):
            f = _frame_at(p, i.duration * frac, sw)
            if f is not None:
                small.append(f.astype(np.int16))
    if len(small) < 12:
        return out
    hh = min(f.shape[0] for f in small)
    stack = np.stack([f[:hh] for f in small])              # N x h x w x 3
    med = np.median(stack, axis=0)
    # cambio típico por píxel, en luminosidad (la compresión «mancha» el color de las letras con el del fondo)
    lum = stack @ np.array([0.114, 0.587, 0.299])
    dev = np.median(np.abs(lum - np.median(lum, axis=0)), axis=0)
    mask = ((dev < 10) & (med.max(axis=2) > 35)).astype(np.uint8)
    if skip_top:      # ahí va tu cámara: el fondo de tu cuarto no cambia, pero no es tu logo
        mask[:int(skip_top * hh)] = 0
    grp = cv2.dilate(mask, np.ones((5, 9), np.uint8))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(grp, 8)
    area = hh * sw
    best = None
    for k in range(1, n):
        x, y, w, h, a = stats[k]
        comp = (lab == k).astype(np.uint8)
        filled = int(mask[comp > 0].sum())
        if filled < area * 0.0003 or w * h > area * 0.08:
            continue
        # un logo es algo fijo RODEADO de imagen que cambia (el fondo fijo de tu cuarto en la facecam no cuenta)
        ring = cv2.dilate(comp, np.ones((15, 15), np.uint8)) & (1 - cv2.dilate(comp, np.ones((5, 5), np.uint8)))
        if ring.sum() == 0 or float(np.median(dev[ring > 0])) < 18:
            continue
        if best is None or filled > best[4]:
            best = (x, y, w, h, filled)
    if best is None:
        log("ℹ️ No veo un logo fijo en tus clips.")
        return out
    x, y, w, h, _ = best
    # ¿aparece en la mayoría de los fotogramas?
    reg = (slice(y, y + h), slice(x, x + w))
    m = mask[reg].astype(bool)
    present = [float((np.abs(f[:hh][reg] - med[reg]).max(axis=2)[m] < 30).mean()) for f in stack]
    if np.mean(np.array(present) > 0.7) < 0.6:
        log("ℹ️ Tu logo no sale en la mayoría de clips; no lo añado.")
        return out
    # 2) recorte a resolución completa con transparencia suave
    k = cw / sw
    pad = 6
    X0, Y0 = max(0, int((x - pad) * k)), max(0, int((y - pad) * k))
    X1, Y1 = min(cw, int((x + w + pad) * k)), min(ch, int((y + h + pad) * k))
    crops = []
    for p, i in same:
        if cancel is not None and cancel():
            return out
        f = _frame_at(p, i.duration * 0.25)
        if f is not None and f.shape[1] == cw:
            crops.append(f[Y0:Y1, X0:X1].astype(np.int16))
    if len(crops) < 8:
        return out
    cs = np.stack(crops)
    cmed = np.median(cs, axis=0)
    clum = cs @ np.array([0.114, 0.587, 0.299])
    cdev = np.median(np.abs(clum - np.median(clum, axis=0)), axis=0)
    alpha = np.clip((20.0 - cdev) / 10.0, 0, 1)
    small_m = cv2.resize(cv2.dilate(mask[y - min(y, pad):y + h + pad, x - min(x, pad):x + w + pad], np.ones((3, 3), np.uint8)),
                         (X1 - X0, Y1 - Y0), interpolation=cv2.INTER_LINEAR)
    alpha = alpha * np.clip(small_m.astype(np.float32) * 1.5, 0, 1)
    alpha = cv2.GaussianBlur(alpha.astype(np.float32), (3, 3), 0)
    if alpha.mean() < 0.02:
        return out
    rgba = np.dstack([np.clip(cmed, 0, 255).astype(np.uint8), (alpha * 255).astype(np.uint8)])
    png = profiles_dir() / f"{profile_name}_logo.png"
    png.write_bytes(cv2.imencode(".png", rgba)[1].tobytes())   # cv2.imwrite falla en silencio con acentos
    out["watermark"] = {"path": str(png), "x": X0 / cw, "y": Y0 / ch, "w": (X1 - X0) / cw}
    log(f"🏷️ Tu logo: {X1 - X0}x{Y1 - Y0} px, al {(X0 + X1) / 2 / cw:.0%} del ancho y {(Y0 + Y1) / 2 / ch:.0%} del alto; "
        f"sale en el {sum(np.array(present) > 0.7) / len(present):.0%} de tus clips")
    return out

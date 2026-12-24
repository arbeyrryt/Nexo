"""Tus zooms: dónde, cómo y por qué haces zoom en los clips que editas.

Al aprender, se mira el clip ENTERO fotograma a fotograma (a 15 por segundo) y entre cada dos fotogramas se calcula
cuánto se amplía la imagen entera (con puntos de la imagen que se siguen de un fotograma al siguiente):
- «golpe»: de un fotograma al siguiente la imagen salta de tamaño (el zoom de una, el corte con zoom);
- «suave»: la imagen crece (o se aleja) poco a poco durante un rato.
De cada zoom se apunta el segundo exacto, cuánto amplía, cuánto tarda en entrar, cuánto se queda y cómo sale, hacia
dónde (el punto que no se mueve), y lo que se decía justo antes y después (su contexto).

Con muchos clips se aprende: cada cuánto haces zoom, de qué tipo, cuánto, y en qué momentos (después de qué frases,
con qué sonidos). Al crear clips con «🔍 Efectos de zoom», los zooms salen así, donde los pondrías tú."""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Callable

import numpy as np

from .config import cache_dir

CACHE_V = 3
FPS = 15.0           # fotogramas por segundo que se miran
ANCHO = 320          # ancho al que se mira cada fotograma
GOLPE = 1.075        # salto de tamaño de un fotograma al siguiente que ya es un zoom de golpe
PASO_SUAVE = 1.0045  # crecimiento por fotograma que cuenta como zoom suave
MIN_SUAVE = 1.06     # un zoom suave tiene que ampliar al menos esto en total
INSTANTE = 0.65      # un golpe tuyo pasa casi entero en UN fotograma real (apuntar con el arma tarda varios)


def _dir() -> Path:
    d = cache_dir() / "zooms"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _clave(p: Path) -> str:
    import hashlib
    st = p.stat()
    return hashlib.sha1(f"{p.name.lower()}|{st.st_size}|{int(st.st_mtime)}|z{CACHE_V}".encode()).hexdigest()[:20]


def _frames(path: str):
    """(t, gris pequeño, centro del fotograma a resolución completa) del clip entero, a FPS por segundo.
    Se van decodificando en otro hilo mientras se miden los anteriores (los mismos fotogramas, en el mismo orden)."""
    import queue
    import threading

    q: "queue.Queue" = queue.Queue(maxsize=24)
    stop = threading.Event()
    END = object()

    def put(item) -> bool:
        while not stop.is_set():
            try:
                q.put(item, timeout=0.2)
                return True
            except queue.Full:
                continue
        return False

    def produce():
        try:
            for item in _frames_seq(path):
                if not put(item):
                    return
            put(END)
        except BaseException as e:  # noqa: BLE001
            put(e)

    th = threading.Thread(target=produce, name="zoom-dec", daemon=True)
    th.start()
    try:
        while True:
            item = q.get()
            if item is END:
                return
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        stop.set()
        th.join(timeout=5)


def _frames_seq(path: str):
    import av
    import cv2
    with av.open(path) as c:
        vs = c.streams.video[0]
        vs.thread_type = "AUTO"
        h = None
        next_t = 0.0
        for fr in c.decode(vs):
            t = float(fr.time or 0.0)
            if t + 1e-6 < next_t:
                continue
            next_t = t + 1.0 / FPS
            g = fr.to_ndarray(format="gray")
            if h is None:
                h = int(ANCHO * g.shape[0] / max(1, g.shape[1])) // 2 * 2
            n = min(CROP, g.shape[0], g.shape[1]) // 2 * 2
            y0, x0 = (g.shape[0] - n) // 2, (g.shape[1] - n) // 2
            yield t, cv2.resize(g, (ANCHO, h), interpolation=cv2.INTER_AREA), g[y0:y0 + n, x0:x0 + n].copy()


CROP = 768


def _perfil(c: np.ndarray) -> np.ndarray:
    """Cuánto detalle fino tiene la imagen, por frecuencias (log)."""
    c = c.astype(np.float32)
    c = (c - c.mean()) * np.outer(np.hanning(c.shape[0]), np.hanning(c.shape[1])).astype(np.float32)
    P = np.abs(np.fft.rfft2(c)) ** 2
    fy = np.fft.fftfreq(c.shape[0])[:, None]
    fx = np.fft.rfftfreq(c.shape[1])[None, :]
    bins = np.clip((np.hypot(fy, fx) / 0.5 * 200).astype(int), 0, 200)
    pr = np.bincount(bins.ravel(), P.ravel(), 201) / np.maximum(1, np.bincount(bins.ravel(), None, 201))
    return np.log10(pr[:200] + 1e-9)


def _ampliado(pa: np.ndarray, pb: np.ndarray) -> float:
    """Cuánto se amplió b respecto de a con PÍXELES (zoom de edición): un zoom de edición estira la imagen y su
    detalle fino se corre hacia frecuencias más bajas en la misma proporción; el zoom del juego (apuntar, prismáticos)
    se dibuja nítido y no lo hace. Devuelve la ampliación que mejor explica el detalle de b (1.0 = nada)."""
    r = (np.arange(200) + 0.5) / 200
    best = (9e9, 1.0)
    for s in np.arange(1.0, 2.2, 0.02):
        m = (r > 0.05) & (r * s < 0.95)
        rr = r[m]
        x, y = np.interp(rr * s, r, pa), np.interp(rr, r, pb)
        k = np.median(y - x)
        best = min(best, (float(np.mean(np.abs(y - x - k))), float(s)))
    return best[1]


def _puntos(img: np.ndarray, orb):
    return orb.detectAndCompute(img, None)


def _medir(a: np.ndarray, b: np.ndarray, orb, bf, fa=None, fb=None):
    """Cuánto cambia de tamaño la imagen de a → b: dict(s escala, rot giro en grados, cx/cy hacia dónde amplía,
    puro: si es una ampliación limpia de la imagen entera, como un zoom de edición). None = no se puede medir (corte de
    escena, imagen sin detalle). `fa`/`fb` = los puntos de a/b si ya se calcularon (son los mismos)."""
    import cv2
    k1, d1 = fa if fa is not None else orb.detectAndCompute(a, None)
    k2, d2 = fb if fb is not None else orb.detectAndCompute(b, None)
    if d1 is None or d2 is None or len(k1) < 25 or len(k2) < 25:
        return None
    m = bf.match(d1, d2)
    if len(m) < 25:
        return None
    p1 = np.float32([k1[x.queryIdx].pt for x in m])
    p2 = np.float32([k2[x.trainIdx].pt for x in m])
    mov = np.linalg.norm(p2 - p1, axis=1) > 0.6
    quieto = {"s": 1.0, "rot": 0.0, "cx": 0.5, "cy": 0.5, "puro": True}
    if mov.mean() < 0.3:                 # casi todo quieto
        return quieto
    q1, q2 = p1[mov], p2[mov]            # sin los rótulos fijos (tu logo, los subtítulos): solo la imagen que cambia
    if len(q1) < 25:
        return quieto
    fits = []
    for thr in (1.2, 3.0):
        M, inl = cv2.estimateAffinePartial2D(q1, q2, method=cv2.RANSAC, ransacReprojThreshold=thr, maxIters=800,
                                             confidence=0.99)
        if M is None or inl is None:
            return None
        fits.append((M, inl.ravel().astype(bool)))
    M, inl = fits[1]
    s = float(np.hypot(M[0, 0], M[1, 0]))
    s_fino = float(np.hypot(fits[0][0][0, 0], fits[0][0][1, 0]))
    rot = max(abs(float(np.degrees(np.arctan2(F[1, 0], F[0, 0])))) for F, _ in fits)
    n_in = int(inl.sum())
    ratio = n_in / len(q1)
    if ratio < 0.2 or n_in < 15:
        return None                      # casi nada encaja: cambio de escena (un corte)
    q = q1[inl]
    hh, ww = a.shape[:2]
    spread = min(q[:, 0].std() / ww, q[:, 1].std() / hh) if len(q) > 3 else 0.0
    # un zoom de edición amplía la imagen ENTERA por igual: sin girar, con los mismos números aunque se mida fino o
    # grueso, con puntos por toda la imagen. La cámara del juego gira y tiene paralaje (cerca y lejos se mueven distinto)
    puro = (rot < 0.35 and abs(s - s_fino) < max(0.006, 0.15 * abs(s - 1)) and ratio >= 0.45 and spread >= 0.07
            and n_in >= 20)
    cx = cy = 0.5
    if abs(s - 1) > 0.01:                # el punto que no se mueve (hacia donde se amplía): x = (I - sR)^-1 · t
        try:
            fx = np.linalg.solve(np.eye(2) - M[:, :2], M[:, 2])
            cx, cy = float(np.clip(fx[0] / ww, 0, 1)), float(np.clip(fx[1] / hh, 0, 1))
        except np.linalg.LinAlgError:
            pass
    return {"s": s, "rot": rot, "cx": cx, "cy": cy, "puro": puro}


def _crop(g: np.ndarray) -> np.ndarray:
    n = min(CROP, g.shape[0], g.shape[1]) // 2 * 2
    y0, x0 = (g.shape[0] - n) // 2, (g.shape[1] - n) // 2
    return g[y0:y0 + n, x0:x0 + n].copy()


def _ventana(fr):
    import cv2
    g = fr.to_ndarray(format="gray")
    h = int(ANCHO * g.shape[0] / max(1, g.shape[1])) // 2 * 2
    return float(fr.time or 0.0), cv2.resize(g, (ANCHO, h), interpolation=cv2.INTER_AREA), g


def _confirmar_golpe(path: str, t: float, orb, bf) -> dict | None:
    """Mira fotograma a fotograma REAL (sin saltarse ninguno) alrededor de `t`. Un zoom de golpe tuyo es un salto de
    tamaño de un fotograma al siguiente, limpio (sin girar) y con los píxeles ampliados; el arma subiendo a la mira,
    los prismáticos o el cambio de cámara del juego tardan varios fotogramas o se dibujan nítidos.
    Devuelve el golpe confirmado (con su segundo exacto) o None."""
    import av
    frames = []
    with av.open(path) as c:
        vs = c.streams.video[0]
        vs.thread_type = "AUTO"
        t0 = max(0.0, t - 0.2)
        c.seek(int(t0 / vs.time_base), stream=vs, backward=True, any_frame=False)
        for fr in c.decode(vs):
            ft = float(fr.time or 0.0)
            if ft < t0:
                continue
            if ft > t + 0.25:
                break
            frames.append(_ventana(fr))
    return _golpe_de(frames, orb, bf)


def _golpe_de(frames: list, orb, bf) -> dict | None:
    """Lo de `_confirmar_golpe` con los fotogramas ya sacados."""
    if len(frames) < 3:
        return None
    steps = []
    feats = [_puntos(f[1], orb) for f in frames]
    for i, ((ta, a, ga), (tb, b, gb)) in enumerate(zip(frames, frames[1:])):
        r = _medir(a, b, orb, bf, feats[i], feats[i + 1])
        steps.append((tb, r, ga, gb))
    # (los pasos que giran mucho no son medidas de tamaño fiables: la cámara del juego)
    logs = [float(np.log(r["s"])) if r and r["rot"] < 3.0 else 0.0 for _, r, _, _ in steps]
    k = int(np.argmax(np.abs(logs)))
    tb, r, ga, gb = steps[k]
    if r is None or r["rot"] >= 2.0 or not (r["s"] >= GOLPE or r["s"] <= 1 / GOLPE):
        return None
    d = 1 if r["s"] > 1 else -1
    # cuánto del salto (en esa dirección) pasa en ESE fotograma: tu golpe ≈ todo; apuntar con el arma, unos pocos
    # fotogramas seguidos. Lo que se acerca y se aleja la cámara del juego alrededor no cuenta en contra.
    window = [abs(v) for (tt, _, _, _), v in zip(steps, logs) if v * d > 0 and abs(tt - tb) <= 0.17]
    if abs(logs[k]) / max(1e-6, sum(window)) < INSTANTE:
        return None                      # tardó varios fotogramas: es del juego
    amount = (r["s"] - 1) if d > 0 else (1 / r["s"] - 1)
    if not _es_de_edicion(_crop(ga), _crop(gb), amount, d):
        return None                      # se dibujó nítido: zoom del juego
    return {"t": round(tb, 3), "kind": "golpe", "dir": d, "amount": round(amount, 3), "attack": 0.0,
            "cx": round(r["cx"], 3), "cy": round(r["cy"], 3)}


def _espectro(c0: np.ndarray, c1: np.ndarray, d: int) -> float:
    try:
        pa, pb = _perfil(c0), _perfil(c1)
        return _ampliado(pa, pb) if d > 0 else _ampliado(pb, pa)
    except Exception:  # noqa: BLE001
        return 1.0


def _es_de_edicion(c0: np.ndarray, c1: np.ndarray, amount: float, d: int) -> bool:
    """¿El zoom (geométrico, `amount`) entre estos dos fotogramas lo hiciste editando (píxeles ampliados)?"""
    try:
        pa, pb = _perfil(c0), _perfil(c1)
        s = _ampliado(pa, pb) if d > 0 else _ampliado(pb, pa)
    except Exception:  # noqa: BLE001
        return False
    return s - 1 >= max(0.035, 0.5 * amount)


def analizar(path: str, cancel=None) -> dict:
    """Los zooms que HICISTE editando en un clip: {"dur", "events": [{"t", "kind" golpe|suave, "dir" +1 acerca /
    -1 aleja, "amount", "attack", "hold", "release", "out", "cx", "cy"}], "cuts": [t], "juego": zooms del juego
    (apuntar…) que se descartaron}. Se mira el clip entero. Se guarda en caché."""
    import cv2
    p = Path(path)
    cp = _dir() / f"{_clave(p)}.json"
    if cp.exists():
        try:
            return json.loads(cp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    cv2.setNumThreads(2)
    orb = cv2.ORB_create(nfeatures=500, fastThreshold=12)
    orb2 = cv2.ORB_create(nfeatures=500, fastThreshold=12)
    bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
    events, cuts, cands = [], [], []
    descartes = 0
    run = None            # zoom suave en marcha
    prev = None
    t_last = 0.0

    def cerrar(run):
        nonlocal descartes
        amount = (run["tot"] - 1) if run["d"] > 0 else (1 / run["tot"] - 1)
        if run["n"] < 6 or amount < MIN_SUAVE - 1:
            return               # muy corto (apuntar con el arma) o muy poco
        puros = len(run["cx"]) / max(1, run["n"])
        esp = _espectro(run["c0"], run["c_last"], run["d"])
        # tu zoom suave amplía los píxeles (el detalle fino se corre en la misma proporción) y, aunque la cámara
        # se mueva debajo, muchos pasos son una ampliación limpia; la cámara del juego avanzando no hace eso
        firme = len(run["cx"]) >= 3 and np.std(run["cx"]) < 0.15 and np.std(run["cy"]) < 0.15
        if esp - 1 < max(0.06, 0.7 * amount) or puros < 0.5 or not firme:
            descartes += 1
            return
        events.append({"t": round(run["t0"], 3), "kind": "suave", "dir": run["d"], "amount": round(amount, 3),
                       "attack": round(run["n"] / FPS, 3),
                       "cx": round(float(np.median(run["cx"])), 3) if run["cx"] else 0.5,
                       "cy": round(float(np.median(run["cy"])), 3) if run["cy"] else 0.5,
                       "esp": round(esp, 3), "puros": round(puros, 2)})

    prev_f = None
    for n, (t, g, crop) in enumerate(_frames(path)):
        if cancel is not None and n % 60 == 0 and cancel.is_set():
            raise RuntimeError("Cancelado")
        cur_f = _puntos(g, orb)
        if prev is not None:
            r = _medir(prev[1], g, orb, bf, prev_f, cur_f)
            s = r["s"] if r else None
            sigue = (r is not None and r["rot"] < 3.0 and 1 / GOLPE < s < GOLPE
                     and (s >= 1.0015 if (run and run["d"] > 0) else s <= 1 / 1.0015))
            if run is not None and not sigue:
                cerrar(run)
                run = None
            if r is None:
                cuts.append(round(t, 3))
            elif (s >= 1.06 or s <= 1 / 1.06) and r["rot"] < 2.0:
                cands.append(prev[0] + 0.5 / FPS)  # posible golpe: se confirma luego fotograma a fotograma
            elif run is not None:
                run["tot"] *= s; run["n"] += 1
                if r["puro"]:          # el centro, solo de los pasos limpios (con la cámara moviéndose no vale)
                    run["cx"].append(r["cx"]); run["cy"].append(r["cy"])
                run["c_last"] = crop
            elif r["rot"] < 3.0 and (s >= PASO_SUAVE or s <= 1 / PASO_SUAVE):
                run = {"d": 1 if s > 1 else -1, "t0": prev[0], "c0": prev[2], "tot": s, "n": 1,
                       "cx": [r["cx"]] if r["puro"] else [], "cy": [r["cy"]] if r["puro"] else [], "c_last": crop}
        prev = (t, g, crop)
        prev_f = cur_f
        t_last = t
    if run is not None:
        cerrar(run)
    junt = []
    for tc in cands:          # varios pasos seguidos del mismo salto: se mira una vez
        if not junt or tc - junt[-1] > 0.3:
            junt.append(tc)

    def uno(tc, frames=None) -> None:
        nonlocal descartes
        if any(abs(e["t"] - tc) < 0.12 for e in events if e["kind"] == "golpe"):
            return
        try:
            e = _golpe_de(frames, orb2, bf) if frames is not None else _confirmar_golpe(path, tc, orb2, bf)
        except Exception:  # noqa: BLE001
            e = None
        if e:
            events.append(e)
        else:
            descartes += 1

    hechos = 0
    if len(junt) >= PASADA_MIN:
        # muchos posibles golpes: en vez de saltar a cada uno (y decodificar cada vez desde el fotograma clave
        # anterior), UNA pasada por el clip junta los fotogramas de todos (los mismos, en el mismo orden)
        hechos = _pasada_golpes(path, junt, uno, cancel)
    for tc in junt[hechos:]:
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Cancelado")
        uno(tc)
    events.sort(key=lambda e: e["t"])
    # cuánto se queda cada zoom de entrada: hasta que sale (un zoom de alejar o un corte) o hasta el final
    for k, e in enumerate(events):
        if e["dir"] < 0:
            continue
        start_out = e["t"] + e.get("attack", 0.0)
        out = next((x for x in events[k + 1:] if x["dir"] < 0), None)
        cut = next((c for c in cuts if c > start_out + 0.05), None)
        end = min([v for v in (out["t"] if out else None, cut, t_last) if v is not None])
        e["hold"] = round(max(0.0, end - start_out), 3)
        e["release"] = round(out["attack"], 3) if out and abs(out["t"] - end) < 0.01 and out["kind"] == "suave" else 0.0
        e["out"] = "alejar" if out and abs(out["t"] - end) < 0.01 else ("corte" if cut and cut == end else "final")
    cl = []
    for c in cuts:
        if not cl or c - cl[-1] > 0.3:
            cl.append(c)
    res = {"dur": round(t_last, 3), "events": events, "cuts": cl, "juego": descartes, "v": CACHE_V}
    try:
        cp.write_text(json.dumps(res), encoding="utf-8")
    except OSError:
        pass
    return res


PASADA_MIN = 6        # con tantos posibles golpes o más, se juntan en una sola pasada por el clip


def _pasada_golpes(path: str, junt: list[float], uno, cancel) -> int:
    """Recorre el clip una vez y, en orden, pasa a `uno(tc, fotogramas)` los de [tc-0.2, tc+0.25] de cada candidato.
    Devuelve cuántos candidatos se miraron (si algo falla a mitad, el resto se mira saltando, como siempre)."""
    import av

    wins = [(max(0.0, tc - 0.2), tc + 0.25, tc) for tc in junt]
    bufs: dict[int, list] = {}
    k = 0                 # el primer candidato que falta por mirar
    entero = False        # se llegó al final del clip sin fallos
    try:
        with av.open(path) as c:
            vs = c.streams.video[0]
            vs.thread_type = "AUTO"
            for n, fr in enumerate(c.decode(vs)):
                if cancel is not None and n % 240 == 0 and cancel.is_set():
                    raise RuntimeError("Cancelado")
                ft = float(fr.time or 0.0)
                while k < len(wins) and ft > wins[k][1]:      # ventana completa: se mira ya (y se libera)
                    uno(wins[k][2], bufs.pop(k, []))
                    k += 1
                if k >= len(wins):
                    break
                item = None
                j = k
                while j < len(wins) and wins[j][0] <= ft:
                    if ft <= wins[j][1]:
                        if item is None:
                            item = _ventana(fr)
                        bufs.setdefault(j, []).append(item)
                    j += 1
            else:
                entero = True
            if k >= len(wins):
                entero = True
    except RuntimeError as e:
        if str(e) == "Cancelado":
            raise
    except Exception:  # noqa: BLE001
        pass
    if entero:
        while k < len(wins):        # el clip acabó: las ventanas que llegan hasta el final
            uno(wins[k][2], bufs.pop(k, []))
            k += 1
    return k

def ya_analizado(path: str) -> bool:
    try:
        return (_dir() / f"{_clave(Path(path))}.json").exists()
    except OSError:
        return False


# ------------------------------------------------------------------ aprender
def learn(clips: list[str], settings, progress: Callable[[float, str], None] | None = None,
          log: Callable[[str], None] = print, cancel=None, words_of=None, sfx_hits=None) -> dict:
    """Mira tus clips y aprende tus zooms. `words_of(clip)` → [(inicio, fin, palabra)] (lo que se dice);
    `sfx_hits(clip)` → [segundos] en que suena uno de tus efectos (para saber si los juntas)."""
    from .sonidos import _clip_words
    words_of = words_of or (lambda c: _clip_words(c, settings))
    uses, per_clip, secs = [], [], 0.0
    for n, clip in enumerate(clips):
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Cancelado")
        if progress:
            progress(n / max(1, len(clips)), f"Mirando tus zooms {n + 1}/{len(clips)}: {Path(clip).name[:60]}")
        try:
            r = analizar(clip, cancel)
        except RuntimeError:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ zooms {Path(clip).name}: {e}")
            continue
        dur = max(1.0, r["dur"])
        secs += dur
        ins = [e for e in r["events"] if e["dir"] > 0]
        per_clip.append(len(ins))
        if not ins:
            continue
        words = words_of(clip) or []
        hits = sfx_hits(clip) if sfx_hits else []
        for e in ins:
            t = e["t"]
            before = " ".join(w for s, e2, w in words if t - 4.0 <= e2 <= t + 0.15)[-150:]
            after = " ".join(w for s, e2, w in words if t < s <= t + 2.0)[:70]
            ends = [e2 for s, e2, w in words if e2 <= t + 0.15]
            dw = round(t - ends[-1], 3) if ends and t - ends[-1] < 3.0 else None
            during = any(s <= t <= e2 for s, e2, w in words)
            uses.append({"t": round(t, 3), "pos": round(t / dur, 3), "kind": e["kind"], "amount": e["amount"],
                         "attack": e.get("attack", 0.0), "hold": e.get("hold", 0.0), "release": e.get("release", 0.0),
                         "out": e.get("out", "final"), "cx": e["cx"], "cy": e["cy"], "before": before, "after": after,
                         "dw": dw, "habla": during, "sfx": any(abs(h - t) <= 0.12 for h in hits),
                         "cut": any(abs(c - t) <= 0.1 for c in r["cuts"]), "clip": Path(clip).stem[:80],
                         "mtime": Path(clip).stat().st_mtime})
    if progress:
        progress(1.0, "Zooms aprendidos")
    with_z = sum(1 for k in per_clip if k)
    out = {"n_clips": len(per_clip), "share": with_z / max(1, len(per_clip)),
           "rate": len(uses) * 60 / max(1.0, secs),
           "rate_used": len(uses) * 60 / max(1.0, secs * with_z / max(1, len(per_clip))), "kinds": {}}
    for kind in ("golpe", "suave"):
        u = [x for x in uses if x["kind"] == kind]
        if not u:
            continue
        med = lambda k: float(np.median([x[k] for x in u]))       # noqa: E731
        out["kinds"][kind] = {"n": len(u), "amount": med("amount"), "attack": med("attack"),
                              "hold": float(np.median([min(4.0, x["hold"]) for x in u])), "release": med("release"),
                              "cx": med("cx"), "cy": med("cy"),
                              "out": Counter(x["out"] for x in u).most_common(1)[0][0],
                              "dw": float(np.median([x["dw"] for x in u if x["dw"] is not None]))
                              if any(x["dw"] is not None for x in u) else 0.15,
                              "sfx": sum(x["sfx"] for x in u) / len(u), "habla": sum(x["habla"] for x in u) / len(u)}
    uses.sort(key=lambda u: -u["mtime"])
    out["uses"] = uses[:600]
    for line in describe(out):
        log(line)
    return out


def describe(z: dict | None) -> list[str]:
    if not z:
        return []
    if not z.get("kinds"):
        return [f"🔍 Zooms: en tus {z.get('n_clips', 0)} clips no haces zoom (así que Chispa tampoco lo hará)."]
    parts = []
    for kind, k in z["kinds"].items():
        name = "de golpe" if kind == "golpe" else "suaves"
        parts.append(f"{k['n']} {name} (amplías ~{k['amount']:.0%}"
                     + (f", entran en {k['attack']:.1f}s" if kind == "suave" else "")
                     + f", se quedan ~{k['hold']:.1f}s"
                     + (f", el {k['sfx']:.0%} con un efecto de sonido" if k.get("sfx") else "") + ")")
    return [f"🔍 Tus zooms: en el {z['share']:.0%} de tus clips haces zoom (~{z['rate_used']:.1f} por minuto cuando lo "
            f"haces): " + "; ".join(parts)]


# ------------------------------------------------------------------ usar (en un clip nuevo)
def spec(z: dict, kind: str) -> dict:
    """Cómo es un zoom tuyo de ese tipo (para el render)."""
    k = (z.get("kinds") or {}).get(kind) or next(iter((z.get("kinds") or {}).values()), None) or {}
    hold = float(k.get("hold", 0.7))
    return {"kind": kind, "amount": float(np.clip(k.get("amount", 0.13), 0.03, 0.6)),
            "attack": float(np.clip(k.get("attack", 0.0), 0.0, 2.5)) if kind == "suave" else 0.0,
            "hold": float(np.clip(hold, 0.15, 6.0)),
            "release": float(np.clip(k.get("release", 0.0), 0.0, 1.5)),
            "cx": float(np.clip(k.get("cx", 0.5), 0.2, 0.8)), "cy": float(np.clip(k.get("cy", 0.5), 0.2, 0.8)),
            "out": str(k.get("out", "final"))}


def examples_text(z: dict, n: int = 14) -> str:
    ex = [u for u in z.get("uses", []) if u["before"]][:n]
    if not ex:
        return ""
    return ("Ejemplos REALES de dónde hace zoom el creador (lo que se decía justo antes → tipo de zoom):\n"
            + "\n".join(f"- «{u['before'][-100:]}» → zoom {u['kind']}" + (" con efecto de sonido" if u["sfx"] else "")
                        for u in ex))


def place_llm(llm_model, lines: list[tuple[float, str]], dur: float, z: dict, about: str = "",
              sfx_times: list[float] | None = None) -> list[dict]:
    """La IA elige en qué segundos del clip harías zoom (y de qué tipo), con tus ejemplos delante."""
    from . import llm as L
    kinds = list((z.get("kinds") or {}).keys())
    if not kinds:
        return []
    most = max(1, int(round(z.get("rate_used", 2.0) * dur / 60 + 0.5)))
    listing = "\n".join(f"[{t:.1f}] {x}" for t, x in lines)
    tipos = " o ".join(f"«{k}»" for k in kinds)
    extra = (f"\nYa hay efectos de sonido en: {', '.join(f'{t:.1f}s' for t in sfx_times)}." if sfx_times else "")
    prompt = (f"Este es un clip de {dur:.0f} s{(' («' + about + '»)') if about else ''}. Lo que se dice, con su segundo "
              f"dentro del clip:\n\n{listing}{extra}\n\n"
              f"Elige dónde haría ZOOM el creador en este clip: como mucho {most}, en el instante que remarca (el remate, "
              f"la reacción, el fallo, el susto), tipo {tipos}. Si este clip no lo necesita, lista vacía.\n"
              'Responde solo JSON: {"z": [{"t": 12.5, "k": "golpe", "p": "por qué (máx. 6 palabras)"}]}')
    system = (L.SYSTEM_EDITOR + "\n\n" + "\n".join(describe(z)) + "\n" + examples_text(z))
    try:
        data = json.loads(llm_model.chat(system, prompt, max_tokens=220, temperature=0.3, json_mode=True))
    except Exception:  # noqa: BLE001
        return []
    out = []
    for e in (data.get("z") or []) if isinstance(data, dict) else []:
        try:
            t = float(e.get("t"))
        except (TypeError, ValueError):
            continue
        k = str(e.get("k", "")).strip().lower()
        k = k if k in kinds else kinds[0]
        if not (0.3 <= t <= dur - 0.4) or any(abs(t - o["t"]) < 1.5 for o in out):
            continue
        out.append({"t": round(t, 3), "kind": k, "why": str(e.get("p", ""))[:60]})
        if len(out) >= most:
            break
    return out


def place_rules(words, energy: np.ndarray, hop: float, a: float, b: float, z: dict, seed: int = 0,
                sfx_times: list[float] | None = None) -> list[dict]:
    """Sin IA: tus zooms en los momentos más fuertes (y donde pusiste efectos, si los juntas), con tu frecuencia."""
    import random
    from .effects import strong_moments
    kinds = z.get("kinds") or {}
    if not kinds:
        return []
    rnd = random.Random(seed)
    if rnd.random() > max(0.15, z.get("share", 0.5)):
        return []
    most = max(1, int(round(z.get("rate_used", 2.0) * (b - a) / 60)))
    ks = list(kinds); w = [kinds[k]["n"] for k in ks]
    out = []
    with_sfx = max(kinds[k].get("sfx", 0) for k in ks)
    for t in (sfx_times or []) if with_sfx >= 0.3 else []:
        if len(out) < most:
            out.append({"t": round(t, 3), "kind": rnd.choices(ks, weights=w)[0], "why": ""})
    for t in strong_moments(energy, hop, a, b, max_n=most, min_gap=3.0):
        if len(out) >= most:
            break
        if all(abs(t - o["t"]) >= 1.5 for o in out):
            out.append({"t": round(t, 3), "kind": rnd.choices(ks, weights=w)[0], "why": ""})
    return sorted(out, key=lambda o: o["t"])


def snap(plan: list[dict], words, a: float, z: dict, sfx_times: list[float] | None = None) -> list[dict]:
    """Al milímetro: cada zoom se pega donde lo pones tú — al efecto de sonido que suena con él (si los juntas) o
    justo después del final de la palabra que remata, con tu separación típica."""
    kinds = z.get("kinds") or {}
    out = []
    for e in plan:
        k = kinds.get(e["kind"], {})
        t = e["t"]
        near_sfx = [s for s in (sfx_times or []) if abs(s - t) <= 0.6]
        if near_sfx and k.get("sfx", 0) >= 0.3:
            t = min(near_sfx, key=lambda s: abs(s - t))
        else:
            ends = [w.end - a for w in words if a <= w.end and abs((w.end - a) - t) <= 0.9]
            if ends and k.get("habla", 0) < 0.5:
                t = min(ends, key=lambda x: abs(x - t)) + float(np.clip(k.get("dw", 0.12), 0.0, 0.8))
        out.append(dict(e, t=round(max(0.0, t), 3)))
    return out


def to_extras(plan: list[dict], z: dict) -> tuple[list[float], list[dict]]:
    """El plan → lo que usa el render: (segundos, forma de cada zoom)."""
    ts, specs = [], []
    for e in sorted(plan, key=lambda e: e["t"]):
        ts.append(float(e["t"]))
        specs.append(spec(z, e["kind"]))
    return ts, specs


def words_text_lines(words, a: float, b: float) -> list[tuple[float, str]]:
    """Lo que se dice en el clip, por frases cortas con su segundo (para la IA)."""
    out, cur, t0 = [], [], None
    for w in words:
        if w.end <= a or w.start >= b:
            continue
        if t0 is None:
            t0 = w.start - a
        cur.append(w.text.strip())
        if re.search(r"[.!?¿¡,]$", w.text.strip()) or len(cur) >= 9:
            out.append((round(t0, 1), " ".join(cur))); cur, t0 = [], None
    if cur:
        out.append((round(t0, 1), " ".join(cur)))
    return out

"""🎙️ Tu narrador: la OTRA voz que a veces pones en tus clips (una voz que lee: la de TikTok o CapCut, un amigo…).

Aprender (al entrenar un estilo, o con el botón «🎙️ Aprender mi narrador» de un estilo ya entrenado): de cada frase
de cada clip tuyo se saca la «huella» de la voz (timbre y tono). Tu voz es la que más sale; si hay otra voz MUY
constante (siempre igual, como una voz de lectura) que sale en una parte de tus clips, es tu narrador. Se apunta en
qué clips sale, en qué momento (al principio, en medio, al final), cuántas frases dice y de qué largo, qué dice
(ejemplos reales, con el título del clip y lo que se decía alrededor) y cómo suena (grave o aguda, rápida o lenta).

Usar («🎙️ Narrador como el mío» en «Crear clips»): la IA escribe lo que diría tu narrador en cada clip (imitando
tus ejemplos), una voz de Windows en español lo lee con un tono y una velocidad parecidos, y entra en el clip donde
lo pondrías tú: el audio del clip baja mientras habla y lo que dice sale en los subtítulos. Sin descargar nada."""
from __future__ import annotations

import hashlib
import json
import os
import pickle
import random
import re
import subprocess
import tempfile
import threading
import wave
from pathlib import Path
from typing import Callable

import numpy as np

from .config import cache_dir

VERSION = 1
SR = 16000
MIN_SEG = 0.8           # frases más cortas no dan una huella fiable
VOCES = {"mujer": "Microsoft Sabina", "hombre": "Microsoft Raul"}


# ------------------------------------------------------------------ la huella de una voz
def _mel_bank(n_fft: int = 512, n_mels: int = 26, lo: float = 60.0, hi: float = 7600.0) -> np.ndarray:
    mel = lambda f: 2595 * np.log10(1 + f / 700)  # noqa: E731
    inv = lambda m: 700 * (10 ** (m / 2595) - 1)  # noqa: E731
    pts = inv(np.linspace(mel(lo), mel(hi), n_mels + 2))
    bins = np.floor((n_fft + 1) * pts / SR).astype(int)
    fb = np.zeros((n_mels, n_fft // 2 + 1), np.float32)
    for m in range(1, n_mels + 1):
        a, b, c = bins[m - 1], bins[m], bins[m + 1]
        for k in range(a, b):
            fb[m - 1, k] = (k - a) / max(1, b - a)
        for k in range(b, c):
            fb[m - 1, k] = (c - k) / max(1, c - b)
    return fb


_FB = None


def _frames(x: np.ndarray, n: int, hop: int) -> np.ndarray:
    if len(x) < n:
        x = np.pad(x, (0, n - len(x)))
    k = 1 + (len(x) - n) // hop
    idx = np.arange(n)[None, :] + hop * np.arange(k)[:, None]
    return x[idx]


def _huella(x: np.ndarray) -> np.ndarray | None:
    """Timbre (MFCC medios y su variación), tono (mediana e intercuartil) y claridad de un trozo de voz."""
    global _FB
    from scipy.fft import dct
    if len(x) < int(MIN_SEG * SR):
        return None
    if _FB is None:
        _FB = _mel_bank()
    fr = _frames(x, 400, 160) * np.hamming(400).astype(np.float32)
    pw = np.abs(np.fft.rfft(fr, 512)) ** 2
    e = np.log(pw.sum(axis=1) + 1e-9)
    voiced = e > np.percentile(e, 35)            # sin los silencios entre palabras
    if voiced.sum() < 20:
        return None
    mel = np.log(pw[voiced] @ _FB.T + 1e-9)
    mf = dct(mel, type=2, axis=1, norm="ortho")[:, 1:16]
    # tono: autocorrelación (por FFT, todas las ventanas a la vez) en ventanas de 40 ms, de 70 a 400 Hz
    w = _frames(x, 640, 320)
    w = w[:: max(1, len(w) // 160)]
    w = w - w.mean(axis=1, keepdims=True)
    w = w[np.abs(w).max(axis=1) >= 1e-3]
    if len(w) < 5:
        return None
    ac = np.fft.irfft(np.abs(np.fft.rfft(w, 1280, axis=1)) ** 2, axis=1)[:, :640]
    ac = ac / np.maximum(ac[:, :1], 1e-12)
    lo, hi = SR // 400, SR // 70
    k = lo + np.argmax(ac[:, lo:hi], axis=1)
    ok = ac[np.arange(len(k)), k] > 0.45
    if ok.sum() < 5:
        return None
    lf = np.log(SR / k[ok].astype(np.float64))
    flat = float(np.mean(np.exp(np.mean(np.log(pw[voiced] + 1e-12), axis=1)) / (np.mean(pw[voiced], axis=1) + 1e-12)))
    return np.concatenate([mf.mean(axis=0), mf.std(axis=0),
                           [np.median(lf), np.subtract(*np.percentile(lf, [75, 25])), flat]]).astype(np.float32)


def _dir() -> Path:
    d = cache_dir() / "narrador"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _clave(p: Path, settings) -> str:
    st = p.stat()
    return hashlib.sha1(f"{p.name.lower()}|{st.st_size}|{int(st.st_mtime)}|{settings.whisper_model}|"
                        f"{settings.language}|n{VERSION}".encode()).hexdigest()[:20]


def _segmentos(path: str, settings):
    """Las frases del clip (de la transcripción guardada; nunca se vuelve a transcribir aquí)."""
    from .media import file_key
    c = cache_dir() / f"{file_key(path)}.{settings.whisper_model}.{settings.language}.json"
    if not c.exists():
        return None
    try:
        return json.loads(c.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


_IO = threading.Semaphore(1)       # de uno en uno: en un disco duro, varias lecturas a la vez van más lentas


def _audio(path: str, wav: str | None = None) -> np.ndarray | None:
    """El audio del clip a 16 kHz (el `wav` ya sacado, o el de la caché; si no, se saca a un temporal y se borra)."""
    from .media import file_key, load_wav_mmap, run_ffmpeg
    for cand in ([Path(wav)] if wav else []) + [cache_dir() / f"{file_key(path)}.wav"]:
        if cand.exists() and cand.stat().st_size > 1000:
            pcm, _sr = load_wav_mmap(str(cand))
            return np.array(pcm, dtype=np.float32) / 32768.0
    fd, tmp = tempfile.mkstemp(suffix=".wav", prefix="chispa_narr_")
    os.close(fd)
    try:
        with _IO:
            run_ffmpeg(["-i", path, "-vn", "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", tmp], timeout=300)
        with wave.open(tmp, "rb") as w:
            data = w.readframes(w.getnframes())
        return np.frombuffer(data, np.int16).astype(np.float32) / 32768.0
    except Exception:  # noqa: BLE001
        return None
    finally:
        Path(tmp).unlink(missing_ok=True)


def voz_de_clip(path: str, settings, wav: str | None = None) -> dict | None:
    """Las huellas de cada frase de un clip (se guarda: repetirlo es instantáneo). None si no hay transcripción.
    `wav` = su audio ya sacado (al entrenar), para no volver a leer el clip."""
    p = Path(path)
    try:
        c = _dir() / f"{_clave(p, settings)}.pkl"
    except OSError:
        return None
    if c.exists():
        try:
            with open(c, "rb") as h:
                return pickle.load(h)
        except Exception:  # noqa: BLE001
            pass
    segs = _segmentos(path, settings)
    if segs is None:
        return None
    out = {"dur": float(segs[-1]["end"]) if segs else 0.0, "segs": [], "X": np.zeros((0, 33), np.float32),
           "titulo": p.stem, "fecha": p.stat().st_mtime}
    good = [s for s in segs if s["end"] - s["start"] >= MIN_SEG and len(s.get("words") or []) >= 2]
    if good:
        x = _audio(path, wav)
        if x is not None:
            rows, meta = [], []
            for s in good:
                h = _huella(x[int(s["start"] * SR):int(s["end"] * SR)])
                if h is None:
                    continue
                ws = s.get("words") or []
                rows.append(np.concatenate([h, [float(np.mean([w.get("prob", 1.0) for w in ws]))]]))
                meta.append((float(s["start"]), float(s["end"]), str(s["text"]).strip(), len(ws)))
            if rows:
                out["X"] = np.array(rows, np.float32)
                out["segs"] = meta
        try:
            sall = [(float(s["start"]), float(s["end"]), str(s["text"]).strip()) for s in segs]
            out["todo"] = sall          # para el contexto (lo que se decía antes y después)
        except Exception:  # noqa: BLE001
            out["todo"] = []
    try:
        tmp = c.with_suffix(f".{threading.get_ident()}.tmp")
        with open(tmp, "wb") as h:
            pickle.dump(out, h)
        tmp.replace(c)
    except OSError:
        pass
    return out


# ------------------------------------------------------------------ aprender
def aprender(files: list, settings, progress: Callable[[float, str], None] | None = None,
             log: Callable[[str], None] = print, cancel=None) -> dict:
    """Busca tu narrador en tus clips. Devuelve {} si no hay ninguno claro (la mayoría de la gente no tiene)."""
    from concurrent.futures import ThreadPoolExecutor

    files = [str(f) for f in files if Path(f).exists()]
    if not files:
        return {}
    done = [0]

    def one(f):
        if cancel is not None and cancel.is_set():
            return f, None
        try:
            r = voz_de_clip(f, settings)
        except Exception:  # noqa: BLE001
            r = None
        done[0] += 1
        if progress and done[0] % 5 == 0:
            progress(0.9 * done[0] / len(files), f"Escuchando las voces de tus clips {done[0]}/{len(files)}…")
        return f, r

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="narrador") as ex:
        got = list(ex.map(one, files))
    if cancel is not None and cancel.is_set():
        raise RuntimeError("Cancelado")
    clips = [(f, r) for f, r in got if r is not None and len(r["segs"])]
    if progress:
        progress(0.92, "Buscando una voz distinta de la tuya…")
    return _agrupar(clips, log)


def _norm(t: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", (t or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", t)).strip()


_MULETILLAS = re.compile(r"\b(guey|wey|gey|wei|we|primo|plebes|plebios|plebe|compa|bro|morro|ay|ah|eh|oh|ok|okay|"
                         r"verga|chingada|chingado|pinche|cabron|mijo|carnal|rey|loco|puta|puto|pendejo|mira|orale|andale)\b")


def _jaccard(a: str, b: str) -> float:
    x, y = set(a.split()), set(b.split())
    return len(x & y) / max(1, len(x | y))


def _semillas(clips: list) -> tuple[np.ndarray, list[dict]]:
    """Las frases que tu narrador dice TAL CUAL en muchos clips («sígueme…», «comparte…»): una persona hablando no
    repite frases largas idénticas en decenas de clips; una voz de lectura sí. Devuelve qué frases (de todas) lo son
    y la lista de esas frases fijas."""
    from collections import defaultdict
    n = len(clips)
    grams = defaultdict(set)
    toks = []
    for i, (_, r) in enumerate(clips):
        for _s0, _s1, txt, _nw in r["segs"]:
            ws = _norm(txt).split()
            toks.append(ws)
            for j in range(len(ws) - 3):
                grams[" ".join(ws[j:j + 4])].add(i)
    min_c = max(3, int(round(0.012 * n)))
    freq = {g for g, cl in grams.items() if len(cl) >= min_c}
    seed = np.array([len(ws) >= 5 and len(set(ws)) >= 4 and not _MULETILLAS.search(" ".join(ws)) and
                     sum(" ".join(ws[j:j + 4]) in freq for j in range(len(ws) - 3)) >= 2 for ws in toks], bool)
    # las frases fijas, juntando las variantes («solo el 7 %…» / «el 7 %…»)
    fijas: list[dict] = []
    cual = np.full(len(seed), -1)
    k = 0
    for i, (_, r) in enumerate(clips):
        d = max(1.0, r["dur"])
        for s0, s1, txt, _nw in r["segs"]:
            if seed[k]:
                nt = _norm(txt)
                hit = next((f for f in fijas if _jaccard(f["_n"], nt) >= 0.55 or nt in f["_n"] or f["_n"] in nt), None)
                if hit is None:
                    hit = {"_n": nt, "_var": defaultdict(int), "_clips": set(), "_pos": [], "_id": len(fijas)}
                    fijas.append(hit)
                cual[k] = hit["_id"]
                hit["_var"][txt.strip()] += 1
                hit["_clips"].add(i)
                hit["_pos"].append(s0 / d)
            k += 1
    out = []
    for f in fijas:
        if len(f["_clips"]) < min_c:
            seed[cual == f["_id"]] = False
            cual[cual == f["_id"]] = -1
            continue
        texto = max(f["_var"].items(), key=lambda kv: (kv[1], len(kv[0])))[0]
        out.append({"texto": texto[:200], "clips": len(f["_clips"]), "share": round(len(f["_clips"]) / n, 3),
                    "pos": round(float(np.median(f["_pos"])), 2), "_id": f["_id"]})
    out.sort(key=lambda f: -f["clips"])
    return seed, cual, out


def _agrupar(clips: list, log) -> dict:
    """Tu narrador: su voz se aprende de sus frases fijas, y con ella se encuentran también las frases que dice
    distintas en cada clip (lo que cuenta del clip)."""
    from sklearn.mixture import GaussianMixture

    if len(clips) < 8:
        log("🎙️ Narrador: pocos clips con frases claras para buscar otra voz.")
        return {}
    X = np.concatenate([r["X"] for _, r in clips])
    owner = np.concatenate([np.full(len(r["X"]), i) for i, (_, r) in enumerate(clips)])
    if len(X) < 60:
        log("🎙️ Narrador: muy pocas frases para buscar otra voz.")
        return {}
    segs = [(i, *sg) for i, (_, r) in enumerate(clips) for sg in r["segs"]]
    seed, cual, fijas = _semillas(clips)
    n_clips = len(clips)
    if not fijas or seed.sum() < 6 or len(set(owner[seed].tolist())) < 3:
        log("🎙️ Narrador: en tus clips no encontré otra voz (ni frases que se repitan tal cual, como las de una voz "
            "de lectura).")
        return {}
    top_id = fijas[0]["_id"] if fijas else -2
    feats = X[:, :-1]
    med = np.median(feats, axis=0)
    iqr = np.subtract(*np.percentile(feats, [75, 25], axis=0))
    Z = (feats - med) / np.where(iqr > 1e-6, iqr, 1.0)
    rng = np.random.RandomState(0)

    def modelo(rows: np.ndarray, k: int):
        k = max(1, min(k, len(rows) // 25))
        return GaussianMixture(k, covariance_type="diag", random_state=0, max_iter=200, reg_covar=2e-2).fit(rows)

    otros = np.flatnonzero(~seed)
    fit_o = rng.choice(otros, min(len(otros), 15000), replace=False)
    g_otros = modelo(Z[fit_o], 6)
    g_narr = modelo(Z[seed], 3)
    llr = g_narr.score_samples(Z) - g_otros.score_samples(Z)
    # umbral: cuánto se parecen a su voz sus propias frases fijas cuando el modelo no las ha visto (por clips)
    sidx = np.flatnonzero(seed)
    held = []
    # con varias frases fijas: cada una contra un modelo hecho con las OTRAS (misma voz, otras palabras: así se
    # parecerán sus frases nuevas); con una sola, por clips
    ids_f = [f["_id"] for f in fijas if (cual == f["_id"]).sum() >= 3]
    grupos = [(sidx[cual[sidx] != i], sidx[cual[sidx] == i]) for i in ids_f] if len(ids_f) >= 2 else \
        [(sidx[owner[sidx] % 2 == 0], sidx[owner[sidx] % 2 == 1]), (sidx[owner[sidx] % 2 == 1], sidx[owner[sidx] % 2 == 0])]
    for tr, te in grupos:
        if len(tr) >= 6 and len(te):
            gm = modelo(Z[tr], 3)
            held.append(gm.score_samples(Z[te]) - g_otros.score_samples(Z[te]))
    held = np.concatenate(held) if held else llr[seed]
    thr = max(0.0, float(np.percentile(held, 50)))
    prob = X[:, -1]
    nw = np.array([sg[4] for sg in segs])
    # una voz de lectura lee frases escritas: sin muletillas de hablar («güey», «primo»…) ni palabras repetidas
    hablado = np.array([bool(_MULETILLAS.search(_norm(sg[3]))) or len(set(_norm(sg[3]).split())) < 0.7 * max(1, sg[4])
                        or sg[3].lstrip().startswith(("¡", "¿")) for sg in segs])
    varia = (~seed) & (llr > thr) & (prob >= 0.8) & (nw >= 4) & ~hablado
    if varia.sum() > 0.06 * max(1, (~seed).sum()):          # demasiadas: su voz no se distingue bien de la tuya
        thr = max(thr, float(np.percentile(llr[~seed], 98)))
        varia = (~seed) & (llr > thr) & (prob >= 0.8) & (nw >= 4) & ~hablado
    sep = float(np.median(held) - np.median(llr[~seed]))
    if os.environ.get("CHISPA_NARR_DEBUG"):
        print(f"  semillas={int(seed.sum())} en {len(set(owner[seed].tolist()))} clips · umbral={thr:.1f} · "
              f"variadas={int(varia.sum())} · separación={sep:.1f}")
    por_clip: dict[int, list] = {}
    for j in np.flatnonzero(varia):
        por_clip.setdefault(int(owner[j]), []).append(segs[j])
    con_fijas = set(owner[seed].tolist())
    from collections import Counter
    ids = {f["_id"]: n for n, f in enumerate(fijas)}
    combos = Counter()
    for i in con_fijas:
        js = [j for j in np.flatnonzero((owner == i) & seed) if int(cual[j]) in ids]
        seq = []
        for j in sorted(js, key=lambda j: segs[j][1]):
            if ids[int(cual[j])] not in seq:
                seq.append(ids[int(cual[j])])
        if seq:
            combos[tuple(seq)] += 1
    combos = [[list(c), n] for c, n in combos.most_common(12) if n >= 2]
    for f in fijas:
        f.pop("_id", None)
    todos = con_fijas | set(por_clip)
    pos = np.array([min(1.0, max(0.0, sg[1] / max(1.0, clips[sg[0]][1]["dur"])))
                    for v in por_clip.values() for sg in v]) if por_clip else np.zeros(0)
    where = {"inicio": float(np.mean(pos < 0.2)), "medio": float(np.mean((pos >= 0.2) & (pos <= 0.8))),
             "final": float(np.mean(pos > 0.8))} if len(pos) else {"inicio": 1.0, "medio": 0.0, "final": 0.0}
    sd = np.array([sg[2] - sg[1] for sg in (segs[j] for j in sidx)])
    sw = np.array([sg[4] for sg in (segs[j] for j in sidx)])
    wps = float(np.median(sw / np.maximum(0.3, sd)))
    f0 = float(np.exp(np.median(feats[cual == top_id, 30])))
    vl = [sg for v in por_clip.values() for sg in v]
    ejemplos = []
    for i in sorted(por_clip, key=lambda i: -clips[i][1].get("fecha", 0)):
        r = clips[i][1]
        for _, s0, s1, txt, _ in por_clip[i]:
            antes = " ".join(t for a, b, t in r.get("todo", []) if s0 - 12 < b <= s0 + 0.05)[-160:]
            despues = " ".join(t for a, b, t in r.get("todo", []) if s1 - 0.05 <= a < s1 + 10)[:160]
            ejemplos.append({"titulo": _limpio(r.get("titulo", "")), "texto": txt.strip()[:240],
                             "pos": round(s0 / max(1.0, r["dur"]), 2), "antes": antes, "despues": despues})
        if len(ejemplos) >= 80:
            break
    conf = "alta" if sep >= 6 else "media" if sep >= 3 else "baja"
    res = {
        "v": VERSION, "share": round(len(todos) / n_clips, 3), "clips": len(todos), "de": n_clips,
        "share_varias": round(len(por_clip) / n_clips, 3), "share_fijas": round(len(con_fijas) / n_clips, 3),
        "frases_por_clip": float(np.median([len(v) for v in por_clip.values()])) if por_clip else 1.0,
        "dur": round(float(np.median([sg[2] - sg[1] for sg in vl])), 2) if vl else round(float(np.median(sd)), 2),
        "palabras": round(float(np.median([sg[4] for sg in vl])), 1) if vl else round(float(np.median(sw)), 1),
        "wps": round(wps, 2), "f0": round(f0, 1), "voz": "mujer" if f0 >= 165 else "hombre", "donde": where,
        "ejemplos": ejemplos, "fijas": fijas, "combos": combos, "confianza": conf, "sep": round(sep, 2),
    }
    for line in describe(res):
        log(line)
    return res


def _limpio(t: str) -> str:
    t = re.sub(r"\[[^\]]*\]|#\S+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def describe(n: dict | None) -> list[str]:
    if not n or not (n.get("ejemplos") or n.get("fijas")):
        return []
    w = n.get("donde", {})
    lugar = max(w, key=w.get) if w else "inicio"
    out = [f"🎙️ Tu narrador: sale en el {n['share']:.0%} de tus clips ({n['clips']} de {n['de']}) · voz de "
           f"{n['voz']} (~{n['f0']:.0f} Hz) · seguridad {n.get('confianza', '?')}"]
    if n.get("ejemplos"):
        out.append(f"   Cuenta cosas en el {n.get('share_varias', 0):.0%} de tus clips, sobre todo "
                   f"{'al principio' if lugar == 'inicio' else 'al final' if lugar == 'final' else 'en medio'} "
                   f"(~{n['frases_por_clip']:g} frase(s) de ~{n['palabras']:g} palabras), p. ej.:")
        for e in n["ejemplos"][:3]:
            out.append(f"      «{e['texto'][:90]}»")
    for f in (n.get("fijas") or [])[:4]:
        out.append(f"   Frase fija en el {f['share']:.0%} de tus clips "
                   f"({'al final' if f['pos'] > 0.8 else 'al principio' if f['pos'] < 0.2 else 'en medio'}): "
                   f"«{f['texto'][:80]}»")
    return out


# ------------------------------------------------------------------ guardar y cargar (aparte del estilo)
SERIE = {"v": VERSION, "share": 1.0, "frases_por_clip": 1.0, "palabras": 10.0, "wps": 2.8, "voz": "hombre",
         "donde": {"inicio": 1.0, "medio": 0.0, "final": 0.0}, "ejemplos": [], "aprendido": False}


def archivo(nombre: str) -> Path:
    """Lo aprendido del narrador de un estilo vive en su propio archivo: el estilo no se toca."""
    from .config import profiles_dir
    return profiles_dir() / f"{nombre}.narrador.json"


def guardar(nombre: str, datos: dict) -> None:
    p = archivo(nombre)
    tmp = p.with_suffix(".tmp")
    hay = bool(datos.get("ejemplos") or datos.get("fijas"))
    tmp.write_text(json.dumps(dict(datos, aprendido=hay, vacio=not hay), ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(p)


def leer(nombre: str) -> dict | None:
    """Lo aprendido de un estilo: None = nunca se buscó; {"vacio": True} = se buscó y no hay narrador."""
    if not nombre:
        return None
    p = archivo(nombre)
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001
        return None


def cargar(nombres: list[str]) -> dict:
    """El narrador del primer estilo que lo tenga aprendido (si ese no cuenta cosas, las frases que cuenta tu
    narrador en otro estilo); si ninguno, uno de serie (una frase al empezar)."""
    from .config import profiles_dir
    otros = []
    for p in sorted(profiles_dir().glob("*.narrador.json")):
        o = leer(p.name[:-len(".narrador.json")]) or {}
        if o.get("ejemplos") or o.get("fijas"):
            otros.append((p.name[:-len(".narrador.json")], o))
    otros.sort(key=lambda x: -int(x[1].get("clips") or 0))       # el estilo donde más sale tu narrador, primero
    vacio = False
    for n in nombres:
        d = leer(n)
        vacio = vacio or bool(d and d.get("vacio"))
        if d and (d.get("ejemplos") or d.get("fijas")):
            d = dict(d, aprendido=True)
            if not d.get("ejemplos"):
                for nombre, o in otros:
                    if o.get("ejemplos"):
                        d.update(ejemplos=o["ejemplos"], donde=o.get("donde", d.get("donde")),
                                 palabras=o.get("palabras", d.get("palabras")), prestado=nombre)
                        break
            return d
    if vacio and otros:
        # en los clips de este estilo no sale tu narrador, pero en otro sí: el tuyo (su voz, sus frases), no uno de serie
        nombre, o = otros[0]
        return dict(o, aprendido=True, prestado_de=nombre)
    return dict(SERIE, vacio=vacio)


# ------------------------------------------------------------------ usar: escribir, leer y colocar
PROMPT = (
    "Eres el NARRADOR de los clips de un streamer de gaming mexicano: una voz aparte (una voz de lectura, no es el "
    "streamer) que él mete en sus clips para contar qué está pasando. Así habla su narrador (ejemplos REALES, con el "
    "título del clip y lo que se decía alrededor):\n{ejemplos}\n\n"
    "Clip nuevo: «{titulo}». Lo que se dice en el clip (segundos desde que empieza):\n{lineas}\n\n"
    "Escribe {n} frase(s) del narrador para este clip, {donde}, con su MISMO estilo (misma persona, mismo tono, mismo "
    "largo: ~{palabras} palabras). No repitas lo que dice el streamer y no cuentes el final.\n"
    'Responde solo JSON: {{"frases": ["..."]}}')

PROMPT_SERIE = (
    "Eres el NARRADOR de un clip corto (TikTok / Shorts) de un streamer de gaming mexicano: una voz aparte que "
    "presenta el clip en una sola frase corta y con gancho, en español de México, con humor, sin groserías fuertes "
    "(estilos posibles: «Pensó que nadie lo estaba viendo…», «Lo que pasó después nadie se lo esperaba», "
    "«Así se defiende una torre con puro cuchillo», «Nunca subestimes a un jugador escondido»).\n\n"
    "Clip: «{titulo}». Lo que se dice en el clip (segundos desde que empieza):\n{lineas}\n\n"
    "Escribe {n} frase(s) del narrador, {donde}, de unas {palabras} palabras, sobre lo que pasa en ESTE clip. "
    "No cuentes el final y no copies los ejemplos (ni su forma de empezar).\n"
    'Responde solo JSON: {{"frases": ["..."]}}')

_DONDE = {"inicio": "para el principio del clip", "medio": "para la mitad del clip", "final": "para el final del clip"}


def cuenta_cosas(narr: dict) -> bool:
    """Si tu narrador cuenta cosas del clip (lo escribe la IA). Con solo frases fijas, no."""
    return bool(narr.get("ejemplos")) or not narr.get("aprendido")


def escribir(model, narr: dict, titulo: str, lineas: list[tuple[float, str]], dur: float, k: int) -> list[dict]:
    """Lo que contaría tu narrador en este clip (la IA, imitando tus ejemplos). [{"cuando", "texto"}]"""
    rnd = random.Random(f"narr{k}{titulo}")
    w = narr.get("donde") or {"inicio": 1.0}
    cuando = rnd.choices(list(w), weights=[max(0.01, v) for v in w.values()])[0]
    n = max(1, min(2, int(round(narr.get("frases_por_clip", 1)))))
    ej = list(narr.get("ejemplos") or [])
    ej = ej[:14] + rnd.sample(ej[14:], min(8, max(0, len(ej) - 14)))
    ejemplos = "\n".join(f"- Clip «{e['titulo']}» ({'al principio' if e['pos'] < 0.2 else 'al final' if e['pos'] > 0.8 else 'en medio'})"
                         + (f": antes se decía «{e['antes'][-90:]}»" if e.get("antes") else "")
                         + f" → NARRADOR: «{e['texto']}»" for e in ej)
    ls = "\n".join(f"[{t:.0f}s] {x}" for t, x in lineas[:60]) or "(casi no se habla)"
    fmt = dict(titulo=titulo, lineas=ls, n=n, donde=_DONDE[cuando], palabras=int(narr.get("palabras", 10) or 10))
    prompt = PROMPT.format(ejemplos=ejemplos, **fmt) if ej else PROMPT_SERIE.format(**fmt)
    raw = model.chat("Escribes en español de México, con el humor de los clips de gaming.", prompt,
                     None, max_tokens=320, temperature=0.8, json_mode=True)
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return []
    try:
        frases = json.loads(m.group(0)).get("frases") or []
    except Exception:  # noqa: BLE001
        return []
    out = []
    for f in frases[:n]:
        txt = f.get("texto") if isinstance(f, dict) else f
        txt = re.sub(r"\s+", " ", str(txt or "")).strip().strip('"«»')
        if txt:
            out.append({"cuando": cuando, "texto": txt[:300]})
    return out


def fijas_para(narr: dict, rnd: random.Random) -> list[dict]:
    """Tus frases fijas para este clip (las que van juntas, con lo que las usas): [{"cuando", "texto"}]."""
    fijas, combos = narr.get("fijas") or [], narr.get("combos") or []
    if not fijas or not combos or rnd.random() > float(narr.get("share_fijas", 0)):
        return []
    combo = rnd.choices([c for c, _ in combos], weights=[n for _, n in combos])[0]
    out = []
    for i in combo:
        if 0 <= i < len(fijas):
            f = fijas[i]
            out.append({"cuando": "final" if f["pos"] > 0.75 else "inicio" if f["pos"] < 0.2 else "medio",
                        "texto": f["texto"], "fija": True})
    return out


def voz_de(narr: dict) -> tuple[str, int]:
    """La voz de Windows y su velocidad (-10..10) que más se parecen a tu narrador."""
    voz = VOCES.get(narr.get("voz", "hombre"), VOCES["hombre"])
    rate = int(np.clip(round((float(narr.get("wps", 2.6)) - 2.6) * 3), -4, 6))
    return voz, rate


_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$job = Get-Content -Raw -Encoding UTF8 -LiteralPath $args[0] | ConvertFrom-Json
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
try { $s.SelectVoice($job.voz) } catch {
  $alt = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'es-*' } | Select-Object -First 1
  if ($alt) { $s.SelectVoice($alt.VoiceInfo.Name) }
}
$s.Rate = [int]$job.rate
$s.Volume = 100
foreach ($it in $job.items) {
  $fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(22050, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
  $s.SetOutputToWaveFile($it.out, $fmt)
  $s.Speak([string]$it.texto)
  $s.SetOutputToNull()
}
$s.Dispose()
"""


def sintetizar(textos: list[str], narr: dict, carpeta: Path) -> list[tuple[str, float]]:
    """Lee cada frase con una voz de Windows en español → [(wav, segundos)]. Una sola llamada para todas."""
    if not textos:
        return []
    carpeta.mkdir(parents=True, exist_ok=True)
    voz, rate = voz_de(narr)
    items = []
    for t in textos:
        h = hashlib.sha1(f"{voz}|{rate}|{t}".encode()).hexdigest()[:16]
        items.append({"texto": t, "out": str(carpeta / f"narr_{h}.wav")})
    todo = [it for it in items if not (Path(it["out"]).exists() and Path(it["out"]).stat().st_size > 1000)]
    if todo:
        with tempfile.TemporaryDirectory(prefix="chispa_tts_") as tmp:
            job = Path(tmp, "job.json")
            job.write_text(json.dumps({"voz": voz, "rate": rate, "items": todo}, ensure_ascii=False), encoding="utf-8")
            ps1 = Path(tmp, "tts.ps1")
            ps1.write_text(_PS, encoding="utf-8-sig")
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                "-File", str(ps1), str(job)], capture_output=True, text=True, timeout=180,
                               creationflags=0x08000000 if os.name == "nt" else 0)
            if r.returncode != 0:
                raise RuntimeError(f"la voz de Windows no pudo leer el texto: {(r.stderr or r.stdout)[-300:]}")
    out = []
    for it in items:
        p = Path(it["out"])
        if not p.exists():
            continue
        with wave.open(str(p), "rb") as w:
            d = w.getnframes() / float(w.getframerate() or 22050)
        out.append((str(p), round(d, 3)))
    return out


def colocar(frases: list[dict], wavs: list[tuple[str, float]], words, a: float, b: float, keep=None) -> list[dict]:
    """Dónde entra cada frase (segundos del directo). Las del principio y las del final van ancladas al clip ya
    montado («ini» / «fin»: se ponen seguidas desde el arranque o hasta el final, con cortes y gancho incluidos); las de
    en medio, al acabar una frase tuya cerca de la mitad, donde más hueco haya. [{"t", "wav", "dur", "texto", "ancla"}]"""
    pieces = [tuple(p) for p in (keep or [(a, b)])]

    def dentro(t: float) -> bool:
        return any(s <= t <= e for s, e in pieces)

    ws = [w for w in words if a <= w.start < b]
    out = []
    for f, (wav, d) in zip(frases, wavs):
        if f["cuando"] == "inicio":
            out.append({"t": round(a, 3), "wav": wav, "dur": d, "texto": f["texto"], "ancla": "ini"})
        elif f["cuando"] == "final":
            out.append({"t": round(b, 3), "wav": wav, "dur": d, "texto": f["texto"], "ancla": "fin"})
        else:
            mid = (a + b) / 2
            best, bt = None, mid
            for w0, w1 in zip(ws, ws[1:] + [None]):
                if not (a + 1.0 <= w0.end <= b - 1.0 and dentro(w0.end)):
                    continue
                gap = (w1.start - w0.end) if w1 is not None else 3.0
                sc = min(gap, d) - 0.15 * abs(w0.end - mid)
                if best is None or sc > best:
                    best, bt = sc, w0.end + 0.05
            out.append({"t": round(bt, 3), "wav": wav, "dur": d, "texto": f["texto"], "ancla": ""})
    return out


def palabras(texto: str, t0: float, dur: float):
    """Las palabras de una frase del narrador, repartidas en su duración (para los subtítulos)."""
    from .transcribe import Word
    ws = texto.split()
    if not ws:
        return []
    peso = np.array([max(2, len(w)) for w in ws], float)
    cum = np.concatenate([[0.0], np.cumsum(peso)]) / peso.sum() * max(0.3, dur)
    return [Word(t0 + cum[i], t0 + cum[i + 1], w, 1.0) for i, w in enumerate(ws)]

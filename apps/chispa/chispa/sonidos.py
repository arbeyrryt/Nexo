"""Tu biblioteca de efectos de sonido: qué sonidos de tu carpeta usas en tus clips, cuándo y a qué volumen
(aprendido ESCUCHANDO tus clips ya editados) y dónde ponerlos en un clip nuevo.

Aprender: cada sonido de tu carpeta se convierte en una «huella» (su espectrograma). En cada clip tuyo se busca esa
huella a lo largo del audio (aunque suene encima de tu voz o del juego). Cada vez que aparece se apunta qué se decía
justo antes, si había disparos o gritos, en qué parte del clip estaba y a qué volumen lo pusiste.
Las recopilaciones (un archivo con muchos sonidos seguidos) se parten por sus silencios en sonidos sueltos.

Usar: la IA lee el clip nuevo con tus sonidos y tus ejemplos reales delante y elige cuáles poner y en qué segundo,
como lo harías tú. Sin IA, se ponen en los momentos que más se parecen a donde tú los pones."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Callable

import numpy as np

SR = 16000
HOP = 256                    # 16 ms por columna del espectrograma
AUDIO_EXTS = {".wav", ".mp3", ".ogg", ".m4a", ".flac", ".aac", ".opus"}
MAX_SINGLE = 12.0            # un archivo más largo se trata como recopilación (se parte por silencios)
TPL_MAX = 2.5                # la huella: los primeros 2,5 s del sonido (lo más reconocible)
CACHE_V = 2


# ------------------------------------------------------------------ audio → espectrograma
def load_audio(path: str, start: float = 0.0, dur: float | None = None) -> np.ndarray:
    """Audio mono a 16 kHz (float32) de cualquier archivo que entienda ffmpeg (mp3, wav, vídeo…)."""
    import subprocess

    from .media import _flags, ffmpeg_exe
    try:      # ffmpeg directo: 5-10 veces más rápido que decodificar aquí (importa con miles de clips)
        cmd = [ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error"]
        if start > 0:
            cmd += ["-ss", f"{start:.3f}"]
        cmd += ["-i", str(path)] + (["-t", f"{dur:.3f}"] if dur else []) + \
               ["-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
        r = subprocess.run(cmd, capture_output=True, timeout=600, creationflags=_flags())
        if r.returncode == 0:
            return np.frombuffer(r.stdout, np.float32).copy()
    except Exception:  # noqa: BLE001
        pass
    import av

    out, got = [], 0
    with av.open(str(path)) as c:
        if not c.streams.audio:
            return np.zeros(0, np.float32)
        st = c.streams.audio[0]
        if start > 0:
            c.seek(int(start / st.time_base), stream=st, any_frame=False, backward=True)
        rs = av.AudioResampler(format="flt", layout="mono", rate=SR)
        need = int(dur * SR) if dur else None
        skip = None
        for fr in c.decode(st):
            if skip is None:
                skip = max(0, int(round((start - float(fr.time or 0.0)) * SR))) if start > 0 else 0
            for r in rs.resample(fr):
                a = r.to_ndarray().reshape(-1)
                if skip:
                    k = min(skip, len(a)); a = a[k:]; skip -= k
                out.append(a); got += len(a)
            if need and got >= need:
                break
    x = np.concatenate(out).astype(np.float32) if out else np.zeros(0, np.float32)
    return x[:need] if need else x


# Huellas tipo «Shazam»: los picos más fuertes del espectrograma, unidos de dos en dos (frecuencia 1, frecuencia 2,
# distancia en el tiempo). Un sonido mezclado encima de tu voz o del juego conserva muchas de esas parejas en su sitio:
# si en el clip aparecen muchas parejas del sonido con el MISMO desfase, ese sonido está ahí.
NFFT_H = 1024
FAN = 6                      # parejas por pico
DT_MAX = 48                  # la pareja, como mucho 0,77 s después
DF_MAX = 96                  # y a ±1,5 kHz


def _spec_db(x: np.ndarray) -> np.ndarray:
    if len(x) < NFFT_H:
        x = np.pad(x, (0, NFFT_H - len(x)))
    n = 1 + (len(x) - NFFT_H) // HOP
    idx = np.arange(NFFT_H)[None, :] + HOP * np.arange(n)[:, None]
    fr = x[idx] * np.hanning(NFFT_H).astype(np.float32)[None, :]
    sp = np.abs(np.fft.rfft(fr, axis=1)).T[1:-1]          # frecuencia × tiempo (sin la continua)
    return 20 * np.log10(sp + 1e-7)


def peaks(x: np.ndarray, per_s: float = 30.0) -> tuple[np.ndarray, np.ndarray]:
    """Los picos del espectrograma (frecuencia, columna), los más fuertes de cada zona."""
    from scipy.ndimage import maximum_filter

    S = _spec_db(x)
    loc = (S == maximum_filter(S, size=(21, 11))) & (S > S.max() - 60)
    loc &= S > np.median(S, axis=1, keepdims=True) + 10    # que destaque sobre lo normal en esa frecuencia
    f, t = np.nonzero(loc)
    keep = int(per_s * S.shape[1] * HOP / SR) + 10
    if len(f) > keep:
        o = np.argsort(-S[f, t])[:keep]
        f, t = f[o], t[o]
    o = np.lexsort((f, t))
    return f[o], t[o]


def hashes(x: np.ndarray, per_s: float = 30.0) -> tuple[np.ndarray, np.ndarray]:
    """(clave de cada pareja de picos, columna del primer pico)."""
    f, t = peaks(x, per_s)
    f, t = f.astype(np.int64), t.astype(np.int64)
    n = len(f)
    keys, ts = [], []
    taken = np.zeros(n, np.int64)
    for d in range(1, 60):                     # el pico i con el i+d (los picos van ordenados por tiempo)
        if d >= n:
            break
        dt = t[d:] - t[:-d]
        ok = (dt >= 1) & (dt <= DT_MAX) & (np.abs(f[d:] - f[:-d]) <= DF_MAX) & (taken[:-d] < FAN)
        if not (dt <= DT_MAX).any():
            break
        i = np.flatnonzero(ok)
        keys.append((f[i] << 16) | (f[i + d] << 6) | dt[i])
        ts.append(t[i])
        taken[i] += 1
    if not keys:
        return np.zeros(0, np.int64), np.zeros(0, np.int32)
    return np.concatenate(keys), np.concatenate(ts).astype(np.int32)


# ------------------------------------------------------------------ la biblioteca
def _nice_name(stem: str) -> str:
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)|#\S+", " ", stem)
    t = re.sub(r"(?i)\b(sound ?effects?|efecto de sonido|sfx|hd|free|for youtube|gaming video|meme)\b", " ", t)
    t = re.sub(r"[_\-–|]+", " ", t)
    return re.sub(r"\s{2,}", " ", t).strip(" .") or stem


def _pieces(x: np.ndarray) -> list[tuple[float, float]]:
    """Los sonidos sueltos de una recopilación: trozos con sonido separados por silencios de 0,25 s o más."""
    hop = int(0.02 * SR)
    n = len(x) // hop
    if n < 5:
        return []
    rms = np.sqrt(np.mean(x[:n * hop].reshape(n, hop) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(rms)
    on = db > max(db.max() - 40, np.percentile(db, 20) + 6)
    out, start, quiet = [], None, 0
    for i, v in enumerate(on):
        if v:
            if start is None:
                start = i
            quiet = 0
        elif start is not None:
            quiet += 1
            if quiet >= 13:                    # 0,26 s de silencio: se acabó este sonido
                out.append((start * 0.02, (i - quiet + 1) * 0.02))
                start, quiet = None, 0
    if start is not None:
        out.append((start * 0.02, n * 0.02))
    return [(a, b) for a, b in out if 0.25 <= b - a <= 8.0][:150]


def library_signature(folder: str) -> str:
    files = sorted(p for p in Path(folder).rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTS)
    h = hashlib.sha1(f"v{CACHE_V}".encode())
    for p in files:
        st = p.stat()
        h.update(f"{p.relative_to(folder)}|{st.st_size}|{int(st.st_mtime)}".encode("utf-8", "replace"))
    return h.hexdigest()[:12]


_LIB: dict = {}


def library(folder: str, log: Callable[[str], None] = print) -> list[dict]:
    """Los sonidos de tu carpeta: [{"id", "file", "off", "dur", "name", "hk"/"ht" (huella), "db" (volumen)}]."""
    sig = library_signature(folder)
    if _LIB.get("sig") == sig:
        return _LIB["sounds"]
    sounds: list[dict] = []
    files = sorted(p for p in Path(folder).rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTS)
    for p in files:
        try:
            x = load_audio(str(p))
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ No pude leer el sonido «{p.name}»: {e}")
            continue
        dur = len(x) / SR
        if dur < 0.15:
            continue
        rel = str(p.relative_to(folder))
        if dur <= MAX_SINGLE:
            parts = [(0.0, dur, None)]
        else:
            parts = [(a, b, k) for k, (a, b) in enumerate(_pieces(x), 1)]
        for a, b, k in parts:
            seg = x[int(a * SR):int(b * SR)]
            # la huella empieza donde empieza a sonar (sin el silencio del principio)
            lv = np.abs(seg)
            on = np.flatnonzero(lv > 0.05 * (lv.max() + 1e-9))
            s0 = int(on[0]) if len(on) else 0
            hk, ht = hashes(seg[s0:s0 + int(TPL_MAX * SR)], per_s=40.0)
            if len(hk) < 12:                             # casi sin picos (muy corto o muy suave): no se reconoce
                continue
            sounds.append({"id": rel + (f"#{k}" if k else ""), "file": str(p), "off": round(a, 3),
                           "dur": round(b - a, 3) if k else 0.0, "lead": s0 / SR,
                           "name": _nice_name(p.stem) + (f" #{k}" if k else ""), "hk": hk, "ht": ht,
                           "db": float(10 * np.log10(np.mean(seg[s0:] ** 2) + 1e-12)), "single": k is None})
    _LIB.update(sig=sig, sounds=sounds)
    return sounds


# ------------------------------------------------------------------ buscar tus sonidos en un clip
def _index(sounds: list[dict]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Todas las parejas de picos de la biblioteca, ordenadas por clave (para buscarlas de golpe)."""
    if _LIB.get("idx_for") is not sounds:
        k = np.concatenate([s["hk"] for s in sounds])
        t = np.concatenate([s["ht"] for s in sounds])
        i = np.concatenate([np.full(len(s["hk"]), n, np.int32) for n, s in enumerate(sounds)])
        o = np.argsort(k, kind="stable")
        _LIB.update(idx_for=sounds, idx=(k[o], t[o], i[o]))
    return _LIB["idx"]


def detect(x: np.ndarray, sounds: list[dict], min_hits: int = 6, min_share: float = 0.05) -> list[dict]:
    """Dónde suena cada sonido de tu biblioteca en este audio: [{"i" (índice del sonido), "t" (s), "score"
    (parejas de picos que coinciden en su sitio), "share" (qué parte de la huella del sonido está), "gain" (dB)}]."""
    if not sounds or len(x) < SR // 2:
        return []
    ck, ct = hashes(x)
    if not len(ck):
        return []
    lk, lt, li = _index(sounds)
    lo, hi = np.searchsorted(lk, ck, "left"), np.searchsorted(lk, ck, "right")
    m = hi > lo
    if not m.any():
        return []
    rep = (hi - lo)[m]
    cidx = np.repeat(np.flatnonzero(m), rep)
    lidx = np.concatenate([np.arange(a, b) for a, b in zip(lo[m], hi[m])])
    snd, off = li[lidx], ct[cidx].astype(np.int64) - lt[lidx]
    code = snd.astype(np.int64) * 1_000_000 + (off + 500_000)
    u, cnt = np.unique(code, return_counts=True)
    # un desfase de ±1 columna es el mismo sitio (el redondeo de los picos)
    cnt3 = cnt.copy()
    for d in (-1, 1):
        j = np.searchsorted(u, u + d)
        ok = (j < len(u)) & (u[np.minimum(j, len(u) - 1)] == u + d)
        cnt3[ok] += cnt[j[ok]]
    hits = []
    for c, n in zip(u[np.argsort(-cnt3)], np.sort(cnt3)[::-1]):
        i, o = int(c // 1_000_000), int(c % 1_000_000) - 500_000
        share = n / max(1, len(sounds[i]["hk"]))
        if n < min_hits:
            break
        if share < min_share or o < -5:
            continue
        if any(h["i"] == i and abs(h["o"] - o) <= 30 for h in hits):
            continue
        hits.append({"i": i, "o": o, "score": int(n), "share": round(float(share), 3)})
    # el mismo instante con dos sonidos (p. ej. el suelto y su copia en una recopilación): el que más coincide; si
    # empatan, el archivo suelto
    hits.sort(key=lambda h: (-h["share"], not sounds[h["i"]]["single"]))
    keep: list[dict] = []
    for h in hits:
        if all(abs(h["o"] - k["o"]) > 25 for k in keep):
            keep.append(h)
    rms = lambda a: float(10 * np.log10(np.mean(a ** 2) + 1e-12))       # noqa: E731
    out = []
    for h in keep:
        s = sounds[h["i"]]
        t = h["o"] * HOP / SR - s["lead"]
        seg = x[max(0, int((t + s["lead"]) * SR)):max(0, int((t + s["lead"]) * SR)) + int(min(2.0, s["dur"] or 2.0) * SR)]
        gain = (rms(seg) - s["db"]) if len(seg) else 0.0
        out.append({"i": h["i"], "t": round(max(0.0, t), 3), "score": h["score"], "share": h["share"],
                    "gain": round(gain, 1)})
    return sorted(out, key=lambda h: h["t"])


# ------------------------------------------------------------------ al milímetro
_WAVE: dict = {}


def _onda(s: dict) -> np.ndarray:
    """El principio del sonido (0,35 s desde que empieza a sonar), para encontrarlo en el clip a la muestra exacta."""
    k = (s["file"], s["off"], s.get("lead", 0.0))
    if k not in _WAVE:
        try:
            _WAVE[k] = load_audio(s["file"], start=s["off"] + s.get("lead", 0.0), dur=0.35)
        except Exception:  # noqa: BLE001
            _WAVE[k] = np.zeros(0, np.float32)
    return _WAVE[k]


def afinar(x: np.ndarray, s: dict, t: float, win: float = 0.05) -> tuple[float, float]:
    """El segundo exacto (a 1/16000 s) en que empieza el sonido `s` en el audio `x`, cerca de `t` (±`win`): se compara
    la forma de onda del sonido con la del clip. Devuelve (segundo, parecido 0..1); si no se parece, el `t` de antes."""
    w = _onda(s)
    if len(w) < 400:
        return t, 0.0
    on = t + s.get("lead", 0.0)
    i0 = int(max(0.0, on - win) * SR)
    seg = x[i0:i0 + int(2 * win * SR) + len(w)]
    if len(seg) < len(w) + 10:
        return t, 0.0
    n = 1 << int(np.ceil(np.log2(len(seg) + len(w))))
    c = np.fft.irfft(np.fft.rfft(seg, n) * np.conj(np.fft.rfft(w, n)), n)[:len(seg) - len(w) + 1]
    e = np.sqrt(np.convolve(seg ** 2, np.ones(len(w)), "valid")[:len(c)] * float(np.sum(w ** 2)) + 1e-12)
    r = c / e
    k = int(np.argmax(r))
    if r[k] < 0.25:          # tu voz o el juego lo tapan demasiado: se queda la huella (±16 ms)
        return t, float(max(0.0, r[k]))
    return round((i0 + k) / SR - s.get("lead", 0.0), 4), float(r[k])


def _afinar_hits(clip: str, res: dict, sounds: list[dict]) -> bool:
    """Pasa los golpes de un clip al segundo exacto (una vez; queda en la caché)."""
    by_id = {s["id"]: s for s in sounds}
    if res.get("fino") or not res.get("hits"):
        return False
    x = load_audio(clip)
    for h in res["hits"]:
        s = by_id.get(h.get("id"))
        if s is not None:
            h["t"], h["fit"] = afinar(x, s, float(h["t"]))
    res["fino"] = 1
    return True


# ------------------------------------------------------------------ aprender (de tus clips)
def learn(clips: list[str], folder: str, settings, progress: Callable[[float, str], None] | None = None,
          log: Callable[[str], None] = print, cancel=None) -> dict:
    """Escucha tus clips y apunta cada vez que suena uno de tus sonidos, con su contexto. Devuelve lo aprendido
    (va al estilo: `profile.sfx`). Lo de cada clip va a la caché: volver a aprender es casi instantáneo."""
    from .config import cache_dir
    from .media import file_key

    sounds = library(folder, log)
    if not sounds:
        raise RuntimeError("No encontré sonidos (.mp3, .wav…) en esa carpeta.")
    n_single = sum(1 for s in sounds if s["single"])
    log(f"🔊 Tu biblioteca: {len(sounds)} sonidos ({n_single} archivos sueltos"
        + (f" y {len(sounds) - n_single} sacados de recopilaciones" if len(sounds) > n_single else "") + ")")
    sig = library_signature(folder)
    uses, per_clip, clip_secs, recent_w = [], [], 0.0, []
    for n, clip in enumerate(clips):
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Cancelado")
        if progress:
            progress(n / max(1, len(clips)), f"Escuchando tus sonidos en tus clips {n + 1}/{len(clips)}…")
        try:
            cp = cache_dir() / f"{file_key(clip)}.sfx{sig}.json"
            if cp.exists():
                res = json.loads(cp.read_text(encoding="utf-8"))
                if _afinar_hits(clip, res, sounds):       # caché de antes: al segundo exacto, una sola vez
                    cp.write_text(json.dumps(res), encoding="utf-8")
            else:
                x = load_audio(clip)
                hits = detect(x, sounds)
                res = {"dur": len(x) / SR, "hits": [{**h, "id": sounds[h["i"]]["id"]} for h in hits]}
                for h in res["hits"]:
                    h["t"], h["fit"] = afinar(x, sounds[h["i"]], float(h["t"]))
                res["fino"] = 1
                cp.write_text(json.dumps(res), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ {Path(clip).name}: {e}")
            continue
        dur = max(1.0, res["dur"])
        clip_secs += dur
        per_clip.append(len(res["hits"]))
        if not res["hits"]:
            continue
        words = _clip_words(clip, settings)
        zr = _zooms_of(clip)
        for h in res["hits"]:
            t = h["t"]
            before = " ".join(w for s, e, w in words if t - 4.5 <= e <= t + 0.2)[-160:]
            after = " ".join(w for s, e, w in words if t < s <= t + 2.5)[:80]
            ends = [e for s, e, w in words if e <= t + 0.2]
            # dónde exactamente: cuánto después de que acaba la última palabra (o encima de una palabra)
            dw = round(t - ends[-1], 3) if ends and t - ends[-1] < 3.0 else None
            habla = any(s + 0.05 < t < e - 0.05 for s, e, w in words)
            uses.append({"id": h["id"], "t": round(t, 3), "pos": round(t / dur, 3), "start": t < 0.8,
                         "end": dur - t < 3.0, "before": before, "after": after, "gain": h["gain"],
                         "dw": dw, "habla": habla,
                         "zoom": any(abs(e["t"] - t) <= 0.12 for e in zr.get("events", []) if e["dir"] > 0)
                         if zr else None,
                         "cut": any(abs(c - t) <= 0.1 for c in zr.get("cuts", [])) if zr else None,
                         "clip": Path(clip).stem[:80], "mtime": Path(clip).stat().st_mtime})
    if progress:
        progress(1.0, "Sonidos aprendidos")
    by_id = {s["id"]: s for s in sounds}
    count = Counter(u["id"] for u in uses)
    used = {}
    for sid, c in count.most_common():
        s = by_id[sid]
        g = [u["gain"] for u in uses if u["id"] == sid]
        mine = [u for u in uses if u["id"] == sid]
        dws = [u["dw"] for u in mine if u.get("dw") is not None]
        used[sid] = {"file": s["file"], "off": s["off"], "dur": s["dur"], "name": s["name"], "n": c,
                     "gain": float(np.median(g)), "start": sum(1 for u in mine if u["start"]),
                     "end": sum(1 for u in mine if u["end"]), "lead": s.get("lead", 0.0),
                     # al milímetro: cuánto después del final de la palabra lo pones, y si va con zoom o con corte
                     "dw": float(np.median(dws)) if dws else None,
                     "habla": sum(1 for u in mine if u.get("habla")) / max(1, len(mine)),
                     "zoom": sum(1 for u in mine if u.get("zoom")) / max(1, len(mine)),
                     "cut": sum(1 for u in mine if u.get("cut")) / max(1, len(mine))}
    uses.sort(key=lambda u: -u["mtime"])
    with_sfx = sum(1 for k in per_clip if k)
    all_dw = [u["dw"] for u in uses if u.get("dw") is not None]
    out = {"library": folder, "sig": sig, "sounds": used, "uses": uses[:800], "n_clips": len(per_clip),
           "share": with_sfx / max(1, len(per_clip)), "rate": len(uses) * 60 / max(1.0, clip_secs),
           "rate_used": len(uses) * 60 / max(1.0, clip_secs * with_sfx / max(1, len(per_clip))),
           "dw": float(np.median(all_dw)) if all_dw else 0.1,
           "habla": sum(1 for u in uses if u.get("habla")) / max(1, len(uses)),
           "con_zoom": (sum(1 for u in uses if u.get("zoom")) / max(1, sum(1 for u in uses if u.get("zoom") is not None)))
           if any(u.get("zoom") is not None for u in uses) else None}
    for line in describe(out):
        log(line)
    return out


def _zooms_of(clip: str) -> dict:
    """Los zooms ya vistos en ese clip (de la caché de zooms.py), para saber si juntas sonido y zoom."""
    try:
        from . import zooms
        p = zooms._dir() / f"{zooms._clave(Path(clip))}.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:  # noqa: BLE001
        return {}


def _clip_words(clip: str, settings) -> list[tuple[float, float, str]]:
    """Lo que se dice en un clip tuyo (de la caché del entrenamiento; si no está, sin palabras)."""
    from .config import cache_dir
    from .media import file_key

    c = cache_dir() / f"{file_key(clip)}.{settings.whisper_model}.{settings.language}.json"
    if not c.exists():
        return []
    try:
        segs = json.loads(c.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    out = []
    for s in segs:
        ws = s.get("words") or []
        if ws:
            out += [(float(w.get("start", s["start"])), float(w.get("end", s["end"])), str(w.get("text", w.get("word", ""))).strip())
                    for w in ws]
        else:
            out.append((float(s["start"]), float(s["end"]), str(s.get("text", "")).strip()))
    return out


def describe(sfx: dict | None) -> list[str]:
    if not sfx:
        return []
    if not sfx.get("sounds"):
        return ["🔊 No encontré los sonidos de esa carpeta en tus clips (¿es la carpeta correcta?)"]
    top = list(sfx["sounds"].values())[:6]
    out = [f"🔊 Tus efectos: en el {sfx['share']:.0%} de tus clips pones alguno (~{sfx['rate_used']:.1f} por minuto "
           f"cuando los usas), {len(sfx['sounds'])} sonidos distintos de tu carpeta",
           "   los que más: " + ", ".join(f"{s['name']} ({s['n']})" for s in top)]
    if sfx.get("dw") is not None and "habla" in sfx:
        out.append(f"   cuándo: ~{sfx['dw'] * 1000:.0f} ms después de acabar la frase que remarcas"
                   + (f"; el {sfx['habla']:.0%} encima de lo que dices" if sfx["habla"] >= 0.1 else "")
                   + (f"; el {sfx['con_zoom']:.0%} junto con un zoom" if sfx.get("con_zoom") else ""))
    return out


# ------------------------------------------------------------------ usar (en un clip nuevo)
def system_text(sfx: dict, max_sounds: int = 40, per_sound: int = 3) -> str:
    """Tus sonidos con ejemplos REALES de cuándo los usas: la parte fija que la IA recuerda de un clip al siguiente."""
    lines = []
    for sid, s in list(sfx["sounds"].items())[:max_sounds]:
        ex = [u for u in sfx["uses"] if u["id"] == sid and (u["before"] or u["start"])][:per_sound]
        where = []
        if s["start"] >= max(2, 0.4 * s["n"]):
            where.append("suele ir al empezar el clip")
        if s["end"] >= max(2, 0.4 * s["n"]):
            where.append("suele ir al final")
        lines.append(f"• «{s['name']}» (lo usaste {s['n']} veces{'; ' + ', '.join(where) if where else ''})"
                     + "".join(f"\n    justo antes se decía: «{u['before'][-110:] or '(al empezar)'}»" for u in ex))
    return ("El streamer pone en sus clips efectos de sonido de SU biblioteca. Estos son los que usa y ejemplos reales "
            "de lo que se decía justo antes de cada uno:\n" + "\n".join(lines) + "\n\n"
            f"En el {sfx['share']:.0%} de sus clips pone alguno; cuando los pone, unos {sfx['rate_used']:.1f} por minuto. "
            "Los pone para remarcar un chiste, un fallo, un susto, una reacción o un momento épico, nunca encima de una "
            "frase importante.")


def place_llm(llm_model, lines: list[tuple[float, str]], dur: float, sfx: dict, about: str = "") -> list[dict]:
    """La IA elige qué sonidos poner y en qué segundo del clip (contado desde su inicio)."""
    from . import llm as L

    names = {s["name"].lower(): sid for sid, s in sfx["sounds"].items()}
    most = max(1, int(round(sfx.get("rate_used", 2.0) * dur / 60 + 0.5)))
    listing = "\n".join(f"[{t:.1f}] {x}" for t, x in lines)
    prompt = (f"Este es un clip de {dur:.0f} s{(' («' + about + '»)') if about else ''}. Lo que se dice, con su segundo "
              "dentro del clip; entre paréntesis lo que se OYE cuando nadie habla:\n\n"
              f"{listing}\n\n"
              f"Elige dónde pondría el streamer sus efectos de sonido (de SU lista) en este clip: como mucho {most}, "
              "justo DESPUÉS de lo que remarcan (el remate, el fallo, el grito), sin tapar lo que se dice. Si este clip "
              "no los necesita, lista vacía.\n"
              'Responde solo JSON: {"e": [{"t": 12.5, "s": "nombre exacto del sonido", "p": "por qué (máx. 6 '
              'palabras)"}]}')
    system = L.SYSTEM_EDITOR + "\n\n" + system_text(sfx)
    try:
        data = json.loads(llm_model.chat(system, prompt, max_tokens=260, temperature=0.3, json_mode=True))
    except Exception:  # noqa: BLE001
        return []
    out = []
    for e in (data.get("e") or []) if isinstance(data, dict) else []:
        try:
            t = float(e.get("t"))
        except (TypeError, ValueError):
            continue
        sid = names.get(str(e.get("s", "")).strip().lower().strip("«»\"'"))
        if sid is None:     # el nombre con alguna letra cambiada: el más parecido
            import difflib
            m = difflib.get_close_matches(str(e.get("s", "")).lower(), list(names), n=1, cutoff=0.75)
            sid = names[m[0]] if m else None
        if sid is None or not (0.0 <= t <= dur - 0.3) or any(abs(t - o["t"]) < 2.0 for o in out):
            continue
        out.append({"t": round(t, 2), "id": sid, "why": str(e.get("p", ""))[:60]})
        if len(out) >= most:
            break
    return out


def place_rules(words, energy: np.ndarray, hop: float, a: float, b: float, sfx: dict, seed: int = 0) -> list[dict]:
    """Sin IA: tus sonidos en los momentos más fuertes del clip (picos de volumen), eligiendo el sonido cuyo
    contexto aprendido (lo que se decía antes) más se parece a lo que se dice ahí."""
    import random

    from .effects import strong_moments

    rnd = random.Random(seed)
    if rnd.random() > max(0.15, sfx.get("share", 0.5)):
        return []
    most = max(1, int(round(sfx.get("rate_used", 2.0) * (b - a) / 60)))
    moments = strong_moments(energy, hop, a, b, max_n=most, min_gap=4.0)
    ids = list(sfx["sounds"])
    pop = np.array([sfx["sounds"][i]["n"] for i in ids], float)
    ctx = {i: Counter(w for u in sfx["uses"] if u["id"] == i for w in re.findall(r"\w{4,}", u["before"].lower()))
           for i in ids}
    out = []
    for t in moments:
        said = Counter(re.findall(r"\w{4,}", " ".join(w.text for w in words if a + t - 4.5 <= w.end <= a + t + 0.2).lower()))
        sc = [p * (1 + 3 * sum(min(said[k], ctx[i][k]) for k in said) / (1 + sum(said.values())))
              for i, p in zip(ids, pop)]
        sid = rnd.choices(ids, weights=sc, k=1)[0]
        out.append({"t": round(t, 2), "id": sid, "why": ""})
    return out


def snap(plan: list[dict], words, a: float, sfx: dict, dur: float) -> list[dict]:
    """Al milímetro: cada sonido se pega donde lo pones tú — justo después del final de la palabra que remata, con
    TU separación (la de ese sonido si lo has usado bastante; si no, la de todos tus sonidos). Si sueles ponerlos
    encima de lo que dices, se deja donde está."""
    out = []
    for e in plan:
        s = sfx["sounds"].get(e["id"]) or {}
        t = float(e["t"])
        if t > 0.05 and float(s.get("habla", sfx.get("habla", 0.0)) or 0.0) < 0.5:
            dw = s.get("dw") if s.get("n", 0) >= 3 and s.get("dw") is not None else sfx.get("dw", 0.1)
            dw = float(np.clip(dw if dw is not None else 0.1, -0.2, 1.0))
            ends = [w.end - a for w in words if a <= w.end and abs((w.end - a) + dw - t) <= 0.9]
            if ends:
                t = min(ends, key=lambda x: abs(x + dw - t)) + dw
        if any(abs(t - o["t"]) < 0.6 for o in out):
            continue
        out.append(dict(e, t=round(float(np.clip(t, 0.0, max(0.0, dur - 0.3))), 3)))
    return out


def to_extras(plan: list[dict], sfx: dict) -> list[tuple]:
    """El plan → lo que necesita el render: (segundo desde el inicio del clip, archivo, volumen, desde, duración)."""
    out = []
    for e in plan:
        s = sfx["sounds"].get(e["id"])
        if not s or not Path(s["file"]).exists():
            continue
        vol = float(np.clip(10 ** (s.get("gain", -6.0) / 20), 0.2, 1.2))
        out.append((max(0.0, e["t"]), s["file"], round(vol, 2), s.get("off", 0.0), s.get("dur", 0.0)))
    return out

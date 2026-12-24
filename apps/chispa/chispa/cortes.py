"""Tus cortes: cómo quitas los silencios y pegas trozos del directo (aprendido viendo tus clips) y cómo se
aplica eso a un clip nuevo con la opción «Cortes como los míos».

Aprender: tu cámara (o la imagen entera) es continua en el directo, así que un salto brusco de un fotograma al
siguiente es un corte TUYO. Con eso y lo que se dice en el clip (tiempos de cada palabra) se sabe cada cuánto
cortas, cuánto silencio dejas entre frases y en qué clips no cortas (los de acción, donde lo que importa pasa en
pantalla).

Aplicar: dentro de cada clip se quitan los silencios entre frases más largos de lo que tú dejas, salvo que en ese
rato pase algo (disparos, golpes, gritos, risas, cambio de escena), y los trozos aburridos que marque la IA.
"""
from __future__ import annotations

import json
import re
from typing import Callable

import numpy as np

SCAN_VERSION = 2         # 2: además de tus cortes, si el clip empieza con un gancho (ganchos.py)
DEFAULT_EDIT = {"pause_max": 0.5, "pad": 0.12, "tight_wps": 1.2}
TIGHT_CPM = 2.0          # un clip con 2+ cortes por minuto es un clip «cortado» (sin silencios)
TOP = 0.32               # franja de arriba (tu cámara en el formato cámara arriba + juego abajo)
LONG_GAP = 1.5           # un silencio de 1,5 s o más jugando: suele ser acción (no una pausa al hablar)
MIN_PIECE = 1.0          # ningún trozo suelto más corto que esto entre dos cortes
REACT_KEEP = 3.0         # si reaccionas justo después de un silencio, sus últimos 3 s se quedan
SETUP_KEEP = 2.5         # si avisas justo antes («ahí viene»), sus primeros 2,5 s se quedan
# reaccionar a lo que acaba de pasar (muertes, bajas, golpes, sustos)
REACT = re.compile(r"\b(m[aá]t[oóaeé]\w*|mataron|matamos|muert\w*|mor[ií]\w*|me (dio|dieron|baj\w+|tumb\w+|revent\w+|"
                   r"agarr\w+|carg\w+|chinga\w+|pegaron|volaron)|cabeza|headshot|granada|explot\w*|kill\w*|baja|bajas|"
                   r"derrib\w*|ca[ií]do|me ca[ií]|uy+|no{2,}|wo+w|qu[eé] (fue|pas[oó])|qui[eé]n (me|fue|era)|"
                   r"le di|le pegu[eé]|pegu[eé]|herid\w*|revent\w*|lo tengo|est[aá] muerto|ya (est[aá]|qued[oó])|"
                   r"dispar\w*|balazo\w*|tiro|tiros|plomo|madrazo\w*|choqu\w+|choc[oó])\b", re.I)
# avisar de lo que va a pasar
SETUP = re.compile(r"\b(escuch\w+|oigo|o[ií]|pasos|ah[ií] (va|vien\w+|est[aá]\w*)|vien(e|en)|enemig\w*|jugador\w*|"
                   r"cuidado|ataca\w*|dispar\w*|recarg\w*|prepar\w+|alguien|est[aá]n ah[ií])\b", re.I)


# ---------------------------------------------------------------- aprender (de tus clips ya editados)
def scan_cuts(path: str) -> dict:
    """Una pasada rápida por un clip tuyo: en qué segundos cortaste y si empieza con un gancho. Va a la caché (no
    se repite al reentrenar)."""
    from .config import cache_dir
    from .ganchos import detect_hook
    from .media import file_key

    cp = cache_dir() / f"{file_key(path)}.cortes{SCAN_VERSION}.json"
    if cp.exists():
        try:
            return json.loads(cp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    ts, top, rest, tt, thumbs = _frame_diffs(path)
    cuts = detect_cuts(ts, top, rest)
    try:
        hook = detect_hook(tt, thumbs, cuts)
    except Exception:  # noqa: BLE001
        hook = None
    res = {"cuts": cuts, "dur": float(ts[-1]) if len(ts) else 0.0, "hook": hook}
    cp.write_text(json.dumps(res), encoding="utf-8")
    return res


def _frame_diffs(path: str):
    """Cuánto cambia la imagen de un fotograma al siguiente: arriba (tu cámara) y en el resto. Y, en la misma
    pasada, miniaturas de todo el clip (15 por segundo) para saber si empieza con un gancho."""
    import av

    from .ganchos import THUMB_FPS

    ts, top, rest, tt, thumbs = [], [], [], [], []
    prev = None
    last = -1.0
    with av.open(path) as c:
        vs = c.streams.video[0]
        cc = vs.codec_context
        cc.thread_type = "AUTO"
        w = 54
        h = max(16, int(round(w * (cc.height or 16) / max(1, cc.width or 9))))
        k = max(1, int(h * TOP))
        for fr in c.decode(vs):
            if fr.time is None:
                continue
            g = fr.to_ndarray(width=w, height=h, format="gray").astype(np.float32)
            t = float(fr.time)
            if prev is not None:
                d = np.abs(g - prev)
                ts.append(t)
                top.append(float(d[:k].mean()))
                rest.append(float(d[k:].mean()))
            if t - last >= 1.0 / THUMB_FPS - 1e-3:
                tt.append(t)
                thumbs.append(((g[0::2, 0::2] + g[1::2, 0::2] + g[0::2, 1::2] + g[1::2, 1::2]) / 4).astype(np.uint8)
                              if h % 2 == 0 else g[::2, ::2].astype(np.uint8))
                last = t
            prev = g
    th = np.stack(thumbs) if thumbs else np.zeros((0, 1, 1), np.uint8)
    o = np.argsort(tt)
    return np.array(ts), np.array(top, np.float32), np.array(rest, np.float32), np.array(tt)[o], th[o]


def detect_cuts(ts: np.ndarray, top: np.ndarray, rest: np.ndarray) -> list[float]:
    """Saltos en la franja de arriba (tu cámara, que en el directo es continua) que destacan muchísimo sobre el
    movimiento normal de ese momento y que están solos: un giro de cabeza cambia varios fotogramas seguidos, un
    corte solo uno. Los fotogramas repetidos (juego a menos fps que el vídeo) no cuentan como «movimiento normal».
    Comprobado a ojo con tus clips de GTA 6: lo que marca son cortes de verdad."""
    x = np.asarray(top, np.float64)
    n = len(x)
    if n < 12:
        return []
    moving = x > 0.15
    base = np.empty(n)
    for i in range(n):          # movimiento normal: p80 de ±0,5 s alrededor (sin el propio fotograma)
        lo, hi = max(0, i - 30), min(n, i + 31)
        w = np.concatenate([x[lo:i][moving[lo:i]], x[i + 1:hi][moving[i + 1:hi]]])
        base[i] = np.percentile(w, 80) if len(w) >= 5 else 0.5
    nb = np.maximum(np.r_[0.0, x[:-1]], np.r_[x[1:], 0.0])
    hit = (x >= 5.0 * np.maximum(base, 0.5)) & (x >= 3.0 * np.maximum(nb, 0.3)) & (x >= 2.0)
    out: list[float] = []
    for i in np.flatnonzero(hit):
        t = float(ts[i])
        if t < 0.2 or t > ts[-1] - 0.2 or (out and t - out[-1] < 0.25):
            continue
        out.append(round(t, 3))
    return out


def clip_edit(cuts: list[float], dur: float, words) -> dict:
    """Lo que cuenta de UN clip tuyo: cuántos cortes, cuánto duran los trozos y qué silencios dejas."""
    ws = [(float(w.start), float(w.end)) for w in words]
    gaps = [(p[1], q[0]) for p, q in zip(ws, ws[1:])]
    lens = [max(0.0, g1 - g0) for g0, g1 in gaps]
    at_cut = []
    for c in cuts:                      # el silencio que dejaste alrededor de cada corte
        for g0, g1 in gaps:
            if g0 - 0.08 <= c <= g1 + 0.08:
                at_cut.append(round(max(0.0, g1 - g0), 3))
                break
    d = max(1.0, dur)
    return {"dur": round(dur, 2), "cuts": len(cuts), "cpm": len(cuts) * 60 / d, "words": len(ws), "wps": len(ws) / d,
            "gap_p90": float(np.percentile(lens, 90)) if len(lens) >= 5 else None, "at_cut": at_cut[:40],
            "seg": float(np.median(np.diff([0.0, *cuts, d])))}


def _wmedian(x, w) -> float:
    x, w = np.asarray(x, float), np.asarray(w, float)
    o = np.argsort(x)
    c = np.cumsum(w[o])
    return float(x[o][np.searchsorted(c, c[-1] / 2)])


def _stump(wps, tight, w) -> float:
    """Palabras por segundo a partir de las que cortas: el umbral que mejor separa tus clips cortados de los que
    dejas enteros (los de acción o paisaje, donde casi no hablas)."""
    wps, tight, w = np.asarray(wps, float), np.asarray(tight, bool), np.asarray(w, float)
    best, thr = 0.0, None
    for t in np.unique(np.round(np.quantile(wps, np.linspace(0.05, 0.95, 37)), 2)):
        pred = wps >= t
        tpr = (w * (pred & tight)).sum() / max(1e-9, (w * tight).sum())
        tnr = (w * (~pred & ~tight)).sum() / max(1e-9, (w * ~tight).sum())
        if 0.5 * (tpr + tnr) > best:
            best, thr = 0.5 * (tpr + tnr), float(t)
    if thr is None or best < 0.6:      # no hay una frontera clara: cortas casi siempre que hablas
        thr = float(np.quantile(wps[tight], 0.15)) if tight.any() else DEFAULT_EDIT["tight_wps"]
    return float(np.clip(thr, 0.3, 3.0))


def learn_edit(stats: list, weights) -> dict:
    """Tu forma de cortar, de todos tus clips (los recientes pesan más)."""
    pairs = [(s, float(w)) for s, w in zip(stats, weights) if s and s.get("dur", 0) >= 8]
    if len(pairs) < 5:
        return {}
    S = [s for s, _ in pairs]
    W = np.array([w for _, w in pairs]) + 1e-6
    tight = np.array([s["cpm"] >= TIGHT_CPM and s["words"] >= 12 for s in S])
    out = {"n": len(S), "n_tight": int(tight.sum()), "share": float(np.average(tight, weights=W)),
           "cpm": float(np.average([s["cpm"] for s in S], weights=W)), "ok": False}
    if tight.sum() < 3:
        return out
    T = [s for s, t in zip(S, tight) if t]
    WT = W[tight]
    p90 = [(s["gap_p90"], w) for s, w in zip(T, WT) if s.get("gap_p90") is not None]
    pm = _wmedian([x for x, _ in p90], [w for _, w in p90]) if p90 else DEFAULT_EDIT["pause_max"]
    ac = [x for s in T for x in s.get("at_cut", []) if x <= 1.5]      # solo cortes en mitad de la conversación
    out.update(
        ok=True,
        pause_max=round(float(np.clip(pm, 0.15, 1.2)), 2),
        # al menos 0,1 s: los tiempos de cada palabra tienen algo de margen y no queremos comernos el final
        pad=round(float(np.clip(np.median(ac) / 2, 0.1, 0.3)), 3) if len(ac) >= 5 else DEFAULT_EDIT["pad"],
        cpm_tight=float(np.average([s["cpm"] for s in T], weights=WT)),
        cpm_hi=float(np.quantile([s["cpm"] for s in T], 0.75)),
        seg=float(np.median([s["seg"] for s in T])),
        tight_wps=round(_stump([s["wps"] for s in S], tight, W), 2),
    )
    return out


def describe_edit(e: dict) -> list[str]:
    if not e:
        return []
    if not e.get("ok"):
        return [f"✂️ Casi no cortas: solo el {e.get('share', 0):.0%} de tus clips tiene cortes"]
    out = [f"✂️ Tus cortes: en el {e['share']:.0%} de tus clips quitas los silencios (~{e['cpm_tight']:.0f} cortes/min, "
           f"trozos de ~{e['seg']:.0f} s)",
           f"   dejas pausas de hasta {e['pause_max']:.1f} s; cortas cuando hablas (≥{e['tight_wps']:.1f} palabras/s) "
           "y no cuando lo importante pasa en pantalla"]
    return out + describe_sil(e.get("sil") or {})


# ---------------------------------------------------------------- los silencios que NO cortas (aprendido)
SIL_VERSION = 1
SIL_MIN = 1.0            # un silencio de 1 s o más (más que una pausa entre palabras)


def silences_of(cuts: list[float], dur: float, words, action: np.ndarray, hop: float) -> dict | None:
    """Los silencios que DEJASTE en un clip tuyo (sin ningún corte dentro) y cuánta acción había en cada uno,
    comparada con el resto del clip («rank»: 0,9 = más acción que el 90 % del clip). Así se aprende qué silencios
    no cortas tú (un tiroteo, una persecución…) en vez de suponerlo."""
    ws = list(words)
    act = np.asarray(action, np.float64)
    if len(ws) < 6 or len(act) < 8 or hop <= 0:
        return None
    kept = []
    for i, (p, q) in enumerate(zip(ws, ws[1:])):
        g0, g1 = float(p.end), float(q.start)
        if g1 - g0 < SIL_MIN:
            continue
        if any(g0 - 0.1 <= c <= g1 + 0.1 for c in cuts):     # aquí cortaste: no es un silencio que dejaste
            continue
        i0, i1 = max(0, int(g0 / hop)), min(len(act), int(np.ceil(g1 / hop)))
        if i1 <= i0:
            continue
        lv = float(act[i0:i1].mean())
        after = " ".join(getattr(w, "text", "") for w in ws[i + 1:i + 5]).lower()
        kept.append([round(g1 - g0, 2), round(float((act <= lv).mean()), 3), 1 if REACT.search(after) else 0])
    return {"v": SIL_VERSION, "dur": round(float(dur), 2), "cuts": len(cuts), "kept": kept}


def _wq(x, w, q: float) -> float:
    x, w = np.asarray(x, float), np.asarray(w, float)
    o = np.argsort(x)
    c = np.cumsum(w[o])
    return float(x[o][min(len(x) - 1, np.searchsorted(c, q * c[-1]))])


def learn_sil(sils: list, weights) -> dict:
    """De tus clips con cortes: cuántos silencios largos dejas por minuto, cuánta acción tienen comparada con el
    resto del clip y cuánto duran. Es lo que luego decide qué silencios se quedan enteros."""
    pairs = [(s, float(w)) for s, w in zip(sils, weights)
             if s and s.get("dur", 0) >= 8 and s.get("cuts", 0) * 60 / max(1.0, s["dur"]) >= TIGHT_CPM]
    if len(pairs) < 5:
        return {"v": SIL_VERSION, "ok": False, "n": len(pairs)}
    ranks, lens, wr, react = [], [], [], []
    num = den = 0.0
    for s, w in pairs:
        longs = [k for k in s.get("kept", []) if k[0] >= LONG_GAP]
        num += w * len(longs)
        den += w * max(1.0, s["dur"]) / 60
        for k in longs:
            lens.append(k[0]); ranks.append(k[1]); react.append(k[2]); wr.append(w)
    out = {"v": SIL_VERSION, "n": len(pairs), "n_sil": len(ranks), "rate": round(num / max(1e-9, den), 3), "ok": False}
    if len(ranks) < 8:
        return out
    out.update(ok=True,
               rank=round(_wq(ranks, wr, 0.25), 3),          # lo normal en los que dejas: más acción que esto
               rank_med=round(_wq(ranks, wr, 0.5), 3),
               len=round(_wq(lens, wr, 0.9), 2),             # y duran como mucho esto (casi siempre)
               react=round(float(np.average(react, weights=wr)), 3))
    return out


def describe_sil(s: dict) -> list[str]:
    if not s or not s.get("ok"):
        return []
    cual = ("suelen ser los de más acción del clip (tiroteos, choques…)" if s["rank_med"] >= 0.6 else
            "con acción o sin ella: los dejas por lo que pasa, no por el ruido")
    return [f"   🔫 los silencios que NO cortas (de {s['n']} clips): dejas ~{s['rate']:.1f} por minuto, de hasta "
            f"{s['len']:.0f} s; {cual}"]


# ---------------------------------------------------------------- aplicar (a un clip nuevo)
def for_stream(edit: dict | None, words) -> dict:
    """Tu forma de cortar, ajustada a este directo: la pausa a partir de la que se corta se sube lo justo para
    que, hablando, salgan como mucho tantos cortes por minuto como haces tú (si no, quedaría a tirones)."""
    e = dict(DEFAULT_EDIT)
    if edit and edit.get("ok"):
        e.update({k: edit[k] for k in ("pause_max", "pad", "tight_wps", "cpm_tight", "cpm_hi", "sil") if k in edit})
    e["pad"] = float(np.clip(e["pad"], 0.1, 0.3))      # sin comerse el final de las palabras
    # cortes por minuto del clip YA CORTADO, como en tus clips; la parte alta de lo que tú haces
    target = e.get("cpm_hi") or e.get("cpm_tight", 6.0) * 1.5
    gaps, talk = [], 0.0
    for w0, w1 in zip(words, words[1:]):
        g = w1.start - w0.end
        if g < 8:
            talk += w1.end - w0.end
            gaps.append(g)
    if talk > 60 and gaps:
        g = np.sort(np.array(gaps))[::-1]
        gone = np.cumsum(np.maximum(0.0, g - 2 * e["pad"]))
        k = 0                                         # cuántos silencios (de mayor a menor) se pueden quitar
        while k < len(g) and g[k] > e["pause_max"] and (k + 1) * 60 / max(1.0, talk - gone[k]) <= target:
            k += 1
        thr = g[k] if k < len(g) else e["pause_max"]  # se quitan los silencios de más de thr
        # pero hablando nunca se deja más de 1 s en silencio: en tus clips de conversación no lo dejas
        e["pause_max"] = float(np.clip(thr, e["pause_max"], max(e["pause_max"], 1.0)))
    return e


def removable_share(words, edit: dict, total: float) -> float:
    """Qué parte de un rato hablando suele irse en silencios que tú quitarías (para pedir clips algo más largos
    en el directo y que, ya cortados, duren como los tuyos)."""
    pm, pad = edit.get("pause_max", 0.5), edit.get("pad", 0.12)
    talk, gone = 0.0, 0.0
    for w0, w1 in zip(words, words[1:]):
        g = w1.start - w0.end
        if g < 8:                         # más de 8 s sin hablar ya no es una pausa en la conversación
            talk += w1.end - w0.end
            if g > pm:
                gone += max(0.0, g - 2 * pad)
    return float(np.clip(gone / talk, 0.0, 0.4)) if talk > 0 else 0.0


def _react_words(ws, i: int, after: bool) -> str:
    """Las primeras palabras tras el silencio (o las últimas antes), para ver si reaccionas a algo."""
    pick = ws[i:i + 4] if after else ws[max(0, i - 5):i]
    return " ".join(getattr(w, "text", "") for w in pick).lower()


def _protected(g0: float, g1: float, before: str, after: str) -> list[tuple[float, float]]:
    """Lo de un silencio que NO se corta aunque parezca vacío: si justo después reaccionas («me mató», «cabeza»,
    «una granada», «uy»…), lo que pasó está al final del silencio; si justo antes avisas («escucho pasos», «ahí
    viene»…), lo que viene está al principio."""
    out = []
    if REACT.search(after):
        out.append((max(g0, g1 - REACT_KEEP), g1))
    if SETUP.search(before):
        out.append((g0, min(g1, g0 + SETUP_KEEP)))
    return out


def _minus(s: float, e: float, spans, min_cut: float) -> list[tuple[float, float]]:
    """[s, e] sin los ratos `spans` (lo que pasa en pantalla): los trozos que se pueden quitar."""
    out, pos = [], s
    for x, y in sorted(spans):
        if y <= pos or x >= e:
            continue
        if x - pos >= min_cut:
            out.append((pos, x))
        pos = max(pos, y)
    if e - pos >= min_cut:
        out.append((pos, e))
    return out


def _keep_of(a: float, b: float, cuts) -> list[tuple[float, float]]:
    keep, pos = [], a
    for c in cuts:
        s, e = c[0], c[1]
        if s - pos >= 0.2:
            keep.append((pos, s))
        pos = max(pos, e)
    if b - pos >= 0.2:
        keep.append((pos, b))
    return keep


def _merge(cuts) -> list[list]:
    """Junta cortes que se tocan. Cada corte: [inicio, fin, ¿lo pidió la IA?]."""
    merged: list[list] = []
    for s, e, ia in sorted(cuts):
        if merged and s <= merged[-1][1] + 0.2:
            merged[-1][1] = max(merged[-1][1], e)
            merged[-1][2] = merged[-1][2] or ia
        else:
            merged.append([s, e, ia])
    return merged


def _sil_whole(a: float, b: float, ws, sil: dict, rank) -> set[int]:
    """Los silencios largos que se quedan ENTEROS, como haces tú (lo aprendido de tus clips, `learn_sil`): tantos
    por minuto como dejas tú, empezando por los de más acción del clip, y además los que tienen tanta acción como
    los que sueles dejar. Cada uno: el índice de la palabra de antes."""
    if not sil.get("ok") or rank is None:
        return set()
    lim = max(4.0, float(sil.get("len", 6.0)) * 1.25)
    cands = []
    for i, (w0, w1) in enumerate(zip(ws, ws[1:])):
        g = w1.start - w0.end
        if LONG_GAP <= g <= 2 * lim:
            cands.append((rank(w0.end, w1.start, a, b), i, g))
    if not cands:
        return set()
    need = float(sil.get("rate", 0.0)) * (b - a) / 60 * 0.85       # ya cortado, el clip dura algo menos
    cap = int(np.ceil(need * 1.5)) + 1
    out: set[int] = set()
    for r, i, g in sorted(cands, reverse=True):
        if len(out) >= cap:
            break
        if len(out) < round(need) and g <= 2 * lim:          # los que dejarías tú, aunque haya poca acción
            out.add(i)
        elif r >= float(sil.get("rank", 0.5)) and g <= lim:  # y los que tienen la acción de los que sueles dejar
            out.add(i)
    return out


def plan_keep(a: float, b: float, words, edit: dict, busy: Callable[[float, float], list],
              skip=()) -> list[tuple[float, float]]:
    """Qué partes de [a, b] se quedan en el clip. De cada silencio largo se quita lo muerto y se queda lo que
    pasa en pantalla (`busy` da esos ratos).

    Un silencio largo jugando casi nunca es aburrido: es cuando pasa la acción (en un tiroteo te callas). Por eso:
    - en los silencios largos (≥ 1,5 s) basta un nivel de acción normal PARA ESTE DIRECTO para quedarse (en un
      directo de disparos hay tiros todo el rato y un tiroteo no destaca sobre el resto, pero se ve y se oye);
    - si justo después reaccionas («me mató», «cabeza», «granada», «uy»…) no se corta lo que pasó antes;
    - nunca quedan trocitos sueltos de menos de 1 s entre dos cortes (se veía a saltos);
    - como mucho tantos cortes por minuto como haces tú (lo aprendido de tus clips); si salen más, se devuelven
      primero los silencios con más acción."""
    long_busy = getattr(busy, "long", None) or busy
    level = getattr(busy, "level", None)
    cuts: list[tuple[float, float, bool]] = []
    ws = [w for w in words if w.end > a and w.start < b]
    for s, e in skip:          # lo que la IA ve aburrido, salvo lo que pasa en pantalla
        s, e = max(a, s), min(b, e)
        if e - s >= 1.0:
            cuts += [(x, y, True) for x, y in _minus(s, e, long_busy(s, e), 1.0)]
    pm, pad = edit.get("pause_max", 0.5), edit.get("pad", 0.12)
    # el final de cada palabra es lo menos preciso (las «s», las vocales que se alargan): ahí más margen
    pad_end, pad_start = float(np.clip(pad + 0.08, 0.18, 0.3)), float(np.clip(pad, 0.06, 0.1))
    ahead = getattr(busy, "ahead", None)
    if len(ws) / max(1.0, b - a) >= edit.get("tight_wps", 1.2):
        whole = _sil_whole(a, b, ws, edit.get("sil") or {}, getattr(busy, "rank", None))
        for i, (w0, w1) in enumerate(zip(ws, ws[1:])):
            g0, g1 = w0.end + pad_end, w1.start - pad_start
            if w1.start - w0.end <= pm or g1 - g0 < 0.25 or i in whole:
                continue
            # antes de cortar, mira los próximos segundos: si en pantalla se viene algo (un choque, una explosión,
            # un cambio brusco), el silencio es la espera de ese momento y se queda entero
            if ahead is not None and ahead(w0.end, min(b, w0.end + getattr(busy, "ahead_s", 10.0))):
                continue
            largo = w1.start - w0.end >= LONG_GAP
            spans = list((long_busy if largo else busy)(w0.end, w1.start))     # lo que pasa en pantalla se queda
            spans += _protected(w0.end, w1.start, _react_words(ws, i + 1, False), _react_words(ws, i + 1, True))
            cuts += [(x, y, False) for x, y in _minus(g0, g1, spans, 1.0 if largo else 0.3)]
    if not cuts:
        return [(a, b)]
    merged = _merge(cuts)

    # tantos cortes por minuto como tú, como mucho: se devuelven primero los silencios con más acción
    cpm = float(edit.get("cpm_hi") or edit.get("cpm_tight", 0) * 1.5 or 10.0)
    while True:
        keep = _keep_of(a, b, merged)
        kept = sum(e - s for s, e in keep)
        allowed = max(1, int(cpm * 1.15 * kept / 60.0 + 0.5))
        gaps = [c for c in merged if not c[2]]
        if len(merged) <= allowed or not gaps:
            break
        back = max(gaps, key=lambda c: (level(c[0], c[1]) if level else 0.0) - 0.02 * (c[1] - c[0]))
        merged.remove(back)

    # sin trocitos sueltos: un trozo de menos de 1 s entre cortes se alarga con lo de justo antes (la reacción
    # suele ir después de lo que pasó)
    for _ in range(len(merged) + 2):
        keep = _keep_of(a, b, merged)
        short = next(((s, e) for s, e in keep if e - s < MIN_PIECE and (s > a or e < b)), None)
        if short is None:
            break
        s, e = short
        need = MIN_PIECE - (e - s)
        prev = next((c for c in merged if abs(c[1] - s) < 0.25), None)
        nxt = next((c for c in merged if abs(c[0] - e) < 0.25), None)
        c = prev or nxt
        if c is None:
            break
        if c is prev:
            c[1] = c[1] - need
        else:
            c[0] = c[0] + need
        if c[1] - c[0] < 0.3:
            merged.remove(c)
    return _keep_of(a, b, merged) or [(a, b)]


def screen_events(video: str, t0: float, t1: float, fps: int = 6) -> list[float]:
    """Los instantes de [t0, t1] en los que pasa algo en pantalla, mirando la imagen de verdad (6 fotogramas por
    segundo, en pequeño): un fogonazo (disparo, explosión) en el centro, el borde de la pantalla que se pone rojo de
    golpe (te dieron, te mataron) o un cambio de imagen mucho más brusco que el resto del rato (un golpe, una caída,
    una muerte). Caminar o mirar alrededor no cuenta: es el movimiento normal de ese rato."""
    import subprocess

    import cv2

    from .media import _flags, ffmpeg_exe, hw_decode_args
    w, h = 192, 108
    a = max(0.0, t0 - 1.2)          # un poco antes: para saber cómo estaba la pantalla
    if t1 - a < 0.3:
        return []
    raw, n = b"", 0
    for hw in ([hw_decode_args(), []] if hw_decode_args() else [[]]):   # con la gráfica va ~6 veces más rápido
        cmd = [ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", *hw, "-ss", f"{a:.3f}",
               "-t", f"{t1 - a:.3f}", "-i", video, "-an", "-vf", f"fps={fps},scale={w}:{h}", "-f", "rawvideo",
               "-pix_fmt", "bgr24", "-"]
        try:
            raw = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, creationflags=_flags(),
                                 timeout=120).stdout
        except Exception:  # noqa: BLE001
            raw = b""
        n = len(raw) // (w * h * 3)
        if n >= 3:
            break
    if n < 3:
        return []
    fr = np.frombuffer(raw[: n * w * h * 3], np.uint8).reshape(n, h, w, 3)
    hsv = np.stack([cv2.cvtColor(f, cv2.COLOR_BGR2HSV) for f in fr])
    H, S, V = hsv[..., 0].astype(np.int16), hsv[..., 1], hsv[..., 2]
    gray = fr.mean(axis=3)
    diff = np.r_[0.0, np.abs(np.diff(gray, axis=0)).mean(axis=(1, 2))]
    cy, cx = slice(h // 4, 3 * h // 4), slice(w // 4, 3 * w // 4)
    flash = ((V[:, cy, cx] > 230) & (S[:, cy, cx] > 90) & (H[:, cy, cx] < 35)).mean(axis=(1, 2))
    edge = np.zeros((h, w), bool)
    edge[: h // 9] = edge[-h // 9:] = True
    edge[:, : w // 10] = edge[:, -w // 10:] = True
    red = (((H < 8) | (H > 170)) & (S > 120) & (V > 60))[:, edge].mean(axis=1)
    big = max(40.0, 1.8 * float(np.median(diff[1:])))
    out, n_look = [], 0
    for k in range(1, n):
        t = a + k / fps
        if t < t0 - 0.2:
            continue
        n_look += 1
        before = slice(max(0, k - fps), k)
        # rojo de golpe: de casi nada a rojo (con poca vida el borde «late» en rojo todo el rato: eso no cuenta)
        hit = red[k] >= 0.25 and float(np.min(red[before])) < 0.10
        # fogonazo: luz naranja que APARECE en el centro (un coche naranja o el sol siempre ahí no cuentan)
        fire = flash[k] >= 0.02 and flash[k] >= 3.0 * float(np.median(flash[before])) + 0.015
        if fire or hit or diff[k] >= big:
            out.append(round(t, 2))
    # si casi todo el rato «pasa algo», no es un momento: es cómo se ve esa escena (un menú, luces, el taller)
    if n_look and len(out) > 0.4 * n_look:
        return []
    return out


def busy_checker(action: np.ndarray, energy: np.ndarray, hop: float, vis=None,
                 margin: float = 0.75, lookahead: float = 10.0, video: str | None = None) -> Callable[[float, float], list]:
    """Los ratos de un silencio en los que pasa algo en pantalla: disparos/golpes/choques (acción), un grito o una
    risa (volumen) o un cambio de escena muy brusco. Con un margen antes y después para que se entienda.
    `lookahead` (s): antes de cortar un silencio se miran los segundos que vienen (`busy.ahead`); 0 = no mirar.
    `busy.long`: lo mismo para silencios largos, con el nivel de acción normal de ESTE directo (en uno de disparos
    un tiroteo no destaca, pero es lo que importa) y uniendo los ratos cercanos para no dejar trocitos.
    `busy.level(a, b)`: cuánta acción hay de media en ese rato.
    Con `video`, en los silencios largos además se MIRA la imagen (`screen_events`): disparos, daño, muertes."""
    def spans_of(g0: float, g1: float, thr: float, vthr: float, mg: float, join: float) -> list[tuple[float, float]]:
        hot: list[float] = []
        i0, i1 = int(g0 / hop), int(np.ceil(g1 / hop))
        for i in range(max(0, i0), min(len(action), i1)):
            if action[i] >= thr or (i < len(energy) and energy[i] >= 1.7):
                hot.append(i * hop + hop / 2)
        if vis is not None and len(vis.times):
            j0, j1 = np.searchsorted(vis.times, [g0, g1])
            hot += [float(vis.times[j]) for j in range(j0, j1) if vis.scene_diff[j] >= vthr]
        spans: list[list[float]] = []
        for t in sorted(hot):
            s, e = max(g0, t - mg), min(g1, t + mg)
            if spans and s <= spans[-1][1] + join:
                spans[-1][1] = max(spans[-1][1], e)
            else:
                spans.append([s, e])
        return [(s, e) for s, e in spans]

    # «algo interesante en imagen»: un golpe visual que destaca en ESTE directo (el 3 % de cambios de imagen más
    # bruscos) o disparos/explosiones fuertes. Más estricto que `busy`, para que no se deje de cortar nunca.
    vis_thr = 1.0
    if vis is not None and len(getattr(vis, "scene_diff", [])) >= 30:
        vis_thr = max(0.5, float(np.percentile(vis.scene_diff, 97)))
    # nivel de acción «normal» de este directo: en un juego de disparos, lo que suena casi siempre (tiros de
    # fondo) ya es acción; en un silencio de verdad el juego casi no suena (≈ 0)
    thr_long = float(np.clip(float(np.percentile(action, 75)) if len(action) else 0.75, 0.45, 0.75))
    seen: dict[tuple, list] = {}

    def look(g0: float, g1: float) -> list[tuple[float, float]]:
        if not video:
            return []
        k = (round(g0, 2), round(g1, 2))
        if k not in seen:
            try:
                seen[k] = screen_events(video, g0, g1)
            except Exception:  # noqa: BLE001
                seen[k] = []
        # lo de antes del golpe (el tiroteo que lo causa) y un poco después (la caída)
        return [(max(g0, t - 2.0), min(g1, t + 1.2)) for t in seen[k]]

    def busy(g0: float, g1: float) -> list[tuple[float, float]]:
        return spans_of(g0, g1, 0.75, 0.85, margin, 0.0)

    def long(g0: float, g1: float) -> list[tuple[float, float]]:
        return spans_of(g0, g1, thr_long, min(0.85, vis_thr), max(margin, 1.0), 1.5) + look(g0, g1)

    def level(t0: float, t1: float) -> float:
        i0, i1 = max(0, int(t0 / hop)), min(len(action), int(np.ceil(t1 / hop)))
        return float(np.mean(action[i0:i1])) if i1 > i0 else 0.0

    def ahead(t0: float, t1: float) -> bool:
        i0, i1 = max(0, int(t0 / hop)), min(len(action), int(np.ceil(t1 / hop)))
        if i1 > i0 and float(np.max(action[i0:i1])) >= 1.2:
            return True
        if vis is not None and len(vis.times):
            j0, j1 = np.searchsorted(vis.times, [t0, t1])
            if j1 > j0 and float(np.max(vis.scene_diff[j0:j1])) >= vis_thr:
                return True
        return False

    def rank(t0: float, t1: float, ra: float, rb: float) -> float:
        """Cuánta acción hay en [t0, t1] comparada con todo el clip [ra, rb] (0 = la que menos, 1 = la que más)."""
        lv = level(t0, t1)
        i0, i1 = max(0, int(ra / hop)), min(len(action), int(np.ceil(rb / hop)))
        w = action[i0:i1]
        return float((w <= lv).mean()) if len(w) else 0.5

    busy.rank = rank
    busy.ahead = ahead if lookahead > 0 else None
    busy.ahead_s = lookahead
    busy.long = long
    busy.level = level
    busy.thr_long = thr_long
    return busy


def _grid(pieces, t0: float, fps: float) -> list[tuple[float, float]]:
    """Trozos relativos a `t0`, en la rejilla de fotogramas: vídeo y audio cortan en el mismo instante exacto."""
    out = []
    for s, e in pieces:
        s1, e1 = round((s - t0) * fps) / fps, round((e - t0) * fps) / fps
        if e1 - s1 >= 2 / fps:
            out.append((s1, e1))
    return out


class TimeMap:
    """Del tiempo del directo (relativo al inicio `a` del clip) al tiempo del clip ya montado.
    El clip son trozos en el orden en que se ven: primero el gancho («Empezar con gancho»: lo mejor del clip, que se
    lee aparte del directo, entrada 1 de ffmpeg) y luego los trozos del clip (entrada 0). Un momento del gancho sale
    dos veces: al principio y cuando llega en el clip."""

    def __init__(self, keep: list[tuple[float, float]], a: float, fps: float, hook=None,
                 keep_speeds=None, hook_speed: float = 1.0):
        self.hs = float(hook[0][0]) if hook else 0.0          # dónde empieza a leerse el gancho en el directo
        self.hook = _grid(hook or [], self.hs, fps)           # relativos a hs (entrada 1)
        self.rel, rel_sp = [], []                             # relativos a a (entrada 0)
        for i, piece in enumerate(keep):
            got = _grid([piece], a, fps)
            if got:
                self.rel += got
                rel_sp.append(float(keep_speeds[i]) if keep_speeds else 1.0)
        self.sp = [float(hook_speed or 1.0)] * len(self.hook) + rel_sp     # velocidad de cada trozo
        self.segs: list[tuple[float, float, float]] = []      # (inicio, fin) relativos a a + dónde sale en el clip
        o = 0.0
        for s, e in self.hook:
            self.segs.append((s + self.hs - a, e + self.hs - a, o))
            o += (e - s) / self.sp[len(self.segs) - 1]
        self.hook_dur = o
        for s, e in self.rel:
            self.segs.append((s, e, o))
            o += (e - s) / self.sp[len(self.segs) - 1]
        self.dur = o

    @property
    def cut(self) -> bool:
        return len(self.segs) > 1 or any(x != 1.0 for x in self.sp)

    def inside(self, t: float) -> bool:
        return any(s <= t <= e for s, e, _ in self.segs)

    def occ(self, t: float) -> list[float]:
        """Todos los momentos del clip en los que se ve el segundo `t` del directo (en el gancho y en su sitio)."""
        return [o + (t - s) / v for (s, e, o), v in zip(self.segs, self.sp) if s <= t <= e]

    def map(self, t: float) -> float:
        """Dónde cae `t` en el clip sin contar el gancho (si se quitó, el siguiente trozo que se queda)."""
        for (s, e, o), v in zip(self.segs[len(self.hook):], self.sp[len(self.hook):]):
            if t < s:
                return o
            if t <= e:
                return o + (t - s) / v
        return self.dur

    def times(self, ts) -> list[float]:
        return sorted(x for t in ts for x in self.occ(t))

    def ranges(self, rs) -> list[tuple[float, float]]:
        out = []
        for x, y in rs:
            for (s, e, o), v in zip(self.segs, self.sp):
                x1, y1 = max(x, s), min(y, e)
                if y1 - x1 > 0.02:
                    out.append((o + (x1 - s) / v, o + (y1 - s) / v))
        return sorted(out)

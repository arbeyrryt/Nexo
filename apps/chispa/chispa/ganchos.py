"""Tus ganchos: muchos de tus clips empiezan con lo mejor del clip (unos segundos: lo más gracioso, una muerte, un
grito, una reacción) y luego el clip arranca desde el principio hasta llegar a ese momento.

Aprender: si los primeros segundos de un clip tuyo son un trozo que vuelve a salir más tarde EN ESE MISMO clip (los
mismos fotogramas), es un gancho. Así se sabe en qué clips lo pones, cuánto dura, de qué parte del clip lo sacas, si
es algo que dices o algo que pasa en pantalla, y lo que se oye en él (ejemplos para la IA).

Aplicar («Empezar con gancho»): la IA lee el clip y elige el momento que tú pondrías delante, con tus ganchos como
ejemplo. Sin IA, el momento más fuerte del clip (volumen, acción, exclamaciones), pesado como en tus ganchos.
"""
from __future__ import annotations

import numpy as np

DEFAULT_HOOK = {"len_med": 3.8, "len_lo": 2.5, "len_hi": 5.5}
MAX_HOOK = 10.0          # un gancho más largo ya no es un gancho
THUMB_FPS = 15.0         # miniaturas por segundo que se guardan al buscar ganchos en tus clips


# ---------------------------------------------------------------- aprender (de tus clips ya editados)
def detect_hook(ts: np.ndarray, thumbs: np.ndarray, cuts=()) -> dict | None:
    """¿Empieza el clip con un trozo que vuelve a salir más tarde? `thumbs` = miniaturas en gris de todo el clip.
    Devuelve {"len": duración del gancho, "src": segundo del clip donde vuelve a salir} o None.
    Se compara cada fotograma del principio con TODO el clip: un gancho tiene los mismos fotogramas más adelante, y
    con el mismo desfase durante todo el gancho (una cara parecida o un menú quieto no dan un desfase constante)."""
    n = len(ts)
    if n < 30:
        return None
    X = thumbs.reshape(n, -1).astype(np.float32)
    small = thumbs[:, ::3, ::3].reshape(n, -1).astype(np.float32)
    sel, last = [], -1.0
    for i in np.flatnonzero(ts < MAX_HOOK):        # ~7 fotogramas por segundo del principio
        if ts[i] - last >= 0.14:
            sel.append(i)
            last = ts[i]
    rng = np.random.default_rng(0)
    res = []
    for i in sel:
        later = np.flatnonzero(ts > ts[i] + 2.5)
        if len(later) < 5:
            break
        d1 = np.abs(small[later] - small[i]).mean(1)
        cand = later[np.argsort(d1)[:6]]
        # el 60 % de los píxeles más parecidos: tolera subtítulos o un título encima que cambien
        d2 = np.percentile(np.abs(X[cand] - X[i]), 60, axis=1)
        k = int(np.argmin(d2))
        ref = later[rng.choice(len(later), size=min(120, len(later)), replace=False)]
        base = float(np.median(np.percentile(np.abs(X[ref] - X[i]), 60, axis=1)))
        res.append((float(ts[i]), float(ts[cand[k]] - ts[i]), float(d2[k]), float(d2[k]) / max(base, 1e-3)))
    run, off, good = 0.0, None, 0
    for t, d, dist, ratio in res:
        ok = ratio < 0.25 and dist < 6
        if off is None:
            if t > 0.6:
                break
            if ok:
                off, run, good = d, t, 1
            continue
        if ok and abs(d - off) < 0.25:
            run, good = t, good + 1
        elif t - run > 0.5:
            break
    if off is None or run < 0.8 or good < 4:
        return None
    length = run + 0.1
    near = [c for c in cuts if run - 0.3 <= c <= run + 0.6]     # acaba donde cortaste
    if near:
        length = near[0]
    if length > MAX_HOOK or off < length + 1.0:                 # su origen tiene que estar después del gancho
        return None
    return {"len": round(float(length), 2), "src": round(float(off), 2)}


def _peak(x: np.ndarray, hop: float, a: float, b: float) -> float:
    i0 = max(0, int(a / hop))
    i1 = min(len(x), max(i0 + 1, int(np.ceil(b / hop))))
    return float(np.max(x[i0:i1])) if i1 > i0 else 0.0


def _window_peaks(x: np.ndarray, hop: float, a: float, b: float) -> np.ndarray:
    """El máximo de cada segundo de [a, b]: con qué se compara un momento para saber si es de lo más fuerte."""
    w = max(1, int(round(1.0 / hop)))
    i0, i1 = max(0, int(a / hop)), min(len(x), int(b / hop))
    return np.array([float(np.max(x[j:j + w])) for j in range(i0, max(i0, i1 - w + 1), w)])


def _rank(x: np.ndarray, hop: float, a: float, b: float, skip_to: float) -> float:
    """Qué tan fuerte es [a, b] comparado con el resto del clip (0 = lo más flojo, 1 = lo más fuerte)."""
    if not len(x):
        return 0.5
    rest = _window_peaks(x, hop, skip_to, len(x) * hop)
    return float(np.mean(rest <= _peak(x, hop, a, b))) if len(rest) else 0.5


def hook_row(h: dict | None, words, energy: np.ndarray, action: np.ndarray, hop: float, dur: float) -> dict:
    """Lo que cuenta del gancho de UN clip tuyo (o {} si ese clip no lleva gancho)."""
    if not h:
        return {}
    L, src = h["len"], h["src"]
    said = [w.text.strip() for w in words if 0 <= (w.start + w.end) / 2 <= L]
    # en su sitio (con contexto) se transcribe mejor que suelto al principio: el que tenga más
    there = [w.text.strip() for w in words if src <= (w.start + w.end) / 2 <= src + L]
    said = there if len(there) > len(said) else said
    before = [w.text.strip() for w in words if src - 7.0 <= (w.start + w.end) / 2 < src]
    return {"len": L, "src": src, "pos": round(src / max(1.0, dur), 3), "text": " ".join(said)[:160],
            "before": " ".join(before)[-160:], "wps": round(len(said) / max(0.5, L), 2),
            # el gancho se mide donde sale DESPUÉS (al principio está repetido); el resto del clip, sin el gancho
            "energy": round(_rank(energy, hop, src, src + L, L), 3), "action": round(_rank(action, hop, src, src + L, L), 3)}


def _wq(x, w, q) -> float:
    x, w = np.asarray(x, float), np.asarray(w, float)
    o = np.argsort(x)
    c = np.cumsum(w[o])
    return float(x[o][min(len(x) - 1, np.searchsorted(c, q * c[-1]))])


def learn_hooks(stats: list, titles: list, weights) -> dict:
    """Tus ganchos, de todos tus clips (los recientes pesan más). `stats` = hook_row de cada clip (None si no se
    pudo mirar ese clip)."""
    trip = [(s, t, float(w)) for s, t, w in zip(stats, titles, weights) if s is not None]
    if len(trip) < 5:
        return {}
    W = np.array([w for _, _, w in trip]) + 1e-6
    has = np.array([bool(s) for s, _, _ in trip])
    out = {"n": int(has.sum()), "n_seen": len(trip), "share": float(np.average(has, weights=W)), "ok": False}
    if has.sum() < 3:
        return out
    H = [(s, t, w) for (s, t, _), w, x in zip(trip, W, has) if x]
    hw = [w for _, _, w in H]
    lens = [s["len"] for s, _, _ in H]
    out.update(
        ok=True,
        len_med=round(float(np.clip(_wq(lens, hw, 0.5), 2.0, 7.0)), 2),
        len_lo=round(float(np.clip(_wq(lens, hw, 0.2), 1.5, 5.0)), 2),
        len_hi=round(float(np.clip(_wq(lens, hw, 0.8), 3.0, 8.0)), 2),
        pos_med=round(_wq([s["pos"] for s, _, _ in H], hw, 0.5), 3),
        pos_lo=round(_wq([s["pos"] for s, _, _ in H], hw, 0.2), 3),
        energy=round(_wq([s["energy"] for s, _, _ in H], hw, 0.5), 3),
        action=round(_wq([s["action"] for s, _, _ in H], hw, 0.5), 3),
        speech=round(float(np.average([s["wps"] >= 0.8 for s, _, _ in H], weights=hw)), 3),
    )
    ex = sorted(H, key=lambda x: -x[2])[:60]           # los más recientes primero: así eres ahora
    out["examples"] = [{"title": t, "hook": s["text"], "before": s["before"],
                        "kind": _kind(s)} for s, t, _ in ex]
    return out


def _kind(s: dict) -> str:
    bits = []
    if s.get("action", 0) >= 0.8:
        bits.append("acción fuerte")
    if s.get("energy", 0) >= 0.85:
        bits.append("grito/lo más intenso")
    if s.get("wps", 0) < 0.8:
        bits.append("casi sin hablar")
    return ", ".join(bits)


def describe_hooks(h: dict) -> list[str]:
    if not h:
        return []
    if not h.get("ok"):
        return [f"🎣 Casi nunca empiezas con gancho ({h.get('n', 0)} de {h.get('n_seen', 0)} clips)"]
    where = "del final" if h["pos_med"] >= 0.66 else "de la mitad" if h["pos_med"] >= 0.33 else "del principio"
    what = ("casi siempre algo que dices o gritas" if h["speech"] >= 0.7
            else "muchas veces algo que pasa en pantalla, sin hablar" if h["speech"] < 0.4 else "lo que dices o lo que pasa")
    return [f"🎣 Tus ganchos: el {h['share']:.0%} de tus clips empieza con lo mejor del clip ({h['n']} clips), "
            f"de ~{h['len_med']:.1f} s ({h['len_lo']:.1f}-{h['len_hi']:.1f} s)",
            f"   lo sacas sobre todo {where} del clip; {what}; suele ser de lo más intenso del clip "
            f"(volumen {h['energy']:.0%}, acción {h['action']:.0%})"]


# ---------------------------------------------------------------- aplicar (a un clip nuevo)
def hook_len(h: dict | None) -> tuple[float, float, float]:
    """(normal, mínimo, máximo) de tus ganchos; si aún no se han aprendido, de 2,5 a 5,5 s."""
    h = h if h and h.get("ok") else DEFAULT_HOOK
    return h["len_med"], h["len_lo"], h["len_hi"]


def earliest(a: float, b: float, h: dict | None) -> float:
    """Desde dónde puede salir el gancho: nunca del arranque (sería repetir lo que se ve justo después)."""
    med, _, _ = hook_len(h)
    return a + max(med + 1.5, 0.2 * (b - a))


_STOP = (".", "?", "!", "…", "¡", "¿")


def _sentence_start(ws, k: int) -> bool:
    return k == 0 or ws[k - 1].text.rstrip().endswith(_STOP) or ws[k].start - ws[k - 1].end > 0.45


def _sentence_end(ws, k: int) -> bool:
    return k == len(ws) - 1 or ws[k].text.rstrip().endswith(_STOP) or ws[k + 1].start - ws[k].end > 0.45


def snap_hook(t0: float, t1: float, words, h: dict | None, a: float, b: float, energy=None, action=None,
              hop: float = 0.5) -> tuple[float, float] | None:
    """El momento que elige la IA (tiempos aproximados) → gancho que empieza y acaba en frases enteras (sin colar
    el final de la frase anterior) y dura como tus ganchos. Si en ese rato casi no se habla (un tiroteo, un choque),
    se centra en el golpe más fuerte."""
    med, lo, hi = hook_len(h)
    first = earliest(a, b, h) - 0.5
    t0, t1 = max(t0, first), min(t1, b - 0.2)
    if t1 - t0 < 0.8:
        return None
    ws = [w for w in words if w.start >= a and w.end <= b]
    idx = [k for k, w in enumerate(ws) if w.end > t0 - 0.3 and w.start < t1 + 0.3]
    if len(idx) < 2 and energy is not None and len(energy):
        x = action if action is not None and len(action) else energy
        i0 = int(t0 / hop)
        i1 = min(len(x), max(i0 + 1, int(np.ceil(t1 / hop))))
        seg = x[i0:i1] + (energy[i0:i1] if len(energy) >= i1 else 0)
        p = (i0 + int(np.argmax(seg))) * hop + hop / 2 if len(seg) else (t0 + t1) / 2
        s = max(first, p - 0.45 * med)
        e = min(b - 0.05, s + med)
        return (round(s, 2), round(e, 2)) if e - s >= 1.2 else None
    if not idx:
        return None
    # inicio: el principio de frase más cercano a lo que dijo la IA (hasta 1,5 s antes o 1 s después)
    near = [k for k in range(len(ws)) if t0 - 1.5 <= ws[k].start <= t0 + 1.0 and _sentence_start(ws, k)]
    k0 = min(near, key=lambda k: abs(ws[k].start - t0)) if near else idx[0]
    if ws[k0].start < t0 - 0.3 and not near:
        k0 = next((k for k in idx if ws[k].start >= t0 - 0.3), idx[0])
    s = max(first, ws[k0].start - 0.12)
    # fin: un final de frase que deje el gancho de tu duración; si no hay, la palabra que mejor cuadre
    ends = [k for k in range(k0, len(ws)) if lo <= ws[k].end + 0.2 - s <= hi]
    full = [k for k in ends if _sentence_end(ws, k)]
    pool = full or ends
    if pool:
        k1 = min(pool, key=lambda k: abs(ws[k].end - t1) + (0 if k in full else 0.6))
        e = ws[k1].end + 0.2
    else:
        e = s + float(np.clip(t1 - s, lo, hi))
    e = min(e, b - 0.05)
    return (round(s, 2), round(e, 2)) if e - s >= 1.2 else None


def pick_hook(a: float, b: float, words, energy: np.ndarray, action: np.ndarray, hop: float,
              h: dict | None, keep=None) -> tuple[float, float] | None:
    """Sin IA: el rato de [a, b] que más se parece a tus ganchos (lo más fuerte del clip: volumen, acción,
    exclamaciones), fuera del arranque y dentro de lo que se queda del clip."""
    from .keywords import keyword_score, punctuation_score

    med, lo, hi = hook_len(h)
    t_min = earliest(a, b, h)
    if b - t_min < lo:
        return None
    hh = h if h and h.get("ok") else {}
    we, wa = 0.5 + hh.get("energy", 0.8), 0.5 + hh.get("action", 0.6)
    sp = hh.get("speech", 0.7)
    keep = keep or [(a, b)]
    pe, pa = _window_peaks(energy, hop, a, b), _window_peaks(action, hop, a, b)   # el resto de ESTE clip

    def rank(ref: np.ndarray, x: np.ndarray, s: float, e: float) -> float:
        return float(np.mean(ref <= _peak(x, hop, s, e))) if len(ref) and len(x) else 0.5
    ws = [w for w in words if w.start >= t_min - 0.3 and w.end <= b]
    starts = [w.start - 0.12 for w in ws]
    # también momentos sin hablar: picos de acción o de volumen
    i0, i1 = int(t_min / hop), int(b / hop)
    for x in (energy, action):
        seg = x[i0:i1] if len(x) else np.zeros(0)
        for k in np.argsort(seg)[::-1][:6]:
            starts.append((i0 + int(k)) * hop - 0.45 * med)
    best, out = -1e9, None
    for s in sorted(set(round(v, 2) for v in starts)):
        if s < t_min - 0.5:
            continue
        ends = [w.end + 0.2 for w in ws if lo <= w.end + 0.2 - s <= hi]
        e = min(ends, key=lambda v: abs(v - s - med)) if ends else s + med
        e = min(e, b - 0.05)
        if e - s < lo:
            continue
        kept = sum(max(0.0, min(e, k1) - max(s, k0)) for k0, k1 in keep)
        if kept < 0.7 * (e - s):
            continue
        txt = " ".join(w.text for w in ws if w.start >= s and w.end <= e + 0.1)
        n_w = len(txt.split())
        r_e = rank(pe, energy, s, e)
        r_a = rank(pa, action, s, e)
        talk = min(1.0, n_w / max(1.0, 2.0 * (e - s)))
        sc = we * r_e + wa * r_a + 0.25 * min(2.0, keyword_score(txt)) + 0.15 * min(3.0, punctuation_score(txt)) \
            + 0.3 * (sp * talk + (1 - sp) * (1 - talk)) + 0.1 * (s - a) / max(1.0, b - a)
        if sc > best:
            best, out = sc, (round(s, 2), round(e, 2))
    return out


def hook_pieces(hook: tuple[float, float] | None, keep) -> list[tuple[float, float]]:
    """El gancho, sin los silencios que ya se quitaron del clip («Cortes como los míos»)."""
    if not hook:
        return []
    s, e = hook
    if not keep:
        return [(s, e)]
    out = [(max(s, k0), min(e, k1)) for k0, k1 in keep if min(e, k1) - max(s, k0) >= 0.3]
    return out or [(s, e)]


def examples_text(h: dict | None, limit: int = 16, budget: int = 2600) -> str:
    """Tus ganchos como ejemplo para la IA: qué pones delante y qué pasaba justo antes."""
    ex = (h or {}).get("examples") or []
    parts = []
    for x in ex[:limit]:
        hook = x["hook"] or "(sin hablar)"
        line = f"• «{x['title']}» → empieza con: «{hook}»"
        if x.get("kind"):
            line += f" [{x['kind']}]"
        if x.get("before"):
            line += f" · justo antes se decía: «{x['before'][-90:]}»"
        parts.append(line)
        budget -= len(line)
        if budget <= 0:
            break
    if not parts:
        return ""
    return "Así empiezan clips REALES del streamer (título → el gancho que puso al principio):\n" + "\n".join(parts) + "\n\n"

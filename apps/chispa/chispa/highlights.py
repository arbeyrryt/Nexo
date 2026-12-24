"""Detección de momentos: genera candidatos alineados a frases y los puntúa."""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .keywords import keyword_score, punctuation_score
from .signals import VisualTrack, window
from .transcribe import Segment

FEATS = ["energy_mean", "energy_peak", "energy_build", "hook_energy", "wps", "kw_density",
         "punct_density", "scene_rate", "silence_ratio", "face_ratio", "clean_cut", "duration"]

# Pesos del modo «Improvisar» (lo que suele funcionar en clips cortos)
VIRAL_WEIGHTS = {
    "energy_peak": 1.6, "energy_mean": 1.0, "energy_build": 0.6, "hook_energy": 1.1,
    "kw_density": 1.7, "punct_density": 0.7, "wps": 0.6, "scene_rate": 0.4,
    "silence_ratio": -0.3, "face_ratio": 0.3, "clean_cut": 0.5,
    # acción del juego (disparos, explosiones): un tiroteo sin hablar NO es silencio aburrido
    "action": 1.5, "dead_air": -1.4,
}

REASON_TEXT = {
    "energy_peak": "pico de emoción/grito", "energy_mean": "mucha energía", "energy_build": "tensión que va a más",
    "hook_energy": "arranque fuerte", "kw_density": "frases virales", "punct_density": "preguntas/exclamaciones",
    "wps": "ritmo rápido", "scene_rate": "mucha acción en pantalla", "face_ratio": "se te ve la cara",
    "clean_cut": "corte limpio", "text_sim": "se parece a tus clips", "style_fit": "encaja con tu estilo",
    "learned": "te gustaron clips así", "hook_peak": "empieza con un golpe",
    "action": "mucha acción (disparos/explosiones)", "ia_situacion": "la IA lo eligió como situación",
}


def add_hook_preroll(c: "Candidate", energy: np.ndarray, hop: float, look_back: float = 2.5,
                     thr: float = 2.0) -> None:
    """Si justo antes del inicio hay un golpe fuerte (disparo, grito), el clip arranca ahí: gancho al mero inicio."""
    if not len(energy):
        return
    i1 = int(c.start / hop)
    i0 = max(0, int((c.start - look_back) / hop))
    if i1 <= i0:
        return
    seg = energy[i0:i1]
    k = int(np.argmax(seg))
    first = float(np.max(energy[i1:i1 + max(1, int(1.5 / hop))])) if i1 < len(energy) else 0.0
    if seg[k] >= thr and seg[k] > first:
        c.start = max(0.0, (i0 + k) * hop - 0.25)


@dataclass
class Candidate:
    start: float
    end: float
    text: str
    seg_range: tuple[int, int]
    feats: dict = field(default_factory=dict)
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    title: str = ""
    note: float = -1.0       # nota de la IA (0..1); -1 si no la valoró
    source: str = "audio"    # "audio" (ventanas por frases) o "ia" (situación propuesta por la IA)
    why: str = ""            # por qué lo eligió la IA
    skip: list = field(default_factory=list)   # trozos aburridos que la IA quitaría de en medio [(inicio, fin)]
    keep: list | None = None                   # «Cortes como los míos»: trozos que se quedan [(inicio, fin)]
    hook: tuple | None = None                  # «Empezar con gancho»: (inicio, fin) de lo que va al principio
    merged: int = 0                            # «Juntar situaciones»: cuántas situaciones lleva juntas (0 = una)
    members: list = field(default_factory=list)  # las situaciones que se juntaron (por si el clip juntado no vale)
    sfx_plan: list | None = None               # tus efectos de sonido elegidos para este clip (render.Extras.sfx)
    zoom_plan: list | None = None              # tus zooms elegidos para este clip [(t, forma)] (render.Extras.zooms)
    narr_plan: list | None = None              # lo que dice tu narrador [(t, wav, duración, texto)] (narrador.py)

    @property
    def duration(self) -> float:
        return self.end - self.start


def generate_candidates(segs: list[Segment], min_d: float, max_d: float, total: float) -> list[Candidate]:
    cands: list[Candidate] = []
    n = len(segs)
    for i in range(n):
        s0 = segs[i]
        start = max(0.0, s0.start - 0.15)
        texts = []
        for j in range(i, n):
            texts.append(segs[j].text)
            end = min(total, segs[j].end + 0.35)
            d = end - start
            if d > max_d:
                break
            if d >= min_d:
                cands.append(Candidate(start, end, " ".join(texts), (i, j)))
    return cands


def _dead_air(c: Candidate, segs: list[Segment], action: np.ndarray | None, hop: float) -> tuple[float, float]:
    """(parte del clip sin hablar Y sin acción, pausa «muerta» más larga). Con acción no cuenta como pausa."""
    dur = max(1e-3, c.duration)
    n = max(1, int(dur / hop))
    talk = np.zeros(n, dtype=bool)
    i, j = c.seg_range
    for s in segs[i:j + 1]:
        for w in s.words:
            a, b = int((w.start - c.start) / hop), int((w.end - c.start) / hop) + 1
            talk[max(0, a):max(0, min(n, b + 1))] = True   # +0,5 s de margen tras cada palabra
    if action is not None and len(action):
        k = int(c.start / hop)
        act = action[k:k + n]
        act = np.pad(act, (0, n - len(act)))
        busy = talk | (act > 0.18)
    else:
        busy = talk
    dead = ~busy
    longest, run = 0, 0
    for v in dead:
        run = run + 1 if v else 0
        longest = max(longest, run)
    return float(dead.mean()), longest * hop


def snap_situation(t0: float, t1: float, segs: list[Segment], min_d: float, max_d: float,
                   total: float, typ: float = 0.0) -> Candidate | None:
    """Convierte la situación que propone la IA (inicio/fin aproximados) en un clip que empieza y acaba en
    frases completas, respetando la duración permitida. Si dura demasiado, se queda con el principio."""
    if not segs or t1 - t0 < 4:
        return None
    # primera frase que empieza en (o justo antes de) el inicio propuesto; última que acaba cerca del fin
    i = min(range(len(segs)), key=lambda k: abs(segs[k].start - t0) + (0.0 if segs[k].start >= t0 - 2.5 else 5.0))
    j = min(range(len(segs)), key=lambda k: abs(segs[k].end - t1) + (0.0 if segs[k].end <= t1 + 3.0 else 4.0))
    if j < i:
        j = i
    start = max(0.0, min(t0, segs[i].start) - 0.15) if t0 < segs[i].start - 0.2 else max(0.0, segs[i].start - 0.15)
    end = min(total, max(t1, segs[j].end) + 0.35) if t1 > segs[j].end else min(total, segs[j].end + 0.35)
    while end - start > max_d and j > i:          # demasiado largo: cortamos en la frase anterior
        j -= 1
        end = min(total, segs[j].end + 0.35)
    if end - start > max_d:
        end = start + max_d
    # demasiado corto: primero ganamos contexto hacia atrás (lo que lleva al remate), luego hacia delante;
    # sin cruzar una pausa larga, que suele ser otra situación
    want_back = start - 0.5 * (min_d - (end - start))
    while end - start < min_d and i > 0 and segs[i - 1].start >= want_back \
            and segs[i].start - segs[i - 1].end < 8 and end - segs[i - 1].start <= max_d:
        i -= 1
        start = max(0.0, segs[i].start - 0.15)
    while end - start < min_d and j + 1 < len(segs) and segs[j + 1].end - start <= max_d \
            and segs[j + 1].start - segs[j].end < 8:
        j += 1                                     # y dejamos que la situación respire hacia delante
        end = min(total, segs[j].end + 0.35)
    while end - start < min_d and i > 0 and end - segs[i - 1].start <= max_d \
            and segs[i].start - segs[i - 1].end < 8:
        i -= 1                                     # si aún falta, más contexto hacia atrás
        start = max(0.0, segs[i].start - 0.15)
    # que no acabe a media conversación: si justo después sigues hablando sin pausa, el clip termina esa idea
    # (hasta tu duración típica como mucho)
    while j + 1 < len(segs) and segs[j + 1].start - segs[j].end < 1.2 and segs[j + 1].end - start <= max_d \
            and end - start < max(min_d, typ):
        j += 1
        end = min(total, segs[j].end + 0.35)
    if end - start < min_d * 0.8:
        end = min(total, start + min_d)
    if end - start < 6:
        return None
    text = " ".join(s.text for s in segs[i:j + 1])
    return Candidate(start, end, text, (i, j), source="ia")


def compute_features(c: Candidate, segs: list[Segment], energy: np.ndarray, hop: float,
                     vis: VisualTrack | None, extra_kw: list[str], action: np.ndarray | None = None) -> dict:
    a, b = int(c.start / hop), max(int(c.start / hop) + 1, int(c.end / hop))
    e = energy[a:b] if len(energy) else np.zeros(1)
    if len(e) == 0:
        e = np.zeros(1)
    third = max(1, len(e) // 3)
    hook = energy[a:a + max(1, int(3 / hop))] if len(energy) else np.zeros(1)
    i, j = c.seg_range
    words = [w for s in segs[i:j + 1] for w in s.words]
    dur = max(1e-3, c.duration)
    spoken = sum(max(0.0, w.end - w.start) for w in words)
    gap_before = segs[i].start - segs[i - 1].end if i > 0 else 2.0
    gap_after = segs[j + 1].start - segs[j].end if j + 1 < len(segs) else 2.0
    f = {
        "energy_mean": float(np.mean(e)),
        "energy_peak": float(np.percentile(e, 95)),
        "energy_build": float(np.mean(e[-third:]) - np.mean(e[:third])),
        "hook_energy": float(np.mean(hook)) if len(hook) else 0.0,
        "wps": len(words) / dur,
        "kw_density": keyword_score(c.text, extra_kw) * 60 / dur,
        "punct_density": punctuation_score(c.text) * 60 / dur,
        "silence_ratio": float(max(0.0, 1 - spoken / dur)),
        "clean_cut": float(min(gap_before, 1.5) + min(gap_after, 1.5)),
        "duration": dur,
        "scene_rate": 0.0, "face_ratio": 0.0,
        # --- (no entran en el modelo de gustos) ---
        # pausa más larga sin hablar dentro del clip: si es muy larga suele haber un salto de situación
        "max_gap": float(max([segs[k + 1].start - segs[k].end for k in range(i, j)] or [0.0])),
        "scene_jumps": 0.0,
        # gancho: lo más fuerte (grito, disparo) de los 2 primeros segundos
        "hook_peak": float(np.percentile(energy[a:a + max(1, int(2 / hop))], 95)) if len(energy) > a else 0.0,
    }
    dead, dead_gap = _dead_air(c, segs, action, hop)
    f["dead_air"] = dead
    if action is not None and len(action) > a:
        act = action[a:b]
        f["action"] = float(np.mean(act)) if len(act) else 0.0
        hk = action[a:a + max(1, int(2.5 / hop))]
        f["hook_peak"] = max(f["hook_peak"], 2.5 * float(np.max(hk)) if len(hk) else 0.0)   # un disparo al inicio
        f["max_gap"] = dead_gap        # solo cuentan las pausas sin acción
    else:
        f["action"] = 0.0
    if vis is not None and len(vis.times):
        sd = window(vis.times, vis.scene_diff, c.start, c.end)
        fc = window(vis.times, vis.face_cx, c.start, c.end)
        f["scene_rate"] = float((sd > 0.35).sum() * 60 / dur) if len(sd) else 0.0
        f["face_ratio"] = float(np.mean(~np.isnan(fc))) if len(fc) else 0.0
        inner = window(vis.times, vis.scene_diff, c.start + 1.5, c.end - 1.5)
        f["scene_jumps"] = float((inner > 0.85).sum()) if len(inner) else 0.0   # cambios bruscos de escena
    return f


def _ranks(values: np.ndarray) -> np.ndarray:
    order = values.argsort(kind="stable")
    r = np.empty(len(values), dtype=np.float32)
    r[order] = np.linspace(0, 1, len(values)) if len(values) > 1 else 0.5
    return r


def score_candidates(cands: list[Candidate], mode: str, profile=None, learned=None,
                     min_d: float = 20, max_d: float = 59) -> None:
    if not cands:
        return
    ranks = {k: _ranks(np.array([c.feats[k] for c in cands], dtype=np.float32)) for k in VIRAL_WEIGHTS}
    contrib = {k: ranks[k] * w for k, w in VIRAL_WEIGHTS.items()}

    # Preferencia de duración
    durs = np.array([c.duration for c in cands])
    if mode == "estilo" and profile is not None and profile.dur_mean:
        mu, sd = profile.dur_mean, max(4.0, profile.dur_std)
    else:
        mu, sd = (min_d + max_d) / 2, (max_d - min_d) / 2.5
    contrib["duration_fit"] = 0.8 * np.exp(-0.5 * ((durs - mu) / sd) ** 2)

    if mode == "estilo" and profile is not None:
        for k in list(VIRAL_WEIGHTS):
            contrib[k] *= 0.6  # en modo estilo, la intuición viral pesa menos que tus gustos
        contrib["text_sim"] = 2.0 * _ranks(profile.text_similarity([c.text for c in cands]))
        contrib["style_fit"] = 1.2 * profile.style_fit([c.feats for c in cands])

    # Una sola situación: castigo a clips con pausas largas o cambios bruscos de escena en medio
    gaps = np.array([c.feats.get("max_gap", 0.0) for c in cands])
    jumps = np.array([c.feats.get("scene_jumps", 0.0) for c in cands])
    contrib["coherencia"] = -1.4 * np.clip((gaps - 2.0) / 4.0, 0, 1) - 0.8 * np.minimum(jumps, 3) / 3
    # Gancho al mero inicio (grito, disparo…), como empiezan tus clips
    contrib["hook_peak"] = (1.3 if mode == "estilo" else 1.0) * _ranks(
        np.array([c.feats.get("hook_peak", 0.0) for c in cands], dtype=np.float32))

    if learned is not None:
        X = np.array([[c.feats[k] for k in FEATS] for c in cands], dtype=np.float32)
        contrib["learned"] = 2.0 * learned.predict_proba(X)[:, 1]

    # Situaciones que la IA encontró leyendo el directo entero: lo que más pesa
    ia = np.array([c.note if (c.source == "ia" and c.note >= 0) else 0.0 for c in cands], dtype=np.float32)
    if ia.any():
        contrib["ia_situacion"] = 6.0 * ia

    total = sum(contrib.values())
    lo, hi = float(np.min(total)), float(np.max(total))
    norm = (total - lo) / (hi - lo + 1e-9)
    for idx, c in enumerate(cands):
        c.score = float(norm[idx] * 100)
        tops = sorted(((contrib[k][idx], k) for k in contrib if k in REASON_TEXT), reverse=True)[:3]
        c.reasons = [REASON_TEXT[k] for v, k in tops if v > 0.3]


def ideal_durations(mode: str, profile=None) -> tuple[float, float]:
    """Rango de duración «idóneo»: el de tus clips si hay un estilo entrenado, también en Improvisar;
    si no hay ninguno, 20-75 s (una situación completa, no un recorte suelto).

    Con tus clips: de tu media − 1 desviación a tu media + 1,5 desviaciones (p. ej. GTA 6: 83 ± 45 s → 38-150 s,
    lo mismo que tu 10 % más corto y tu 10 % más largo). Antes era ± 2 desviaciones y el mínimo se iba a 15 s:
    salían recortes de 15-30 s cuando tú cuentas la situación entera en ~70-80 s."""
    if profile is not None and profile.dur_mean:
        sd = max(8.0, profile.dur_std)
        lo = float(np.clip(profile.dur_mean - sd, 15, 60))
        hi = float(np.clip(profile.dur_mean + 1.5 * sd, lo + 20, 180))
        return lo, hi
    return 20.0, 75.0


def select_ideal(cands: list[Candidate], total: float, min_gap: float = 4.0) -> list[Candidate]:
    """Nº de clips «idóneo»: todos los momentos que destacan de verdad y ninguno de relleno.

    Recorre los candidatos de mejor a peor (sin solaparse) y se queda con los que superan el listón de calidad.
    Si la IA los valoró, exige que le gusten (nota ≥ 0,6). Tope: 1 clip cada 2,5 min de vídeo (máx. 40)."""
    cap = int(np.clip(total / 150, 1, 40))
    picks: list[Candidate] = []
    for c in sorted(cands, key=lambda c: c.score, reverse=True):
        if any(c.start < o.end + min_gap and c.end > o.start - min_gap for o in picks):
            continue
        picks.append(c)
    if not picks:
        return []
    scores = np.array([c.score for c in picks])
    top = float(scores.max())
    # listón: lo que está cerca de lo mejor del vídeo y por encima de la media de lo que hay
    bar = max(top * 0.72, float(np.mean(scores) + 0.5 * np.std(scores)))
    good = [c for c in picks if c.score >= bar and (c.note < 0 or c.note >= 0.6)]
    if not good:
        good = picks[:1]
    return sorted(good[:cap], key=lambda c: c.score, reverse=True)


def select(cands: list[Candidate], n_min: int, n_max: int, total: float, min_gap: float = 4.0) -> list[Candidate]:
    target = int(np.clip(round(total / 60 / 6), n_min, n_max))  # ~1 clip cada 6 min de directo
    chosen: list[Candidate] = []
    for c in sorted(cands, key=lambda c: c.score, reverse=True):
        if any(c.start < o.end + min_gap and c.end > o.start - min_gap for o in chosen):
            continue
        if len(chosen) >= n_min and (len(chosen) >= target or c.score < 45):
            break
        chosen.append(c)
        if len(chosen) >= n_max:
            break
    return sorted(chosen, key=lambda c: c.score, reverse=True)

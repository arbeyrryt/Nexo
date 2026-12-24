"""Orquestador: vídeo largo -> N clips verticales listos para subir (y re-edición desde el mini editor)."""
from __future__ import annotations

import gc
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import numpy as np

from . import feedback, llm
from .config import CONFIG_KEYS, Settings, cache_dir
from .highlights import (Candidate, add_hook_preroll, compute_features, generate_candidates, ideal_durations,
                         score_candidates, select, select_ideal, snap_situation)
from .media import extract_audio, file_key, grab_frames, perf, probe, run_ffmpeg, set_performance
from .naming import find_summary, side, side_existing, summary_path, unique_mp4
from .render import Extras, render_clip, thumbnail
from .signals import VisualTrack, action_track, audio_energy, keyframe_spacing, visual_track
from . import cortes, edits, ganchos, stats
from .render import find_webcam
from .style import StyleProfile
from .games import DEFAULT_GAMES, video_game
from .subtitles import Look
from .titles import hook_caption, make_title
from .transcribe import _MODEL_CACHE, all_words, transcribe


class Cancelled(Exception):
    pass


_TL = threading.local()      # el plan de tiempos de la pasada en curso de este hilo (para el desglose por etapa)


Peek = Callable[[str, object], None]


def _slug(text: str) -> str:
    t = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE).strip().lower()
    return re.sub(r"\s+", "_", t)[:40] or "clip"


def _hashtags(profile: StyleProfile | None) -> list[str]:
    tags = ["#shorts", "#clips", "#viral", "#gaming"]
    if profile and profile.top_terms:
        tags += ["#" + t.replace(" ", "") for t in profile.top_terms[:3]]
    return tags


def _fmt(t: float) -> str:
    t = int(t); return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def _visual_cache(path: str, faces: bool) -> Path:
    return cache_dir() / f"{file_key(path)}.visual3{'' if faces else 'nf'}.npz"


def _cached_visual(path: str, duration: float, prog=None, faces: bool = True, peek: Peek | None = None,
                   use_gpu: bool = True) -> VisualTrack:
    # un análisis CON caras sirve también cuando las caras están apagadas
    for p in ([_visual_cache(path, True)] + ([] if faces else [_visual_cache(path, False)])):
        if p.exists():
            d = np.load(p)
            return VisualTrack(d["t"], d["s"], d["x"], d["y"], d["w"])
    v = visual_track(path, duration, step=1.0, progress=prog, detect_faces=faces, peek=peek, use_gpu=use_gpu)
    p = _visual_cache(path, faces)
    np.savez_compressed(p, t=v.times, s=v.scene_diff, x=v.face_cx, y=v.face_cy, w=v.face_w)
    return v


def _active_profile(settings: Settings) -> StyleProfile | None:
    return StyleProfile.load(settings.active_profile) if settings.active_profile else None


def _profile_of(meta: dict, settings: Settings) -> StyleProfile | None:
    """El estilo con el que se hizo el clip (los clips nuevos lo recuerdan); si no lo dice o ya no existe, el
    elegido ahora en «Crear clips». Se lee de la memoria si ya se había leído (aquí solo se consulta)."""
    for name in (meta.get("profile") or "", settings.active_profile or ""):
        if not name:
            continue
        try:
            p = StyleProfile.load_shared(name)
            if p is not None:
                return p
        except Exception:  # noqa: BLE001
            pass
    return None


def _any_visual_profile() -> StyleProfile | None:
    """El estilo entrenado más reciente que tenga tus letras aprendidas."""
    from .config import profiles_dir

    for p in sorted(profiles_dir().glob("*.chispa"), key=lambda p: p.stat().st_mtime, reverse=True):
        prof = StyleProfile.load(p.stem)
        if prof is not None and prof.visual.get("sub_y"):
            return prof
    return None


def _folder_safe(name: str, limit: int = 60) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\[\]]', " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")[:limit].strip(" .")
    return name or "video"


def _unique_dir(p: Path) -> Path:
    if not p.exists():
        return p
    n = 2
    while (p.parent / f"{p.name} ({n})").exists():
        n += 1
    return p.parent / f"{p.name} ({n})"


# Letras del nombre de la carpeta de una tanda: cortas, para que quepan títulos largos aunque luego la muevas.
FOLDER_MAX = 75


def folder_name(video_stem: str, label_txt: str) -> str:
    """«vídeo fecha [ajustes]», sin que la ruta se haga tan larga que otros programas no abran los clips."""
    stamp = time.strftime("%Y-%m-%d %H.%M")
    room = FOLDER_MAX - len(stamp) - 4      # para el vídeo y los ajustes
    stem = _folder_safe(video_stem, 30)
    parts = label_txt.split(", ")
    while len(parts) > 1 and len(stem) + len(", ".join(parts)) > room:
        parts.pop()
    return f"{stem} {stamp} [{', '.join(parts)}]"


def run_label(settings: Settings, mode: str, profile, layout: str, fmt_v, outro, use_llm: bool,
              game: str = "") -> str:
    """Los ajustes con los que se hizo esta tanda, en corto (para el nombre de la carpeta)."""
    parts = [f"estilo {_folder_safe(profile.name, 25)}" if mode == "estilo" and profile else "improvisar"]
    if game:
        parts.append(_folder_safe(game, 20))
    if fmt_v is not None:
        parts.append(f"mi formato {round(settings.squeeze * 100)}%")
    else:
        parts.append({"auto": "formato auto", "cara": "formato cara", "desenfoque": "formato desenfoque",
                      "split": "formato split", "lleno": "formato lleno"}.get(layout, f"formato {layout}"))
    parts.append(f"subs {settings.subtitle_style}" if settings.subtitles and settings.subtitle_style != "ninguno"
                 else "sin subs")
    rng_txt = score_range_text(parse_score_range(getattr(settings, "score_range", ""))).replace("★ ", "★")
    parts.append(((f"todas las situaciones {settings.all_min_note:.0f}+" if settings.all_min_note > 0 else "todas las situaciones")
                  + (f" {rng_txt}" if rng_txt else "")) if settings.all_situations else "nº idóneo" if settings.auto_count else f"{settings.clips_min}-{settings.clips_max} clips")
    parts.append("duración idónea" if settings.auto_duration
                 else f"{settings.min_duration:.0f}-{settings.max_duration:.0f}s")
    if use_llm:
        parts.append("IA")
    for on, txt in ((settings.hook_title, "título"), (fmt_v is not None and not settings.add_logo, "sin logo"), (settings.jump_cuts, "cortes"),
                    (settings.open_hook, "gancho"), (settings.censor, "censura"),
                    (settings.zoom_fx, "zoom"), (settings.sound_fx, "efectos"),
                    (settings.combine_situations, "juntar")):
        if on:
            parts.append(txt)
    if settings.label_tag:
        parts.insert(0, _folder_safe(settings.label_tag, 30))
    return ", ".join(parts)


def _any_title_profile() -> StyleProfile | None:
    """El estilo entrenado más reciente que haya aprendido tus títulos."""
    from .config import profiles_dir

    for p in sorted(profiles_dir().glob("*.chispa"), key=lambda p: p.stat().st_mtime, reverse=True):
        prof = StyleProfile.load(p.stem)
        if prof is not None and prof.title_examples:
            return prof
    return None


def make_look(settings: Settings, profile: StyleProfile | None, mode: str, hook: str,
              sub_style: str | None = None) -> Look:
    style = sub_style or (settings.subtitle_style if settings.subtitles else "ninguno")
    if style == "mio" and (profile is None or not profile.visual.get("sub_y")):
        profile = _any_visual_profile() or profile   # tus letras aunque no haya perfil elegido
    if profile is not None and profile.visual and (mode == "estilo" or style == "mio"):
        # 'mio' = exactamente tus letras aprendidas, también en modo Improvisar
        return Look.from_profile(profile.visual, style, hook)
    lk = Look(mode="karaoke" if style == "mio" else style, hook=hook)
    if lk.mode == "palabra":
        lk.colors = ["#FFE679", "#FFFFFF", "#C1F0DC", "#FFC8DD"]
    return lk


def _hook_text(title: str, look_learned: bool) -> str:
    return re.sub(r"[\U0001F300-\U0001FAFF☀-➿]", "", title).strip() if look_learned else hook_caption(title)


def llm_title(src: str, start: float, end: float, text: str, profile: StyleProfile | None,
              avoid: list[str] | None = None, log=print, temperature: float = 0.9, about: str = "") -> str:
    """Título recomendado por la IA mirando 3 fotogramas y leyendo lo que se dice."""
    model = llm.LocalLLM.get(log)
    d = end - start
    frames = grab_frames(src, [start + d * 0.2, start + d * 0.5, start + d * 0.8])
    examples = profile.title_examples if profile else None
    # cómo se escriben las palabras en lo que dices en tus clips: para arreglar tildes y pillar palabras inventadas
    vocab = llm.vocab_from(profile.name, [x for _, x in profile.clip_examples] + list(profile.title_examples)) \
        if profile else None
    return llm.suggest_title(model, text, frames, examples, avoid, temperature, about=about,
                             rules=getattr(profile, "_over", None), vocab=vocab,
                             weights=stats.boosted(profile.title_examples, profile.title_weights) if profile else None,
                             guide=getattr(profile, "title_guide", "") or "",
                             lessons=getattr(profile, "title_lessons", None))


def choose_situations(cands, dur: float, min_d: float, min_note: float = 0.65) -> list:
    """Nº idóneo con la IA grande: las situaciones que la IA aprueba, de mejor a peor, sin solaparse.
    Dos situaciones que solo se tocan conviven (cada una se queda con su parte)."""
    # como mucho 1 clip cada 5 min de directo: antes salían ~40 por directo de 2 h (1 cada 3 min) y muchos eran
    # relleno; tú sacas bastantes menos y con la situación entera
    cap = int(np.clip(dur / 300, 1, 40))
    chosen: list = []
    # manda la nota de la IA (que leyó el directo entero); el análisis de audio solo desempata
    ranked = sorted([c for c in cands if c.source == "ia" and c.note >= min_note],
                    key=lambda c: c.note * 100 + 0.3 * c.score, reverse=True)
    for c in ranked:
        # si casi todo ya está en otro clip, sobra; si solo se pisan un poco, cada uno se queda con su parte
        if any(min(c.end, o.end) - max(c.start, o.start) > 0.5 * c.duration for o in chosen):
            continue
        for o in chosen:
            if o.start <= c.start < o.end:
                c.start = o.end
            elif o.start < c.end <= o.end:
                c.end = o.start
        if c.duration < min_d * 0.7 or any(c.start < o.end and c.end > o.start for o in chosen):
            continue
        chosen.append(c)
        if len(chosen) >= cap:
            break
    return chosen


def combine_pool(model, pool: list, segs, energy, hop, vis, settings, action, max_span: float, game: str,
                 log, peek) -> list:
    """«Juntar situaciones»: las situaciones seguidas que la IA ve como la MISMA historia se vuelven un solo clip
    más largo (con la nota que la IA le pone al conjunto). Solo se juntan si juntas valen al menos lo mismo que la
    mejor de ellas por separado."""
    pool = sorted(pool, key=lambda c: c.start)
    try:
        groups = llm.combine_situations(model, [{"start": c.start, "end": c.end, "note": c.note, "title": c.title,
                                                  "why": c.why} for c in pool], max_span, game)
    except Cancelled:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"⚠️ No pude juntar situaciones ({e})")
        return pool
    used, merged = set(), []
    for g in groups:
        mem = [pool[i] for i in g["ids"]]
        best = max(m.note for m in mem)
        if g["note"] < best - 0.1:        # juntas quedan peor que la mejor sola: se quedan separadas
            continue
        i0, j1 = mem[0].seg_range[0], max(m.seg_range[1] for m in mem)
        a, b = mem[0].start, max(m.end for m in mem)
        c = Candidate(a, b, " ".join(s.text for s in segs[i0:j1 + 1]), (i0, j1), source="ia")
        c.note, c.merged = max(g["note"], best), len(mem)
        c.members = list(mem)
        c.title = g["title"] or mem[0].title
        c.why = g["why"] or " / ".join(m.why for m in mem if m.why)[:200]
        c.skip = sorted(x for m in mem for x in m.skip)
        c.feats = compute_features(c, segs, energy, hop, vis, settings.extra_keywords, action)
        merged.append(c)
        used.update(g["ids"])
        log(f"🔗 Junto {len(mem)} situaciones de la misma historia [{_fmt(a)}–{_fmt(b)}] «{c.title}» "
            f"({c.note * 10:.0f}/10; por separado: {', '.join(f'{m.note * 10:.0f}' for m in mem)})")
        peek("situacion", {"start": a, "end": b, "note": c.note, "title": c.title})
    if not merged:
        log("🔗 Ninguna situación seguida es la misma historia: se quedan como están")
    return sorted([c for i, c in enumerate(pool) if i not in used] + merged, key=lambda c: c.start)


def parse_score_range(txt: str) -> tuple[int, int] | None:
    """Los puntos ★ (0-100) que escribiste: «85» = de 85 para arriba; «60-69», «60 a 69» = de 60 a 69;
    «hasta 70» o «-70» = de 0 a 70. Vacío o sin números = sin filtro (None)."""
    import re
    s = (txt or "").strip().lower()
    nums = [int(x) for x in re.findall(r"\d{1,3}", s)]
    if not nums:
        return None
    nums = [max(0, min(100, n)) for n in nums]
    if len(nums) >= 2:
        lo, hi = sorted(nums[:2])
        return lo, hi
    n = nums[0]
    if re.match(r"^\s*(hasta|<|-|menos de|máx|max)", s):
        return 0, n
    return n, 100


def shown_score(c) -> int:
    """Los puntos ★ tal como salen en la tarjeta del clip."""
    return int(f"{round(c.score, 1):.0f}")


def in_score_range(c, rng) -> bool:
    return rng is None or rng[0] <= shown_score(c) <= rng[1]


def score_range_text(rng) -> str:
    if rng is None:
        return ""
    return f"★ {rng[0]} o más" if rng[1] >= 100 else (f"★ hasta {rng[1]}" if rng[0] <= 0 else f"★ {rng[0]}-{rng[1]}")


def all_situations(cands, min_note: float = 0.0) -> list:
    """«Todas las situaciones»: un clip por cada una con nota de `min_note` o más, sin tope. Solo se junta lo que
    es el mismo trozo de vídeo (coincide más del 80 %); dos situaciones que se pisan en parte salen las dos completas.
    Con «Juntar situaciones», una situación floja entra si va junto a otra buena (la nota es la del conjunto)."""
    chosen: list = []
    ia = [c for c in cands if c.source == "ia" and c.note >= min_note - 1e-6]
    for c in sorted(ia, key=lambda c: c.note * 100 + 0.3 * c.score, reverse=True):
        if all(min(c.end, o.end) - max(c.start, o.start) <= 0.8 * max(c.duration, o.duration) for o in chosen):
            chosen.append(c)
    return chosen


def editor_lines(segs, energy: np.ndarray, action: np.ndarray, hop: float,
                 describe=None, max_desc: int = 60, progress=None) -> list[tuple[float, str]]:
    """Transcripción para que la IA lea el directo como un editor: lo que se dice, más lo que se OYE cuando
    nadie habla (tiroteos, explosiones o calma) y los gritos. Con `describe(a, b)` la IA además MIRA los ratos
    largos sin hablar con acción y cuenta qué se ve (un ataque, un vehículo, una muerte…)."""
    seen: dict[float, str] = {}
    if describe is not None:
        gaps, prev = [], 0.0
        for s in segs:
            if s.start - prev >= 8.0:
                x = action[int(prev / hop):int(s.start / hop)]
                a = float(np.mean(x)) if len(x) else 0.0
                if a > 0.1:
                    gaps.append(((s.start - prev) * a, prev, s.start))
            prev = max(prev, s.end)
        gaps = sorted(gaps, reverse=True)[:max_desc]
        for n, (_, a, b) in enumerate(sorted(gaps, key=lambda g: g[1])):
            if progress:
                progress(n / max(1, len(gaps)))
            try:
                d = describe(a, b)
            except Exception:  # noqa: BLE001
                d = ""
            if d:
                seen[round(a, 2)] = d
    def act(a: float, b: float) -> float:
        x = action[int(a / hop):max(int(a / hop) + 1, int(b / hop))]
        return float(np.mean(x)) if len(x) else 0.0

    def peak(a: float, b: float) -> float:
        x = energy[int(a / hop):max(int(a / hop) + 1, int(b / hop))]
        return float(np.max(x)) if len(x) else 0.0

    out: list[tuple[float, str]] = []
    prev_end = 0.0
    for s in segs:
        gap = s.start - prev_end
        if gap >= 4.0:
            a = act(prev_end, s.start)
            desc = ("tiroteo/explosiones fuertes" if a > 0.55 else "disparos y acción" if a > 0.25
                    else "algo de ruido del juego" if a > 0.1 else "calma")
            vis_d = seen.get(round(prev_end, 2))
            out.append((prev_end, f"(sin hablar {gap:.0f} s · {desc}" + (f" · se ve: {vis_d})" if vis_d else ")")))
        tags = []
        if peak(s.start, s.end) > 2.5:
            tags.append("¡grito!")
        if act(s.start, s.end) > 0.55:
            tags.append("con disparos")
        out.append((s.start, s.text + (f"  ({', '.join(tags)})" if tags else "")))
        prev_end = max(prev_end, s.end)
    return out


def _release_whisper():
    _MODEL_CACHE.clear()
    gc.collect()


def resolve_layout(req: str, fmt_profile: StyleProfile | None) -> tuple[str, dict | None]:
    """«mio» = tu formato aprendido: 4:5 lleno y estrechado (Arma) o tu 9:16 (p. ej. split de GTA 6), con tu logo.
    Devuelve (formato para el render, identidad visual a aplicar o None)."""
    if req != "mio":
        return req, None
    if fmt_profile is None:
        return "auto", None
    v = fmt_profile.visual or {}
    if v.get("layout_over"):      # el encuadre que pusiste a mano en tu estilo
        return v["layout_over"], v
    cw, ch = v.get("canvas") or (1080, 1920)
    if abs(cw / ch - 9 / 16) > 0.03:
        return "lleno", v
    return (fmt_profile.layout_guess or "auto"), v


def build_extras(flags: dict, fmt_visual: dict | None, squeeze: float, words, energy, hop: float,
                 a: float, b: float, seed: int, sfx_plan: list | None = None,
                 zoom_plan: list | None = None, narr_plan: list | None = None) -> Extras:
    """Lienzo/logo de «Mi formato» + censura + zoom + efectos de sonido para un clip.
    `sfx_plan` / `zoom_plan`: TUS efectos y TUS zooms (aprendidos de tus clips), en segundos desde `a`; con ellos no
    se improvisa nada. None = no hay nada aprendido: los de serie, en los momentos fuertes."""
    import random

    from .censor import beep_intervals
    from .effects import pick_sound, strong_moments

    ex = Extras(squeeze=squeeze)
    if flags.get("narrator") and narr_plan:     # «🎙️ Narrador como el mío»
        ex.narr = [(float(x[0]), str(x[1]), float(x[2]), str(x[3]), *([str(x[4])] if len(x) > 4 else []))
                   for x in narr_plan]
    if fmt_visual:
        if fmt_visual.get("canvas"):
            ex.canvas = tuple(fmt_visual["canvas"])
        if fmt_visual.get("out_size"):      # la resolución que escribiste en tu estilo
            ex.canvas = ex.out_size = tuple(fmt_visual["out_size"])
        # «No poner logo»: Chispa no añade el tuyo (si el directo ya lo trae grabado de OBS, ese se queda)
        ex.watermark = fmt_visual.get("watermark") if flags.get("logo", True) else None
    if flags.get("censor"):
        ex.beeps = beep_intervals(words, a, b)
    need = (flags.get("zoom_fx") and zoom_plan is None) or (flags.get("sound_fx") and sfx_plan is None)
    moments = strong_moments(energy, hop, a, b) if need else []
    if flags.get("zoom_fx") and zoom_plan is not None:
        zp = sorted(zoom_plan, key=lambda z: z[0])     # TUS zooms: donde los harías tú y como los haces tú
        ex.zooms = [float(z[0]) for z in zp]
        ex.zoom_specs = [dict(z[1]) if len(z) > 1 and z[1] else None for z in zp]
    elif flags.get("zoom_fx"):
        ex.zooms = moments
    if flags.get("sound_fx") and sfx_plan is not None:
        ex.sfx = list(sfx_plan)        # TUS sonidos, donde los pondrías tú (sonidos.py)
    elif flags.get("sound_fx"):
        rnd = random.Random(seed)
        s0 = pick_sound("inicio", rnd)
        if s0:
            ex.sfx.append((0.0, s0, 0.5))
        for t in moments:
            s = pick_sound("impacto", rnd)
            if s:
                ex.sfx.append((max(0.0, t - 0.05), s, 0.55))
    return ex


def auto_fx(meta: dict, kind: str, words, energy, hop: float) -> list[dict]:
    """Los pitidos («beep»), zooms o sonidos («sfx») que el render pondría solo en este clip, como lista que el
    editor puede enseñar, mover y borrar. Tiempos en segundos del directo."""
    a, b = meta["start"], meta["end"]
    plan = [(x[0] - a, *x[1:]) for x in meta["sfx_plan"] if x[0] >= a - 0.05] \
        if meta.get("sfx_plan") is not None else None
    ex = build_extras({"censor": True, "zoom_fx": True, "sound_fx": True}, None, 0.0, words, energy, hop, a, b,
                      seed=int(meta.get("k") or a), sfx_plan=plan, zoom_plan=_zoom_plan_of(meta))
    if kind == "beep":
        return [{"t": round(a + x, 3), "d": round(y - x, 3)} for x, y in ex.beeps]
    if kind == "zoom":
        return [{"t": round(a + z, 3), **(sp or {})} for z, sp in zip(ex.zooms, ex.zoom_specs or [None] * len(ex.zooms))]
    out = []
    for it in ex.sfx:
        t, path, vol = it[:3]
        e = {"t": round(a + t, 3), "file": str(path), "vol": float(vol), "name": Path(path).stem,
             "off": float(it[3]) if len(it) > 3 else 0.0, "dur": float(it[4]) if len(it) > 4 else 0.0}
        if t <= 0.05:
            e["where"] = "start"
        out.append(e)
    return out


def _zoom_plan_of(meta: dict) -> list | None:
    """Los zooms aprendidos guardados en el clip (en segundos del directo) → segundos desde su inicio."""
    zp = meta.get("zoom_plan")
    if zp is None:
        return None
    a = meta["start"]
    return [(float(z[0]) - a, z[1] if len(z) > 1 else None) for z in zp if float(z[0]) >= a - 0.05]


def _fx_flags(settings: Settings) -> dict:
    return {"censor": settings.censor, "zoom_fx": settings.zoom_fx, "sound_fx": settings.sound_fx,
            "logo": settings.add_logo, "jump_cuts": settings.jump_cuts, "open_hook": settings.open_hook,
            "narrator": settings.narrator}


def _narr_plan_of(meta: dict) -> list | None:
    """Lo que dice tu narrador en el clip (guardado en segundos del directo) → segundos desde su inicio."""
    a, b = meta["start"], meta["end"]
    out = [(float(x[0]) - a, x[1], float(x[2]), x[3], *x[4:5]) for x in (meta.get("narr_plan") or [])
           if (len(x) > 4 and x[4] in ("ini", "fin")) or a - 0.05 <= float(x[0]) < b]
    return out or None


def _learned_edit(*profiles) -> dict:
    """Tus cortes aprendidos: los del juego, los del estilo elegido o los del estilo de «Mi formato»."""
    for p in profiles:
        e = getattr(p, "edit", None) if p is not None else None
        if e:
            return e
    return {}


def _learned_sfx(*profiles) -> dict:
    """Tus efectos de sonido aprendidos (los del juego, los del estilo elegido o los del estilo de «Mi formato»)."""
    for p in profiles:
        s = getattr(p, "sfx", None) if p is not None else None
        if s and s.get("sounds"):
            return s
    return {}


def _learned_zoom(*profiles) -> dict:
    """Tus zooms aprendidos (los del juego, los del estilo elegido o los del estilo de «Mi formato»)."""
    for p in profiles:
        z = getattr(p, "zoom", None) if p is not None else None
        if z and z.get("n_clips"):
            return z
    return {}


def _learned_hooks(*profiles) -> dict:
    """Tus ganchos aprendidos: los del juego, los del estilo elegido o los del estilo de «Mi formato»."""
    for p in profiles:
        h = getattr(p, "hooks", None) if p is not None else None
        if h and h.get("ok"):
            return h
    return {}


def _kept_lines(lines, keep, a: float, b: float) -> list:
    """Las líneas para la IA que caen en lo que se queda del clip (lo quitado no puede ser el gancho)."""
    keep = keep or [(a, b)]
    return [(t, x) for t, x in lines if a - 0.5 <= t <= b and any(k0 - 0.5 <= t <= k1 for k0, k1 in keep)]


def _peak_lines(words, energy, action, hop: float, a: float, b: float, keep) -> list:
    """Los golpes fuertes de los ratos sin hablar, en su segundo exacto (para que la IA pueda elegir una muerte o
    una explosión como gancho, no solo frases)."""
    out = []
    if action is None or not len(action):
        return out
    prev, gaps = a, []
    for w in words:
        if w.end <= a or w.start >= b:
            continue
        if w.start - prev >= 2.5:
            gaps.append((prev, w.start))
        prev = max(prev, w.end)
    if b - prev >= 2.5:
        gaps.append((prev, b))
    for g0, g1 in gaps:
        i0, i1 = int(g0 / hop), min(len(action), int(g1 / hop))
        seg = action[i0:i1]
        for k in np.argsort(seg)[::-1][:3]:
            if seg[k] < 0.75:
                continue
            t = (i0 + int(k)) * hop
            txt = "disparos/explosión fuerte" if seg[k] >= 1.2 else "golpe o disparo"
            if i0 + k < len(energy) and energy[i0 + k] >= 2.0:
                txt += " y grito"
            out.append((t, f"({txt})"))
    return [(t, x) for t, x in out if any(k0 <= t <= k1 for k0, k1 in (keep or [(a, b)]))]


def choose_hook(c, words, energy, action, hop: float, learned: dict, model=None, lines=None,
                game: str = "", log=print) -> tuple[float, float] | None:
    """«Empezar con gancho»: el trozo de este clip que va al principio. Lo elige la IA mirando tus ganchos; si no
    hay IA o no acierta, el momento más fuerte del clip (pesado como tus ganchos)."""
    a, b = c.start, c.end
    _, lo, hi = ganchos.hook_len(learned)
    first = ganchos.earliest(a, b, learned)
    if b - first < lo:
        return None
    if model is not None and lines:
        try:
            about = f"{c.title}: {c.why}" if getattr(c, "source", "") == "ia" and c.title else ""
            seen = sorted(_kept_lines(lines, c.keep, a, b) + _peak_lines(words, energy, action, hop, a, b, c.keep),
                          key=lambda x: x[0])
            got = llm.choose_hook(model, seen, a, b, first, lo, hi, ganchos.examples_text(learned), about, game)
            if got:
                h = ganchos.snap_hook(got[0], got[1], words, learned, a, b, energy, action, hop)
                kept = sum(e - s for s, e in ganchos.hook_pieces(h, c.keep)) if h else 0.0
                if h and kept >= max(1.2, 0.6 * (h[1] - h[0])):
                    if got[2]:
                        log(f"   la IA: {got[2]}")
                    return h
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ gancho IA: {e}")
    return ganchos.pick_hook(a, b, words, energy, action, hop, learned, c.keep)


def choose_sfx(c, k: int, learned: dict, lines, words, energy, hop: float, use_llm: bool, log) -> list | None:
    """Tus efectos de sonido para este clip: la IA los elige leyendo el clip (con tus ejemplos delante); sin IA, en
    los momentos fuertes. Devuelve lo que necesita el render (segundos desde el inicio del clip)."""
    from . import sonidos
    plan = []
    if use_llm and lines:
        try:
            seen = [(t - c.start, x) for t, x in _kept_lines(lines, c.keep, c.start, c.end)]
            about = f"{c.title}: {c.why}" if c.source == "ia" and c.title else ""
            plan = sonidos.place_llm(llm.LocalLLM.get(log), seen, c.end - c.start, learned, about)
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ efectos de sonido IA: {e}")
            plan = sonidos.place_rules(words, energy, hop, c.start, c.end, learned, seed=k)
    else:
        plan = sonidos.place_rules(words, energy, hop, c.start, c.end, learned, seed=k)
    if plan:
        plan = sonidos.snap(plan, words, c.start, learned, c.end - c.start)      # al milímetro, como tú
        names = {sid: s["name"] for sid, s in learned["sounds"].items()}
        log(f"🔊 Clip {k}: " + ", ".join(f"«{names.get(e['id'], '?')}» en {e['t']:.2f}s" for e in plan))
    return sonidos.to_extras(plan, learned)


def profile_names(*items) -> list[str]:
    """Los nombres de estilo (sin «__juego») de los estilos o nombres dados, sin repetir."""
    out = []
    for p in items:
        n = p if isinstance(p, str) else getattr(p, "name", "") if p is not None else ""
        n = (n or "").split("__", 1)[0]
        if n and n not in out:
            out.append(n)
    return out


def choose_narr(c, k: int, title: str, narr: dict, words, log, use_llm: bool = True) -> list | None:
    """Lo que diría tu narrador en este clip, como en tus clips: lo que cuenta (lo escribe la IA imitando tus
    ejemplos) y tus frases fijas (las de siempre, con lo que las usas). Una voz de Windows lo lee y se coloca donde
    lo pondrías tú. Devuelve [(segundos desde el inicio del clip, wav, duración, texto, ancla)]."""
    import random

    from . import narrador
    from .config import data_dir
    rnd = random.Random(f"narr{k}{c.start:.1f}")
    frases = []
    try:
        if use_llm and narrador.cuenta_cosas(narr):
            said = _lineas_de([((w.start - c.start), w.text) for w in words if c.start <= w.start < c.end])
            frases += narrador.escribir(llm.LocalLLM.get(log), narr, title, said, c.end - c.start, k)
        frases += narrador.fijas_para(narr, rnd)
        if not frases:
            log(f"🎙️ Clip {k}: sin narrador (como en muchos de tus clips)")
            return None
        wavs = narrador.sintetizar([f["texto"] for f in frases], narr, data_dir() / "narraciones")
        plan = narrador.colocar(frases, wavs, words, c.start, c.end, c.keep)
    except Cancelled:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"⚠️ narrador del clip {k}: {str(e)[-200:]}")
        return None
    donde = {"ini": "al empezar", "fin": "al final"}
    for p in plan:
        log(f"🎙️ Clip {k}: «{p['texto'][:80]}» " + (donde.get(p["ancla"]) or f"en {p['t'] - c.start:.1f}s"))
    return [(round(p["t"] - c.start, 3), p["wav"], p["dur"], p["texto"], p["ancla"]) for p in plan]


def _lineas_de(lines: list[tuple[float, str]]) -> list[tuple[float, str]]:
    """Las palabras del clip juntadas en frases cortas con su segundo (para que la IA lea el clip)."""
    out, cur, t0 = [], [], None
    for t, w in lines:
        if t0 is None:
            t0 = t
        cur.append(w.strip())
        if w.strip().endswith((".", "?", "!", "…")) or len(cur) >= 14:
            out.append((max(0.0, t0), " ".join(cur)))
            cur, t0 = [], None
    if cur:
        out.append((max(0.0, t0 or 0.0), " ".join(cur)))
    return out


def choose_zoom(c, k: int, learned: dict, lines, words, energy, hop: float, use_llm: bool, log,
                sfx_plan: list | None = None) -> list:
    """Tus zooms para este clip, como los harías tú: la IA elige dónde leyendo el clip (con tus ejemplos reales
    delante); sin IA, en los momentos fuertes con tu frecuencia. Cada uno se pega al milímetro (a tu efecto de sonido
    o al final de la palabra, con tu separación) y sale con TU forma de zoom. Si en tus clips no haces zoom, ninguno.
    Devuelve [(segundos desde el inicio del clip, forma)]."""
    from . import zooms
    if not (learned.get("kinds")):
        return []
    import random
    # en cuántos de tus clips haces zoom: si es en pocos, en pocos clips de los nuevos también
    if random.Random(f"zoom{k}{c.start:.1f}").random() > max(0.2, float(learned.get("share", 1.0))):
        log(f"🔍 Clip {k}: sin zoom (en tus clips lo haces en el {learned.get('share', 0):.0%})")
        return []
    sfx_times =[float(x[0]) for x in (sfx_plan or []) if x[0] > 0.05]
    plan = []
    if use_llm and lines:
        try:
            seen = [(t - c.start, x) for t, x in _kept_lines(lines, c.keep, c.start, c.end)]
            about = f"{c.title}: {c.why}" if c.source == "ia" and c.title else ""
            plan = zooms.place_llm(llm.LocalLLM.get(log), seen, c.end - c.start, learned, about, sfx_times)
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ zooms IA: {e}")
            plan = zooms.place_rules(words, energy, hop, c.start, c.end, learned, seed=k, sfx_times=sfx_times)
    else:
        plan = zooms.place_rules(words, energy, hop, c.start, c.end, learned, seed=k, sfx_times=sfx_times)
    plan = zooms.snap(plan, words, c.start, learned, sfx_times)
    if c.keep:      # que caigan en lo que se queda del clip
        plan = [e for e in plan if any(k0 - 0.05 <= c.start + e["t"] <= k1 for k0, k1 in c.keep)]
    if plan:
        log(f"🔍 Clip {k}: " + ", ".join(f"zoom {e['kind']} en {e['t']:.2f}s" + (f" ({e['why']})" if e.get("why") else "")
                                         for e in plan))
    ts, specs = zooms.to_extras(plan, learned)
    return [(t, sp) for t, sp in zip(ts, specs)]


def fit_cuts(c, segs, words, edit: dict, busy, min_d: float, max_d: float, total: float) -> float:
    """«Cortes como los míos»: qué trozos se quedan del clip y que, YA CORTADO, dure como tus clips (si queda
    corto sigue con lo que se dice justo después; si queda largo, acaba una frase antes). Devuelve su duración."""
    keep, kept = [(c.start, c.end)], c.end - c.start
    for _ in range(30):
        keep = cortes.plan_keep(c.start, c.end, words, edit, busy, c.skip)
        kept = sum(e - s for s, e in keep)
        if kept > max_d:
            prev = [s for s in segs if c.start + min_d * 0.5 < s.end + 0.35 < c.end - 0.3]
            if not prev:
                break
            c.end = prev[-1].end + 0.35
            continue
        if kept < min_d:
            nxt = next((s for s in segs if s.start >= c.end - 0.3), None)
            if nxt is None or nxt.start - c.end > 8 or nxt.end + 0.35 > total:
                break
            c.end = min(total, nxt.end + 0.35)
            continue
        break
    c.keep = keep
    return kept


_FILES = threading.RLock()


def render_from_meta(meta: dict, settings: Settings, log=print, progress=None) -> dict:
    """Vuelve a renderizar un clip con los cambios del mini editor (inicio/fin, título, formato…)."""
    src = meta["source"]
    if not Path(src).exists():
        raise RuntimeError("El vídeo original ya no existe; solo puedo cambiar el título del archivo.")
    set_performance(settings.perf_mode, settings.use_gpu)
    info = probe(src)
    wav = extract_audio(src)
    draft = not meta.get("file")            # un clip en revisión que todavía no se ha renderizado
    manual = bool(meta.get("manual_keep") or draft) and bool(meta.get("keep"))    # los cortes, tal cual están
    segs = transcribe(src, wav, info.duration, meta.get("whisper_model", settings.whisper_model),
                      meta.get("language", settings.language), settings.use_gpu, log=log)
    active = _profile_of(meta, settings)
    base = StyleProfile.for_format(active)
    game_style = base.for_game(meta["game"]) if meta.get("game") and base is not None and base.games else None
    if game_style is not None and active is not None:
        active = game_style
    profile = active if meta.get("mode") == "estilo" else None
    hook_on = meta.get("hook_on", True)
    lk = make_look(settings, profile or active or game_style, meta.get("mode", "improvisar"), "", meta.get("sub_style"))
    lk.hook = _hook_text(meta["title"], lk.hook_style == "texto") if hook_on else ""
    flags = {k: meta.get(k, False) for k in ("censor", "zoom_fx", "sound_fx", "jump_cuts", "narrator")}
    flags["logo"] = meta.get("logo", True)      # clips de antes de existir la opción: con logo, como se hicieron
    lk.censor = bool(flags["censor"])
    outro = None      # «Mi cierre aprendido» ya no existe
    req = meta.get("layout_req", "auto")
    lay_req, fmt_v = editor_layout(req, game_style, active)
    # un formato con tu cámara necesita saber dónde está tu cara aunque «Analizar caras» esté apagado
    vis = _cached_visual(src, info.duration, faces=settings.detect_faces or lay_req in ("split", "cara"),
                         use_gpu=settings.use_gpu)
    energy, hop = audio_energy(wav)
    words = all_words(segs)
    # tus subtítulos corregidos (para lo que se ve y la censura; los cortes se calculan con lo que se oyó)
    subs = edits.visible_words(edits.apply_words(words, meta.get("word_edits")))
    plan = [(x[0] - meta["start"], *x[1:]) for x in meta["sfx_plan"] if x[0] >= meta["start"] - 0.05] \
        if meta.get("sfx_plan") is not None else None
    ex = build_extras(flags, fmt_v, meta.get("squeeze", settings.squeeze), subs, energy, hop,
                      meta["start"], meta["end"], seed=int(meta.get("k") or meta["start"]), sfx_plan=plan,
                      zoom_plan=_zoom_plan_of(meta), narr_plan=_narr_plan_of(meta))
    if meta.get("canvas"):              # lienzo y posición elegidos en el editor
        ex.canvas = ex.out_size = tuple(meta["canvas"])
    ex.pan = float(meta.get("pan") or 0.0)
    ex.cam_box, ex.game_box = meta.get("cam_box"), meta.get("game_box")
    ex.overlays = list(meta.get("overlays") or [])
    manual_fx = {k: meta.get("fx_" + k) for k, flag in (("beep", "censor"), ("zoom", "zoom_fx"), ("sfx", "sound_fx"))
                 if flags.get(flag) and meta.get("fx_" + k) is not None}
    ex.manual_fx = manual_fx or None
    keep = None
    action = action_track(wav, hop) if (meta.get("jump_cuts") or meta.get("open_hook")) else None
    if manual:
        keep = [(float(a), float(b)) for a, b in meta["keep"]]
    elif meta.get("jump_cuts"):     # tus cortes, otra vez (por si cambiaste el inicio o el fin)
        edit = cortes.for_stream(_learned_edit(game_style, active, base), words)
        busy = cortes.busy_checker(action, energy, hop, vis, lookahead=settings.cut_lookahead, video=src)
        keep = cortes.plan_keep(meta["start"], meta["end"], words, edit, busy,
                                [tuple(x) for x in meta.get("skip", [])])
        meta["keep"] = [[round(s, 2), round(e, 2)] for s, e in keep]
    hook = None
    if meta.get("open_hook"):     # el gancho que eligió la IA, si sigue dentro del clip; si no, el momento más fuerte
        learned_h = _learned_hooks(game_style, active, base)
        g = meta.get("gancho")
        first = ganchos.earliest(meta["start"], meta["end"], learned_h)
        if g and (manual or first - 0.6 <= g[0] < g[1] <= meta["end"]):
            hook = (float(g[0]), float(g[1]))
        else:
            hook = ganchos.pick_hook(meta["start"], meta["end"], words, energy, action, hop, learned_h, keep)
        meta["gancho"] = [round(hook[0], 2), round(hook[1], 2)] if hook else None
    pieces = ganchos.hook_pieces(hook, keep)
    if draft:
        folder = Path(meta["out_dir"])
        folder.mkdir(parents=True, exist_ok=True)
        old = None
        new = unique_mp4(folder, meta["title"])
    else:
        old = Path(meta["file"])
        folder = old.parent
        new = unique_mp4(folder, meta["title"], keep=old)
    tmp_out = folder / f"render_{threading.get_ident()}.tmp.mp4"      # en el mismo disco que el clip
    try:
        used = render_clip(src, info, vis, subs, meta["start"], meta["end"], str(tmp_out), lay_req, lk, outro,
                           progress=progress, extras=ex, keep=keep, hook=pieces or None,
                           speeds=meta.get("speeds"), hook_speed=meta.get("hook_speed") or 1.0)
    except BaseException:       # cancelado o fallido: que no quede un video a medias en tu carpeta
        try:
            tmp_out.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    with _FILES:       # con varios renders a la vez: nombre y resumen, de uno en uno
        if old is None:
            new = unique_mp4(folder, meta["title"])
        old_side = {ext: side_existing(old, ext) for ext in (".jpg", ".json")} if old else {}
        if old and old.exists() and old != new:
            old.unlink()
        tmp_out.replace(new)
    for p in old_side.values():
        if p is not None and p.exists():
            p.unlink()
    for k in ("draft", "out_dir", "selected"):
        meta.pop(k, None)
    meta.update(file=str(new), layout=used, thumb=str(side(new, ".jpg")))
    meta["text"] = " ".join(s.text for s in segs if s.end > meta["start"] and s.start < meta["end"])
    if old is not None:                         # la portada del nombre anterior ya no vale
        _cover_file(old).unlink(missing_ok=True)
    try:
        items = edits.clip_pieces({**meta, "keep": meta.get("keep") if keep else None})
        cover = meta.get("cover") or {}
        at = None
        if cover:
            at = edits.clip_time(items, cover["t"], cover.get("where"))
            at = at if at is not None else edits.clip_time(items, cover["t"])
        if at is not None:                      # tu portada: miniatura y además una imagen junto al video
            thumbnail(str(new), at, meta["thumb"])
            run_ffmpeg(["-ss", f"{at:.2f}", "-i", str(new), "-frames:v", "1", "-q:v", "2", str(_cover_file(new))])
        else:
            hd = sum(i["dur"] for i in items if i["kind"] == "hook")
            kept = sum(i["dur"] for i in items if i["kind"] == "main")
            # con gancho, la miniatura es el gancho (lo mejor del clip)
            thumbnail(str(new), hd / 2 if hd else min(2.0, kept / 2), meta["thumb"])
    except Exception as e:  # noqa: BLE001
        log(f"⚠️ miniatura: {e}")
        meta["thumb"] = ""
    side(new, ".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    with _FILES:
        if old is None:
            s = find_summary(folder) or summary_path(folder)
            items = json.loads(s.read_text(encoding="utf-8")) if s.exists() else []
            items = sorted(items + [meta], key=lambda m: m.get("score", 0), reverse=True)
            s.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            _update_summary(new.parent, meta, old)
    return meta


def _cover_file(mp4: Path) -> Path:
    return mp4.with_name(f"{mp4.stem} portada.jpg")


def editor_layout(req: str, game_style, active) -> tuple[str, dict | None]:
    """El formato que pide un clip (también «lleno», elegido a mano en el editor, con tu logo del estilo)."""
    fmt_prof = game_style or StyleProfile.for_format(active)
    if req == "lleno":
        return "lleno", (fmt_prof.visual if fmt_prof is not None else None) or None
    return resolve_layout(req, fmt_prof if req == "mio" else None)


def _update_summary(folder: Path, meta: dict, old_file: Path) -> None:
    s = find_summary(folder)
    if s is None:
        return
    items = json.loads(s.read_text(encoding="utf-8"))
    items = [meta if Path(m["file"]) in (old_file, Path(meta["file"])) else m for m in items]
    s.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


class _Plan:
    """Reparte la barra de progreso según el TIEMPO estimado de cada etapa, para que avance de forma
    pareja y el «tiempo restante» sea creíble. Las estimaciones se pueden corregir sobre la marcha."""

    def __init__(self, progress: Callable[[float, str], None], cancel: threading.Event, est: dict[str, float]):
        self.progress, self.cancel, self.est = progress, cancel, dict(est)
        self.order = list(est)
        self.pos = 0.0
        self.lock = threading.Lock()
        self.abort = threading.Event()
        self.marks: list[tuple[str, float]] = []      # (etapa, cuándo empezó): para el desglose de tiempos
        _TL.plan = self

    def set(self, key: str, seconds: float) -> None:
        self.est[key] = max(0.0, seconds)

    def durations(self, end: float) -> dict[str, float]:
        """Segundos por etapa: audio, voz (transcripción), analisis (energía, imagen, momentos, IA) y render."""
        out = {"audio": 0.0, "voz": 0.0, "analisis": 0.0, "render": 0.0}
        names = {"audio": "audio", "voz": "voz", "clips": "render"}
        for i, (k, t) in enumerate(self.marks):
            nxt = self.marks[i + 1][1] if i + 1 < len(self.marks) else end
            out[names.get(k, "analisis")] += max(0.0, nxt - t)
        return out

    def stage(self, key: str, label: str) -> Callable[[float], None]:
        self.marks.append((key, time.time()))
        rest = self.order[self.order.index(key):]
        tot = sum(self.est[k] for k in rest) or 1.0
        lo = self.pos
        hi = lo + (1.0 - lo) * self.est[key] / tot
        self.pos = hi
        last = [-1.0]

        def f(x: float, lbl: str | None = None):
            if self.cancel.is_set() or self.abort.is_set():
                raise Cancelled()
            v = lo + (hi - lo) * min(1.0, max(0.0, x))
            with self.lock:
                if v >= last[0]:
                    last[0] = v
                    self.progress(v, lbl or label)
        f(0)
        return f


def run(video: str, settings: Settings, progress: Callable[[float, str], None],
        log: Callable[[str], None], cancel: threading.Event | None = None,
        on_clip: Callable[[dict], None] | None = None, peek: Peek | None = None,
        ahead: Callable[[], None] | None = None, timing: dict | None = None) -> list[dict]:
    """Igual que siempre; con `timing` (un dict) se rellena el tiempo total y el de cada etapa, también si falla."""
    t0 = time.time()
    _TL.plan = None
    try:
        return _run(video, settings, progress, log, cancel, on_clip, peek, ahead)
    finally:
        if timing is not None:
            try:
                end = time.time()
                plan = getattr(_TL, "plan", None)
                timing["total"] = end - t0
                timing["etapas"] = plan.durations(end) if plan is not None else {}
            except Exception:  # noqa: BLE001
                pass


def _run(video: str, settings: Settings, progress: Callable[[float, str], None],
         log: Callable[[str], None], cancel: threading.Event | None = None,
         on_clip: Callable[[dict], None] | None = None, peek: Peek | None = None,
         ahead: Callable[[], None] | None = None) -> list[dict]:
    cancel = cancel or threading.Event()
    peek = peek or (lambda kind, data: None)
    set_performance(settings.perf_mode, settings.use_gpu)

    t0 = time.time()
    info = probe(video)
    log(f"🎞️ {Path(video).name} · {info.duration / 60:.0f} min · {info.width}x{info.height} @ {info.fps:.0f} fps")
    peek("texto", f"🎞️ Abriendo {Path(video).name} ({info.width}x{info.height}, {info.duration / 60:.0f} min)")

    profile = _active_profile(settings)
    mode = settings.mode if profile is not None or settings.mode == "improvisar" else "improvisar"
    if settings.mode == "estilo" and profile is None:
        log("ℹ️ No hay perfil de estilo entrenado: uso el modo Improvisar.")
    # estilo con varios juegos: averiguar a qué se juega y editar como tú editas ESE juego
    game, game_style = "", None
    base = StyleProfile.for_format(profile)
    if base is not None and base.games and (profile is not None or settings.layout == "mio"
                                            or settings.subtitle_style == "mio"):
        peek("texto", "🎮 Mirando a qué juego estás jugando…")
        get_model = (lambda: llm.LocalLLM.get(log)) if settings.use_llm and llm.is_available() else None
        if settings.force_game:
            game = settings.force_game
            log(f"🎮 Juego: {game} (lo elegiste tú)")
        else:
            game = video_game(get_model, video, list(settings.games or DEFAULT_GAMES), log)
        if not (cache_dir() / f"{file_key(video)}.{settings.whisper_model}.{settings.language}.json").exists():
            llm.LocalLLM.shutdown()      # primero hay que transcribir: la gráfica no da para las dos a la vez
        game_style = base.for_game(game)
        used_game = game if game in base.games else base.main_game
        log(f"🎮 Edito como tus clips de {used_game}")
        game = used_game
        if profile is not None:
            profile = game_style
    # un formato con cámara necesita encontrar tu cara aunque «Analizar caras» esté apagado (si no, no sé dónde
    # está tu cámara y el clip sale con el fondo desenfocado en vez de cámara arriba + juego abajo)
    fmt_check = game_style or StyleProfile.for_format(profile)
    faces = settings.detect_faces or settings.layout in ("split", "cara") or bool(
        settings.layout == "mio" and fmt_check is not None
        and resolve_layout("mio", fmt_check)[0] in ("split", "cara"))
    if faces and not settings.detect_faces:
        log("👤 Tu formato lleva tu cámara: busco dónde está aunque «Analizar caras» esté apagado")
    if settings.auto_duration:
        min_d, max_d = ideal_durations(mode, profile)
        log(f"⏱️ Duración idónea: entre {min_d:.0f} y {max_d:.0f} s")
    else:
        min_d, max_d = settings.min_duration, settings.max_duration
    if info.duration < min_d:
        raise RuntimeError("El vídeo es más corto que la duración mínima de un clip.")

    # ---- estimación de tiempos (para una barra pareja y un «tiempo restante» realista)
    dur = info.duration
    key = file_key(video)
    size = os.path.getsize(video)
    batch = perf("whisper_batch") if settings.use_gpu else 0
    have_wav = (cache_dir() / f"{key}.wav").exists()
    have_txt = (cache_dir() / f"{key}.{settings.whisper_model}.{settings.language}.json").exists()
    have_vis = _visual_cache(video, True).exists() or (not faces and _visual_cache(video, False).exists())
    kf = keyframe_spacing(video) if not have_vis else 0
    use_llm = settings.use_llm and llm.is_available()
    n_guess = int(np.clip(round(dur / 360), settings.clips_min, settings.clips_max)) if not (settings.auto_count or settings.all_situations) \
        else int(np.clip(dur / 300, 1, 40))
    clip_s = (min_d + max_d) / 2 \
        * (0.3 if settings.use_gpu else 1.2) + 2
    jobs = perf("render_jobs")
    plan = _Plan(progress, cancel, {
        "audio": 0 if have_wav else 2 + size / 150e6,
        "voz": 0 if have_txt else (10 + dur * (0.008 if batch else 0.016) if settings.use_gpu else dur * 0.3),
        "energia": 1,
        "imagen": 0 if have_vis else (3 + dur * 0.004 if kf <= 6 else dur * (0.2 if settings.use_gpu else 0.7)),
        "momentos": 3,
        "ia": ((40 + dur * 0.32) if llm.is_smart() else (25 + 1.0 * n_guess * 3)) if use_llm else 0,
        "clips": n_guess * (clip_s / max(1, jobs * 0.8) + (5 if use_llm else 0.3)),
    })

    from . import prefetch
    prefetch.esperar(video)       # si se estaba precalentando mientras trabajaba el video anterior, se espera a que acabe
    wav = extract_audio(video, plan.stage("audio", "Extrayendo audio"), dur)
    if ahead is not None:
        try:
            ahead()           # a partir de aqui la tarjeta de video queda ocupada: se prepara el siguiente video
        except Exception:  # noqa: BLE001
            pass
    peek("texto", "🎧 Audio listo. Escuchando lo que dices…")
    peek("linea", {"dur": dur})

    def seg_peek(s):
        peek("texto", f"[{_fmt(s.start)}] {s.text}")
        peek("habla", (s.start, s.end))

    segs = transcribe(video, wav, dur, settings.whisper_model, settings.language, settings.use_gpu,
                      progress=plan.stage("voz", "Transcribiendo con IA"), log=log, batch_size=batch,
                      on_segment=seg_peek)
    peek("habla_todo", [(s.start, s.end) for s in segs])
    log(f"📝 {len(segs)} frases transcritas")
    if not segs:
        raise RuntimeError("No se detectó voz en el vídeo.")

    plan.stage("energia", "Midiendo emoción del audio")
    energy, hop = audio_energy(wav)
    action = action_track(wav, hop)
    peek("senales", {"energy": energy, "action": action})
    vis_label = "Analizando imagen y caras" if faces else "Analizando imagen (sin caras)"
    peek("texto", "👀 Mirando el vídeo: cambios de escena" + (" y dónde está tu cara…" if faces else "…"))
    vis = _cached_visual(video, dur, plan.stage("imagen", vis_label), faces, peek, settings.use_gpu)

    learned_h = {}
    if settings.open_hook:
        learned_h = _learned_hooks(game_style, profile, StyleProfile.for_format(profile))
        hl = ganchos.hook_len(learned_h)[0]
        # la duración de tus clips ya incluye su gancho: lo que va detrás dura unos segundos menos
        lo_d = max(8.0, min_d - hl)
        min_d, max_d = lo_d, max(lo_d + 6.0, max_d - hl)
        if learned_h:
            log(f"🎣 Empiezo cada clip con su mejor momento, como tú (~{hl:.1f} s; aprendido de {learned_h['n']} "
                "de tus clips)")
        else:
            log(f"🎣 Empiezo cada clip con su mejor momento (~{hl:.1f} s). Aún no he aprendido tus ganchos: vuelve a "
                "entrenar tu estilo para que los elija como tú")
    edit, busy, fin, stretch = None, None, (min_d, max_d), 1.0
    if settings.jump_cuts:
        learned_e = _learned_edit(game_style, profile, StyleProfile.for_format(profile))
        ws_all = all_words(segs)
        edit = cortes.for_stream(learned_e, ws_all)
        busy = cortes.busy_checker(action, energy, hop, vis, lookahead=settings.cut_lookahead, video=video)
        r = cortes.removable_share(ws_all, edit, dur)
        if learned_e.get("ok"):
            log(f"✂️ Cortes como los tuyos: al hablar quito los silencios de más de {edit['pause_max']:.1f} s "
                "(salvo si pasa algo en pantalla)")
        else:
            log("✂️ Aún no he aprendido tus cortes (vuelve a entrenar tu estilo): uso cortes suaves")
        # en el directo se buscan tramos algo más largos: ya sin silencios durarán como tus clips
        stretch = 1.0 / (1.0 - r)
        min_d, max_d = min_d * stretch, max_d * stretch
        log(f"   aquí se va ~{r:.0%} del rato hablando en silencios: busco tramos de {min_d:.0f}-{max_d:.0f} s "
            f"para que queden de {fin[0]:.0f}-{fin[1]:.0f} s")

    learned = feedback.load_model()
    plan.stage("momentos", "Buscando los mejores momentos")
    cands = generate_candidates(segs, min_d, max_d, dur)
    for c in cands:
        c.feats = compute_features(c, segs, energy, hop, vis, settings.extra_keywords, action)
    score_candidates(cands, mode, profile, learned, min_d, max_d)
    peek("momentos", [{"start": c.start, "end": c.end, "score": c.score, "text": c.text[:90]}
                      for c in sorted(cands, key=lambda c: c.score, reverse=True)[:6]])

    situations = False
    if use_llm and llm.is_smart():
        # La IA grande lee el directo ENTERO y propone situaciones completas, como haría tu editor.
        plan.set("ia", 40 + dur * 0.32)
        try:
            _release_whisper()
            prog_ia = plan.stage("ia", "La IA está leyendo el directo entero")
            model = llm.LocalLLM.get(log)
            peek("texto", "🧠 La IA está leyendo todo el directo como un editor…")
            examples = profile.examples(settings) if profile is not None else []
            if examples:
                log(f"📚 La IA tiene presentes {len(examples)} de tus clips (los lee una vez y los recuerda de un "
                    "video al siguiente)")
            typ = profile.dur_mean * stretch if (profile is not None and profile.dur_mean) else (min_d + max_d) / 2
            # lo que la IA ya leyó de este directo (qué se ve en cada rato sin hablar y las situaciones) se guarda:
            # si vuelves a hacer clips del mismo video con los mismos ajustes, no lo lee otra vez
            ia_file = cache_dir() / f"{key}.ia_{llm.active_model()}.json"
            try:
                ia_mem = json.loads(ia_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                ia_mem = {}
            seen_desc = ia_mem.setdefault("desc", {})
            notes = llm.taste_notes(stats.top_examples(examples), *feedback.examples(game))
            import hashlib
            sig = hashlib.sha1(json.dumps([profile.name if profile else "", len(examples), round(min_d), round(max_d),
                                           round(typ), settings.jump_cuts, game, notes],
                                          ensure_ascii=False).encode("utf-8")).hexdigest()[:16]

            def save_mem():
                try:
                    ia_file.write_text(json.dumps(ia_mem, ensure_ascii=False), encoding="utf-8")
                except Exception:  # noqa: BLE001
                    pass

            peek("texto", "👀 La IA mira los ratos en los que no hablas para saber qué pasa en pantalla…")
            def look(a, b):
                k = f"{a:.2f}"
                if k in seen_desc:
                    return seen_desc[k]
                fr = grab_frames(video, [a + (b - a) * 0.5], width=448)
                d = llm.describe_moment(model, fr)
                if fr:
                    peek("vision", {"jpg": fr[0], "t": a + (b - a) * 0.5, "desc": d})
                seen_desc[k] = d
                return d

            def prog_read(p):
                prog_ia(0.3 + 0.7 * p)
                peek("ia_lee", p * dur)

            sits = (ia_mem.get("sits") or {}).get(sig)
            if sits is not None:
                log(f"♻️ La IA ya había leído este directo con estos ajustes: reutilizo sus {len(sits)} situaciones")
                prog_ia(1.0)
            else:
                lines = editor_lines(segs, energy, action, hop, describe=look,
                                     max_desc=int(np.clip(dur / 30, 10, 60)), progress=lambda p: prog_ia(0.3 * p))
                save_mem()
                sits = llm.find_situations(model, lines, min_d, max_d, typ, examples, progress=prog_read,
                                            weights=stats.boosted([t for t, _ in examples], profile.clip_weights)
                                            if profile is not None else None, notes=notes, cuts=settings.jump_cuts)
                if sits:
                    ia_mem.setdefault("sits", {})[sig] = sits
                    save_mem()
            pool = []
            for d in sits:
                skip = d.get("skip", []) if settings.jump_cuts else []
                # lo que la IA quita de en medio no cuenta para la duración
                c = snap_situation(d["start"], d["end"], segs, min_d, max_d + sum(y - x for x, y in skip), dur, typ)
                if c is None:
                    continue
                c.note, c.why, c.title, c.skip = d["note"], d["why"], d["title"], skip
                c.feats = compute_features(c, segs, energy, hop, vis, settings.extra_keywords, action)
                pool.append(c)
                peek("texto", f"🧠 {d['note'] * 10:.0f}/10 · [{_fmt(c.start)}–{_fmt(c.end)}] {d['title']} — {d['why'][:70]}")
                peek("situacion", {"start": c.start, "end": c.end, "note": d["note"], "title": d["title"]})
            if settings.combine_situations and len(pool) >= 2:
                pool = combine_pool(model, pool, segs, energy, hop, vis, settings, action, 1.5 * max_d, game, log,
                                    peek)
            if pool:
                cands = pool + cands
                # las situaciones que se juntaron también llevan sus puntos: si el clip juntado se queda fuera del
                # rango de puntos que pediste, ellas pueden salir solas (no se pierde una buena por juntarla)
                members = [m for c in pool for m in (c.members or [])]
                score_candidates(cands + members, mode, profile, learned, min_d, max_d)
                for c in pool:
                    c.reasons = (["la IA lo eligió como situación"] + [r for r in c.reasons
                                                                       if r != "la IA lo eligió como situación"])[:3]
                situations = True
                log(f"🧠 La IA encontró {len(pool)} situaciones en el directo")
            else:
                log("⚠️ La IA no propuso situaciones; uso el análisis de audio.")
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ La IA grande falló ({e}); uso el método normal.")

    if use_llm and not situations:
        # La IA lee los mejores candidatos y valora si se entienden solos y tienen gracia/remate.
        n_short = min(60, max(24, int(dur / 75))) if settings.auto_count or settings.all_situations else settings.clips_max * 3
        shortlist = select(cands, n_short, n_short, dur, min_gap=1.0)
        plan.set("ia", 25 + 1.0 * len(shortlist))
        try:
            _release_whisper()  # dejamos sitio en la GPU
            prog_ia = plan.stage("ia", "La IA está viendo el contexto")
            model = llm.LocalLLM.get(log)
            peek("texto", "🧠 La IA está leyendo los mejores momentos…")
            notes = llm.rate_candidates(model, [c.text for c in shortlist], progress=prog_ia)
            for c, n in zip(shortlist, notes):
                c.note = n
                c.score = 0.55 * c.score + 45 * (n if n >= 0 else 0.5)
                if n >= 0.7:
                    c.reasons = (["a la IA le encanta"] + c.reasons)[:3]
            for c in sorted(shortlist, key=lambda c: c.note, reverse=True)[:8]:
                if c.note >= 0:
                    peek("texto", f"🧠 {c.note * 10:.0f}/10 · [{_fmt(c.start)}] {c.text[:80]}…")
            cands = shortlist
            log(f"🧠 La IA valoró {len(shortlist)} momentos")
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            use_llm = False
            log(f"⚠️ IA de títulos no disponible ({e}); sigo sin ella.")
    elif not situations:
        plan.stage("ia", "Buscando los mejores momentos")

    rng = parse_score_range(getattr(settings, "score_range", "")) if settings.all_situations else None
    if situations and settings.all_situations:
        lim = max(0.0, settings.all_min_note) / 10
        # solo los puntos ★ que pediste (antes de quitar los repetidos: así no se pierde uno bueno que se pisaba con
        # otro fuera del rango)
        en_rango = [c for c in cands if in_score_range(c, rng)]
        rescatadas = [m for c in cands if c.members and not in_score_range(c, rng)
                      for m in c.members if in_score_range(m, rng)]
        if rescatadas:
            log(f"🔗 {len(rescatadas)} situaciones juntadas en un clip con otros puntos salen solas con los suyos")
            en_rango += rescatadas
        fuera = sum(1 for c in pool if c.note >= lim - 1e-6 and not in_score_range(c, rng))
        chosen = all_situations(en_rango, lim)
        low = sum(1 for c in pool if c.note < lim - 1e-6)
        same = len(pool) - low - fuera - len(chosen)
        log(f"📋 Todas las situaciones: {len(chosen)} clips de {len(pool)} que encontró la IA"
            + (f" ({low} con nota menor de {settings.all_min_note:.0f} se quedan fuera)" if low else "")
            + (f" ({fuera} sin los puntos {score_range_text(rng)})" if rng and fuera else "")
            + (f" ({same} eran el mismo trozo de vídeo que otra)" if same > 0 else "") + f" (modo {mode})")
    elif settings.all_situations:
        if rng is not None:       # sin la IA: todos los momentos con esos puntos (sin pisarse)
            chosen = []
            for c in sorted((c for c in cands if in_score_range(c, rng)), key=lambda c: c.score, reverse=True):
                if not any(c.start < o.end + 4.0 and c.end > o.start - 4.0 for o in chosen):
                    chosen.append(c)
        else:
            chosen = select_ideal(cands, dur)
        log("⚠️ «Todas las situaciones» necesita la IA de contexto (Qwen) y no hubo situaciones: "
            f"saco los {len(chosen)} momentos que destacan" + (f" con {score_range_text(rng)}" if rng else ""))
    elif situations and settings.auto_count:
        # Nº idóneo con la IA grande: las situaciones que la IA aprueba (≥ 8/10; si salen menos de 3, ≥ 7/10)
        chosen = choose_situations(cands, dur, min_d, min_note=0.8)     # 8/10 o más: clip seguro
        if len(chosen) < 3:
            chosen = choose_situations(cands, dur, min_d, min_note=0.7) or select_ideal(cands, dur)
        log(f"✨ Nº idóneo: {len(chosen)} situaciones que valen la pena (modo {mode})")
    elif settings.auto_count:
        chosen = select_ideal(cands, dur)
        log(f"✨ Nº idóneo: {len(chosen)} clips que destacan de verdad (modo {mode})")
    else:
        chosen = select(cands, settings.clips_min, settings.clips_max, dur)
        log(f"✨ Elegidos {len(chosen)} clips (modo {mode})")
    if not chosen and rng is not None:
        raise RuntimeError(f"No hay clips con {score_range_text(rng)} puntos en este vídeo (prueba con otro rango).")
    if not chosen:
        raise RuntimeError("No encontré momentos con suficiente calidad en este vídeo.")
    for c in chosen:   # si justo antes hay un disparo/grito, el clip arranca con ese golpe
        add_hook_preroll(c, energy, hop)
    if edit is not None:
        ws_all = all_words(segs)
        by_start = sorted(chosen, key=lambda c: c.start)
        for c, nxt in zip(by_start, by_start[1:] + [None]):
            # las situaciones juntadas pueden durar más (para eso se juntan)
            kd = fit_cuts(c, segs, ws_all, edit, busy, fin[0], fin[1] * (1.5 if c.merged else 1.0),
                          nxt.start if nxt is not None else dur)
            gone = (c.end - c.start) - kd
            if gone > 0.5:
                log(f"✂️ «{(c.title or c.text)[:40]}»: {len(c.keep) - 1} cortes, quito {gone:.0f} s → {kd:.0f} s")
    peek("elegidos", [{"k": k, "start": c.start, "end": c.end} for k, c in enumerate(chosen, 1)])
    plan.set("clips", len(chosen) * ((0 if not settings.no_review else clip_s / max(1, min(jobs, len(chosen)) * 0.8))
                                    + (5 if use_llm else 0.3)))

    words = all_words(segs)
    # lo que se dice y lo que se oye, para que la IA elija el gancho de cada clip
    hook_lines = editor_lines(segs, energy, action, hop) if settings.open_hook and use_llm else None
    layout = settings.layout
    fmt_v = None
    if layout == "mio":
        fmt_prof = game_style or StyleProfile.for_format(profile)
        layout, fmt_v = resolve_layout("mio", fmt_prof)
        if fmt_v is None:
            log("ℹ️ «Mi formato» necesita un estilo entrenado; uso el formato automático de Chispa.")
        else:
            if fmt_prof is not profile and not game_style:
                log(f"🎨 No hay estilo elegido: uso el formato de «{fmt_prof.name}»")
            log(f"🎨 Mi formato: {layout} {'x'.join(map(str, fmt_v.get('out_size') or fmt_v.get('canvas') or [1080, 1920]))}"
                + ((" con tu logo" if settings.add_logo else " sin logo (lo elegiste tú)")
                   if fmt_v.get("watermark") else ""))
    if layout == "auto" and mode == "estilo" and profile is not None and profile.layout_guess != "auto":
        layout = profile.layout_guess
    outro = None      # «Mi cierre aprendido» ya no existe
    flags = _fx_flags(settings)
    if layout == "split" and find_webcam(video, info, vis) is None:
        log("⚠️ No encuentro el recuadro de tu cámara en una esquina (¿la moviste en OBS?). "
            "Recorto alrededor de tu cara; revisa los clips.")
    reserved: set = set()
    # la carpeta lleva en el nombre la configuración usada, para saber qué ajustes dieron qué clips
    label_txt = run_label(settings, mode, _active_profile(settings), layout, fmt_v, outro, use_llm, game)
    if settings.create_config:     # con una configuración guardada: solo el nombre del vídeo y el de la configuración
        tag = f", {settings.label_tag}" if settings.label_tag else ""
        cfg = _folder_safe(settings.create_config + tag, 35)
        folder = f"{_folder_safe(Path(video).stem, FOLDER_MAX - 3 - len(cfg))} [{cfg}]"
    else:
        folder = folder_name(Path(video).stem, label_txt)
    out_dir = _unique_dir(Path(settings.output_dir) / folder)
    review = not settings.no_review
    drafts: list[dict] = []
    if review:
        log(f"📝 Con revisión: no renderizo todavía. Cuando los apruebes irán a la carpeta «{out_dir.name}»")
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        log(f"📁 Carpeta: {out_dir.name}")

    n = len(chosen)
    prog_clips = plan.stage("clips", f"Editando {n} clips" if not review else f"Preparando {n} clips para revisar")
    frac = [0.0] * n
    done = [0]
    lock = threading.Lock()
    title_share = 0.3 if use_llm else 0.02

    def upd(i: int, x: float):
        with lock:
            frac[i] = x
            tot = sum(frac) / n
            lbl = f"Editando clips · {done[0]}/{n} listos"
        prog_clips(tot, lbl)

    def do_render(k: int, c, title: str, mp4: Path):
        i = k - 1
        lk = make_look(settings, profile or game_style, mode, "")
        lk.censor = settings.censor
        if settings.hook_title:
            lk.hook = _hook_text(title, lk.hook_style == "texto")
        xtra = build_extras(flags, fmt_v, settings.squeeze, words, energy, hop, c.start, c.end, seed=k,
                            sfx_plan=c.sfx_plan, zoom_plan=getattr(c, "zoom_plan", None),
                            narr_plan=getattr(c, "narr_plan", None))
        peek("texto", f"🎬 Montando clip {k}: «{title}» ({c.duration:.0f}s)")
        peek("montando", {"k": k, "start": c.start, "title": title})
        pieces = ganchos.hook_pieces(c.hook, c.keep)
        hd = sum(e - s for s, e in pieces)
        kd = (sum(e - s for s, e in c.keep) if c.keep else c.duration) + hd
        try:
            used = render_clip(video, info, vis, words, c.start, c.end, str(mp4), layout, lk, outro,
                               progress=lambda x: upd(i, title_share + (1 - title_share) * x), extras=xtra,
                               keep=c.keep, hook=pieces or None)
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001  un clip que falla no tumba a los demás
            log(f"⚠️ No pude montar el clip {k}: {str(e)[-300:]}")
            upd(i, 1.0)
            return None
        a, b = int(c.start / hop), max(int(c.start / hop) + 1, int(c.end / hop))
        peak = (int(np.argmax(energy[a:b])) * hop) if b <= len(energy) and b > a else c.duration / 2
        jpg = side(mp4, ".jpg")
        try:     # con gancho, la miniatura es el gancho (lo mejor del clip)
            thumbnail(str(mp4), hd / 2 if hd else max(0.0, min(peak, kd - 0.5)), str(jpg))
        except Exception:
            jpg = None
        meta = {
            "file": str(mp4), "thumb": str(jpg) if jpg else "", "title": title, "score": round(c.score, 1),
            "reasons": c.reasons, "start": round(c.start, 2), "end": round(c.end, 2), "source": video,
            "layout": used, "layout_req": "mio" if fmt_v is not None else layout, "text": c.text, "feats": c.feats,
            "hashtags": _hashtags(profile), "mode": mode, "profile": settings.active_profile if mode == "estilo" else "",
            "sub_style": settings.subtitle_style if settings.subtitles else "ninguno",
            "hook_on": settings.hook_title, "outro": bool(outro), "whisper_model": settings.whisper_model,
            "language": settings.language, "duration_src": info.duration, "squeeze": settings.squeeze, "game": game,
            **flags,
        }
        if c.keep:
            meta["keep"] = [[round(s, 2), round(e, 2)] for s, e in c.keep]
            meta["skip"] = [[round(s, 2), round(e, 2)] for s, e in c.skip]
        if c.hook:
            meta["gancho"] = [round(c.hook[0], 2), round(c.hook[1], 2)]
        if c.sfx_plan is not None:   # en segundos del directo, para que el editor los vuelva a poner igual
            meta["sfx_plan"] = [[round(x[0] + c.start, 3), *x[1:]] for x in c.sfx_plan]
        if getattr(c, "zoom_plan", None) is not None:
            meta["zoom_plan"] = [[round(z + c.start, 3), sp] for z, sp in c.zoom_plan]
        if getattr(c, "narr_plan", None):
            meta["narr_plan"] = [[round(x[0] + c.start, 3), *x[1:]] for x in c.narr_plan]
        side(mp4, ".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        with lock:
            done[0] += 1
        upd(i, 1.0)
        if on_clip:
            on_clip(meta)
        peek("clip", meta)
        log(f"✅ Clip {k}: «{title}» ({kd:.0f}s, {used}, puntuación {c.score:.0f}"
            + (f", {len(c.keep) - 1} cortes" if c.keep and len(c.keep) > 1 else "")
            + (f", gancho de {hd:.1f} s" if hd else "") + ")")
        return meta

    def make_draft(k: int, c, title: str) -> dict:
        """Todo lo que hace falta para verlo, editarlo y renderizarlo después (sin renderizar nada ahora)."""
        kept = c.keep or [(c.start, c.end)]
        a, b = int(c.start / hop), max(int(c.start / hop) + 1, int(c.end / hop))
        peak = (int(np.argmax(energy[a:b])) * hop) if b <= len(energy) and b > a else c.duration / 2
        m = {
            "title": title, "score": round(c.score, 1), "reasons": c.reasons, "k": k,
            "start": round(c.start, 2), "end": round(c.end, 2), "source": video,
            "layout": layout, "layout_req": "mio" if fmt_v is not None else layout, "text": c.text, "feats": c.feats,
            "hashtags": _hashtags(profile), "mode": mode, "profile": settings.active_profile if mode == "estilo" else "",
            "sub_style": settings.subtitle_style if settings.subtitles else "ninguno", "hook_on": settings.hook_title,
            "outro": False, "whisper_model": settings.whisper_model, "language": settings.language,
            "duration_src": info.duration, "squeeze": settings.squeeze, "game": game, **flags,
            "keep": [[round(s, 2), round(e, 2)] for s, e in kept],
            "skip": [[round(s, 2), round(e, 2)] for s, e in c.skip] if c.keep else [],
            "draft": True, "selected": False, "out_dir": str(out_dir), "video_name": Path(video).stem,
            "peak": round(c.start + peak, 2),
            "cfg": {key: getattr(settings, key) for key in (*CONFIG_KEYS, "whisper_model", "language", "use_gpu",
                                                            "cut_lookahead", "output_dir")},
        }
        if c.hook:
            m["gancho"] = [round(c.hook[0], 2), round(c.hook[1], 2)]
        if c.sfx_plan is not None:
            m["sfx_plan"] = [[round(x[0] + c.start, 3), *x[1:]] for x in c.sfx_plan]
        if getattr(c, "zoom_plan", None) is not None:
            m["zoom_plan"] = [[round(z + c.start, 3), sp] for z, sp in c.zoom_plan]
        if getattr(c, "narr_plan", None):
            m["narr_plan"] = [[round(x[0] + c.start, 3), *x[1:]] for x in c.narr_plan]
        log(f"📝 Clip {k} listo para revisar: «{title}» ({sum(e - s for s, e in kept):.0f}s)")
        return m

    results: list[dict] = []
    learned_sfx = _learned_sfx(game_style, profile, base, StyleProfile.for_format(profile)) if settings.sound_fx else {}
    sfx_lines = None
    if learned_sfx:
        log(f"🔊 Pongo TUS efectos de sonido donde los pondrías tú (aprendidos de {learned_sfx.get('n_clips', 0)} de "
            f"tus clips, {len(learned_sfx['sounds'])} sonidos)")
        sfx_lines = hook_lines or (editor_lines(segs, energy, action, hop) if use_llm else None)
    elif settings.sound_fx:
        log("🔊 Efectos de sonido de serie (para que use los tuyos: «Entrenar mi estilo» → «Mis efectos de sonido», "
            "o el botón «🎬 Aprender sonidos y zooms» de tu estilo)")
    learned_zoom = _learned_zoom(game_style, profile, base, StyleProfile.for_format(profile)) if settings.zoom_fx else {}
    if learned_zoom:
        from . import zooms as _zm
        for line in _zm.describe(learned_zoom):
            log(line.replace("🔍 Tus zooms:", "🔍 Hago TUS zooms, como los haces tú:", 1))
        if sfx_lines is None and use_llm:
            sfx_lines = hook_lines or editor_lines(segs, energy, action, hop)
    elif settings.zoom_fx:
        log("🔍 Zooms de serie en los momentos fuertes (para que haga los tuyos: el botón «🎬 Aprender sonidos y "
            "zooms» de tu estilo, o entrena un estilo nuevo)")
    # títulos con TU forma de escribir en cualquier modo (como tus subtítulos), si tienes algún estilo entrenado
    title_prof = next((p for p in (profile, game_style) if p and p.title_examples), None) or _any_title_profile()
    titles_list: list[str] = []
    used_titles: set = set()
    futures = []
    narr = None
    if settings.narrator:          # «🎙️ Narrador como el mío»
        from . import narrador
        narr = narrador.cargar(profile_names(profile, game_style, base, settings.active_profile))
        if narr.get("aprendido"):
            if narr.get("prestado_de"):
                log(f"🎙️ En tus clips de este estilo no sale tu narrador: uso el tuyo de «{narr['prestado_de']}» "
                    "(su voz y su forma de hablar), no uno de serie.")
            for line in narrador.describe(narr):
                log(line.replace("🎙️ Tu narrador:", "🎙️ Hablará tu narrador, como en tus clips:", 1))
            if not use_llm and narr.get("ejemplos"):
                log("🎙️ Sin la IA, tu narrador solo dice sus frases fijas (lo que cuenta de cada clip lo escribe la IA).")
            if not narr.get("fijas") and not use_llm:
                narr = None
        elif not use_llm:
            log("🎙️ Para que hable un narrador hace falta la IA (Qwen 3.6) o aprender el tuyo: esta vez no habla.")
            narr = None
        elif narr.get("vacio"):
            log("🎙️ En tus clips no sale un narrador: uso uno de clips de serie, una frase al empezar.")
        else:
            log("🎙️ No he aprendido tu narrador (botón «🎙️ Aprender mi narrador» de tu estilo): uso un narrador "
                "de clips de serie, una frase al empezar.")
    # Mientras la IA escribe el título del siguiente clip, los anteriores ya se están renderizando.
    with ThreadPoolExecutor(max_workers=max(1, min(jobs, n)), thread_name_prefix="render") as ex:
        try:
            for k, c in enumerate(chosen, 1):
                if cancel.is_set():
                    raise Cancelled()
                if settings.open_hook:
                    peek("texto", f"🎣 Buscando el gancho del clip {k}…")
                    model = None
                    if use_llm:
                        try:
                            model = llm.LocalLLM.get(log)
                        except Exception as e:  # noqa: BLE001
                            log(f"⚠️ IA para el gancho: {e}")
                    c.hook = choose_hook(c, words, energy, action, hop, learned_h, model, hook_lines, game, log)
                    if c.hook:
                        said = " ".join(w.text.strip() for w in words if c.hook[0] <= (w.start + w.end) / 2 <= c.hook[1])
                        log(f"🎣 Clip {k} empieza con [{_fmt(c.hook[0])}] «{said[:70] or '(sin hablar)'}» "
                            f"({c.hook[1] - c.hook[0]:.1f} s)")
                    else:
                        log(f"🎣 Clip {k}: demasiado corto para un gancho")
                if learned_sfx:
                    peek("texto", f"🔊 Eligiendo tus efectos de sonido para el clip {k}…")
                    c.sfx_plan = choose_sfx(c, k, learned_sfx, sfx_lines, words, energy, hop, use_llm, log)
                if learned_zoom:
                    peek("texto", f"🔍 Eligiendo tus zooms para el clip {k}…")
                    c.zoom_plan = choose_zoom(c, k, learned_zoom, sfx_lines, words, energy, hop, use_llm, log,
                                              c.sfx_plan)
                title = ""
                if use_llm:
                    try:
                        peek("texto", f"✍️ Pensando un título para el clip {k}…")
                        about = f"{c.title} ({c.why})" if c.source == "ia" and c.title else ""
                        title = llm_title(video, c.start, c.end, c.text, title_prof, titles_list, log,
                                          temperature=0.65, about=about)
                    except Exception as e:  # noqa: BLE001
                        log(f"⚠️ título IA: {e}")
                title = title or llm.clean_title_words(make_title(c.text, title_prof, seed=k, avoid=used_titles)) \
                    or f"clip {k}"
                titles_list.append(title)
                used_titles.add(title)
                if narr is not None:
                    peek("texto", f"🎙️ Tu narrador habla en el clip {k}…")
                    c.narr_plan = choose_narr(c, k, title, narr, words, log, use_llm)
                if review:
                    drafts.append(make_draft(k, c, title))
                    upd(k - 1, 1.0)
                    continue
                # nombre del archivo = el título tal cual (sin números ni guiones bajos); « (2)» si se repite
                mp4 = unique_mp4(out_dir, title)
                n_try = 2
                while mp4.name.lower() in reserved:
                    mp4 = out_dir / f"{mp4.stem.rsplit(' (', 1)[0]} ({n_try}).mp4"
                    n_try += 1
                reserved.add(mp4.name.lower())
                peek("texto", f"🏷️ Clip {k}: «{title}»")
                upd(k - 1, title_share)
                futures.append(ex.submit(do_render, k, c, title, mp4))
            for f in futures:
                m = f.result()
                if m:
                    results.append(m)
        except BaseException:
            plan.abort.set()      # que los renders en curso paren ya (sin cancelar el resto de la cola)
            ex.shutdown(wait=True, cancel_futures=True)
            raise
    if review:
        from .review import save_project
        drafts.sort(key=lambda m: m["score"], reverse=True)
        save_project(video, str(out_dir), drafts, log)
        progress(1.0, "¡Listos para revisar!")
        log(f"🎉 Analizado en {(time.time() - t0) / 60:.1f} min → {len(drafts)} clips esperando tu revisión")
        return drafts
    if not results:
        raise RuntimeError("No se pudo montar ningún clip (mira el registro).")
    results.sort(key=lambda m: m["score"], reverse=True)
    summary_path(out_dir).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    progress(1.0, "¡Listo!")
    log(f"🎉 Terminado en {(time.time() - t0) / 60:.1f} min → {out_dir}")
    return results

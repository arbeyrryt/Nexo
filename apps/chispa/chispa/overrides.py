"""Valores de un estilo que tú cambias a mano. Se guardan aparte («<estilo>.ajustes.json») y se ponen encima de lo
aprendido al cargar el estilo: lo que dejes vacío se queda como se aprendió, y el entrenamiento no se toca."""
from __future__ import annotations

import copy
import json

from .config import profiles_dir

LAYOUT_CHOICES = [("split", "Facecam arriba + juego abajo"), ("cara", "Seguir mi cara"),
                  ("desenfoque", "Vídeo con fondo desenfocado"), ("lleno", "Llenar todo el cuadro (recorta los lados)")]
MIN_SIDE, MAX_SIDE = 240, 4096


def path(name: str):
    return profiles_dir() / f"{name}.ajustes.json"


def load(name: str) -> dict:
    try:
        d = json.loads(path(name).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save(name: str, data: dict) -> None:
    if data:
        path(name).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    elif path(name).exists():
        path(name).unlink()


def _apply_one(p, d: dict) -> None:
    """Pone los cambios encima de un perfil. Nunca modifica los diccionarios aprendidos: crea otros."""
    for key, attr, k in (("dur_mean", "dur_mean", 1), ("dur_std", "dur_std", 1), ("vertical", "vertical_ratio", 0.01),
                         ("title_upper", "title_upper_ratio", 0.01), ("title_emoji", "title_emoji_ratio", 0.01),
                         ("title_words", "title_avg_words", 1)):
        if key in d:
            setattr(p, attr, float(d[key]) * k)
    feats = {f: float(d[f]) for f in ("wps", "scene_rate") if f in d}
    if feats:
        p.feat_mean = {**(p.feat_mean or {}), **feats}

    if "pause_max" in d or "cpm" in d:
        e = {"share": 1.0, "cpm_tight": 6.0, "seg": 8.0, "tight_wps": 1.2, "pad": 0.12, "pause_max": 0.5,
             **(getattr(p, "edit", None) or {}), "ok": True}
        if "pause_max" in d:
            e["pause_max"] = float(d["pause_max"])
        if "cpm" in d:
            e["cpm_tight"] = e["cpm_hi"] = float(d["cpm"])
        p.edit = e
    if "hook_len" in d:
        n = float(d["hook_len"])
        h = {"n": 0, "n_seen": 0, "share": 1.0, "pos_med": 0.6, "pos_lo": 0.3, "energy": 0.8, "action": 0.6,
             "speech": 0.7, **(getattr(p, "hooks", None) or {}), "ok": True}
        h.update(len_med=n, len_lo=max(1.5, n * 0.7), len_hi=min(10.0, n * 1.4))
        p.hooks = h

    v = dict(p.visual or {})
    if "sub_y" in d:
        v["sub_y"] = float(d["sub_y"]) / 100
    if "one_word" in d:
        v["one_word"] = bool(d["one_word"])
    if "sub_colors" in d:
        v["sub_colors"] = list(d["sub_colors"])
    if "title_overlay" in d:
        v["title_overlay"] = bool(d["title_overlay"])
    if "title_y" in d:
        v["title_y"] = float(d["title_y"]) / 100
    if "layout" in d:
        v["layout_over"] = d["layout"]
        if d["layout"] != "lleno":
            p.layout_guess = d["layout"]
    if "res_w" in d and "res_h" in d:
        v["out_size"] = (int(d["res_w"]) // 2 * 2, int(d["res_h"]) // 2 * 2)
    if v != (p.visual or {}):
        p.visual = v


def apply(prof, data: dict) -> None:
    """Aplica los cambios al perfil recién cargado (también a sus juegos). `learned()` devuelve lo de antes."""
    if not data:
        return
    original = dict(prof.__dict__)
    games = {}
    for k, g in (prof.games or {}).items():
        g2 = copy.copy(g)
        _apply_one(g2, data)
        g2.__dict__["_over"] = data
        games[k] = g2
    _apply_one(prof, data)
    prof.games = games
    prof.__dict__["_over"] = data
    prof.__dict__["_learned"] = original


def learned_state(prof) -> dict:
    """Lo que hay que guardar en el archivo del estilo: lo aprendido, sin tus cambios (se guardan aparte)."""
    state = dict(prof.__dict__)
    original = state.pop("_learned", None)
    state.pop("_over", None)
    if original:
        for k in ("dur_mean", "dur_std", "vertical_ratio", "title_upper_ratio", "title_emoji_ratio",
                  "title_avg_words", "feat_mean", "edit", "hooks", "visual", "layout_guess", "games"):
            if k in original:
                state[k] = original[k]
    return state

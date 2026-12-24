"""Títulos y ganchos 'clickbait' generados a partir de lo que se dice en el clip."""
from __future__ import annotations

import random
import re

from .keywords import keyword_score, norm, punctuation_score

EMOJI_BY_MOOD = {
    "risa": ["😂", "🤣", "💀"],
    "shock": ["😱", "🤯", "😳"],
    "victoria": ["🔥", "🏆", "💪"],
    "enfado": ["😡", "🤬", "💢"],
    "miedo": ["😨", "👀", "😰"],
    "default": ["🔥", "👀", "😳"],
}
MOOD_WORDS = {
    "risa": ["jaja", "risa", "me muero", "gracioso"],
    "shock": ["no puede ser", "que", "imposible", "increible", "madre mia", "wtf", "no me lo creo"],
    "victoria": ["ganamos", "victoria", "lo logre", "lo conseguimos", "epico", "gg"],
    "enfado": ["joder", "mierda", "puta", "verga", "trampa", "robo"],
    "miedo": ["miedo", "susto", "cuidado", "corre", "ayuda"],
}
FALLBACK_HOOKS = ["NADIE ESPERABA ESTO", "ESTO SE DESCONTROLÓ", "NO VAS A CREER LO QUE PASÓ",
                  "EL MOMENTO MÁS LOCO DEL DIRECTO", "MIRA HASTA EL FINAL"]


def _mood(text: str) -> str:
    t = norm(text)
    best, score = "default", 0
    for mood, ws in MOOD_WORDS.items():
        s = sum(t.count(w) for w in ws)
        if s > score:
            best, score = mood, s
    return best


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?¡¿])\s+", text)
    return [p.strip(" .,") for p in parts if 2 <= len(p.split()) <= 14]


def make_title(text: str, profile=None, seed: int = 0, avoid: set | None = None) -> str:
    rnd = random.Random(seed)
    if avoid is None:
        avoid = set()
    sents = [s for s in _sentences(text) if norm(s).strip() not in avoid]
    if sents:
        best = max(sents, key=lambda s: keyword_score(s) * 2 + punctuation_score(s) - abs(len(s.split()) - 6) * 0.3)
        if keyword_score(best) + punctuation_score(best) < 0.5:
            best = rnd.choice(FALLBACK_HOOKS)
    else:
        best = rnd.choice(FALLBACK_HOOKS)
    avoid.add(norm(best).strip())
    max_words = int(round(profile.title_avg_words)) + 2 if profile else 9
    words = best.split()
    title = " ".join(words[:max(4, max_words)])
    title = title.strip(" ,.;:")
    if not re.search(r"[!?]$", title) and keyword_score(title) > 1:
        title += "!"
    upper = profile.title_upper_ratio > 0.5 if profile else True
    use_emoji = profile.title_emoji_ratio > 0.3 if profile else True
    if upper:
        title = title.upper()
    if use_emoji:
        title += " " + rnd.choice(EMOJI_BY_MOOD[_mood(text)])
    return title


def hook_caption(title: str) -> str:
    """Texto corto que aparece arriba los primeros segundos (sin emojis: libass no los pinta en color)."""
    t = re.sub(r"[\U0001F300-\U0001FAFF☀-➿]", "", title).strip()
    return t.upper()

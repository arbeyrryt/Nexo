"""Vocabulario de 'momentos virales' para directos en español (ES + LATAM)."""
import re
import unicodedata

# Peso alto: el propio streamer o el chat pide clip / reacción fuerte
STRONG = [
    "clip", "clipea", "clipeen", "clipealo", "clipeenlo", "clipéalo", "no puede ser", "no me lo creo",
    "madre mia", "dios mio", "que acaba de pasar", "que ha pasado", "que paso", "imposible",
    "no manches", "no mames", "hostia", "increible", "brutal", "locura", "te lo juro", "en serio",
    "wtf", "jajaja", "jaja", "ajaja", "primera vez", "nunca habia", "lo logre", "lo conseguimos",
    "ganamos", "victoria", "epico", "historico", "me muero", "estoy temblando", "que miedo",
]
# Peso medio: muletillas de tensión, sorpresa o polémica
MEDIUM = [
    "mira", "miren", "atencion", "cuidado", "corre", "ayuda", "espera", "no no no", "si si si",
    "que", "como", "por que", "verdad", "secreto", "nadie", "todo el mundo", "polemica", "mentira",
    "joder", "mierda", "puta", "cabron", "verga", "wey", "bro", "tio", "flipa", "flipando",
    "perdimos", "gg", "muerto", "me mato", "robo", "trampa", "hack", "dinero", "euros", "dolares",
    "pelea", "funado", "funa", "drama", "confieso", "confesion", "nunca", "jamas", "peor", "mejor",
]


def norm(text: str) -> str:
    t = unicodedata.normalize("NFD", text.lower())
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z0-9ñ¿?¡! ]+", " ", t)


def keyword_score(text: str, extra: list[str] | None = None) -> float:
    t = " " + re.sub(r"[¿?¡!]", " ", norm(text)) + " "
    s = 0.0
    for k in STRONG + [norm(e) for e in (extra or [])]:
        s += 2.0 * t.count(" " + k + " ") if " " not in k else 2.5 * t.count(k)
    for k in MEDIUM:
        s += 0.6 * t.count(" " + k + " ") if " " not in k else 1.0 * t.count(k)
    # risas repetidas: "jajajaja"
    s += 1.5 * len(re.findall(r"(ja){3,}|(ha){3,}|(je){3,}", t))
    return s


def punctuation_score(text: str) -> float:
    return text.count("?") * 0.8 + text.count("!") * 1.0 + text.count("¡") * 0.3

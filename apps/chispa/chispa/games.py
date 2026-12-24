"""¿A qué juego se está jugando? Primero lo que dicen los nombres de carpeta/archivo; si no, la IA mira la imagen
eligiendo de una lista cerrada (con pregunta abierta confunde unos juegos con otros)."""
from __future__ import annotations

import collections
import json
import re
import unicodedata
from pathlib import Path

from .config import cache_dir
from .media import file_key, grab_frames, probe

OTHER = "otro"
MIN_CLIPS = 15      # con menos clips de un juego no se puede aprender cómo lo editas

# juego → (cómo reconocerlo en la imagen, formas de nombrarlo en carpetas/archivos)
KNOWN = {
    "Arma Reforger": ("simulador militar realista en pueblos y campo; con mods de camionetas, policías y militares "
                      "; mapa topográfico; miras de ametralladora", ("arma reforger", "reforger")),
    "GTA 6": ("mundo abierto moderno tipo Miami, personajes muy realistas, coches, tiendas, antros",
              ("gta 6", "gta6", "gta vi")),
    "Escape from Tarkov": ("shooter de saqueo en primera persona, interiores oscuros y en ruinas, interfaz mínima",
                           ("tarkov",)),
    "Roblox": ("juego dentro de Roblox: aunque parezca realista, tiene arriba a la izquierda el icono cuadrado de "
               "Roblox y botones redondos oscuros", ("roblox",)),
    "Minecraft": ("mundo de cubos con barra de inventario", ("minecraft",)),
}
DEFAULT_GAMES = list(KNOWN)


def _plain(text: str) -> str:
    t = unicodedata.normalize("NFD", text.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return " " + " ".join(re.findall(r"[a-z0-9ñ]+", t)) + " "


def name_hint(text: str, games: list[str]) -> str | None:
    """El juego que se nombra en un texto (nombre de archivo o carpeta), si se nombra uno solo."""
    t = _plain(text)
    found = [g for g in games
             if any(_plain(a) in t for a in (KNOWN.get(g, ("", ()))[1] or (g,)))]
    return found[0] if len(found) == 1 else None


def ask(model, frames: list[bytes], games: list[str]) -> str:
    """La IA elige entre tus juegos mirando fotogramas. Devuelve «otro» si no es ninguno."""
    if not frames:
        return OTHER
    options = "\n".join(f"- {g}" + (f": {KNOWN[g][0]}" if g in KNOWN else "") for g in games)
    out = model.chat(
        "Reconoces videojuegos por su imagen e interfaz.",
        "Fotograma(s) de un vídeo de un streamer (puede traer subtítulos, un logo, un avatar dibujado o su cámara; "
        f"ignóralos y mira el JUEGO). ¿Cuál es?\n{options}\n- {OTHER}: cualquier otro juego o algo que no es un juego\n"
        'Responde solo JSON: {"juego": "<nombre exacto de la lista>"}',
        frames, max_tokens=30, temperature=0.0, json_mode=True)
    try:
        answer = str(json.loads(out)["juego"])
    except Exception:  # noqa: BLE001
        return OTHER
    return next((g for g in games if g.lower() == answer.strip().lower()), OTHER)


def clip_game(model, path: str, duration: float, games: list[str]) -> str:
    """El juego de un clip tuyo ya editado (se guarda para no volver a preguntar)."""
    cache = cache_dir() / f"{file_key(path)}.juego.json"
    listed = "|".join(games)
    if cache.exists():
        try:
            d = json.loads(cache.read_text(encoding="utf-8"))
            if d["lista"] == listed:
                return d["juego"]
        except Exception:  # noqa: BLE001
            pass
    game = OTHER
    for frac in (0.35, 0.65):      # si el primer momento no dice nada (menú, pantalla negra), miramos otro
        game = ask(model, grab_frames(path, [duration * frac], width=448), games)
        if game != OTHER:
            break
    cache.write_text(json.dumps({"lista": listed, "juego": game}), encoding="utf-8")
    return game


def video_game(get_model, path: str, games: list[str], log=print) -> str:
    """El juego de un directo: por su nombre o, si no lo dice, por mayoría de varios momentos."""
    hint = name_hint(Path(path).stem, games)
    if hint:
        log(f"🎮 Juego: {hint} (por el nombre del archivo)")
        return hint
    if get_model is None:
        return OTHER
    model = get_model()
    dur = probe(path).duration
    votes = collections.Counter(ask(model, grab_frames(path, [dur * f], width=448), games)
                                for f in (0.12, 0.3, 0.5, 0.7, 0.88))
    game, n = votes.most_common(1)[0]
    if n < 3:
        game = OTHER
    log(f"🎮 Juego: {game if game != OTHER else 'no reconocido'} (la IA miró 5 momentos: "
        + ", ".join(f"{k} {v}" for k, v in votes.most_common()) + ")")
    return game

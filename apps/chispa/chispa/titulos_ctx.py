"""Cómo titulas TÚ, entendido por contexto.

Para cada clip con el que se entrenó un estilo, la IA mira unos fotogramas, lee lo que se dice y, sabiendo el título
que TÚ le pusiste, explica qué pasa en el clip y POR QUÉ ese título le queda (describe la situación, exagera, hace
una broma, cita el remate…). Con muchas de esas «lecciones» escribe tu forma de titular en unas reglas.

Al poner títulos a clips nuevos, la IA recibe esas reglas y las lecciones de los clips más PARECIDOS al nuevo, para
que el título salga como uno tuyo y no como una frase cualquiera sacada del video.

Cada lección se guarda en caché (por archivo y título): volver a aprender o añadir clips solo mira los nuevos."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Callable

from . import llm
from .config import VIDEO_EXTS, cache_dir

LIMITE = 0              # 0 = TODOS los clips del estilo se estudian para entender tus títulos
_STOP = set("de la que el en y a los se no me lo es un una por con para mi te le su al del las yo ya pero como si eso "
            "esto este muy ahi asi bueno vale va tu o pues nos ni porque cuando donde wey we este esta ese esa hay "
            "fue era son estan esta estoy".split())


def _dir() -> Path:
    d = cache_dir() / "titulos_contexto"
    d.mkdir(parents=True, exist_ok=True)
    return d


def clave_archivo(p: Path, extra: str = "") -> str:
    """Clave que no depende de la carpeta: si mueves el clip a otra carpeta se sigue reconociendo."""
    st = p.stat()
    return hashlib.sha1(f"{p.name.lower()}|{st.st_size}|{int(st.st_mtime)}|{extra}".encode()).hexdigest()[:16]


def _palabras(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-záéíóúñü0-9]+", (t or "").lower()) if len(w) > 2 and w not in _STOP}


def archivos_del_estilo(prof) -> list[Path]:
    """Los clips con los que se entrenó el estilo (los guardados o, en estilos antiguos, los de su carpeta cuyo nombre
    coincide con alguno de sus títulos)."""
    from .style import _clean_title
    files = [Path(f) for f in (getattr(prof, "train_files", None) or []) if Path(f).exists()]
    if files:
        return files
    src = getattr(prof, "source_folder", "")
    if not src or not Path(src).is_dir():
        return []
    titulos = {t.strip().lower() for t in (prof.title_examples or [])}
    todos = [p for p in Path(src).rglob("*") if p.suffix.lower() in VIDEO_EXTS and p.is_file()]
    elegidos = [p for p in todos if _clean_title(p.stem).strip().lower() in titulos]
    return elegidos or todos


def _transcripcion(p: Path, settings, por_titulo: dict) -> str:
    from .style import _clean_title, fila_guardada
    fila = fila_guardada(p, settings)
    if fila and fila.get("text"):
        return fila["text"]
    try:
        from .media import file_key
        c = cache_dir() / f"{file_key(str(p))}.{settings.whisper_model}.{settings.language}.json"
        if c.exists():
            return " ".join(s["text"] for s in json.loads(c.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001
        pass
    return por_titulo.get(_clean_title(p.stem).strip().lower(), "")


PROMPT_LECCION = (
    "Este es un clip corto de un canal de gaming en español de México. Mira los fotogramas y lee lo que se dice.\n"
    "Lo que se dice: \"\"\"{texto}\"\"\"\n\n"
    "El creador le puso este título: «{titulo}»\n\n"
    "Explica, como un editor que estudia al creador:\n"
    "1) «pasa»: qué pasa en el clip en una frase (quién hace qué, qué tiene de gracioso o llamativo).\n"
    "2) «porque»: por qué ESE título le queda a ESE clip: qué parte del clip toma (la situación, el remate, una "
    "frase dicha, una exageración, una pregunta, una broma interna…) y cómo la cuenta.\n"
    "3) «tipo»: una de: situacion, remate, frase_dicha, exageracion, pregunta, broma, reaccion, otro.\n"
    'Responde solo JSON: {{"pasa": "...", "porque": "...", "tipo": "..."}}')

SISTEMA = ("Eres un editor experto en clips cortos de gaming en español de México. Analizas con precisión por qué un "
           "creador titula sus videos como lo hace. Respondes siempre en español.")


def _leccion(modelo, p: Path, titulo: str, texto: str) -> dict | None:
    from .media import grab_frames, probe
    try:
        d = max(1.0, probe(str(p)).duration)
    except Exception:  # noqa: BLE001
        d = 10.0
    fotos = grab_frames(str(p), [d * 0.15, d * 0.5, d * 0.85], width=448)
    raw = modelo.chat(SISTEMA, PROMPT_LECCION.format(texto=(texto or "(no se dice nada)")[:1200], titulo=titulo),
                      fotos, max_tokens=260, temperature=0.2, json_mode=True)
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    data = json.loads(m.group(0))
    pasa, porque = str(data.get("pasa") or "").strip(), str(data.get("porque") or "").strip()
    if not pasa:
        return None
    return {"titulo": titulo, "pasa": pasa[:300], "porque": porque[:300], "tipo": str(data.get("tipo") or "otro")[:20]}


PROMPT_GUIA = (
    "Estos son títulos REALES de un creador de clips de gaming, con lo que pasaba en cada clip y por qué el título le "
    "queda:\n\n{lista}\n\n"
    "Escribe la GUÍA de cómo titula este creador, para que otra persona pueda titular clips nuevos igual que él: de "
    "8 a 12 reglas cortas y concretas (qué cuenta del clip y qué no, si cita frases o describe, cómo usa el humor, la "
    "exageración o las preguntas, en qué persona habla, largo, mayúsculas/minúsculas, jerga, qué NUNCA hace). "
    "Pon junto a cada regla un ejemplo suyo entre paréntesis.\n"
    'Responde solo JSON: {{"reglas": ["...", "..."]}}')


def _guia(modelo, lecciones: list[dict]) -> str:
    paso = max(1, len(lecciones) // 70)          # 70 repartidas por TODOS los clips (de antiguos a recientes)
    lista = "\n".join(f"- «{x['titulo']}» → pasaba: {x['pasa']} · por qué: {x['porque']}"
                      for x in lecciones[::paso][:70])
    raw = modelo.chat(SISTEMA, PROMPT_GUIA.format(lista=lista), None, max_tokens=900, temperature=0.3, json_mode=True)
    m = re.search(r"\{.*\}", raw or "", re.S)
    reglas = json.loads(m.group(0)).get("reglas") if m else None
    reglas = [str(r).strip() for r in (reglas or []) if str(r).strip()]
    return "\n".join(f"- {r}" for r in reglas[:14])


def aprender_titulos(prof, settings, progress: Callable[[float, str], None], log: Callable[[str], None],
                     cancel=None, limite: int = LIMITE, guardar=None) -> int:
    """Llena prof.title_lessons y prof.title_guide (y lo mismo en los estilos por juego). Devuelve cuántas lecciones
    hay. No guarda el estilo: lo hace quien llama."""
    from .style import _clean_title, fila_guardada
    if not llm.is_available():
        raise RuntimeError("Para entender tus títulos hace falta la IA (Qwen 3.6). Descárgala en Ajustes.")
    archivos = archivos_del_estilo(prof)
    if not archivos:
        raise RuntimeError("No encuentro los clips con los que se entrenó este estilo (¿se movió o borró la carpeta?).")
    archivos.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    por_titulo = {t.strip().lower(): x for t, x in (prof.clip_examples or [])}
    items = []
    for p in archivos:
        t = _clean_title(p.stem)
        if len(t) > 3 and len(t.split()) >= 2:
            items.append((p, t))
        if limite and len(items) >= limite:
            break
    lecciones: list[dict] = []
    nuevos = 0
    ultimo_guardado = 0
    modelo = None
    for n, (p, titulo) in enumerate(items):
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Cancelado")
        progress(0.9 * n / max(1, len(items)), f"Entendiendo tus títulos {n + 1}/{len(items)}: «{titulo[:50]}»")
        c = _dir() / f"{clave_archivo(p, titulo)}.json"
        lec = None
        if c.exists():
            try:
                lec = json.loads(c.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                lec = None
        if lec is None:
            try:
                if modelo is None:
                    modelo = llm.LocalLLM.get(log)
                lec = _leccion(modelo, p, titulo, _transcripcion(p, settings, por_titulo))
            except Exception as e:  # noqa: BLE001
                log(f"⚠️ título de {p.name}: {e}")
                lec = None
            if lec:
                c.write_text(json.dumps(lec, ensure_ascii=False), encoding="utf-8")
                nuevos += 1
        if lec:
            fila = fila_guardada(p, settings) or {}
            lec = dict(lec, fecha=p.stat().st_mtime, juego=fila.get("game", ""))
            lecciones.append(lec)
            if guardar is not None and nuevos - ultimo_guardado >= 40:
                ultimo_guardado = nuevos
                guardar(list(lecciones))        # lo ya entendido queda guardado por si se corta (con 1000+ clips tarda)
    if not lecciones:
        raise RuntimeError("La IA no pudo entender ningún título.")
    progress(0.93, "Escribiendo tu forma de titular…")
    guia = ""
    try:
        if modelo is None:
            modelo = llm.LocalLLM.get(log)
        guia = _guia(modelo, lecciones)
    except Exception as e:  # noqa: BLE001
        log(f"⚠️ No pude escribir la guía de tus títulos ({e}); uso solo los ejemplos.")
    prof.title_lessons, prof.title_guide = lecciones, guia
    for g, sub in (getattr(prof, "games", None) or {}).items():
        propias = [x for x in lecciones if x.get("juego") == g]
        sub.title_lessons = propias if len(propias) >= 8 else lecciones
        sub.title_guide = guia
    log(f"📝 Entendí {len(lecciones)} títulos tuyos ({nuevos} nuevos)" + (". Tu forma de titular:\n" + guia if guia else "."))
    progress(1.0, "Títulos aprendidos ✔")
    return len(lecciones)


def parecidas(lecciones: list[dict] | None, texto: str, k: int = 6) -> list[dict]:
    """Las lecciones de los clips más parecidos al nuevo (por lo que pasa y se dice), más un par recientes."""
    if not lecciones:
        return []
    w = _palabras(texto)
    puntos = []
    for i, x in enumerate(lecciones):
        o = _palabras(f"{x.get('pasa', '')} {x.get('titulo', '')}")
        sim = len(w & o) / (len(w | o) ** 0.5 + 1e-6) if w and o else 0.0
        puntos.append((sim, -i, x))
    puntos.sort(reverse=True, key=lambda z: (z[0], z[1]))
    elegidas = [x for s, _, x in puntos[:max(1, k - 2)] if s > 0] or []
    for x in lecciones:                      # lecciones ya vienen de lo más reciente a lo más antiguo
        if len(elegidas) >= k:
            break
        if x not in elegidas:
            elegidas.append(x)
    return elegidas[:k]


def bloque_ejemplos(lecciones: list[dict] | None, texto: str) -> str:
    sel = parecidas(lecciones, texto)
    if not sel:
        return ""
    return ("\n\nAsí tituló el creador clips PARECIDOS (lo que pasaba → su título → por qué le queda). Son de OTROS "
            "videos: aprende CÓMO piensa el título, no copies sus palabras:\n"
            + "\n".join(f"- Pasaba: {x['pasa']} → «{x['titulo']}» ({x.get('porque', '')})" for x in sel))

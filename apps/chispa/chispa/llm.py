"""IA local de texto + visión (Qwen 3.6 35B-A3B vía llama.cpp incluido en la app).

Sirve para: 1) entender el contexto de cada momento y valorar si funciona como clip,
2) proponer títulos mirando fotogramas del vídeo y leyendo lo que se dice, imitando tus títulos.
Todo corre en tu PC: el motor (llama-server) va dentro de la app y el modelo se descarga una sola vez.
"""
from __future__ import annotations

import atexit
import base64
import json
import os
import random
import re
import socket
import subprocess
import threading
import time
import urllib.request

import numpy as np
from pathlib import Path
from typing import Callable

import nexo_rutas

from .config import app_root
from .media import _flags, perf, perf_name, tie_to_app


def _perf_args(spec_args: list[str]) -> list[str]:
    """Cómo trabaja la IA según el modo de rendimiento: hilos de CPU, si espera «dando vueltas» (sondeo, gasta
    CPU sin hacer nada), prioridad y cuánta memoria de la tarjeta gráfica deja libre (para jugar en «ligero»)."""
    a: list[str] = []
    if perf("llm_threads"):
        a += ["-t", str(perf("llm_threads")), "-tb", str(perf("llm_threads"))]
    a += ["--poll", str(perf("llm_poll"))]
    if perf("llm_prio") > 0:   # 0 = se queda con la prioridad del modo (baja/inactiva); llama no la toca
        a += ["--prio", str(perf("llm_prio"))]
    if "--fit" in spec_args:
        a += ["-fitt", str(perf("llm_vram_free"))]
    return a

# Modelos disponibles, del mejor al más ligero. Chispa usa el mejor que esté descargado.
MODELS = {
    "qwen36": {
        "repo": "ggml-org/Qwen3.6-35B-A3B-GGUF",
        "files": {"model": "Qwen3.6-35B-A3B-Q4_K_M.gguf", "mmproj": "mmproj-Qwen3.6-35B-A3B-Q8_0.gguf"},
        "label": "Qwen 3.6 35B (visión) · la más lista · ~19,7 GB",
        # MoE: lo más usado va a la tarjeta gráfica y los «expertos» a la RAM (--fit lo reparte solo)
        # -b/-ub 2048: lee el texto en lotes grandes (los «expertos» van a la gráfica una vez por lote, no cada 512
        # palabras): lee ~3,3 veces más rápido y escribe igual de rápido en los tres modos (medido: 200 → 667 tok/s)
        "args": ["-c", "32768", "--fit", "on", "-ctk", "q8_0", "-ctv", "q8_0", "-b", "2048", "-ub", "2048"],
        "thinking_off": True,
    },
}
BEST = "qwen36"
SMART = ("qwen36",)


def llm_dir() -> Path:
    d = nexo_rutas.IA / "modelos" / "qwen36"
    d.mkdir(parents=True, exist_ok=True)
    return d


def server_exe() -> Path:
    return app_root() / "bin" / "llama" / ("llama-server.exe" if os.name == "nt" else "llama-server")


def model_downloaded(key: str) -> bool:
    if key not in MODELS:          # p. ej. una IA que ya no está en Chispa (Qwen 4)
        return False
    return all((llm_dir() / f).exists() for f in MODELS[key]["files"].values())


_OVERRIDE: dict = {"key": ""}


def use_model(key: str = "") -> None:
    """IA para esta tanda (elegida en un video de la cola); "" = la de Ajustes."""
    _OVERRIDE["key"] = key or ""


def active_model() -> str:
    """El modelo elegido en Ajustes (`llm_model`) si está descargado; si no, el primero que lo esté."""
    forced = _OVERRIDE["key"]
    if forced in MODELS and model_downloaded(forced):
        return forced
    try:
        from .config import Settings
        want = Settings.load().llm_model
    except Exception:  # noqa: BLE001
        want = BEST
    if want in MODELS and model_downloaded(want):
        return want
    for k in (BEST, *MODELS):
        if model_downloaded(k):
            return k
    return BEST


def is_downloaded() -> bool:
    return any(model_downloaded(k) for k in MODELS)


def is_available() -> bool:
    return is_downloaded() and server_exe().exists()


def is_smart() -> bool:
    """¿Hay un modelo capaz de leer el directo entero y elegir situaciones como un editor?"""
    return active_model() in SMART and model_downloaded(active_model())


def model_label() -> str:
    return MODELS[active_model()]["label"]


MODEL_LABEL = MODELS[BEST]["label"]


def download(progress: Callable[[float, str], None] | None = None, key: str = BEST) -> None:
    """Descarga el modelo desde Hugging Face con barra de progreso (solo la primera vez; se puede reanudar)."""
    repo, files = MODELS[key]["repo"], MODELS[key]["files"]
    sizes, urls = {}, {}
    for k, name in files.items():
        urls[k] = f"https://huggingface.co/{repo}/resolve/main/{name}"
        req = urllib.request.Request(urls[k], method="HEAD")
        with urllib.request.urlopen(req, timeout=30) as r:
            sizes[k] = int(r.headers.get("Content-Length", 0))
    total = sum(sizes.values()) or 1
    done = 0
    for k, name in files.items():
        dest = llm_dir() / name
        if dest.exists() and dest.stat().st_size == sizes[k]:
            done += sizes[k]
            continue
        tmp = dest.with_suffix(".part")
        have = tmp.stat().st_size if tmp.exists() else 0     # reanuda si se cortó
        req = urllib.request.Request(urls[k], headers={"Range": f"bytes={have}-"} if have else {})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "ab" if have else "wb") as f:
            if have and r.status != 206:      # el servidor no reanuda: empezamos de cero
                f.seek(0); f.truncate(); have = 0
            done += have
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done / total, f"Descargando IA… {done / 1e9:.2f} / {total / 1e9:.2f} GB")
        tmp.replace(dest)
    if progress:
        progress(1.0, "IA de títulos lista ✔")


def _memoria_fija(spec: dict, d: Path) -> bool:
    """¿Cargar la IA en RAM fija (-lm none) en vez de leerla del archivo según la usa (mmap)?
    Los «expertos» que no caben en la gráfica viajan a ella en cada lectura; desde RAM fija viajan ~2,5 veces más
    rápido, así que la IA lee 2-3 veces más rápido (medido: 889 palabras 4,9 → 1,5 s; 3 imágenes 10 → 4,2 s; 2869
    palabras 6,3 → 3,0 s) y escribe igual. Cuesta tener ~15 GB de RAM apartados mientras la IA está encendida
    (se apaga sola a los 5 min sin uso): solo si sobra RAM, y nunca en «Ligero» (ahí el PC es para ti)."""
    try:
        if os.name != "nt" or perf_name() == "ligero" or os.environ.get("CHISPA_LLM_MMAP"):
            return False
        from .media import ram_disponible_gb, vram_total_mb
        size = sum((d / f).stat().st_size for f in spec["files"].values()) / 2 ** 30
        vram = (vram_total_mb() or 8192) / 1024
        en_ram = max(0.0, size - max(0.0, vram - perf("llm_vram_free") / 1024 - 2.0))
        libre = ram_disponible_gb()
        return libre is not None and libre >= en_ram + 4.0
    except Exception:  # noqa: BLE001
        return False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LocalLLM:
    """Arranca llama-server en segundo plano (oculto) y habla con él por HTTP local."""

    _inst: "LocalLLM | None" = None
    _lock = threading.Lock()

    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.last_used = time.time()

    IDLE_SECONDS = 300  # si nadie la usa en 5 min, se apaga y libera la tarjeta gráfica

    @classmethod
    def get(cls, log: Callable[[str], None] = print) -> "LocalLLM":
        with cls._lock:
            if cls._inst is not None and cls._inst.alive() and (
                    getattr(cls._inst, "perf", "") != perf_name() or getattr(cls._inst, "key", "") != active_model()):
                cls._inst.stop()      # cambiaste el modo de rendimiento: la IA arranca otra vez con el nuevo
            if cls._inst is None or not cls._inst.alive():
                inst = LocalLLM()
                inst.start(log)
                cls._inst = inst
                threading.Thread(target=cls._idle_watch, args=(inst,), daemon=True).start()
            cls._inst.last_used = time.time()
            return cls._inst

    @classmethod
    def _idle_watch(cls, inst: "LocalLLM") -> None:
        while inst.alive():
            time.sleep(15)
            if time.time() - inst.last_used > cls.IDLE_SECONDS:
                with cls._lock:
                    if cls._inst is inst:
                        inst.stop()
                        cls._inst = None
                return

    @classmethod
    def shutdown(cls) -> None:
        with cls._lock:
            if cls._inst:
                cls._inst.stop()
                cls._inst = None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, log: Callable[[str], None]) -> None:
        if not is_available():
            raise RuntimeError("La IA de títulos no está descargada (Ajustes → Descargar IA).")
        d = llm_dir()
        self.key = active_model()
        spec = MODELS[self.key]
        self.perf = perf_name()
        log(f"🧠 Despertando la IA ({spec['label'].split(' · ')[0]}, modo {self.perf})…")
        fija = _memoria_fija(spec, d)
        for intento in ((True, False) if fija else (False,)):
            self.port = _free_port()
            cmd = [str(server_exe()), "-m", str(d / spec["files"]["model"]), "--mmproj", str(d / spec["files"]["mmproj"]),
                   "--host", "127.0.0.1", "--port", str(self.port), *spec["args"], *(["-lm", "none"] if intento else []),
                   "--no-webui", "-np", "1", *_perf_args(spec["args"])]
            self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         cwd=str(server_exe().parent), creationflags=_flags())
            tie_to_app(self.proc)   # si Chispa se cierra o se cae, la IA se cierra con ella
            t0 = time.time()
            while time.time() - t0 < 420:   # el modelo grande tarda en cargar 20 GB desde el disco
                if self.proc.poll() is not None:
                    break
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as r:
                        if r.status == 200:
                            return
                except Exception:
                    pass
                time.sleep(0.5)
            else:
                self.stop()
                raise RuntimeError("La IA de títulos tardó demasiado en arrancar.")
            self.proc = None
            # con la RAM fija no arrancó (Windows no le dio la memoria): otra vez, como siempre
        raise RuntimeError("La IA de títulos no pudo arrancar.")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except Exception:
                self.proc.kill()
        self.proc = None

    def chat(self, system: str, text: str, images: list[bytes] | None = None, max_tokens: int = 120,
             temperature: float = 0.7, json_mode: bool = False) -> str:
        if not self.alive():
            # se apagó (5 min sin uso, p. ej. tras una pausa larga): la despertamos y le pasamos la pregunta
            live = LocalLLM.get()
            if live is not self:
                out = live.chat(system, text, images, max_tokens, temperature, json_mode)
                self.timings = live.timings
                return out
        content: list = [{"type": "text", "text": text}]
        for img in images or []:
            content.append({"type": "image_url",
                            "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(img).decode()}})
        body = {"messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
                "max_tokens": max_tokens, "temperature": temperature}
        if MODELS.get(getattr(self, "key", ""), {}).get("thinking_off"):
            body["chat_template_kwargs"] = {"enable_thinking": False}   # respuesta directa, sin «pensar en voz alta»
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        self.last_used = time.time()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/chat/completions",
                                     data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=900) as r:
            out = json.loads(r.read().decode())
        self.last_used = time.time()
        self.timings = out.get("timings") or {}    # cuánto leyó/escribió y en cuánto tiempo (para medir)
        _anotar_ia(text, images, self.timings, time.time() - t0)
        msg = out["choices"][0]["message"]
        text = (msg.get("content") or "").strip()
        return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def _anotar_ia(text: str, images, t: dict, secs: float) -> None:
    """Una línea en el registro de Nexo por cada pregunta a la IA: qué era, cuánto leyó y cuánto tardó."""
    try:
        import sys
        reg = sys.modules.get("nexo_registro")
        if reg is None:
            return
        que = re.sub(r"\s+", " ", text[:70])
        reg.anotar("IA", f"{secs:.1f} s · lee {t.get('prompt_n', '?')} (+{t.get('cache_n', 0)} de caché) en "
                         f"{t.get('prompt_ms', 0) / 1000:.1f} s · escribe {t.get('predicted_n', '?')} en "
                         f"{t.get('predicted_ms', 0) / 1000:.1f} s · {len(images or [])} imágenes · «{que}…»",
                   clave="ia", cada=200)
    except Exception:  # noqa: BLE001
        pass


atexit.register(LocalLLM.shutdown)


# ------------------------------------------------------------------ tareas
SYSTEM_EDITOR = ("Eres el editor de un canal de clips cortos de gaming en español de México "
                 "(TikTok, YouTube Shorts). Sabes qué momentos enganchan: risas, sustos, jugadas épicas, "
                 "reacciones exageradas, frases graciosas y remates. Respondes siempre en español.")


def rate_candidates(llm: LocalLLM, texts: list[str], batch: int = 6,
                    progress: Callable[[float], None] | None = None) -> list[float]:
    """Nota 0..1 de cada fragmento según la IA (¿se entiende solo?, ¿tiene gracia/tensión/remate?).
    -1 = la IA no pudo valorarlo."""
    scores = [-1.0] * len(texts)
    for b in range(0, len(texts), batch):
        if progress:
            progress(b / max(1, len(texts)))
        chunk = texts[b:b + batch]
        listing = "\n\n".join(f"[{i + 1}] {t[:700]}" for i, t in enumerate(chunk))
        prompt = ("Estos son fragmentos transcritos de un directo. Para cada uno, valora del 0 al 10 lo bien que "
                  "funcionaría como clip viral independiente: que se entienda sin contexto, que trate de UNA sola "
                  "situación (sin saltar de un tema a otro), que arranque fuerte desde el primer segundo (grito, "
                  "disparo, reacción) y que tenga algo gracioso, tenso, sorprendente o un buen remate. "
                  "Sé exigente.\n\n"
                  f"{listing}\n\nResponde solo JSON: {{\"notas\": [{{\"id\": 1, \"nota\": 7}}, ...]}}")
        try:
            raw = llm.chat(SYSTEM_EDITOR, prompt, max_tokens=40 + 25 * len(chunk), temperature=0.2, json_mode=True)
            data = json.loads(raw)
            for item in data.get("notas", []):
                i = int(item.get("id", 0)) - 1
                if 0 <= i < len(chunk):
                    scores[b + i] = max(0.0, min(10.0, float(item.get("nota", 5)))) / 10
        except Exception:
            continue
    return scores


def describe_moment(llm: LocalLLM, frames: list[bytes]) -> str:
    """Qué está pasando en pantalla (2 fotogramas seguidos), en pocas palabras, para los ratos sin hablar."""
    if not frames:
        return ""
    out = llm.chat("Describes escenas de videojuegos en español, muy breve y concreto.",
                   "Es un fotograma de un videojuego. En 10 palabras o menos, ¿qué está pasando? "
                   "Fíjate en lo importante: enemigos, vehículos, aviones, helicópteros, explosiones, disparos, "
                   "muertes, menús o inventario. Responde solo la descripción.",
                   frames, max_tokens=30, temperature=0.1)
    return out.splitlines()[0].strip(" .\"'") if out else ""


def _mmss(t: float) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def _parse_t(v) -> float | None:
    """«8:20», «1:02:05», «500» o 500.0 → segundos."""
    if isinstance(v, (int, float)):
        return float(v)
    m = re.match(r"^\s*(?:(\d+):)?(\d{1,3}):(\d{1,2}(?:\.\d+)?)\s*$", str(v))
    if m:
        h, mi, s = m.groups()
        return int(h or 0) * 3600 + int(mi) * 60 + float(s)
    try:
        return float(str(v).strip())
    except ValueError:
        return None


def _weighted_order(items: list, weights: list[float] | None, rng) -> list:
    """Orden al azar en el que lo de más peso (tus clips recientes) tiende a salir antes."""
    if not weights or len(weights) != len(items):
        out = list(items)
        rng.shuffle(out)
        return out
    keys = [rng.random() ** (1.0 / max(1e-3, w)) for w in weights]
    return [items[i] for i in sorted(range(len(items)), key=lambda i: -keys[i])]


def taste_notes(popular: list, liked: list, disliked: list) -> str:
    """Lo que sabemos que funcionó (vistas) y lo que el streamer calificó, dicho con claridad a la IA."""
    out = ""
    for head, items in (("Los clips del canal que MÁS vistas tuvieron", popular),
                        ("Al streamer le GUSTARON estos clips (busca momentos así)", liked),
                        ("Al streamer NO le gustaron estos (evita momentos así)", disliked)):
        if items:
            out += head + ":\n" + "\n".join(f"• «{t}»: {x[:220]}" for t, x in items) + "\n\n"
    return out


def find_situations(llm: LocalLLM, lines: list[tuple[float, str]], min_d: float, max_d: float, typ_d: float,
                    examples: list[tuple[str, str]] | None = None, game: str = "",
                    chunk_s: float = 540, overlap_s: float = 90,
                    progress: Callable[[float], None] | None = None,
                    weights: list[float] | None = None, notes: str = "", cuts: bool = False) -> list[dict]:
    """La IA lee el directo entero (por bloques de ~12 min) como lo haría un editor y devuelve las situaciones
    que merecen un clip: [{"start", "end", "title", "note" (0..1), "why", "skip"}].
    Con `cuts` («Cortes como los míos») puede quitar trozos aburridos de en medio («skip»: [(inicio, fin)]) y
    pegar las partes buenas, como hace el streamer.

    `lines` = [(segundo, «texto o marca»)], con marcas como «(sin hablar · tiroteo fuerte)»."""
    if not lines:
        return []
    ex_txt = ""
    if examples:
        ex = _weighted_order(examples, weights, random.Random(7))
        parts, budget = [], 5000
        for title, text in ex:
            t = text[:420]
            if len(t.split()) < 6:
                continue
            parts.append(f"• «{title}»: {t}")
            budget -= len(t) + len(title)
            if budget <= 0:
                break
        if parts:
            ex_txt = ("Así son clips REALES que el streamer ya hizo (título y lo que se dice en ellos). Busca momentos "
                      "parecidos a estos:\n" + "\n".join(parts) + "\n\n")
    ex_txt += notes
    # tus clips van en la parte fija de la petición: la IA los lee una vez y los recuerda (bloque tras bloque y
    # video tras video), en vez de volver a leerlos en cada trozo del directo
    ex_txt = SYSTEM_EDITOR + ("\n\n" + ex_txt.strip() if ex_txt.strip() else "")
    end_t = lines[-1][0]
    starts = [0.0]
    while starts[-1] + chunk_s < end_t:
        starts.append(starts[-1] + chunk_s - overlap_s)
    found: list[dict] = []
    for n, s0 in enumerate(starts):
        if progress:
            progress(n / len(starts))
        block = [(t, x) for t, x in lines if s0 <= t < s0 + chunk_s]
        if len(block) < 3:
            continue
        items = _ask_block(llm, block, ex_txt, min_d, max_d, typ_d, game, cuts)
        if items is None and len(block) >= 12:
            # la IA se inventó los tiempos: lo preguntamos en dos mitades, que se le da mejor
            half = len(block) // 2
            items = (_ask_block(llm, block[:half + 3], ex_txt, min_d, max_d, typ_d, game, cuts) or []) + \
                    (_ask_block(llm, block[half - 3:], ex_txt, min_d, max_d, typ_d, game, cuts) or [])
        found.extend(items or [])
    if progress:
        progress(1.0)
    # bloques solapados: si dos propuestas son la misma situación, nos quedamos con la mejor
    found.sort(key=lambda d: d["note"], reverse=True)
    out: list[dict] = []
    for d in found:
        dup = False
        for o in out:
            inter = min(d["end"], o["end"]) - max(d["start"], o["start"])
            if inter > 0.5 * min(d["end"] - d["start"], o["end"] - o["start"]):
                dup = True
                break
        if not dup:
            out.append(d)
    return sorted(out, key=lambda d: d["start"])


def combine_situations(llm: LocalLLM, sits: list[dict], max_span: float, game: str = "") -> list[dict]:
    """«Juntar situaciones»: la IA mira la lista de situaciones (en orden) y dice cuáles seguidas son la MISMA
    historia y quedan mejor juntas en un clip más largo. Devuelve [{"ids": [i, j, …] (índices de `sits`, seguidos),
    "note" (0..1), "title", "why"}]."""
    out: list[dict] = []
    for b0 in range(0, len(sits), 45):            # por tandas, para que la lista no se haga eterna
        part = sits[max(0, b0 - 3):b0 + 45]
        off = max(0, b0 - 3)
        listing = "\n".join(f"[{k + 1}] {_mmss(s['start'])}-{_mmss(s['end'])} · nota {s['note'] * 10:.0f} · "
                            f"{s.get('title') or '(sin título)'}" + (f" — {s['why']}" if s.get("why") else "")
                            for k, s in enumerate(part))
        prompt = (f"Estas son las situaciones de un directo{(' de ' + game) if game else ''}, en orden, con su nota de "
                  "0 a 10 como clip:\n\n"
                  f"{listing}\n\n"
                  "Algunas seguidas son la MISMA historia: lo que pasa en una sigue en la siguiente (la misma "
                  "persecución, la misma pelea, el mismo tema o la misma broma que continúa). Junta en un solo clip "
                  "más largo las situaciones SEGUIDAS que juntas se entienden mejor y cuentan algo completo (cómo "
                  "empieza, qué pasa y cómo acaba). No juntes temas distintos, ni situaciones separadas por otra que "
                  "no va, ni situaciones lejanas (entre una y la siguiente, como mucho 3 minutos), "
                  f"ni más de {max_span:.0f} s en total. Si nada debe juntarse, lista vacía. Ponle al clip "
                  "juntado una nota de 0 a 10 (sé exigente).\n"
                  'Responde solo JSON: {"g": [{"ids": [3, 4], "n": 8, "t": "título corto", "p": "por qué (máx. 10 '
                  'palabras)"}]}')
        try:
            data = json.loads(llm.chat(SYSTEM_EDITOR, prompt, max_tokens=900, temperature=0.2, json_mode=True))
        except Exception:  # noqa: BLE001
            continue
        for g in (data.get("g") or []) if isinstance(data, dict) else []:
            try:
                ids = sorted({int(x) - 1 + off for x in g.get("ids", [])})
                note = max(0.0, min(10.0, float(g.get("n", 0)))) / 10
            except (TypeError, ValueError, AttributeError):
                continue
            if len(ids) < 2 or ids[0] < 0 or ids[-1] >= len(sits) or ids != list(range(ids[0], ids[-1] + 1)):
                continue
            if sits[ids[-1]]["end"] - sits[ids[0]]["start"] > max_span * 1.15:
                continue
            # solo lo cercano: de una situación a la siguiente, como mucho 3 minutos (el mismo contexto)
            if any(sits[b]["start"] - sits[a]["end"] > 180 for a, b in zip(ids, ids[1:])):
                continue
            if any(set(ids) & set(o["ids"]) for o in out):
                continue
            out.append({"ids": ids, "note": note, "title": str(g.get("t", ""))[:120], "why": str(g.get("p", ""))[:200]})
    return out


def _times_look_real(items: list[dict], block: list[tuple[float, str]]) -> bool:
    """¿Los inicios que propone la IA salen de la transcripción, o se los inventó (p. ej. una rejilla de 30 s)?"""
    if not items:
        return True
    ts = np.array([t for t, _ in block])
    d = [float(np.min(np.abs(ts - it["start"]))) for it in items]
    near = np.mean([x <= 2.0 for x in d])
    lens = [round(it["end"] - it["start"]) for it in items]
    same = max(lens.count(v) for v in set(lens)) / len(lens)
    inside = np.mean([block[0][0] - 5 <= it["start"] <= block[-1][0] + 30 for it in items])
    return near >= 0.6 and not (len(items) >= 5 and same >= 0.6) and inside >= 0.8


def _ask_block(llm: LocalLLM, block: list[tuple[float, str]], system: str, min_d: float, max_d: float,
               typ_d: float, game: str, cuts: bool = False) -> list[dict] | None:
    """Pide a la IA las situaciones de un tramo. None si la respuesta no es fiable.
    `system` = la parte fija (quién es la IA + tus clips de ejemplo), que la IA guarda en su memoria."""
    listing = "\n".join(f"[{_mmss(t)}] {x}" for t, x in block)
    cut_rule, cut_json = "", ""
    if cuts:
        cut_rule = (
            "4) El streamer edita con cortes: quita los ratos muertos de EN MEDIO de una situación (esperar, caminar "
            "o conducir sin que pase nada, menús, cargas, hablar de otra cosa) y pega las partes buenas. Si una "
            "situación tiene ratos así, ponlos en \"q\" como [\"m:ss-m:ss\"] y la situación puede abarcar más tiempo "
            f"del directo, siempre que lo que QUEDE dure entre {min_d:.0f} y {max_d:.0f} s. Nunca quites lo que hace "
            "falta para entender el remate ni lo importante que pasa en pantalla (tiroteos, choques, persecuciones). "
            "Si no sobra nada, \"q\": [].\n")
        cut_json = ", \"q\": [\"m:ss-m:ss\"]"
    prompt = (
        f"Esta es la transcripción con tiempos de un directo{(' de ' + game) if game else ''} "
        f"(de {_mmss(block[0][0])} a {_mmss(block[-1][0])}). Las líneas entre paréntesis describen lo que se OYE "
        "cuando nadie habla (disparos, explosiones, calma).\n\n"
        f"{listing}\n\n"
        "Eres el editor del canal y vas a revisar la línea de tiempo ENTERA, como en el editor de vídeo.\n"
        "1) Divide este tramo en SITUACIONES seguidas, sin dejar huecos: cada situación es lo que está pasando "
        "(«nos emboscan en la carretera», «discutimos en broma sobre algo raro del juego», «se nos acaba la munición "
        "en pleno tiroteo», «caminamos sin que pase nada»). Una situación empieza cuando arranca (llega el enemigo, sale el tema, "
        "empieza el tiroteo) e incluye su contexto, el desarrollo y el remate; acaba cuando se resuelve o se "
        "cambia de tema.\n"
        f"2) Cada situación dura entre {min_d:.0f} y {max_d:.0f} s. Los clips del canal duran normalmente "
        f"~{typ_d:.0f} s porque cuentan la situación ENTERA: cómo empieza, qué pasa y cómo acaba. Una situación de "
        f"menos de {min_d:.0f} s casi siempre está incompleta: amplíala con lo que pasa antes y después. NUNCA "
        "recortes solo la frase graciosa: el clip necesita el contexto que la hace graciosa. Si algo dura más de "
        f"{max_d:.0f} s, pártelo en varias situaciones que se entiendan solas.\n"
        "3) Ponle a cada una una nota de 0 a 10 de lo bien que funcionaría como clip del canal: la acción sin "
        "hablar (ataques, tiroteos, muertes) vale tanto como una broma; el relleno (caminar, inventario, hablar de "
        "nada) lleva 0-3. Sé exigente: 8+ = clip seguro.\n"
        f"{cut_rule}\n"
        "Responde solo JSON, en orden: {\"s\": [{\"i\": \"m:ss\", \"f\": \"m:ss\", \"t\": \"título corto\", "
        f"\"n\": 7, \"p\": \"por qué (máx. 10 palabras)\"{cut_json}}}]}}\n"
        "En el relleno (nota 0-3) pon solo {\"i\", \"f\", \"t\", \"n\"}, sin \"p\" ni \"q\"."
    )
    try:
        raw = llm.chat(system, prompt, max_tokens=2600, temperature=0.25, json_mode=True)
        data = json.loads(raw)
    except Exception:
        return None
    items = (data.get("s") or data.get("clips") or []) if isinstance(data, dict) else []
    res: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        it = {"inicio": it.get("i", it.get("inicio")), "fin": it.get("f", it.get("fin")),
              "titulo": it.get("t", it.get("titulo", "")), "nota": it.get("n", it.get("nota", 5)),
              "por_que": it.get("p", it.get("por_que", ""))}
        a, b = _parse_t(it.get("inicio")), _parse_t(it.get("fin"))
        if a is None or b is None or b <= a:
            continue
        try:
            note = max(0.0, min(10.0, float(it.get("nota", 5)))) / 10
        except (TypeError, ValueError):
            note = 0.5
        skip = []
        for q in (it.get("q") or []) if isinstance(it.get("q"), list) else []:
            s0, _, s1 = str(q).partition("-")
            x, y = _parse_t(s0.strip()), _parse_t(s1.strip())
            if x is not None and y is not None and a + 2 <= x < y <= b - 2 and y - x >= 3:
                skip.append((x, y))
        res.append({"start": a, "end": b, "title": str(it.get("titulo", ""))[:120],
                    "note": note, "why": str(it.get("por_que", ""))[:200], "skip": skip})
    return res if _times_look_real(res, block) else None


def choose_hook(llm: LocalLLM, lines: list[tuple[float, str]], a: float, b: float, earliest: float,
                lo: float, hi: float, examples: str = "", about: str = "", game: str = "") -> tuple | None:
    """«Empezar con gancho»: la IA lee el clip entero (lo que se dice y lo que se oye) y elige el trozo que el
    streamer pondría al principio para que la gente se quede. Devuelve (inicio, fin, por qué); segundos del directo."""
    def ts(t: float) -> str:
        return f"{int(t // 60)}:{t % 60:04.1f}"
    body = "\n".join(f"[{ts(t)}] {x}" for t, x in lines if a - 0.5 <= t <= b)
    if not body:
        return None
    prompt = (
        f"Este es un clip de un directo{(' de ' + game) if game else ''}"
        f"{(' («' + about + '»)') if about else ''}, de {ts(a)} a {ts(b)}. Lo que se dice, con tiempos; entre "
        "paréntesis lo que se OYE cuando nadie habla:\n\n"
        f"{body}\n\n"
        f"El streamer abre sus clips con un GANCHO: un trozo de {lo:.0f}-{hi:.0f} s con LO MEJOR del clip, puesto al "
        "principio para que la gente se quede a verlo; después el clip empieza desde el inicio hasta llegar a ese "
        "momento. Suele ser lo más gracioso, una muerte o un kill, un grito, una reacción de sorpresa o el momento en "
        "que todo se va a la verga. Mira los ejemplos: así los elige él.\n"
        f"Elige ese trozo DENTRO de este clip y después de {ts(earliest)} (el arranque no vale: se vería dos veces "
        "seguidas). Tiene que impactar sin contexto y dejar con ganas de ver cómo se llegó ahí. No lo cortes a media "
        "palabra.\n"
        "Responde solo JSON: {\"i\": \"m:ss.s\", \"f\": \"m:ss.s\", \"p\": \"qué pasa (máx. 10 palabras)\"}"
    )
    try:
        # tus ganchos de ejemplo, en la parte fija: la IA los recuerda de un clip al siguiente
        system = SYSTEM_EDITOR + ("\n\n" + examples.strip() if examples.strip() else "")
        data = json.loads(llm.chat(system, prompt, max_tokens=200, temperature=0.2, json_mode=True))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    x, y = _parse_t(data.get("i")), _parse_t(data.get("f"))
    if x is None or y is None or y <= x or not (a - 1 <= x and y <= b + 1):
        return None
    return float(x), float(y), str(data.get("p", ""))[:120]


def _mostly_lower(examples: list[str]) -> bool:
    letters = [t for t in examples if any(c.isalpha() for c in t)]
    if not letters:
        return False
    upper = sum(1 for t in letters if sum(c.isupper() for c in t) > 0.6 * sum(c.isalpha() for c in t))
    return upper < 0.35 * len(letters)


_TITLE_STOP = set("de la que el en y a los se no me lo es un una por con para mi mis te le su al del las yo ya pero "
                  "como si eso esto este esta muy ahi asi tu o nos les sus mas más fue era hay ser va van".split())


def _title_words(t: str) -> set[str]:
    """Palabras con contenido de un título (sin emojis, tildes ni palabras vacías), por su raíz (5 letras)."""
    import unicodedata
    t = unicodedata.normalize("NFD", t.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return {w[:5] for w in re.findall(r"[a-zñ0-9]+", t) if w not in _TITLE_STOP and len(w) > 2}


def title_similarity(a: str, b: str) -> float:
    """0..1: cuánto se parecen dos títulos (por sus palabras con contenido y por cómo están escritos)."""
    import difflib
    wa, wb = _title_words(a), _title_words(b)
    if not wa or not wb:
        return 1.0 if re.sub(r"\W+", "", a.lower()) == re.sub(r"\W+", "", b.lower()) else 0.0
    shared = len(wa & wb)
    jac = shared / len(wa | wb)
    over = shared / min(len(wa), len(wb))          # el corto está casi entero dentro del otro
    raw = difflib.SequenceMatcher(None, re.sub(r"\W+", " ", a.lower()), re.sub(r"\W+", " ", b.lower())).ratio()
    return max(jac, 0.85 * over if shared >= 2 else 0.0, raw if raw > 0.8 else 0.0)


# Groserías → palabra limpia y chistosa («lo mandamos a comer verga» → «lo mandamos a comer salchicha»), para que las
# plataformas no castiguen el clip. Van de lo más largo a lo más corto.
_GROSERIAS_CLIP = [
    (r"no mam[eé]s", "no manches"),
    (r"hij[oa]s? de (?:su )?(?:pinche |puta |reputa )*madre", "malandrines"), (r"hij[oa]s? de puta", "malandrines"),
    (r"de (?:la )?(?:puta|re)madre", "de pelos"), (r"de poca madre", "de pelos"), (r"a toda madre", "de pelos"),
    (r"de (?:la )?verga", "del nabo"), (r"pelen la verga", "ni modo"), (r"a la verga", "a la goma"),
    (r"puta ?madre", "recórcholis"), (r"vergu?azos?", "trancazos"), (r"verguer[oa]s?", "tremendo"),
    (r"vergas", "salchichas"), (r"verga", "salchicha"),
    (r"a la chingada", "a la goma"), (r"de la chingada", "de lo peor"),
    (r"chingadazos?", "trancazos"), (r"chingader[ao]s?", "cosas"),
    (r"chingon(?:es|as)", "chidos"), (r"ching[oó]na", "chida"), (r"ching[oó]n", "chido"),
    (r"vale(?:n)? madres?", "vale gorro"), (r"(?:de a )?pura madre", "con todo"), (r"a la madre", "a la goma"),
    (r"en la madre", "en la goma"), (r"hasta la madre", "hasta el tope"), (r"con la madre", "con todo"),
    (r"qu[eé] poca madre", "qué poca"), (r"madrizas?", "palizas"), (r"un huevo", "un montón"),
    (r"a huevos?", "a fuerza"), (r"huev[oó]n(?:a|es|as)?", "flojo"), (r"qu[eé] pedo", "qué onda"),
    (r"ni pedo", "ni modo"), (r"un pedo", "una bronca"), (r"pedos", "broncas"),
    (r"putazos?", "trancazos"), (r"putiza", "paliza"), (r"put[oa]s?", "mensos"), (r"pendejadas?", "tonterías"),
    (r"pendej[oa]s", "mensos"), (r"pendej[oa]", "menso"), (r"cabron(?:es|as)", "compas"), (r"cabr[oó]na?", "compa"),
    (r"cabronc(?:it|ill)[oa]s", "compitas"), (r"cabronc(?:it|ill)[oa]", "compita"),
    (r"culer[oa]s?", "gachos"), (r"(en|por) el ano", r"\1 la pompa"), (r"(en|por) el culo", r"\1 la pompa"),
    (r"culos", "pompas"), (r"culo", "pompa"), (r"mierdas?", "porquería"), (r"jodid[oa]s?", "fregado"),
    (r"joder", "fregar"), (r"coño", "caray"), (r"carajo", "caray"), (r"pinches", "mendigos"), (r"pinche", "mendigo"),
    (r"mamadas?", "locuras"), (r"mam[oó]n(?:es)?", "payasos"), (r"ojetes?", "gachos"), (r"madrazos?", "trancazos"),
    (r"fuck\w*", ""), (r"shit", ""),
]
_GROS_RX = [(re.compile(r"(?<![\w])" + p + r"(?![\w])", re.I), c) for p, c in _GROSERIAS_CLIP]

# Verbos groseros conjugados → el mismo tiempo y persona del verbo limpio («me la chingo» → «me la friego»,
# «la cagué» → «la regué», «lo madrearon» → «lo golpearon»), para que el título siga teniendo sentido.
_CONJ = {
    "ching": ("freg", "frieg", "fregu", "friegu"), "cag": ("reg", "rieg", "regu", "riegu"),
}
def _verbo_limpio(raiz: str, suf: str) -> str:
    """Raíz grosera + terminación → el verbo limpio con la misma terminación."""
    freg, frieg, fregu, friegu = _CONJ[raiz]
    s = suf.lower()
    if s in ("o", "as", "a", "an"):
        return frieg + s
    if s in ("ue", "ues", "uen"):
        return friegu + s[1:]
    if s in ("ué", "uemos"):
        return fregu + s[1:]
    if s in ("ó", "aste", "amos", "aron", "aba", "abas", "aban", "ábamos", "ando", "ar", "ará", "arán", "aría",
             "arían", "aremos", "ado", "ada", "ados", "adas", "aré"):
        return freg + s
    m = re.match(r"^(ar|ándo|ando)(me|te|se|nos|lo|la|los|las|le|les|mela|tela|sela|selo)$", s)
    if m:
        return freg + ("ar" if m.group(1) == "ar" else "ándo") + m.group(2)
    m = re.match(r"^(a|ue)(le|les|lo|la|me|te)$", s)       # «chíngale» → «friégale»
    if m:
        tonica = frieg.replace("ieg", "iég")
        return (tonica + "a" if m.group(1) == "a" else tonica.replace("g", "gu") + "e") + m.group(2)
    return freg + "ar"


_VERB_RX = re.compile(r"(?<![\w])(ch[ií]ng|c[aá]g)(\w*)(?![\w])", re.I)
_MADRE_RX = re.compile(r"(?<![\w])madre(ar|aron|ó|ando|amos|aste|aba|aban|ado|ada|ados|adas|a|an|o)(?![\w])", re.I)
# lo sexual no se arregla cambiando una palabra: el título se descarta
_SEXUAL_RX = re.compile(r"(?<![\w])(viol(?:a|ar|aron|ó|ando|ador|adores|an|en|e|o|aste|amos|ación)?|sex\w*|porn\w*|"
                        r"coger|cog[ií]|cogi[óo]|cogemos|cogieron|cogiendo|cogerse|pito|pitos|chichis?|nalgas?|"
                        r"orgasm\w*|semen|cond[oó]n(?:es)?|desnud\w*|encuerad\w*|pene|vagina|tetas?|calient\w+ conmigo)"
                        r"(?![\w])", re.I)


def is_sexual(t: str) -> bool:
    return bool(_SEXUAL_RX.search(t or ""))


def _same_case(src: str, new: str) -> str:
    if src.isupper() and len(src) > 1:
        return new.upper()
    return new[:1].upper() + new[1:] if src[:1].isupper() else new
_CJK_RX = re.compile(r"[⺀-⿟　-〿぀-ヿ㄀-ㇿ㐀-䶿一-鿿가-힯"
                     r"豈-﫿＀-￯]+")


def clean_title_words(t: str) -> str:
    """Sin groserías (cambiadas por una palabra limpia) y sin caracteres chinos/japoneses/coreanos."""
    t = _CJK_RX.sub(" ", str(t or ""))
    for rx, cambio in _GROS_RX:
        def rep(m, cambio=cambio):
            c = m.expand(cambio) if "\\" in cambio else cambio
            return (c[:1].upper() + c[1:]) if c and m.group(0)[:1].isupper() else c
        t = rx.sub(rep, t)
    t = _VERB_RX.sub(lambda m: _same_case(m.group(0), _verbo_limpio(
        "ching" if m.group(1).lower().startswith("ch") else "cag", m.group(2))), t)
    t = _MADRE_RX.sub(lambda m: _same_case(m.group(0), "golpe" + m.group(1).lower()), t)
    return re.sub(r"\s{2,}", " ", t).strip()


def _foreign_words(title: str, clip_text: str, examples: list[str]) -> list[str]:
    """Palabras propias de títulos de OTROS videos (salen en 1-2 de tus títulos) que no se dicen en este clip:
    p. ej. «civic» de un directo de GTA puesto a un clip donde nadie habla de un Civic."""
    from collections import Counter
    said = _title_words(clip_text)
    seen = Counter(w for e in examples for w in _title_words(e))
    raw = {w[:5]: w for w in re.findall(r"\w+", title.lower())}
    return [raw.get(w, w) for w in _title_words(title) if w not in said and 0 < seen[w] <= 2]


_EMOJI_RX = re.compile(r"[\U0001F300-\U0001FAFF☀-➿‍️]")


def _clean_out_title(out: str, lower: bool, emoji: bool | None = None) -> str:
    """`emoji`: None = como tu canal (sin ellos si escribes en minúsculas); True/False = lo pusiste a mano."""
    out = out.splitlines()[0] if out else ""
    out = re.sub(r"^(t[ií]tulo\s*:\s*)", "", out, flags=re.I)
    out = re.sub(r"[\"“”«»*#]", "", out).strip(" '‘’-")     # sin comillas sueltas (p. ej. «VLADIMIR!" 🤣»)
    if emoji is False or (emoji is None and lower):
        out = _EMOJI_RX.sub("", out).strip()   # tu canal no usa emojis
    if lower:
        letters = [c for c in out if c.isalpha()]
        if letters and sum(c.isupper() for c in letters) > 0.6 * len(letters):
            out = out.lower()   # el modelo a veces grita aunque le pidamos minúsculas
    return out[:120]


# ------------------------------------------------------------------ vocabulario (ortografía sin IA)
def _norm(w: str) -> str:
    import unicodedata
    w = unicodedata.normalize("NFD", w.lower())
    return "".join(c for c in w if unicodedata.category(c) != "Mn")


_VOCABS: dict = {}
_WORD_RX = re.compile(r"[a-záéíóúüñ]+", re.I)


def vocab_from(key: str, texts: list[str]) -> dict:
    """Cómo se escriben las palabras en lo que dices en tus clips (Whisper las escribe con buena ortografía) y en
    tus títulos: palabra sin tildes → {forma: veces}. Se calcula una vez por estilo."""
    if key in _VOCABS:
        return _VOCABS[key]
    from collections import Counter
    forms: dict = {}
    for t in texts:
        for w in _WORD_RX.findall(str(t).lower()):
            forms.setdefault(_norm(w), Counter())[w] += 1
    _VOCABS.clear()            # solo el del estilo en uso (no llenamos la memoria)
    _VOCABS[key] = forms
    return forms


def _wey_form(examples: list[str]) -> str | None:
    """Cómo escribe el canal «wey» (wey, güey, guey), si lo escribe."""
    from collections import Counter
    c = Counter(w for e in examples for w in re.findall(r"\w+", e.lower()) if w in ("wey", "güey", "guey", "buey"))
    return c.most_common(1)[0][0] if c else None


def fix_words(title: str, vocab: dict | None, wey: str | None = None) -> str:
    """Tildes y eñes que faltan («avion» → «avión», «anos» → «años») cuando en tus clips esa palabra SIEMPRE se
    escribe así, y «wey» como lo escribe tu canal. Las que cambian de sentido con la tilde (esta/está, paso/pasó)
    no se tocan: ahí las dos formas aparecen."""
    def rep(m):
        w = m.group(0)
        lw = w.lower()
        if wey and lw in ("wey", "güey", "guey", "buey") and lw != wey:
            return _same_case(w, wey)
        if not vocab or len(lw) < 3:
            return w
        f = vocab.get(_norm(lw))
        if not f or lw in f:
            return w
        best, n = f.most_common(1)[0]
        if n >= 3 and n >= 0.9 * sum(f.values()) and _norm(best) == _norm(lw):
            return _same_case(w, best)
        return w
    return _WORD_RX.sub(rep, title)


def rare_words(title: str, clip_text: str, vocab: dict | None) -> list[str]:
    """Palabras del título que no salen nunca en lo que dices en tus clips, ni en tus títulos, ni en este clip:
    casi siempre palabras inventadas o mal escritas («machimples», «enaipeado»)."""
    if not vocab:
        return []
    said = {_norm(w) for w in _WORD_RX.findall(clip_text.lower())}
    out = []
    for w in _WORD_RX.findall(title.lower()):
        k = _norm(w)
        if len(k) >= 4 and k not in vocab and k not in said:
            out.append(w)
    return out


# ------------------------------------------------------------------ títulos
TITLE_RULES = (
    "Reglas para TODOS los títulos:\n"
    "- Hablan de lo que de verdad pasa o se dice en ESE clip (una frase, un detalle, lo que pasa). Los títulos de "
    "ejemplo son de OTROS videos: copia solo su estilo, NUNCA sus frases, nombres, objetos ni situaciones.\n"
    "- Cada título es una frase con sentido que se entiende sola: el verbo concuerda con quién lo hace (yo, "
    "nosotros, mi compa, ellos) y con el tiempo («me friegan», no «me fregar»).\n"
    "- Palabras reales en español (o la jerga que aparece), con buena ortografía y acentos; no inventes palabras ni "
    "nombres.\n"
    "- SIN groserías ni nada sexual: si la frase lleva una grosería, cámbiala por una palabra limpia y chistosa "
    "(«lo mandamos a comer verga» → «lo mandamos a comer salchicha»; «balazo en el culo» → «balazo en la pompa»), "
    "para que las plataformas no castiguen el video.\n"
    "- Sin comillas ni hashtags.")


def _title_style(examples: list[str] | None, weights: list[float] | None, rules: dict | None, guide: str = ""):
    """La parte fija de la petición de títulos (tus títulos de ejemplo + reglas). Siempre en el mismo orden, para
    que la IA la guarde en su memoria y no tenga que volver a leerla en cada clip."""
    ex = [e for e in _weighted_order(examples or [], weights, random.Random(11)) if 2 <= len(e.split()) <= 14][:40]
    lower = _mostly_lower(ex)
    if ex:
        style = ("Imita el estilo de estos títulos REALES del canal (largo, jerga mexicana, humor, forma de escribir):\n"
                 + "\n".join(f"- {t}" for t in ex)
                 + ("\nOJO: el canal escribe sus títulos casi siempre en minúsculas, como una frase dicha en voz alta, "
                    "sin emojis. NO uses mayúsculas sostenidas." if lower else ""))
    else:
        style = "Estilo: clickbait, intrigante y gracioso, en MAYÚSCULAS, máximo 8 palabras, puede llevar 1 emoji."
    if guide:
        # lo que la IA entendió mirando cada clip tuyo con su título: CÓMO piensas tus títulos
        style += ("\n\nASÍ TITULA ESTE CREADOR (aprendido mirando sus clips con sus títulos; síguelo para que el título "
                  "parezca escrito por él, no por una máquina):\n" + guide)
    # lo que cambiaste a mano en el estilo manda sobre lo aprendido
    rules = rules or {}
    upper, emoji, max_words = False, None, 10
    if "title_upper" in rules:
        upper = rules["title_upper"] >= 50
        lower = not upper
        style += "\nEscribe el título en MAYÚSCULAS." if upper else "\nEscribe el título en minúsculas."
    if "title_emoji" in rules:
        emoji = rules["title_emoji"] >= 30
        style += "\nAgrega 1 emoji." if emoji else "\nSin emojis."
    if "title_words" in rules:
        max_words = max(2, int(round(rules["title_words"])))
        style += f"\nLargo del título: cerca de {max_words} palabras."
    return f"{SYSTEM_EDITOR}\n\n{style}\n\n{TITLE_RULES}", lower, upper, emoji, max_words


def _parse_titles(raw: str) -> tuple[str, list[str]]:
    try:
        m = re.search(r"\{.*\}", raw or "", re.S)
        data = json.loads(m.group(0)) if m else {}
        ts = data.get("titulos") or data.get("títulos") or data.get("titles") or []
        return str(data.get("pasa") or ""), [str(t) for t in ts if isinstance(t, (str, int, float))][:6]
    except Exception:  # noqa: BLE001
        lines = [re.sub(r"^\s*(\d+[.)-]|-|•)\s*", "", x) for x in (raw or "").splitlines() if x.strip()]
        return "", [x for x in lines if 1 < len(x.split()) <= 16][:6]


def review_title(llm: "LocalLLM", cands: list[str], what: str, transcript: str, rare: dict) -> tuple[int, str]:
    """Revisión final (sin imágenes, rápida): de los mejores títulos, el que tiene sentido con lo que pasa, con la
    ortografía, los acentos y la concordancia corregidos. Devuelve (cuál eligió, título corregido)."""
    listing = "\n".join(f"{i + 1}. {t}" + (f"   (revisa: {', '.join(rare[t])} no parece una palabra real)"
                                           if rare.get(t) else "") for i, t in enumerate(cands))
    prompt = (f"Lo que pasa en el clip: {what or '(no se sabe)'}\n"
              f"Lo que se dice en él: \"\"\"{transcript[:700]}\"\"\"\n\n"
              f"Títulos propuestos:\n{listing}\n\n"
              "Elige el título que mejor cuenta lo que pasa y que se entiende solo, como frase con sentido. Devuélvelo "
              "corregido: ortografía (b/v, c/s/z, ll/y, h, g/j), acentos, palabras pegadas o inventadas y concordancia "
              "(persona y tiempo del verbo). Cambia lo mínimo y respeta el estilo: si está en minúsculas, sigue en "
              "minúsculas; la jerga mexicana bien escrita (wey, compa, troca, plebes…) se queda.\n"
              'Responde solo JSON: {"n": 1, "titulo": "el título corregido"}')
    raw = llm.chat("Eres el corrector de un canal de clips de gaming en español de México: revisas que cada título "
                   "esté bien escrito y tenga sentido.", prompt, None, max_tokens=90, temperature=0.0, json_mode=True)
    m = re.search(r"\{.*\}", raw or "", re.S)
    data = json.loads(m.group(0)) if m else {}
    n = int(data.get("n") or 1) - 1
    return (n if 0 <= n < len(cands) else 0), str(data.get("titulo") or "").strip()


def suggest_title(llm: LocalLLM, transcript: str, frames: list[bytes], examples: list[str] | None = None,
                  avoid: list[str] | None = None, temperature: float = 0.75, about: str = "",
                  weights: list[float] | None = None, rules: dict | None = None, vocab: dict | None = None,
                  guide: str = "", lessons: list | None = None) -> str:
    """Un título para el clip, distinto de los que ya se pusieron en esta tanda (`avoid`).
    `about` = de qué va la situación (lo que la IA vio al leer el directo), para que cada título hable de lo suyo.
    La IA propone varios de una vez mirando el clip; aquí se descartan los que copian otros videos, se parecen a los
    de esta tanda o llevan palabras inventadas, y una revisión final elige el que tiene sentido y lo corrige."""
    system, lower, upper, emoji, max_words = _title_style(examples, weights, rules, guide)
    from .titulos_ctx import bloque_ejemplos
    parecidos = bloque_ejemplos(lessons, f"{transcript} {about}")
    human = ("\nEscríbelos como los escribiría ESTE creador: piensa qué parte del clip elegiría él y cómo la contaría "
             "(su guía y sus clips parecidos). Un título humano cuenta el momento con gracia; no es solo una frase "
             "copiada de lo que se dice, salvo que él suela hacerlo así.") if (guide or parecidos) else ""

    wey = _wey_form(examples or [])
    avoid = [a for a in (avoid or []) if a]
    # palabras que ya salen en 2+ títulos de esta tanda: prohibidas, para que no todo sea «mi compa…»
    from collections import Counter
    used = Counter(w for a in avoid for w in {x for x in re.findall(r"\w+", a.lower()) if x not in _TITLE_STOP and len(x) > 2})
    worn = [w for w, n in used.most_common(12) if n >= 2]
    known = {re.sub(r"\W+", " ", e.lower()).strip() for e in (examples or [])}
    clip_text = f"{transcript} {about}"
    scored: dict[str, float] = {}
    rare: dict[str, list[str]] = {}
    what, extra = "", ""
    for attempt in range(2):
        av = ("\n\nTítulos que YA puse a otros clips de este directo (los nuevos tienen que ser DISTINTOS, sobre lo que "
              "pasa en ESTE clip):\n" + "\n".join(f"- {a}" for a in avoid[-25:])) if avoid else ""
        if worn:
            av += "\nNo uses estas palabras, ya están muy repetidas: " + ", ".join(worn) + "."
        ab = f"\nDe qué va este clip: {about}" if about else ""
        prompt = (f"Mira los fotogramas del clip y lee lo que se dice en él:\n\"\"\"{transcript[:1500]}\"\"\"{ab}{parecidos}{av}{extra}\n\n"
                  "Primero di en una frase qué pasa en ESTE clip (quién hace qué). Después escribe 4 títulos DISTINTOS "
                  f"para él (máximo {max_words} palabras cada uno), cada uno sobre algo concreto de este momento.{human}\n"
                  'Responde solo JSON: {"pasa": "qué pasa", "titulos": ["...", "...", "...", "..."]}')
        try:
            raw = llm.chat(system, prompt, frames, max_tokens=260, temperature=temperature, json_mode=True)
        except Exception:  # noqa: BLE001
            raw = ""
        w, outs = _parse_titles(raw)
        what = what or w
        for out in outs:
            out = fix_words(clean_title_words(_clean_out_title(out, lower, emoji)), vocab, wey)
            if not out or out in scored or is_sexual(out):
                continue
            copy = re.sub(r"\W+", " ", out.lower()).strip() in known          # copió uno de tus títulos tal cual
            ajenas = _foreign_words(out, clip_text, examples or [])             # detalles de otros videos
            sim = max((title_similarity(out, a) for a in avoid), default=0.0)
            rare[out] = rare_words(out, clip_text, vocab)
            long = len(out.split()) > max_words + 3
            scored[out] = sim + (1.0 if copy else 0.0) + (1.0 if ajenas else 0.0) + 0.4 * len(rare[out]) + 0.3 * long
        if scored and min(scored.values()) < 0.6:
            break
        bad = sorted(scored, key=scored.get)[:2]
        extra = ("\n\nOJO: estos títulos no sirven (copian cosas de otros videos, se parecen a los de esta tanda o "
                 "llevan palabras que no existen): " + "; ".join(f"«{b}»" for b in bad) + ". Escribe otros.") if bad else ""
        temperature = min(1.1, temperature + 0.15)
    if not scored or min(scored.values()) >= 1.0:
        return ""   # todos copiaban cosas de otros videos: mejor el título sacado de lo que se dice
    best = sorted(scored, key=scored.get)[:3]
    out = best[0]
    try:
        n, fixed = review_title(llm, best, what or about, transcript, rare)
        out = best[n]
        fixed = fix_words(clean_title_words(_clean_out_title(fixed, lower, emoji)), vocab, wey)
        # la corrección solo arregla: si reescribe el título entero o mete algo raro, se queda el elegido
        if fixed and not is_sexual(fixed) and title_similarity(fixed, out) >= 0.45 \
                and len(fixed.split()) <= max_words + 4 and len(rare_words(fixed, clip_text, vocab)) <= len(rare[out]):
            out = fixed
    except Exception:  # noqa: BLE001
        pass
    out = clean_title_words(out)
    return out.upper() if upper else out



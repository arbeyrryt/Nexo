"""Transcripción local con Whisper (faster-whisper). Sin internet tras la primera descarga del modelo."""
from __future__ import annotations

import json
import os
import site
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

import numpy as np

import nexo_rutas

from .config import cache_dir, models_dir
from .media import file_key


@dataclass
class Word:
    start: float
    end: float
    text: str
    prob: float = 1.0


@dataclass
class Segment:
    start: float
    end: float
    text: str
    words: list[Word]


def _register_cuda_dlls() -> None:
    """Las DLL de CUDA/cuDNN vienen como paquetes pip (nvidia-*). Las hacemos visibles."""
    if os.name != "nt":
        return
    roots = list(site.getsitepackages()) + [site.getusersitepackages()]
    if getattr(sys, "frozen", False):
        roots.append(getattr(sys, "_MEIPASS", ""))
    roots.append(str(nexo_rutas.IA / "motores" / "cuda"))
    for root in roots:
        nv = Path(root) / "nvidia"
        if not nv.is_dir():
            continue
        for bin_dir in nv.glob("*/bin"):
            try:
                os.add_dll_directory(str(bin_dir))
            except OSError:
                pass
            os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")


_register_cuda_dlls()
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")

_MODEL_CACHE: dict = {}


def _load_model(name: str, use_gpu: bool, log: Callable[[str], None]):
    from faster_whisper import WhisperModel

    attempts = [("cuda", "float16"), ("cpu", "int8")] if use_gpu and nexo_rutas.NVIDIA else [("cpu", "int8")]
    last = None
    for device, ctype in attempts:
        key = (name, device)
        if key in _MODEL_CACHE:
            return _MODEL_CACHE[key], device
        try:
            log(f"Cargando modelo Whisper «{name}» en {device.upper()}… (la primera vez se descarga)")
            local = nexo_rutas.IA / "modelos" / "whisper-turbo"   # ya descargado por Nexo: sin internet
            origen = str(local) if name == "large-v3-turbo" and (local / "model.bin").is_file() else name
            m = WhisperModel(origen, device=device, compute_type=ctype, download_root=str(models_dir()))
            _MODEL_CACHE[key] = m
            return m, device
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"No se pudo usar {device.upper()}: {e}")
    raise RuntimeError(f"No se pudo cargar Whisper: {last}")


def transcribe(path: str, audio_path: str, duration: float, model: str = "large-v3-turbo",
               language: str = "es", use_gpu: bool = True,
               progress: Callable[[float], None] | None = None,
               log: Callable[[str], None] = print, batch_size: int = 0,
               on_segment: Callable[[Segment], None] | None = None) -> list[Segment]:
    cache = cache_dir() / f"{file_key(path)}.{model}.{language}.json"
    if cache.exists():
        log("Transcripción encontrada en caché ✔")
        raw = json.loads(cache.read_text(encoding="utf-8"))
        return clean_hallucinations(
            [Segment(s["start"], s["end"], s["text"], [Word(**w) for w in s["words"]]) for s in raw])

    m, device = _load_model(model, use_gpu, log)
    lang = None if language == "auto" else language
    log("Transcribiendo audio con IA… (esto es lo más lento, se guarda en caché)")
    from .media import load_wav_mmap

    pcm, _ = load_wav_mmap(audio_path)  # WAV 16 kHz mono propio: evitamos el decodificador de faster-whisper
    audio = np.asarray(pcm, dtype=np.float32) / 32768.0
    kw = dict(language=lang, word_timestamps=True, vad_filter=True, beam_size=5 if device == "cuda" else 1,
              condition_on_previous_text=False, vad_parameters={"min_silence_duration_ms": 400})
    batch = int(batch_size) if device == "cuda" else 0
    if batch > 1:
        # Por lotes en la GPU: ~2x más rápido. Devuelve bloques de ~30 s, que luego cortamos en frases.
        from faster_whisper import BatchedInferencePipeline

        segs_iter, info = BatchedInferencePipeline(m).transcribe(audio, batch_size=batch, **kw)
    else:
        segs_iter, info = m.transcribe(audio, **kw)
    if lang is None:
        log(f"Idioma detectado: {info.language} ({info.language_probability:.0%})")
    out: list[Segment] = []
    for s in segs_iter:
        words = [Word(w.start, w.end, w.word.strip(), w.probability) for w in (s.words or []) if w.word.strip()]
        new = _split_sentences(words) if batch > 1 and words else [Segment(s.start, s.end, s.text.strip(), words)]
        out.extend(new)
        if on_segment:
            for x in new:
                on_segment(x)
        if progress and duration > 0:
            progress(min(1.0, s.end / duration))
    cache.write_text(json.dumps([{**asdict(s)} for s in out], ensure_ascii=False), encoding="utf-8")
    return clean_hallucinations(out)


_FAKE = ("amara.org", "subtítulos realizados", "subtitulos realizados", "gracias por ver el video",
         "suscríbete al canal", "subtítulos por la comunidad")


def clean_hallucinations(segs: list[Segment], keep: int = 3) -> list[Segment]:
    """Whisper a veces «alucina» con ruido del juego: repite una palabra decenas de veces («fuga fuga fuga…»)
    o escribe frases de créditos. Dejamos como mucho `keep` repeticiones seguidas y quitamos lo inventado."""
    out: list[Segment] = []
    last, run = "", 0
    for s in segs:
        low = s.text.lower()
        if any(f in low for f in _FAKE):
            continue
        words = []
        for w in s.words:
            k = w.text.lower().strip(".,;:!?¿¡…\"' ")
            run = run + 1 if k and k == last else 1
            last = k
            if run <= keep:
                words.append(w)
        if len(words) == len(s.words):
            out.append(s)
        elif words:
            text = " ".join(w.text for w in words).replace(" ,", ",").strip()
            out.append(Segment(words[0].start, words[-1].end, text, words))
    return out


def _split_sentences(words: list[Word], max_len: float = 12.0) -> list[Segment]:
    """Corta un bloque largo en frases: tras . ? ! … , en pausas de más de 0,6 s o si pasa de `max_len` s."""
    out: list[Segment] = []
    cur: list[Word] = []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        gap = (nxt.start - w.end) if nxt else 99.0
        end_punct = w.text[-1:] in ".?!…"
        too_long = w.end - cur[0].start >= max_len and (w.text[-1:] in ",;:" or gap > 0.25)
        if nxt is None or end_punct or gap > 0.6 or too_long or w.end - cur[0].start >= max_len * 1.6:
            text = " ".join(x.text for x in cur).replace(" ,", ",").strip()
            out.append(Segment(cur[0].start, cur[-1].end, text, cur))
            cur = []
    return out


def all_words(segments: list[Segment]) -> list[Word]:
    return [w for s in segments for w in s.words]

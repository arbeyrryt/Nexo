"""Perfil de estilo: aprende de tus clips ya editados qué contenido eliges y cómo lo presentas."""
from __future__ import annotations

import json
import pickle
import re
import shutil
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

import numpy as np

from . import llm, overrides
from .config import VIDEO_EXTS, profiles_dir
from .evolution import _shape, current_count, describe, recency_weights, stages, wmean_std
from .games import DEFAULT_GAMES, MIN_CLIPS, OTHER, clip_game, name_hint
from .keywords import keyword_score, norm, punctuation_score

STYLE_FEATS = ["wps", "scene_rate", "kw_density", "punct_density", "face_ratio"]
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF☀-➿]")


@dataclass
class StyleProfile:
    name: str
    n_clips: int = 0
    dur_mean: float = 0.0
    dur_std: float = 0.0
    vertical_ratio: float = 1.0
    layout_guess: str = "auto"
    feat_mean: dict = field(default_factory=dict)
    feat_std: dict = field(default_factory=dict)
    top_terms: list = field(default_factory=list)
    title_examples: list = field(default_factory=list)
    title_upper_ratio: float = 0.5
    title_emoji_ratio: float = 0.5
    title_avg_words: float = 6.0
    hook_examples: list = field(default_factory=list)
    visual: dict = field(default_factory=dict)   # identidad visual aprendida (ver identity.py)
    source_folder: str = ""                      # carpeta con la que se entrenó
    clip_examples: list = field(default_factory=list)   # [(título, lo que se dice)] de tus clips: la IA los imita
    title_weights: list = field(default_factory=list)   # peso por fecha de cada título (ver evolution.py)
    clip_weights: list = field(default_factory=list)    # ídem para clip_examples
    evolution: list = field(default_factory=list)       # cómo han cambiado tus clips por etapas
    games: dict = field(default_factory=dict)           # juego → StyleProfile de cómo editas ese juego
    main_game: str = ""
    edit: dict = field(default_factory=dict)            # tus cortes: silencios que quitas, cada cuánto cortas (cortes.py)
    hooks: dict = field(default_factory=dict)           # tus ganchos: cuándo empiezas con lo mejor y cómo (ganchos.py)
    sfx: dict = field(default_factory=dict)             # tus efectos de sonido: cuáles usas y cuándo (sonidos.py)
    zoom: dict = field(default_factory=dict)            # tus zooms: cuándo, de qué tipo y cómo (zooms.py)
    title_lessons: list = field(default_factory=list)   # por qué cada clip tuyo lleva su título (titulos_ctx.py)
    title_guide: str = ""                               # tu forma de titular, en reglas (titulos_ctx.py)
    train_keys: list = field(default_factory=list)      # clips analizados a fondo (clave de su análisis guardado)
    train_files: list = field(default_factory=list)     # sus rutas
    train_extra: list = field(default_factory=list)     # títulos de clips que solo enseñaron su nombre
    _vectorizer: object = None
    _corpus: object = None
    _corpus_w: object = None

    # ---------- uso ----------
    def text_similarity(self, texts: list[str]) -> np.ndarray:
        if self._vectorizer is None or self._corpus is None or not texts:
            return np.zeros(len(texts), dtype=np.float32)
        from sklearn.metrics.pairwise import cosine_similarity

        X = self._vectorizer.transform([norm(t) for t in texts])
        sim = cosine_similarity(X, self._corpus)
        w = getattr(self, "_corpus_w", None)
        if w is not None and len(w) == sim.shape[1]:
            sim = sim * (0.5 + 0.5 * w)    # parecerse a lo que haces ahora vale más que a lo antiguo
        k = min(3, sim.shape[1])
        return np.sort(sim, axis=1)[:, -k:].mean(axis=1).astype(np.float32)

    def style_fit(self, feats: list[dict]) -> np.ndarray:
        if not self.feat_mean:
            return np.zeros(len(feats), dtype=np.float32)
        out = np.zeros(len(feats), dtype=np.float32)
        for k in STYLE_FEATS:
            mu, sd = self.feat_mean.get(k, 0), max(1e-3, self.feat_std.get(k, 1))
            v = np.array([f.get(k, 0) for f in feats], dtype=np.float32)
            out += np.exp(-0.5 * ((v - mu) / (sd * 1.5)) ** 2)
        return out / len(STYLE_FEATS)

    # ---------- persistencia ----------
    def save(self) -> Path:
        p = profiles_dir() / f"{self.name}.chispa"
        plain = object.__new__(type(self))       # sin tus cambios a mano: esos viven en su propio archivo
        plain.__dict__.update(overrides.learned_state(self))
        with open(p, "wb") as f:
            pickle.dump(plain, f)
        return p

    @staticmethod
    def load(name: str, raw: bool = False) -> "StyleProfile | None":
        """`raw` = solo lo aprendido, sin los valores que cambiaste a mano."""
        p = profiles_dir() / f"{name}.chispa"
        if not p.exists():
            return None
        with open(p, "rb") as f:
            prof = pickle.load(f)
        prof.name = name      # se guarda siempre en SU archivo (aunque el estilo venga de una copia renombrada)
        if not hasattr(prof, "visual"):
            prof.visual = {}
        if not hasattr(prof, "clip_examples"):
            prof.clip_examples = []
        for attr, empty in (("title_weights", []), ("clip_weights", []), ("evolution", []), ("games", {}),
                            ("main_game", ""), ("edit", {}), ("hooks", {}), ("sfx", {}), ("zoom", {}), ("title_lessons", []),
                            ("title_guide", ""), ("train_keys", []), ("train_files", []), ("train_extra", [])):
            if attr not in prof.__dict__:
                setattr(prof, attr, empty)
        if _relocate_files(prof):      # la carpeta de Chispa cambió de sitio: logo y cierre, en su sitio nuevo
            prof.save()
        v = prof.visual or {}
        if v.get("outro_path") and v.get("outro_fixed", 0) < 2 and Path(v["outro_path"]).exists():
            # perfiles entrenados antes del arreglo: su cierre podía empezar con el final negro de otro clip
            try:
                from .identity import trim_outro_start
                d = trim_outro_start(v["outro_path"])
                if d:
                    v["outro_dur"] = d
                v["outro_fixed"] = 2
                prof.save()
            except Exception:  # noqa: BLE001
                pass
        if not raw:
            overrides.apply(prof, overrides.load(name))
        return prof

    @staticmethod
    def load_shared(name: str) -> "StyleProfile | None":
        """Como `load`, pero se recuerda mientras el archivo (y tus ajustes a mano) no cambien: abrir el editor o
        re-renderizar un clip ya no vuelve a leer el estilo entero. SOLO para leerlo: no lo modifiques."""
        p = profiles_dir() / f"{name}.chispa"
        try:
            st = p.stat()
            ov = json.dumps(overrides.load(name), sort_keys=True, default=str)
        except Exception:  # noqa: BLE001
            return StyleProfile.load(name)
        k = (name, st.st_mtime_ns, st.st_size, ov)
        with _SHARED_LOCK:
            hit = _SHARED.get(name)
            if hit is not None and hit[0] == k:
                return hit[1]
        prof = StyleProfile.load(name)
        if prof is not None:
            try:
                st = p.stat()          # load() puede haberlo vuelto a guardar (rutas movidas)
                k = (name, st.st_mtime_ns, st.st_size, ov)
            except OSError:
                pass
            with _SHARED_LOCK:
                _SHARED[name] = (k, prof)
        return prof

    def for_game(self, game: str) -> "StyleProfile":
        """Cómo editas ese juego; si no aprendiste ninguno parecido, tu estilo principal."""
        return self.games.get(game) or self.games.get(self.main_game) or self

    def examples(self, settings, limit: int = 600) -> list[tuple[str, str]]:
        """Ejemplos (título, transcripción) de tus clips para enseñar a la IA qué recortas.
        Perfiles antiguos: se recuperan de la caché de transcripciones del entrenamiento, sin volver a entrenar."""
        if self.clip_examples or not self.source_folder or not Path(self.source_folder).exists():
            return self.clip_examples
        import json

        from .config import cache_dir
        from .media import file_key

        files = [p for p in Path(self.source_folder).rglob("*") if p.suffix.lower() in VIDEO_EXTS]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        out = []
        for p in files:
            c = cache_dir() / f"{file_key(str(p))}.{settings.whisper_model}.{settings.language}.json"
            if not c.exists():
                continue
            try:
                text = " ".join(s["text"] for s in json.loads(c.read_text(encoding="utf-8")))
            except Exception:
                continue
            if len(text.split()) >= 6:
                out.append((_clean_title(p.stem), text))
            if len(out) >= limit:
                break
        if out:
            self.clip_examples = out
            self.save()
        return out

    @staticmethod
    def list_names() -> list[str]:
        return sorted(p.stem for p in profiles_dir().glob("*.chispa"))

    @staticmethod
    def for_format(chosen: "StyleProfile | None" = None) -> "StyleProfile | None":
        """El estilo del que sale «Mi formato»: el elegido o, si no hay ninguno elegido, el entrenado más
        reciente que haya aprendido tu lienzo. Pedir «Mi formato» nunca debe acabar en otro formato."""
        if chosen is not None and chosen.visual:
            return chosen
        for p in sorted(profiles_dir().glob("*.chispa"), key=lambda p: p.stat().st_mtime, reverse=True):
            prof = StyleProfile.load(p.stem)
            if prof is not None and (prof.visual or {}).get("canvas"):
                return prof
        return None

    @staticmethod
    def _files(name: str, folder: Path) -> list[Path]:
        mine = (f"{name}.chispa", f"{name}_cierre.mp4", f"{name}_logo.png", f"{name}.ajustes.json",
                f"{name}.narrador.json")
        return [p for p in folder.iterdir() if p.is_file() and
                (p.name in mine or (p.name.startswith(f"{name}__") and p.name.endswith(("_cierre.mp4", "_logo.png"))))]

    @staticmethod
    def backup(name: str) -> Path | None:
        """Copia el estilo (con su logo y su cierre) a datos\\copias, para no tener que volver a entrenar."""
        files = StyleProfile._files(name, profiles_dir())
        if not files:
            return None
        dest = profiles_dir().parent / "copias" / f"{name} {time.strftime('%Y-%m-%d %H.%M.%S')}"
        dest.mkdir(parents=True, exist_ok=True)
        for p in files:
            shutil.copy2(p, dest / p.name)
        return dest

    @staticmethod
    def restore(folder: str) -> str:
        """Recupera un estilo desde una carpeta de copias. Devuelve su nombre."""
        found = list(Path(folder).glob("*.chispa"))
        if len(found) != 1:
            raise ValueError("Elige una de las carpetas de copia (tiene dentro un archivo .chispa).")
        name = found[0].stem
        StyleProfile.backup(name)      # lo que hubiera con ese nombre no se pierde
        for p in StyleProfile._files(name, Path(folder)):
            shutil.copy2(p, profiles_dir() / p.name)
        return name

    @staticmethod
    def exists(name: str) -> bool:
        return (profiles_dir() / f"{name}.chispa").exists()

    @staticmethod
    def delete(name: str) -> None:
        """Borra el perfil y su tarjeta de cierre aprendida (los demás estilos no se tocan)."""
        StyleProfile.backup(name)
        for p in StyleProfile._files(name, profiles_dir()):
            p.unlink()

    def summary(self) -> str:
        lay = {"split": "facecam arriba + juego abajo", "cara": "centrado en tu cara",
               "desenfoque": "vídeo con fondo desenfocado", "auto": "variado"}.get(self.layout_guess, self.layout_guess)
        lines = [
            f"📚 {self.n_clips} clips analizados",
            f"⏱️ Duración típica: {self.dur_mean:.0f}s (±{self.dur_std:.0f}s)",
            f"📱 Verticales: {self.vertical_ratio:.0%}  ·  Formato: {lay}",
            f"🗣️ Ritmo de habla: {self.feat_mean.get('wps', 0):.1f} palabras/seg",
            f"🎬 Cortes de escena: {self.feat_mean.get('scene_rate', 0):.1f} por minuto",
            f"🔠 Títulos en MAYÚSCULAS: {self.title_upper_ratio:.0%}  ·  con emojis: {self.title_emoji_ratio:.0%}",
        ]
        if self.top_terms:
            lines.append("🔑 Temas frecuentes: " + ", ".join(self.top_terms[:12]))
        v = self.visual or {}
        if v.get("sub_y"):
            lines.append(f"💬 Subtítulos: {'una palabra cada vez' if v.get('one_word') else 'por frases'}, "
                         f"al {v['sub_y']:.0%} de la altura, colores {' '.join(v.get('sub_colors', []))}")
        if v.get("title_overlay"):
            lines.append(f"🏷️ Pones el título al inicio (al {v.get('title_y', 0.27):.0%} de la altura)")
        if v.get("canvas"):
            cw, ch = v["canvas"]
            shape = "4:5" if abs(cw / ch - 0.8) < 0.03 else "9:16" if abs(cw / ch - 0.5625) < 0.03 else f"{cw}:{ch}"
            lines.append(f"📐 Tu formato: {cw}x{ch} ({shape})" + (" · con tu logo" if v.get("watermark") else ""))
        if v.get("layout_over"):
            lines.append("✏️ Encuadre que tú elegiste: " + dict(overrides.LAYOUT_CHOICES).get(v["layout_over"], ""))
        if v.get("out_size"):
            lines.append(f"✏️ Resolución que tú elegiste: {v['out_size'][0]}x{v['out_size'][1]}")
        from .cortes import describe_edit
        from .ganchos import describe_hooks
        lines += describe_edit(getattr(self, "edit", None) or {})
        lines += describe_hooks(getattr(self, "hooks", None) or {})
        from .sonidos import describe as describe_sfx
        lines += describe_sfx(getattr(self, "sfx", None) or {})
        from .zooms import describe as describe_zoom
        lines += describe_zoom(getattr(self, "zoom", None) or {})
        if self.games:
            lines.append("🎮 Cada juego a tu manera:")
            for game, g in self.games.items():
                cv = (g.visual or {}).get("canvas")
                shape = _shape(tuple(cv)) if cv else "9:16"
                lay_g = {"split": "cámara arriba + juego abajo", "cara": "centrado en tu cara"}.get(g.layout_guess)
                ge = getattr(g, "edit", None) or {}
                gh = getattr(g, "hooks", None) or {}
                lines.append(f"• {game}: {g.n_clips} clips · {g.dur_mean:.0f}s · {shape}"
                             + (f" · {lay_g}" if lay_g and shape == "9:16" else "")
                             + (f" · cortas el {ge['share']:.0%}" if ge else "")
                             + (f" · gancho en el {gh['share']:.0%}" if gh else ""))
        lines += describe(self.evolution)
        return "\n".join(lines)


_SHARED: dict = {}
_SHARED_LOCK = __import__("threading").Lock()


def _relocate_files(prof: "StyleProfile") -> bool:
    """Arregla las rutas guardadas del logo y del cierre (también las de cada juego) si ya no existen."""
    from .config import profile_file

    changed = False
    for p in [prof, *(getattr(prof, "games", None) or {}).values()]:
        v = getattr(p, "visual", None) or {}
        if v.get("outro_path"):
            new = profile_file(v["outro_path"])
            if new != v["outro_path"]:
                v["outro_path"], changed = new, True
        wm = v.get("watermark")
        if isinstance(wm, dict) and wm.get("path"):
            new = profile_file(wm["path"])
            if new != wm["path"]:
                wm["path"], changed = new, True
    return changed


def _clean_title(stem: str) -> str:
    t = re.sub(r"[_\-]+", " ", stem)
    t = re.sub(r"\b(final|v\d+|export|render|clip\d*|\d{6,})\b", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip()


def top_folder(p: Path, root) -> str:
    """Subcarpeta de primer nivel de `root` donde está el clip («(sueltos)» si está en la raíz)."""
    rel = p.parent.relative_to(root)
    return rel.parts[0] if rel.parts else "(sueltos)"


def rel_folder(p: Path, root) -> str:
    """Carpeta (ruta relativa a `root`, con «/») donde está el clip; «(sueltos)» si está justo en la raíz."""
    rel = p.parent.relative_to(root)
    return "/".join(rel.parts) if rel.parts else "(sueltos)"


def _filas_dir() -> Path:
    from .config import cache_dir
    d = cache_dir() / "filas_estilo"
    d.mkdir(parents=True, exist_ok=True)
    return d


def clave_fila(p: Path, settings=None) -> str:
    """Clave del análisis de un clip: no depende de la carpeta (si lo mueves se sigue reconociendo)."""
    import hashlib
    st = p.stat()
    extra = f"{settings.whisper_model}|{settings.language}" if settings is not None else ""
    return hashlib.sha1(f"{p.name.lower()}|{st.st_size}|{int(st.st_mtime)}|{extra}".encode()).hexdigest()[:20]


_ULTIMO_SETTINGS: dict = {}


def fila_guardada(p: Path, settings=None) -> dict | None:
    """El análisis guardado de un clip (de un entrenamiento anterior), o None."""
    settings = settings or _ULTIMO_SETTINGS.get("s")
    if settings is None:
        try:
            from .config import Settings
            settings = Settings.load()
        except Exception:  # noqa: BLE001
            return None
    try:
        f = _filas_dir() / f"{clave_fila(p, settings)}.pkl"
        if not f.exists():
            return None
        with open(f, "rb") as h:
            r = pickle.load(h)
        r["path"] = p
        return r
    except Exception:  # noqa: BLE001
        return None


def fila_por_clave(clave: str) -> dict | None:
    try:
        with open(_filas_dir() / f"{clave}.pkl", "rb") as h:
            return pickle.load(h)
    except Exception:  # noqa: BLE001
        return None


def _guardar_fila(r: dict) -> None:
    if not r.get("clave"):
        return
    try:
        tmp = _filas_dir() / f"{r['clave']}.tmp"
        with open(tmp, "wb") as h:
            pickle.dump(r, h)
        tmp.replace(_filas_dir() / f"{r['clave']}.pkl")
    except Exception:  # noqa: BLE001
        pass


def _elegir_archivos(folder: str, only_dirs) -> list[Path]:
    all_files = [p for p in Path(folder).rglob("*") if p.suffix.lower() in VIDEO_EXTS and p.is_file()]
    if only_dirs is not None:
        keep = set(only_dirs)
        all_files = [p for p in all_files if rel_folder(p, folder) in keep]
    return all_files


def _analizar(files: list[Path], folder: str, settings, progress, log, cancel, p0: float = 0.0,
              p1: float = 0.8) -> list[dict]:
    """El análisis a fondo de cada clip. Lo de cada clip se guarda: si ya se analizó en otro entrenamiento (aunque lo
    hayas movido de carpeta), se reutiliza al instante."""
    from concurrent.futures import ThreadPoolExecutor

    from .cortes import clip_edit, scan_cuts, silences_of
    from .ganchos import hook_row
    from .identity import analyze_clip
    from .media import extract_audio, perf, probe
    from .signals import action_track, audio_energy, visual_track
    from .transcribe import all_words, transcribe

    import os

    _ULTIMO_SETTINGS["s"] = settings
    rows: list[dict] = []
    reused = 0
    # En cadena: mientras la tarjeta gráfica transcribe un clip, los siguientes ya se están mirando (tus cortes,
    # fotograma a fotograma; tu aspecto y tu cara). Cada clip da exactamente lo mismo que uno por uno, pero varios
    # a la vez: el entrenamiento va bastante más rápido.
    ncpu = os.cpu_count() or 8
    n_scan = max(1, min(4, ncpu // 6))
    n_look = max(2, min(4, ncpu // 8))
    ahead = n_scan + 2                        # cuántos clips por delante se adelantan
    scan_pool = ThreadPoolExecutor(max_workers=n_scan, thread_name_prefix="cortes")
    look_pool = ThreadPoolExecutor(max_workers=n_look, thread_name_prefix="imagen")   # tu aspecto y tu cara
    batch = perf("whisper_batch") if settings.use_gpu else 0
    futs: dict[int, tuple] = {}

    def lanzar(j: int) -> None:
        """Empieza a mirar el clip j (si no estaba ya analizado de otra vez)."""
        if j >= len(files) or j in futs:
            return
        g = files[j]
        try:
            if fila_guardada(g, settings) is not None:
                futs[j] = ("hecho",)
                return
            inf = probe(str(g))
        except Exception as e:  # noqa: BLE001
            futs[j] = ("error", e)
            return
        if inf.duration <= 0 or inf.duration > 600:
            futs[j] = ("saltar",)
            return
        futs[j] = ("ok", inf, scan_pool.submit(scan_cuts, str(g)), look_pool.submit(analyze_clip, str(g)),
                   look_pool.submit(visual_track, str(g), inf.duration, step=4.0, method="seek"))

    def cerrar_pools() -> None:
        scan_pool.shutdown(wait=False, cancel_futures=True)
        look_pool.shutdown(wait=False, cancel_futures=True)

    for n, f in enumerate(files):
        if cancel is not None and cancel.is_set():
            cerrar_pools()
            raise RuntimeError("Entrenamiento cancelado")
        progress(p0 + (p1 - p0) * n / len(files), f"Analizando {n + 1}/{len(files)}: {f.name}")
        try:
            key = clave_fila(f, settings)
            old = fila_guardada(f, settings)
            if old is not None:
                futs.pop(n, None)
                old.update(path=f, folder=top_folder(f, folder), game=OTHER, clave=key)
                rows.append(old); reused += 1
                continue
            for j in range(n, n + ahead + 1):
                lanzar(j)
            fu = futs.pop(n, None) or ("saltar",)
            if fu[0] == "error":
                raise fu[1]
            if fu[0] != "ok":
                continue
            _, info, scan, looking, seeing = fu
            ident = None
            wav = extract_audio(str(f))
            segs = transcribe(str(f), wav, info.duration, settings.whisper_model, settings.language,
                              settings.use_gpu, log=lambda *_: None, batch_size=batch)
            try:     # volumen y acción del clip: para saber cómo es el momento que pones de gancho
                energy, hop = audio_energy(wav)
                action = action_track(wav, hop)
            except Exception:  # noqa: BLE001
                energy, action, hop = np.zeros(0), np.zeros(0), 0.5
            try:     # la huella de cada voz del clip, para encontrar tu narrador (con el audio que ya está sacado)
                from . import narrador
                narrador.voz_de_clip(str(f), settings, wav=wav)
            except Exception:  # noqa: BLE001
                pass
            Path(wav).unlink(missing_ok=True)   # no llenamos el disco con el audio de miles de clips
            vis = seeing.result()
            try:
                ident = looking.result()
            except Exception as e:  # noqa: BLE001
                log(f"⚠️ identidad {f.name}: {e}")
            text = " ".join(s.text for s in segs)
            words = sum(len(s.words) for s in segs)
            d = max(1.0, info.duration)
            fc = vis.face_cx
            face = None
            if len(fc) and np.any(~np.isnan(fc)):
                face = (float(np.nanmean(vis.face_cy)), float(np.nanmean(vis.face_w)))
            edit, gancho, sil = None, None, None
            try:
                sc = scan.result(timeout=900)
                ws = all_words(segs)
                edit = clip_edit(sc["cuts"], info.duration, ws)
                gancho = hook_row(sc.get("hook"), ws, energy, action, hop, info.duration)
                sil = silences_of(sc["cuts"], info.duration, ws, action, hop)
            except Exception as e:  # noqa: BLE001
                log(f"⚠️ cortes {f.name}: {e}")
            row = {
                "path": f, "date": f.stat().st_mtime, "folder": top_folder(f, folder), "dur": info.duration,
                "vertical": 1.0 if info.is_vertical else 0.0, "size": (info.width, info.height), "ident": ident,
                "title": _clean_title(f.stem), "text": text, "hook": segs[0].text if segs else "", "face": face,
                "game": OTHER, "wps": words / d, "cuts": float((vis.scene_diff > 0.35).sum() * 60 / d), "edit": edit,
                "gancho": gancho, "clave": key, "sil": sil,
                "feats": {
                    "wps": words / d,
                    "scene_rate": float((vis.scene_diff > 0.35).sum() * 60 / d),
                    "kw_density": keyword_score(text) * 60 / d,
                    "punct_density": punctuation_score(text) * 60 / d,
                    "face_ratio": float(np.mean(~np.isnan(fc))) if len(fc) else 0.0,
                },
            }
            _guardar_fila(row)
            rows.append(row)
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ {f.name}: {e}")
    cerrar_pools()
    if reused:
        log(f"⚡ {reused} clips ya estaban analizados de antes: no los repito.")
    return rows


def _aprender_titulos_seguro(prof: "StyleProfile", settings, progress, log, cancel, p0: float = 0.96) -> None:
    """Entender tus títulos por contexto (si la IA está): nunca estropea el resto del entrenamiento."""
    if not (settings.use_llm and llm.is_available()):
        log("ℹ️ Sin la IA no puedo entender por qué pones cada título (se puede hacer luego con «📝 Aprender títulos»).")
        return
    from . import titulos_ctx
    from .transcribe import _MODEL_CACHE
    _MODEL_CACHE.clear()      # Whisper ya terminó: la memoria de la gráfica es para la IA
    try:
        titulos_ctx.aprender_titulos(prof, settings, lambda x, m: progress(p0 + (0.995 - p0) * x, m), log, cancel)
    except Exception as e:  # noqa: BLE001
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Entrenamiento cancelado") from e
        log(f"⚠️ No pude entender tus títulos ({e}). El resto del estilo sí quedó aprendido.")


def _sil_de_clip(path: Path, settings) -> dict | None:
    """Los silencios que dejaste en un clip ya analizado (con su transcripción guardada): solo se escucha el audio."""
    from .config import cache_dir
    from .cortes import SIL_VERSION, scan_cuts, silences_of
    from .media import extract_audio, file_key, probe
    from .signals import action_track
    from .transcribe import all_words, transcribe

    if not path.exists():
        return None
    key = file_key(str(path))
    cp = cache_dir() / f"{key}.sil{SIL_VERSION}.json"
    if cp.exists():
        try:
            return json.loads(cp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    if not (cache_dir() / f"{key}.{settings.whisper_model}.{settings.language}.json").exists():
        return None            # sin su transcripción guardada no se repite el análisis entero
    info = probe(str(path))
    wav = extract_audio(str(path))
    try:
        segs = transcribe(str(path), wav, info.duration, settings.whisper_model, settings.language, settings.use_gpu,
                          log=lambda *_: None)
        hop = 0.5
        action = action_track(wav, hop)
    finally:
        Path(wav).unlink(missing_ok=True)
    res = silences_of(scan_cuts(str(path))["cuts"], info.duration, all_words(segs), action, hop)
    if res is not None:
        try:
            cp.write_text(json.dumps(res), encoding="utf-8")
        except OSError:
            pass
    return res


def _silencios(rows: list[dict], settings, progress, log, cancel, p0: float = 0.8, p1: float = 0.9) -> int:
    """Completa en los clips analizados antes los silencios que dejaste (lo único que les faltaba). Se guarda en el
    análisis de cada clip: solo se hace una vez. Devuelve cuántos se completaron."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from .cortes import SIL_VERSION

    falta = [r for r in rows if not (r.get("sil") or {}).get("v") == SIL_VERSION]
    if not falta:
        return 0
    log(f"🔫 Aprendo qué silencios no cortas: escucho {len(falta)} clips (solo esta vez)…")
    hechos = 0
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="silencios") as ex:
        futs = {ex.submit(_sil_de_clip, Path(r["path"]), settings): r for r in falta}
        for n, fu in enumerate(as_completed(futs), 1):
            if cancel is not None and cancel.is_set():
                for f in futs:
                    f.cancel()
                raise RuntimeError("Entrenamiento cancelado")
            if n % 10 == 0 or n == len(falta):
                progress(p0 + (p1 - p0) * n / len(falta), f"Silencios que no cortas {n}/{len(falta)}")
            r = futs[fu]
            try:
                s = fu.result()
            except Exception:  # noqa: BLE001
                s = None
            if s is not None:
                r["sil"] = s
                _guardar_fila(r)
                hechos += 1
    return hechos


def aprender_silencios(name: str, settings, progress, log, cancel=None) -> StyleProfile:
    """Solo lo de los silencios que no cortas, en un estilo ya entrenado: no se toca nada más de lo aprendido."""
    from .cortes import describe_sil, learn_sil

    prof = StyleProfile.load(name, raw=True)
    if prof is None:
        raise RuntimeError(f"No encuentro el estilo «{name}».")
    _ULTIMO_SETTINGS["s"] = settings
    rows = [r for r in (fila_por_clave(k) for k in (prof.train_keys or [])) if r]
    for r in rows:
        r["path"] = Path(r["path"])
    if len(rows) < 5:
        # estilo entrenado con una versión que no guardaba el análisis de cada clip: sus clips son los de su carpeta
        # con los títulos que aprendió (y su transcripción y sus cortes siguen guardados)
        from .config import cache_dir
        from .media import file_key
        titles = {t.strip().lower() for t in (prof.title_examples or [])}
        src = prof.source_folder or ""
        files = _elegir_archivos(src, None) if src and Path(src).exists() else []
        rows = [{"path": f, "date": f.stat().st_mtime, "game": OTHER} for f in files
                if _clean_title(f.stem).strip().lower() in titles
                and (cache_dir() / f"{file_key(str(f))}.{settings.whisper_model}.{settings.language}.json").exists()]
        if len(rows) < 5:
            raise RuntimeError("No encuentro los clips con los que se entrenó este estilo: entrénalo de nuevo.")
        log(f"📂 {len(rows)} clips del estilo encontrados en su carpeta.")
    _silencios(rows, settings, progress, log, cancel, 0.0, 0.95)
    w = recency_weights([r["date"] for r in rows])
    groups: dict[str, list[int]] = {}
    for i, r in enumerate(rows):
        groups.setdefault(r.get("game") or OTHER, []).append(i)
    StyleProfile.backup(name)

    def poner(p, idx):
        if not getattr(p, "edit", None):
            return
        p.edit = dict(p.edit)
        p.edit["sil"] = learn_sil([rows[i].get("sil") for i in idx], [w[i] for i in idx])

    if prof.games:
        for g, sub in prof.games.items():
            poner(sub, groups.get(g, []))
        main = prof.games.get(prof.main_game)
        if main is not None and getattr(prof, "edit", None):
            prof.edit = dict(prof.edit)
            prof.edit["sil"] = (main.edit or {}).get("sil", {})
    else:
        poner(prof, list(range(len(rows))))
    for line in describe_sil((prof.edit or {}).get("sil") or {}):
        log(line.strip())
    prof.save()
    progress(1.0, "Listo")
    return prof


def train_profile(name: str, folder: str, settings, progress: Callable[[float, str], None],
                  log: Callable[[str], None], max_clips: int = 300, cancel=None,
                  only_dirs: list[str] | None = None, prev_rows: list[dict] | None = None,
                  prev_extra: list[dict] | None = None, keep_folder: str = "",
                  extras: bool = True) -> StyleProfile:
    """Entrena con los clips de `folder` y de TODAS sus subcarpetas. `max_clips=0` = todos.
    `only_dirs` = carpetas a usar, a cualquier profundidad (ruta relativa con «/», p. ej. «VOL 4/Arma Reforger»;
    «(sueltos)» = los vídeos sueltos en la raíz). Cada una cuenta solo con los clips que tiene directamente; None = todas.
    Si hay clips de varios juegos, aprende además cómo editas cada uno (prof.games).
    `prev_rows`/`prev_extra` = lo que ya sabía el estilo (para añadirle clips sin volver a analizar los de antes)."""
    all_files = _elegir_archivos(folder, only_dirs) if folder else []
    if not all_files and not prev_rows:
        raise RuntimeError("No encontré vídeos en esa carpeta (ni en las subcarpetas elegidas).")
    # el análisis profundo, de los clips más recientes. En todo, cada clip pesa según su fecha.
    all_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    files = all_files[:max_clips] if max_clips else all_files
    if all_files:
        n_dirs = len({top_folder(p, folder) for p in all_files})
        where = f" en {n_dirs} carpetas" if n_dirs > 1 else ""
        log(f"Encontré {len(all_files)} clips{where}. " + (f"Analizo a fondo TODOS ({len(files)})…" if len(files) == len(all_files)
                                                          else f"Analizo a fondo los {len(files)} más recientes…"))
    rows: list[dict] = list(prev_rows or [])
    rows += _analizar(files, folder, settings, progress, log, cancel)
    if not rows:
        raise RuntimeError("No pude analizar ningún clip.")

    if StyleProfile.exists(name):
        StyleProfile.backup(name)      # el estilo que vas a sustituir se guarda antes
    _silencios(rows, settings, progress, log, cancel)
    _label_games(rows, settings, progress, log, cancel)
    groups: dict[str, list[dict]] = {}
    for r in rows:
        if r["game"] != OTHER:
            groups.setdefault(r["game"], []).append(r)
    groups = {g: v for g, v in sorted(groups.items(), key=lambda kv: -len(kv[1])) if len(v) >= MIN_CLIPS}
    # los títulos de los clips que no se analizaron a fondo también enseñan (solo su nombre)
    analysed = {r["path"] for r in rows}
    extra = [{"title": _clean_title(p.stem), "date": p.stat().st_mtime} for p in all_files if p not in analysed]
    extra += list(prev_extra or [])
    for r in rows:      # el juego que reconoció la IA también se guarda: la próxima vez no hay que volver a mirarlo
        _guardar_fila(r)

    cancel_fn = (lambda: cancel.is_set()) if cancel is not None else None
    if len(groups) >= 2:
        log("🎮 Juegos encontrados: " + ", ".join(f"{g} ({len(v)} clips)" for g, v in groups.items()))
        main = next(iter(groups))      # lo que no se reconozca se edita como tu juego principal
        progress(0.9, f"Aprendiendo tu estilo principal ({main})…")
        prof = _build(name, groups[main], extra, log, cancel, cancel_fn)
        for k, (game, group) in enumerate(groups.items()):
            progress(0.92 + 0.07 * k / len(groups), f"Aprendiendo cómo editas {game}…")
            if game == main:      # ya está aprendido arriba: no repetimos el trabajo
                prof.games[game] = replace(prof, name=f"{name}__{game}", games={})
                continue
            log(f"\n🎮 Cómo editas {game}:")
            prof.games[game] = _build(f"{name}__{game}", group, [], log, cancel, cancel_fn)
        prof.main_game = main
        prof.n_clips = len(rows)
        prof.evolution = stages(rows)
    else:
        if groups:
            log(f"🎮 Todo lo reconocido es {next(iter(groups))}: aprendo un solo estilo.")
        progress(0.9, "Aprendiendo tu estilo…")
        prof = _build(name, rows, extra, log, cancel, cancel_fn)
    for line in describe(prof.evolution):
        log(line)
    prof.source_folder = keep_folder or str(folder)
    prof.train_keys = [r["clave"] for r in rows if r.get("clave")]
    prof.train_files = [str(r["path"]) for r in rows]
    prof.train_extra = extra
    prof.save()                                    # lo aprendido ya queda guardado aunque falle lo que sigue
    if extras:
        # tus efectos de sonido y tus zooms: cuáles, cuándo y cómo, al milímetro (sonidos.py, zooms.py)
        _sonidos_zooms_seguro(prof, settings, progress, log, cancel, rows)
        prof.save()
        _aprender_titulos_seguro(prof, settings, progress, log, cancel)
        prof.save()
        _narrador_seguro(prof, settings, progress, log, cancel, [r["path"] for r in rows])
    saved = StyleProfile.backup(name)
    log(f"💾 Copia de seguridad en {saved}")
    progress(1.0, "Perfil listo")
    return prof


ZOOM_MAX_CLIPS = 0        # 0 = TODOS los clips del estilo (se miran fotograma a fotograma: tarda, pero se guarda)


def aprender_sonidos_zooms(prof: "StyleProfile", settings, progress, log, cancel=None, files=None,
                           games_of: dict | None = None, max_zoom: int = ZOOM_MAX_CLIPS, guardar=None) -> dict:
    """Mira y escucha los clips con los que se entrenó el estilo y aprende, al milímetro:
    - tus ZOOMS (cuándo, de qué tipo —de golpe, suave, corte con zoom—, cuánto, cuánto se quedan, hacia dónde y
      después de qué frases o efectos) → prof.zoom (y el de cada juego);
    - tus EFECTOS DE SONIDO (si tienes elegida la carpeta con ellos): cuáles, en qué segundo exacto respecto a lo que
      dices y si van con un zoom → prof.sfx (y el de cada juego).
    No vuelve a entrenar nada más. Todo queda en caché: repetirlo es casi instantáneo."""
    import os
    from concurrent.futures import ThreadPoolExecutor

    from . import sonidos, zooms
    files = [Path(f) for f in (files if files is not None else _archivos_del_estilo(prof)) if Path(f).exists()]
    out_dir = Path(settings.output_dir).resolve() if getattr(settings, "output_dir", "") else None
    if out_dir is not None:      # los clips que hizo Chispa no son tuyos: no enseñan cómo editas
        files = [f for f in files if not _dentro(f, out_dir)]
    if not files:
        raise RuntimeError("No encuentro los clips con los que se entrenó este estilo (¿se movieron de carpeta?).")
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    zfiles = files[:max_zoom] if max_zoom else files
    res = {"zoom_clips": len(zfiles), "sfx_clips": 0}

    # 1) los zooms, fotograma a fotograma (varios clips a la vez)
    pend = [f for f in zfiles if not zooms.ya_analizado(str(f))]
    if pend:
        log(f"🔍 Miro tus zooms fotograma a fotograma en {len(pend)} clips"
            + (f" (los otros {len(zfiles) - len(pend)} ya los había visto)" if len(pend) < len(zfiles) else "") + "…")
    workers = max(1, min(4, (os.cpu_count() or 4) // 3))
    done = [0]

    def one(f):
        if cancel is not None and cancel.is_set():
            return
        try:
            zooms.analizar(str(f), cancel)
        except RuntimeError:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ zooms {f.name}: {e}")
        done[0] += 1
        progress(0.7 * done[0] / max(1, len(pend)), f"Mirando tus zooms {done[0]}/{len(pend)}…")

    from .titulos_ctx import clave_archivo

    def parcial() -> None:
        """Lo visto hasta ahora ya queda aprendido y guardado (con muchos clips tarda horas: si se corta, no se pierde)."""
        vistos = [f for f in zfiles if zooms.ya_analizado(str(f))]
        if guardar is None or not vistos:
            return
        prof.zoom = zooms.learn([str(f) for f in vistos], settings, None, lambda *_: None, None)
        prof.zoom["claves"] = [clave_archivo(f) for f in vistos]
        guardar()

    if pend:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="zoom") as ex:
            for i in range(0, len(pend), 100):
                list(ex.map(one, pend[i:i + 100]))
                if cancel is not None and cancel.is_set():
                    break
                if i + 100 < len(pend):
                    try:
                        parcial()
                    except RuntimeError:
                        raise
                    except Exception as e:  # noqa: BLE001
                        log(f"⚠️ guardado parcial de zooms: {e}")
    if cancel is not None and cancel.is_set():
        try:      # lo que alcanzó a mirar se guarda igualmente
            parcial()
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError("Cancelado")

    # 2) tus efectos de sonido (al milímetro), ya sabiendo dónde hiciste zoom
    lib = getattr(settings, "sound_library", "")
    sig = ""
    if lib and Path(lib).is_dir():
        try:
            prof.sfx = sonidos.learn([str(f) for f in files], lib, settings,
                                     lambda x, t: progress(0.7 + 0.2 * x, t), log, cancel)
            sig = prof.sfx.get("sig", "")
            res["sfx_clips"] = len(files)
        except Exception as e:  # noqa: BLE001
            if cancel is not None and cancel.is_set():
                raise RuntimeError("Cancelado") from e
            log(f"⚠️ No pude aprender tus efectos de sonido ({e}).")
    elif not (prof.sfx or {}).get("sounds"):
        log("ℹ️ Efectos de sonido: elige la carpeta con tus sonidos en «🔊 Mis efectos de sonido» para que también "
            "aprenda cuáles usas y cuándo.")

    def hits(clip: str) -> list[float]:
        if not sig:
            return []
        try:
            from .config import cache_dir
            from .media import file_key
            cp = cache_dir() / f"{file_key(clip)}.sfx{sig}.json"
            return [float(h["t"]) for h in json.loads(cp.read_text(encoding="utf-8")).get("hits", [])] \
                if cp.exists() else []
        except Exception:  # noqa: BLE001
            return []

    # 3) tus zooms: cuándo y cómo (con lo que dices y tus sonidos)
    prof.zoom = zooms.learn([str(f) for f in zfiles], settings, lambda x, t: progress(0.9 + 0.05 * x, t), log,
                            cancel, sfx_hits=hits)
    prof.zoom["claves"] = [clave_archivo(f) for f in zfiles]            # de qué clips lo aprendió (para saber qué falta)
    if res["sfx_clips"]:
        prof.sfx["claves"] = [clave_archivo(f) for f in files]
    # 4) lo mismo para cada juego (de sus propios clips)
    if prof.games:
        games_of = games_of or _juegos_de(files, settings, list(prof.games))
        for g, gp in prof.games.items():
            mine = [str(f) for f in zfiles if games_of.get(str(f)) == g]
            if len(mine) >= 3:
                gp.zoom = zooms.learn(mine, settings, None, lambda *_: None, cancel, sfx_hits=hits)
            else:
                gp.zoom = prof.zoom
            if prof.sfx:
                gs = [str(f) for f in files if games_of.get(str(f)) == g]
                if sig and len(gs) >= 3:
                    try:
                        gp.sfx = sonidos.learn(gs, lib, settings, None, lambda *_: None, cancel)
                    except Exception:  # noqa: BLE001
                        gp.sfx = prof.sfx
                else:
                    gp.sfx = prof.sfx
    progress(1.0, "Sonidos y zooms aprendidos")
    return res


def _archivos_del_estilo(prof) -> list[Path]:
    from .titulos_ctx import archivos_del_estilo
    return archivos_del_estilo(prof)


def _dentro(f: Path, d: Path) -> bool:
    try:
        return f.resolve().is_relative_to(d)
    except Exception:  # noqa: BLE001
        return False


def _juegos_de(files: list[Path], settings, games: list[str]) -> dict:
    """A qué juego es cada clip: lo que se guardó al entrenar o, si no, por el nombre de su carpeta o título."""
    out = {}
    for f in files:
        r = fila_guardada(f, settings)
        g = (r or {}).get("game") or (r or {}).get("game_ia")
        if g not in games:
            g = name_hint(f.parent.name, games) or name_hint(_clean_title(f.stem), games)
        if g:
            out[str(f)] = g
    return out


def _sonidos_zooms_seguro(prof, settings, progress, log, cancel, rows) -> None:
    """Al entrenar: tus sonidos y tus zooms (si falla, el resto del estilo queda igual de bien)."""
    try:
        games_of = {str(r["path"]): r.get("game") for r in rows if r.get("game")}
        log("\n🎬 Aprendiendo tus efectos de sonido y tus zooms (al milímetro)…")
        aprender_sonidos_zooms(prof, settings, lambda x, t: progress(0.99, t), log, cancel,
                               files=[r["path"] for r in rows], games_of=games_of)
    except Exception as e:  # noqa: BLE001
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Entrenamiento cancelado") from e
        log(f"⚠️ No pude aprender tus sonidos y zooms ({e}). El resto de tu estilo sí quedó aprendido; puedes "
            "repetirlo con el botón «🎬 Aprender sonidos y zooms».")


def _narrador_seguro(prof, settings, progress, log, cancel, files) -> None:
    """Al entrenar: tu narrador (la otra voz de tus clips). Si falla, el resto del estilo queda igual de bien."""
    from . import narrador
    try:
        log("\n🎙️ Buscando tu narrador (otra voz en tus clips)…")
        res = narrador.aprender(files, settings, lambda x, t: progress(0.995, t), log, cancel)
        narrador.guardar(prof.name, res or {})
    except Exception as e:  # noqa: BLE001
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Entrenamiento cancelado") from e
        log(f"⚠️ No pude buscar tu narrador ({e}). Se puede repetir con «🎙️ Aprender mi narrador».")


def _label_games(rows: list[dict], settings, progress, log, cancel) -> None:
    """Pone a cada clip su juego: por el nombre de su carpeta o título, o mirándolo con la IA."""
    games = list(settings.games or DEFAULT_GAMES)
    pending = []
    for r in rows:
        hint = name_hint(r["folder"], games) or name_hint(r["title"], games)
        if hint:
            r["game"] = hint
        elif r.get("game_ia") in (*games, OTHER):      # ya lo miró la IA otra vez (también «no reconocido»)
            r["game"] = r["game_ia"]
        else:
            pending.append(r)
    if not pending:
        return
    if not (settings.use_llm and llm.is_available()):
        log("ℹ️ Sin la IA descargada solo reconozco juegos por el nombre de carpetas y archivos.")
        return
    from .transcribe import _MODEL_CACHE
    _MODEL_CACHE.clear()      # Whisper ya terminó: la memoria de la gráfica es para la IA
    log(f"🎮 La IA mira {len(pending)} clips para saber a qué juego jugabas (solo la primera vez)…")
    for n, r in enumerate(pending):
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Entrenamiento cancelado")
        progress(0.8 + 0.1 * n / len(pending), f"Reconociendo el juego {n + 1}/{len(pending)}: {r['path'].name}")
        try:
            r["game"] = clip_game(llm.LocalLLM.get(log), str(r["path"]), r["dur"], games)
            r["game_ia"] = r["game"]
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ juego {r['path'].name}: {e}")


def _build(name: str, rows: list[dict], extra_titles: list[dict], log, cancel, cancel_fn) -> StyleProfile:
    """Un estilo a partir de un grupo de clips ya analizados (todos, o los de un juego)."""
    from sklearn.feature_extraction.text import TfidfVectorizer

    from .identity import learn_canvas_and_logo, summarize

    everything = rows + extra_titles
    all_w = recency_weights([r["date"] for r in everything]).tolist()
    w = np.asarray(all_w[:len(rows)], dtype=np.float64)
    order = sorted(range(len(rows)), key=lambda i: -rows[i]["date"])
    recent = [rows[i] for i in order[:current_count(w)]]    # tu etapa actual

    prof = StyleProfile(name=name, n_clips=len(rows))
    prof.dur_mean, prof.dur_std = wmean_std([r["dur"] for r in rows], w)
    prof.vertical_ratio = float(np.average([r["vertical"] for r in rows], weights=w))
    for k in STYLE_FEATS:
        mu, sd = wmean_std([r["feats"][k] for r in rows], w)
        prof.feat_mean[k], prof.feat_std[k] = mu, sd + 1e-3
    now_faces = [r["face"] for r in recent if r["face"]]
    if now_faces:
        fy, fw = float(np.median([f[0] for f in now_faces])), float(np.median([f[1] for f in now_faces]))
        prof.layout_guess = "split" if fy < 0.4 and fw < 0.35 else "cara" if fw >= 0.2 else "desenfoque"
    texts = [norm(r["text"]) for r in rows]
    ok = [i for i, t in enumerate(texts) if len(t.split()) >= 3]
    if len(ok) >= 2:
        vec = TfidfVectorizer(ngram_range=(1, 2), min_df=1, max_features=20000, sublinear_tf=True)
        prof._corpus = vec.fit_transform([texts[i] for i in ok])
        prof._vectorizer = vec
        prof._corpus_w = np.array([w[i] for i in ok], dtype=np.float32)
        weights = np.asarray(prof._corpus.T @ prof._corpus_w).ravel() / float(prof._corpus_w.sum())
        terms = vec.get_feature_names_out()
        stop = set("de la que el en y a los se no me lo es un una por con para mi te le su al del las yo ya pero como si eso esto este muy ahi asi bueno vale va tu o".split())
        prof.top_terms = [terms[i] for i in weights.argsort()[::-1] if terms[i] not in stop and len(terms[i]) > 2][:25]
    pairs = [(r["title"], x) for r, x in zip(everything, all_w) if len(r["title"]) > 3]
    prof.title_examples = [t for t, _ in pairs]          # todos, pero al imitarlos salen más los recientes
    prof.title_weights = [x for _, x in pairs]
    if pairs:
        letters = [(t, x) for t, x in pairs if re.search(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]", t)]
        if letters:
            prof.title_upper_ratio = float(np.average(
                [sum(c.isupper() for c in t) / max(1, sum(c.isalpha() for c in t)) > 0.6 for t, _ in letters],
                weights=[x for _, x in letters]))
        prof.title_emoji_ratio = float(np.average([bool(EMOJI_RE.search(t)) for t, _ in pairs], weights=prof.title_weights))
        prof.title_avg_words = float(np.average([len(t.split()) for t, _ in pairs], weights=prof.title_weights))
    prof.hook_examples = [r["hook"] for r in rows if r["hook"]]
    from .cortes import describe_edit, learn_edit, learn_sil
    prof.edit = learn_edit([r.get("edit") for r in rows], w)
    if prof.edit:
        prof.edit["sil"] = learn_sil([r.get("sil") for r in rows], w)
    for line in describe_edit(prof.edit):
        log(line)
    from .ganchos import describe_hooks, learn_hooks
    prof.hooks = learn_hooks([r.get("gancho") for r in rows], [r["title"] for r in rows], w)
    for line in describe_hooks(prof.hooks):
        log(line)
    with_text = [(r, x) for r, x in zip(rows, w) if len(r["text"].split()) >= 6]
    prof.clip_examples = [(r["title"], r["text"]) for r, _ in with_text]
    prof.clip_weights = [float(x) for _, x in with_text]
    prof.evolution = stages(rows)
    # el aspecto (subtítulos, formato, logo) es el de AHORA, no una mezcla con tus primeros vídeos
    now = [r["ident"] for r in recent if r["ident"]]
    every = [r["ident"] for r in rows if r["ident"]]
    prof.visual = (summarize(now) if now else {}) or (summarize(every) if every else {})
    if prof.visual:
        log(f"🎨 Subtítulos detectados: {'una palabra' if prof.visual.get('one_word') else 'frases'}, "
            f"colores {', '.join(prof.visual.get('sub_colors', []))}")
    now_files = [str(r["path"]) for r in recent if Path(r["path"]).exists()]
    try:
        cl = learn_canvas_and_logo(now_files, name, log, cancel=cancel_fn,
                                   skip_top=0.32 if prof.layout_guess == "split" else 0.0)
        prof.visual.update(cl)
        if cl.get("canvas"):
            log(f"📐 Tu formato: {cl['canvas'][0]}x{cl['canvas'][1]}")
    except Exception as e:  # noqa: BLE001
        log(f"⚠️ No pude aprender tu formato/logo ({e}).")
    return prof


def add_to_profile(name: str, folder: str, settings, progress: Callable[[float, str], None],
                   log: Callable[[str], None], cancel=None, only_dirs: list[str] | None = None) -> tuple[StyleProfile, int]:
    """Añade a un estilo ya entrenado los clips NUEVOS de `folder` (los que ya conoce se saltan). Devuelve
    (estilo, cuántos clips nuevos aprendió).
    - Estilos con el análisis de cada clip guardado: se vuelve a calcular todo con los de antes + los nuevos, pero
      solo se analizan los nuevos (el resultado es igual que entrenar todo junto).
    - Estilos antiguos (sin ese análisis): se analizan solo los nuevos y se suman a lo aprendido."""
    prof = StyleProfile.load(name, raw=True)
    if prof is None:
        raise RuntimeError(f"No encuentro el estilo «{name}».")
    files = _elegir_archivos(folder, only_dirs)
    if not files:
        raise RuntimeError("No encontré vídeos en esa carpeta (ni en las subcarpetas elegidas).")
    keys = set(prof.train_keys or [])
    titles = {t.strip().lower() for t in (prof.title_examples or [])}
    _ULTIMO_SETTINGS["s"] = settings
    new = []
    for p in files:
        try:
            if clave_fila(p, settings) in keys:
                continue
        except OSError:
            continue
        if not keys and _clean_title(p.stem).strip().lower() in titles:
            continue      # estilo antiguo: ese clip ya estaba (mismo título)
        new.append(p)
    if not new:
        raise RuntimeError("Todos esos clips ya están en el estilo: no hay nada nuevo que aprender.")
    new.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    log(f"➕ {len(new)} clips nuevos para «{name}» (de {len(files)} en la carpeta; los demás ya los conocía).")
    prev = [fila_por_clave(k) for k in (prof.train_keys or [])]
    if prof.train_keys and all(prev):
        # todo lo de antes está guardado: entrenamiento completo, analizando solo lo nuevo
        for r in prev:
            r["path"] = Path(r["path"]); r["game"] = OTHER
        out = _train_with(name, new, folder, settings, progress, log, cancel, prev, prof.train_extra,
                          prof.source_folder)
        _heredar(out, prof)      # títulos, sonidos y zooms ya aprendidos se quedan; lo nuevo queda «por aprender»
        out.save()
        log("ℹ️ Los clips nuevos quedan pendientes de aprender títulos, sonidos y zooms: usa los botones del estilo "
            "(solo miran lo que falta).")
        return out, len(new)
    # estilo antiguo: se analiza lo nuevo y se suma a lo aprendido
    rows = _analizar(new, folder, settings, progress, log, cancel, 0.0, 0.85)
    if not rows:
        raise RuntimeError("No pude analizar ninguno de los clips nuevos.")
    StyleProfile.backup(name)
    _label_games(rows, settings, lambda x, m: progress(0.85 + 0.05 * (x - 0.8) / 0.1, m), log, cancel)
    for r in rows:
        _guardar_fila(r)
    progress(0.9, "Sumando lo nuevo a tu estilo…")
    _merge_rows(prof, rows, log)
    if prof.games:
        groups: dict[str, list[dict]] = {}
        for r in rows:
            if r["game"] != OTHER:
                groups.setdefault(r["game"], []).append(r)
        cancel_fn = (lambda: cancel.is_set()) if cancel is not None else None
        for g, grp in groups.items():
            if g in prof.games:
                _merge_rows(prof.games[g], grp, lambda *_: None)
            elif len(grp) >= MIN_CLIPS:
                log(f"🎮 Juego nuevo en el estilo: {g} ({len(grp)} clips)")
                prof.games[g] = _build(f"{name}__{g}", grp, [], log, cancel, cancel_fn)
    prof.train_files = list(prof.train_files or []) + [str(r["path"]) for r in rows]
    prof.save()
    log("ℹ️ Los clips nuevos quedan pendientes de aprender títulos, sonidos y zooms: usa los botones del estilo "
        "(solo miran lo que falta).")
    saved = StyleProfile.backup(name)
    log(f"💾 Copia de seguridad en {saved}")
    progress(1.0, "Clips añadidos ✔")
    return prof, len(rows)


def _heredar(out: "StyleProfile", old: "StyleProfile") -> None:
    """Lo que el estilo ya había aprendido de títulos, sonidos y zooms (el reentrenamiento no lo toca)."""
    for attr in ("title_lessons", "title_guide", "sfx", "zoom"):
        setattr(out, attr, getattr(old, attr, None) or ({} if attr in ("sfx", "zoom") else ([] if attr == "title_lessons" else "")))
    for g, sub in (out.games or {}).items():
        o = (old.games or {}).get(g)
        for attr in ("title_lessons", "title_guide", "sfx", "zoom"):
            setattr(sub, attr, getattr(o, attr, None) if o is not None and getattr(o, attr, None) else getattr(out, attr))


def _train_with(name, new_files, folder, settings, progress, log, cancel, prev_rows, prev_extra, keep_folder):
    """train_profile con una lista de archivos ya elegida (los nuevos) + lo que ya sabía."""
    rows = list(prev_rows) + _analizar(new_files, folder, settings, progress, log, cancel)
    return train_profile(name, "", settings, progress, log, max_clips=0, cancel=cancel, only_dirs=None,
                         prev_rows=rows, prev_extra=prev_extra, keep_folder=keep_folder, extras=False)


def _merge_rows(prof: StyleProfile, rows: list[dict], log) -> None:
    """Suma clips nuevos a un estilo antiguo (sin el análisis de sus clips guardado), con su peso por número."""
    n_old, n_new = max(0, prof.n_clips), len(rows)
    tot = max(1, n_old + n_new)
    a, b = n_old / tot, n_new / tot

    def mean(vals):
        return float(np.mean(vals)) if vals else 0.0

    prof.dur_mean = a * prof.dur_mean + b * mean([r["dur"] for r in rows])
    prof.dur_std = a * prof.dur_std + b * float(np.std([r["dur"] for r in rows]))
    prof.vertical_ratio = a * prof.vertical_ratio + b * mean([r["vertical"] for r in rows])
    for k in STYLE_FEATS:
        vals = [r["feats"][k] for r in rows]
        prof.feat_mean[k] = a * prof.feat_mean.get(k, mean(vals)) + b * mean(vals)
        prof.feat_std[k] = a * prof.feat_std.get(k, float(np.std(vals))) + b * (float(np.std(vals)) + 1e-3)
    new_titles = [r["title"] for r in rows if len(r["title"]) > 3]
    w_new = max([1.0, *[float(x) for x in (prof.title_weights or [])]])     # lo nuevo es lo más reciente
    if new_titles:
        n_t = len(prof.title_examples or [])
        a_t = n_t / max(1, n_t + len(new_titles)); b_t = 1 - a_t
        letters = [t for t in new_titles if re.search(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]", t)]
        if letters:
            up = mean([sum(c.isupper() for c in t) / max(1, sum(c.isalpha() for c in t)) > 0.6 for t in letters])
            prof.title_upper_ratio = a_t * prof.title_upper_ratio + b_t * up
        prof.title_emoji_ratio = a_t * prof.title_emoji_ratio + b_t * mean([bool(EMOJI_RE.search(t)) for t in new_titles])
        prof.title_avg_words = a_t * prof.title_avg_words + b_t * mean([len(t.split()) for t in new_titles])
        weights = list(prof.title_weights or [])
        if len(weights) != n_t:
            weights = [1.0] * n_t
        prof.title_examples = list(prof.title_examples or []) + new_titles
        prof.title_weights = weights + [w_new] * len(new_titles)
    prof.hook_examples = list(prof.hook_examples or []) + [r["hook"] for r in rows if r["hook"]]
    with_text = [r for r in rows if len(r["text"].split()) >= 6]
    cw = list(prof.clip_weights or [])
    if len(cw) != len(prof.clip_examples or []):
        cw = [1.0] * len(prof.clip_examples or [])
    prof.clip_examples = list(prof.clip_examples or []) + [(r["title"], r["text"]) for r in with_text]
    prof.clip_weights = cw + [w_new] * len(with_text)
    # lo que se dice en tus clips (para reconocer momentos tuyos), con todo junto
    texts = [norm(x) for _, x in prof.clip_examples]
    ok = [i for i, x in enumerate(texts) if len(x.split()) >= 3]
    if len(ok) >= 2:
        from sklearn.feature_extraction.text import TfidfVectorizer
        vec = TfidfVectorizer(ngram_range=(1, 2), min_df=1, max_features=20000, sublinear_tf=True)
        prof._corpus = vec.fit_transform([texts[i] for i in ok])
        prof._vectorizer = vec
        prof._corpus_w = np.array([prof.clip_weights[i] for i in ok], dtype=np.float32)
        weights = np.asarray(prof._corpus.T @ prof._corpus_w).ravel() / float(prof._corpus_w.sum())
        terms = vec.get_feature_names_out()
        stop = set("de la que el en y a los se no me lo es un una por con para mi te le su al del las yo ya pero como si eso esto este muy ahi asi bueno vale va tu o".split())
        prof.top_terms = [terms[i] for i in weights.argsort()[::-1] if terms[i] not in stop and len(terms[i]) > 2][:25]
    prof.n_clips = n_old + n_new
    log(f"📚 Ahora el estilo conoce {prof.n_clips} clips ({n_new} nuevos).")

"""Clips «en revisión»: se guardan sin renderizar, se ven y se editan, y solo los marcados en verde salen a su carpeta.

Cada tanda es un proyecto en datos\\revision\\<id>\\proyecto.json (sobrevive a cerrar Chispa)."""
from __future__ import annotations

import json
import pickle
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import numpy as np

from .config import Settings, cache_dir, data_dir
from .media import (amf_works, extract_audio, file_key, grab_frames, hw_decode_args, load_wav_mmap, nvenc_works, perf, probe,
                    run_ffmpeg, set_performance)

MARGIN = 40.0          # segundos de material alrededor de cada clip para poder alargarlo en el editor
_LOCK = threading.RLock()


def review_dir() -> Path:
    d = data_dir() / "revision"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def save_project(video: str, out_dir: str, clips: list[dict], log=print) -> None:
    pid = time.strftime("%Y%m%d_%H%M%S") + "_" + file_key(video)[:6]
    n = 2
    while (review_dir() / pid).exists():
        pid = f"{pid.split('-')[0]}-{n}"; n += 1
    folder = review_dir() / pid
    folder.mkdir(parents=True)
    for i, m in enumerate(clips):
        m["id"], m["project"] = f"{pid}/{i}", pid
        try:      # miniatura de la tarjeta: el gancho o el momento más fuerte
            at = sum(m["gancho"]) / 2 if m.get("gancho") else m.get("peak", m["start"] + 1)
            fr = grab_frames(video, [at], width=270)
            if fr:
                (folder / f"{i}.jpg").write_bytes(fr[0])
                m["thumb"] = str(folder / f"{i}.jpg")
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ miniatura: {e}")
    _write(folder / "proyecto.json", {"video": video, "name": Path(video).stem, "out_dir": out_dir,
                                      "created": time.time(), "clips": clips})


def load_projects() -> list[dict]:
    """Las tandas con clips pendientes, la más reciente primero."""
    out = []
    for f in review_dir().glob("*/proyecto.json"):
        try:
            p = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if p.get("clips"):
            out.append(p)
    return sorted(out, key=lambda p: p.get("created", 0), reverse=True)


def pending_count() -> int:
    return sum(len(p["clips"]) for p in load_projects())


def _change(clip_id: str, fn) -> None:
    pid = clip_id.split("/")[0]
    f = review_dir() / pid / "proyecto.json"
    with _LOCK:
        if not f.exists():
            return
        p = json.loads(f.read_text(encoding="utf-8"))
        p["clips"] = [y for y in (fn(c) if c["id"] == clip_id else c for c in p["clips"]) if y is not None]
        if p["clips"]:
            _write(f, p)
        else:
            shutil.rmtree(f.parent, ignore_errors=True)


def update_clip(meta: dict) -> None:
    _change(meta["id"], lambda _c: meta)


def remove_clip(clip_id: str) -> None:
    _change(clip_id, lambda _c: None)


def learn(meta: dict, liked: bool) -> None:
    """Lo que apruebas o descartas en la revisión cuenta como 👍/👎 (lo mismo que en «Mis clips»)."""
    from . import feedback

    try:
        with _LOCK:
            feedback.add_rating(meta, liked)
    except Exception as e:  # noqa: BLE001  nunca estropea el render
        print(f"no pude apuntar tu valoración: {e}")


def set_cover_thumb(meta: dict) -> None:
    """La miniatura de la tarjeta, con la portada que elegiste."""
    cover = meta.get("cover")
    if not cover or not meta.get("id"):
        return
    pid, n = meta["id"].split("/")
    try:
        fr = grab_frames(meta["source"], [cover["t"]], width=270)
        if fr:
            out = review_dir() / pid / f"{n}_portada.jpg"
            out.write_bytes(fr[0])
            meta["thumb"] = str(out)
    except Exception as e:  # noqa: BLE001
        print(f"portada: {e}")


def settings_for(meta: dict, base: Settings) -> Settings:
    """Los ajustes con los que se creó el clip (estilo, subtítulos…), con la velocidad y la GPU de ahora."""
    cfg = {k: v for k, v in (meta.get("cfg") or {}).items()
           if k in base.__dataclass_fields__ and k not in ("perf_mode", "use_gpu", "no_review")}
    return replace(base, **cfg)


def render_selected(metas: list[dict], base: Settings, progress, log, cancel, on_clip=None) -> tuple[int, int]:
    """Renderiza los marcados en verde. Cada uno que sale bien deja de estar pendiente. Devuelve (bien, mal)."""
    from .pipeline import Cancelled, render_from_meta

    set_performance(base.perf_mode, base.use_gpu)
    n = len(metas)
    frac, done, bad = [0.0] * n, [0], [0]
    lock = threading.Lock()

    def report():
        progress(sum(frac) / n, f"Renderizando · {done[0]}/{n} listos")

    def one(i: int, meta: dict):
        if cancel.is_set():
            return

        def prog(x):
            if cancel.is_set():
                raise Cancelled()
            with lock:
                frac[i] = x
                report()

        try:
            m = dict(meta)
            clip_id = m.pop("id", "")
            m.pop("project", None)
            out = render_from_meta(m, settings_for(meta, base), log=lambda *_: None, progress=prog)
        except Cancelled:
            return
        except Exception as e:  # noqa: BLE001  uno que falla no tumba a los demás y sigue pendiente
            log(f"⚠️ No pude renderizar «{meta['title']}»: {str(e)[-300:]}")
            with lock:
                bad[0] += 1; frac[i] = 1.0
                report()
            return
        remove_clip(clip_id)
        from . import historial
        historial.contar(clip_id, "aprobados")
        learn(out, True)          # lo renderizaste: ese momento te gustó
        with lock:
            done[0] += 1; frac[i] = 1.0
            report()
        log(f"✅ «{out['title']}» → {Path(out['file']).parent.name}")
        if on_clip:
            on_clip(out)

    report()
    with ThreadPoolExecutor(max_workers=max(1, perf("render_jobs")), thread_name_prefix="render") as ex:
        list(ex.map(lambda a: one(*a), enumerate(metas)))
    return done[0], bad[0]


# ------------------------------------------------------------------ material para ver y editar sin renderizar
def clean_proxies(days: float = 3.0) -> None:
    for f in [*cache_dir().glob("proxy*_*.mp4"), *cache_dir().glob("proxy*_*.thumbs")]:
        try:
            if time.time() - f.stat().st_mtime > days * 86400:
                f.unlink()
        except OSError:
            pass


class Apartado(Exception):
    """Lo de fondo se paró porque abriste un clip (se repetirá luego)."""


_LOCKS: dict = {}
_LOCKS_LOCK = threading.Lock()


def _lock_for(key) -> threading.Lock:
    with _LOCKS_LOCK:
        if len(_LOCKS) > 500:
            _LOCKS.clear()
        return _LOCKS.setdefault(key, threading.Lock())


# lo que se está haciendo para ti AHORA (abrir un clip): el trabajo de fondo se aparta mientras tanto
_FG = {"n": 0}
_FG_LOCK = threading.Lock()
_BG_STOP = threading.Event()
_BG_KEY: dict = {"k": None}       # el clip que se está preparando de fondo ahora mismo


def foreground_busy() -> bool:
    return _FG["n"] > 0


class primer_plano:
    """Mientras dure (abrir un clip, renderizar lo que guardaste…), lo que se prepara de fondo se aparta."""

    def __enter__(self):
        with _FG_LOCK:
            _FG["n"] += 1
            _BG_STOP.set()
        return self

    def __exit__(self, *exc):
        with _FG_LOCK:
            _FG["n"] -= 1
        return False


def proxy_path(src: str, w0: float, w1: float) -> Path:
    return cache_dir() / f"proxy2_{file_key(src)}_{int(round(w0 * 10))}_{int(round(w1 * 10))}.mp4"


def _touch(p: Path) -> None:
    try:      # en uso: que la limpieza de 3 días no se lo lleve
        if time.time() - p.stat().st_mtime > 3600:
            import os
            os.utime(p, None)
    except OSError:
        pass


def _run_ff(args: list[str], cancel: threading.Event | None) -> None:
    """ffmpeg que se puede parar a mitad (lo de fondo se aparta en cuanto abres un clip)."""
    if cancel is None:
        run_ffmpeg(args, timeout=1800)
        return
    import subprocess

    from .media import _flags, ffmpeg_exe, tie_to_app
    cmd = [ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args]
    pr = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          creationflags=_flags())
    tie_to_app(pr)      # si cierras Chispa, lo que se preparaba de fondo se cierra con ella
    t0 = time.time()
    while pr.poll() is None:
        if cancel.is_set() or time.time() - t0 > 1800:
            pr.kill(); pr.wait()
            raise Apartado()
        time.sleep(0.05)
    err = pr.stderr.read().decode("utf-8", "replace") if pr.stderr else ""
    if pr.returncode != 0:
        raise RuntimeError(f"ffmpeg falló:\n{err[-2000:]}")


def make_proxy(src: str, w0: float, w1: float, cancel: threading.Event | None = None) -> str:
    """Copia pequeña (540p, fotogramas clave muy seguidos) del tramo: así el ratón recorre el video sin tirones.
    No es el render final; solo se usa para ver y editar. Se hace entera en la tarjeta gráfica (decodificar,
    reducir y codificar sin pasar por el procesador): ~3 veces más rápido. Si dos la piden a la vez, se hace una."""
    out = proxy_path(src, w0, w1)
    if out.exists() and out.stat().st_size > 1000:
        _touch(out)
        return str(out)
    with _lock_for(("proxy", out.name)):
        if out.exists() and out.stat().st_size > 1000:
            return str(out)
        tmp = out.with_suffix(f".{threading.get_ident()}.tmp.mp4")
        try:
            fps = probe(src).fps
        except Exception:  # noqa: BLE001
            fps = 30.0
        cap = ["fps=30"] if fps > 31 else []         # para ver y editar sobra con 30 (la mitad de trabajo)
        aud = ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(tmp)]
        cut = ["-ss", f"{w0:.3f}", "-t", f"{w1 - w0:.3f}", "-i", src]
        tries = []
        if nvenc_works() and hw_decode_args():
            tries.append(["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", *cut,
                          "-vf", ",".join([*cap, "scale_cuda=-2:540:format=yuv420p"]),
                          "-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ull", "-cq", "28", "-g", "6", "-bf", "0", *aud])
        enc = ["-c:v", "h264_nvenc", "-preset", "p2", "-cq", "28"] if nvenc_works() \
            else ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", "28", "-qp_p", "28"] if amf_works() \
            else ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "26"]
        plain = [*cut, "-vf", ",".join([*cap, "scale=-2:540"]), *enc, "-pix_fmt", "yuv420p", "-g", "6", "-bf", "0", *aud]
        if hw_decode_args():
            tries.append([*hw_decode_args(), *plain])
        tries.append(plain)
        err = None
        try:
            for args in tries:
                try:
                    _run_ff(args, cancel)
                    if tmp.exists() and tmp.stat().st_size > 1000:
                        break
                except RuntimeError as e:
                    err = e
            else:
                raise err or RuntimeError("no pude preparar el video para editar")
            tmp.replace(out)
        finally:
            tmp.unlink(missing_ok=True)
    return str(out)


def proxy_thumbs(proxy: str) -> list[bytes]:
    """Una miniatura por segundo para la línea de tiempo. Se guardan junto al proxy (al abrir otra vez, al instante);
    se sacan solo de los fotogramas clave (no hace falta decodificar todo)."""
    f = Path(proxy).with_suffix(".thumbs")
    try:
        if f.exists() and f.stat().st_mtime >= Path(proxy).stat().st_mtime - 1:
            with open(f, "rb") as h:
                return pickle.load(h)
    except Exception:  # noqa: BLE001
        pass
    with _lock_for(("thumbs", f.name)):
        try:
            if f.exists() and f.stat().st_mtime >= Path(proxy).stat().st_mtime - 1:
                with open(f, "rb") as h:
                    return pickle.load(h)
        except Exception:  # noqa: BLE001
            pass
        thumbs: list[bytes] = []
        try:
            import av
            import cv2

            with av.open(proxy) as c:
                vs = c.streams.video[0]
                vs.thread_type = "AUTO"
                vs.codec_context.skip_frame = "NONKEY"
                t0 = float(vs.start_time * vs.time_base) if vs.start_time else 0.0
                nxt = 0.0
                for fr in c.decode(vs):
                    t = (fr.time or 0.0) - t0
                    if t + 0.06 < nxt:
                        continue
                    w = max(2, int(round(fr.width * 64 / max(1, fr.height) / 2)) * 2)
                    img = fr.to_ndarray(width=w, height=64, format="bgr24")
                    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 75])
                    if ok:
                        thumbs.append(buf.tobytes())
                    nxt = max(nxt + 1.0, float(int(t + 0.06)) + 1.0)
            if not thumbs:
                raise RuntimeError("sin miniaturas")
        except Exception:  # noqa: BLE001
            with tempfile.TemporaryDirectory(prefix="chispa_th_") as tmp:
                run_ffmpeg(["-i", proxy, "-vf", "fps=1,scale=-2:64", "-q:v", "6", str(Path(tmp, "%05d.jpg"))],
                           timeout=300)
                thumbs = [x.read_bytes() for x in sorted(Path(tmp).glob("*.jpg"))]
        try:
            tmpf = f.with_suffix(f".{threading.get_ident()}.tmp")
            with open(tmpf, "wb") as h:
                pickle.dump(thumbs, h)
            tmpf.replace(f)
        except Exception:  # noqa: BLE001
            pass
    return thumbs


def edit_window(meta: dict, duration: float) -> tuple[float, float]:
    """El tramo del directo que se puede ver en el editor: el clip y MARGIN segundos alrededor (en décimas exactas,
    para que la copia ligera se pueda reutilizar al volver a abrir el clip aunque lo hayas recortado)."""
    import math

    keep = meta.get("keep") or [[meta["start"], meta["end"]]]
    lo = min(meta["start"], keep[0][0], *([meta["gancho"][0]] if meta.get("gancho") else []))
    hi = max(meta["end"], keep[-1][1], *([meta["gancho"][1]] if meta.get("gancho") else []))
    w0 = math.floor(max(0.0, lo - MARGIN) * 10) / 10
    w1 = math.ceil((hi + MARGIN) * 10) / 10
    if duration > 0 and w1 > duration:
        w1 = math.floor(duration * 10) / 10
    return w0, max(w1, w0 + 0.1)


def _window(src: str, meta: dict, duration: float) -> tuple[float, float]:
    """El tramo del editor; si ya hay una copia ligera que lo cubre (de otra vez que lo abriste), esa."""
    w0, w1 = edit_window(meta, duration)
    if proxy_path(src, w0, w1).exists():
        return w0, w1
    best = None
    try:
        for p in cache_dir().glob(f"proxy2_{file_key(src)}_*_*.mp4"):
            try:
                a, b = (int(x) / 10 for x in p.stem.split("_")[-2:])
            except ValueError:
                continue
            if a <= w0 + 1e-6 and b >= w1 - 1e-6 and (b - a) <= (w1 - w0) + 240 and p.stat().st_size > 1000:
                if best is None or b - a < best[1] - best[0]:
                    best = (a, b)
    except OSError:
        pass
    return best or (w0, w1)


# lo que el editor ya cargó (de los últimos clips): abrir otra vez el mismo clip es instantáneo
_DATA: "OrderedDict[tuple, dict]" = OrderedDict()
_DATA_LOCK = threading.Lock()
_SHARED: "OrderedDict[tuple, object]" = OrderedDict()      # lo que comparten los clips de un mismo directo


def _shared(key: tuple, make, keep: int = 24):
    with _DATA_LOCK:
        if key in _SHARED:
            _SHARED.move_to_end(key)
            return _SHARED[key]
    with _lock_for(("shared",) + key):
        with _DATA_LOCK:
            if key in _SHARED:
                return _SHARED[key]
        v = make()
        with _DATA_LOCK:
            _SHARED[key] = v
            while len(_SHARED) > keep:
                _SHARED.popitem(last=False)
        return v


def _data_key(meta: dict, settings: Settings, w0: float, w1: float) -> tuple:
    from .config import profiles_dir
    prof = meta.get("profile") or settings.active_profile or ""
    try:
        pst = (profiles_dir() / f"{prof}.chispa").stat().st_mtime_ns if prof else 0
    except OSError:
        pst = 0
    return (file_key(meta["source"]), round(w0, 2), round(w1, 2), prof, pst, meta.get("game") or "",
            meta.get("whisper_model", settings.whisper_model), meta.get("language", settings.language),
            meta.get("layout_req", "auto"), bool(settings.detect_faces), bool(settings.use_gpu))


def _styles(meta: dict, settings: Settings):
    from .pipeline import _profile_of
    from .style import StyleProfile

    active = _profile_of(meta, settings)
    base = StyleProfile.for_format(active)
    game_style = base.for_game(meta["game"]) if meta.get("game") and base is not None and base.games else None
    if game_style is not None and active is not None:
        active = game_style
    return active, base, game_style


def needs_faces(meta: dict, settings: Settings, game_style=None, active=None) -> bool:
    """¿El formato de este clip lleva tu cámara? (entonces hace falta saber dónde está tu cara; si no, no)."""
    from .pipeline import editor_layout

    if settings.detect_faces:
        return True
    if game_style is None and active is None:
        active, _b, game_style = _styles(meta, settings)
    try:
        lay, _fv = editor_layout(meta.get("layout_req", "auto"), game_style, active)
    except Exception:  # noqa: BLE001
        return True
    return lay in ("split", "cara")


def can_prepare(meta: dict, settings: Settings) -> bool:
    """¿Se puede preparar de fondo sin trabajo pesado? (lo que dices y la imagen del directo ya están analizados)"""
    from .pipeline import _visual_cache

    src = meta.get("source") or ""
    try:
        if not src or not Path(src).exists():
            return False
        k = file_key(src)
        if not (cache_dir() / f"{k}.{meta.get('whisper_model', settings.whisper_model)}."
                              f"{meta.get('language', settings.language)}.json").exists():
            return False
        if _visual_cache(src, True).exists():
            return True
        return _visual_cache(src, False).exists() and not needs_faces(meta, settings)
    except Exception:  # noqa: BLE001
        return False


def is_ready(meta: dict, settings: Settings) -> bool:
    """¿Abrir este clip en el editor será instantáneo?"""
    try:
        info = probe(meta["source"])
        w0, w1 = _window(meta["source"], meta, info.duration)
        with _DATA_LOCK:
            if _data_key(meta, settings, w0, w1) in _DATA:
                return True
        return proxy_path(meta["source"], w0, w1).exists()
    except Exception:  # noqa: BLE001
        return False


def load_data(meta: dict, settings: Settings, log=print, background: bool = False) -> dict:
    """Todo lo que el reproductor y la línea de tiempo necesitan de un clip. Lo ya cargado (o preparado de antemano
    en segundo plano) sale de la memoria o del disco al instante. `background` = lo pide el trabajo de fondo
    (se para en cuanto abres un clip)."""
    src = meta["source"]
    if not Path(src).exists():
        raise RuntimeError("El video original ya no está donde estaba; sin él no se puede editar.")
    info = probe(src)
    w0, w1 = _window(src, meta, info.duration)
    k = _data_key(meta, settings, w0, w1)
    with _DATA_LOCK:
        hit = _DATA.get(k)
        if hit is not None:
            _DATA.move_to_end(k)
    if hit is not None and Path(hit["proxy"]).exists():
        return dict(hit)
    if not background and _BG_KEY.get("k") == k:
        # justo este clip se está preparando de fondo: se espera a que acabe (no se tira lo ya hecho para empezar de
        # cero); si lo de fondo se tuviera que apartar por otra cosa, se sigue aquí como siempre
        log("Preparando el video (ya casi está)…")
        with _lock_for(("data",) + k):
            with _DATA_LOCK:
                hit = _DATA.get(k)
        if hit is not None and Path(hit["proxy"]).exists():
            return dict(hit)
    fg = primer_plano() if not background else None      # lo de fondo se aparta: la tarjeta gráfica, para ti
    if fg is not None:
        fg.__enter__()
    try:
        with _lock_for(("data",) + k):
            with _DATA_LOCK:
                hit = _DATA.get(k)
            if hit is not None and Path(hit["proxy"]).exists():
                return dict(hit)
            if background:
                _BG_KEY["k"] = k
            try:
                data = _load_data(meta, settings, log, info, w0, w1, _BG_STOP if background else None)
            finally:
                if background:
                    _BG_KEY["k"] = None
            with _DATA_LOCK:
                _DATA[k] = data
                while len(_DATA) > 80:
                    _DATA.popitem(last=False)
            return dict(data)
    finally:
        if fg is not None:
            fg.__exit__(None, None, None)


def faces_vis(src: str, duration: float, settings: Settings):
    """El análisis de la imagen CON tu cara (cuando eliges en el editor un formato con cámara)."""
    from .pipeline import _cached_visual
    from .render import find_webcam

    vis = _cached_visual(src, duration, faces=True, use_gpu=settings.use_gpu)
    try:
        find_webcam(src, probe(src), vis)
    except Exception:  # noqa: BLE001
        pass
    with _DATA_LOCK:
        _SHARED[("vis", file_key(src), True)] = vis
    return vis


def _load_data(meta: dict, settings: Settings, log, info, w0: float, w1: float, cancel=None) -> dict:
    from .config import profile_file
    from .pipeline import _cached_visual, _learned_sfx, _visual_cache
    from .render import find_webcam, logo_in_source
    from .signals import audio_energy
    from .style import StyleProfile
    from .transcribe import all_words, transcribe

    src = meta["source"]
    key = file_key(src)
    ready = proxy_path(src, w0, w1).exists()
    if not ready:
        log("Preparando el video (solo la primera vez tarda unos segundos)…")
    # la copia ligera (tarjeta gráfica) se hace A LA VEZ que todo lo demás (procesador)
    from concurrent.futures import ThreadPoolExecutor
    ex = ThreadPoolExecutor(max_workers=3, thread_name_prefix="editor")
    fut = ex.submit(make_proxy, src, w0, w1, cancel)
    try:
        wav = extract_audio(src)
        if ready:
            log("Cargando lo que dices y tu formato…")
        model, lang = meta.get("whisper_model", settings.whisper_model), meta.get("language", settings.language)
        tcache = cache_dir() / f"{key}.{model}.{lang}.json"
        try:
            tst = tcache.stat().st_mtime_ns
        except OSError:
            tst = 0
        words = _shared(("words", key, model, lang, tst), lambda: all_words(
            transcribe(src, wav, info.duration, model, lang, settings.use_gpu, log=lambda *_: None)))
        active, base, game_style = _styles(meta, settings)
        faces = needs_faces(meta, settings, game_style, active) or _visual_cache(src, True).exists()
        vis = _shared(("vis", key, faces), lambda: _cached_visual(src, info.duration, faces=faces,
                                                                  use_gpu=settings.use_gpu))
        fmt_prof = game_style or StyleProfile.for_format(active)
        logo_fut = None
        wm = (fmt_prof.visual or {}).get("watermark") if fmt_prof is not None else None
        if wm and profile_file(wm.get("path")) and Path(profile_file(wm.get("path"))).exists():
            logo_fut = ex.submit(logo_in_source, src, round(info.duration, 1), profile_file(wm.get("path")))
        cam_fut = ex.submit(find_webcam, src, info, vis)       # tu logo y tu cámara, a la vez
        energy, hop = _shared(("energy", wav), lambda: audio_energy(wav), keep=24)
        learned = _learned_sfx(game_style, active, base) or {}
        zoom_spec = None
        try:
            from .pipeline import _learned_zoom
            from .zooms import spec as _zspec
            lz = _learned_zoom(game_style, active, base)
            if lz.get("kinds"):       # un zoom que añades a mano sale como los tuyos (el tipo que más usas)
                kind = max(lz["kinds"], key=lambda k: lz["kinds"][k]["n"])
                zoom_spec = _zspec(lz, kind)
        except Exception:  # noqa: BLE001
            zoom_spec = None
        pcm, sr = load_wav_mmap(wav)
        part = np.abs(np.asarray(pcm[int(w0 * sr):int(w1 * sr)], dtype=np.float32))
        step = sr // 50                      # 50 picos por segundo
        peaks = part[:len(part) // step * step].reshape(-1, step).max(axis=1) if len(part) >= step else np.zeros(1)
        peaks = np.clip(peaks / max(1.0, float(np.percentile(peaks, 99))), 0, 1)
        logo_baked = bool(logo_fut.result()) if logo_fut is not None else False
        cam_fut.result()
        if not fut.done():
            log("Preparando el video (solo la primera vez tarda unos segundos)…")
        proxy = fut.result()
    finally:
        ex.shutdown(wait=True)
    log("Dibujando la línea de tiempo…")
    thumbs = proxy_thumbs(proxy)
    return {"info": info, "words": words, "vis": vis, "proxy": proxy, "w0": w0, "w1": w1, "thumbs": thumbs,
            "peaks": peaks, "game_style": game_style, "active": active, "logo_baked": logo_baked,
            "energy": energy, "hop": hop, "sounds": learned.get("sounds") or {}, "zoom_spec": zoom_spec,
            "faces": faces}

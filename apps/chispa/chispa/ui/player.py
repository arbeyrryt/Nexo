"""Reproductor integrado: enseña el clip como va a quedar (formato, cortes, gancho, velocidad, subtítulos, título,
logo, efectos, textos y stickers) sin renderizarlo."""
from __future__ import annotations

import json
import os
import struct
import wave
from functools import lru_cache
from pathlib import Path

import numpy as np
from PySide6.QtCore import QElapsedTimer, QPointF, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetricsF, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QSoundEffect, QVideoSink
from PySide6.QtWidgets import QWidget

from .. import edits, overlays, render
from ..censor import mask_text
from ..config import app_root, cache_dir, profile_file
from ..cortes import TimeMap
from ..subtitles import HIGHLIGHTS, _chunks, _clean_word
from ..transcribe import Word

_FONTS = {"done": False}


def _load_fonts() -> None:
    if not _FONTS["done"]:
        for f in (app_root() / "assets" / "fonts").glob("*.ttf"):
            QFontDatabase.addApplicationFont(str(f))
        _FONTS["done"] = True


@lru_cache(maxsize=8)
def _em_ratio(name: str) -> float:
    """unitsPerEm / (winAscent + winDescent) leído del .ttf: la escala que aplica libass al tamaño ASS."""
    path = app_root() / "assets" / "fonts" / "Bangers-Regular.ttf" if name == "Bangers" \
        else Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "ariblk.ttf"
    if not path.exists():
        path = next(iter((app_root() / "assets" / "fonts").glob(f"{name}*.ttf")), path)
    try:
        b = path.read_bytes()
        tables = {b[12 + 16 * i:16 + 16 * i]: struct.unpack(">I", b[20 + 16 * i:24 + 16 * i])[0]
                  for i in range(struct.unpack(">H", b[4:6])[0])}
        upm = struct.unpack(">H", b[tables[b"head"] + 18:tables[b"head"] + 20])[0]
        asc, desc = struct.unpack(">HH", b[tables[b"OS/2"] + 74:tables[b"OS/2"] + 78])
        return upm / (asc + desc)
    except Exception:  # noqa: BLE001
        return 0.7


def _ass_color(c: str) -> QColor:
    """&H00BBGGRR (subtítulos) → color de Qt."""
    h = c.upper().replace("&H", "").rjust(8, "0")
    return QColor(int(h[6:8], 16), int(h[4:6], 16), int(h[2:4], 16))


def timeline_items(meta: dict) -> list[dict]:
    """El clip tal como se ve: primero el gancho y luego sus trozos, con su sitio (`off`) y duración (`dur`)."""
    return edits.clip_pieces(meta)


def _beep_wav(dur: float) -> str:
    """El pitido de la censura, del mismo tono y volumen que en el render."""
    ms = max(40, int(round(dur * 100)) * 10)
    out = cache_dir() / f"beep_{ms}.wav"
    if not out.exists():
        x = (np.sin(2 * np.pi * 1000 * np.arange(48000 * ms // 1000) / 48000) * 0.32 * 32767).astype(np.int16)
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000); w.writeframes(x.tobytes())
    return str(out)


class ClipPlayer(QWidget):
    moved = Signal(float)          # posición de reproducción, en segundos del clip
    state = Signal(bool)           # ¿reproduciendo?
    ov_pick = Signal(int)          # clic en un texto/sticker (-1 = en ninguno)
    ov_drag_start = Signal()
    ov_move = Signal(int, float, float)   # índice y su nuevo centro (fracciones del lienzo)
    ov_scale = Signal(int, float)         # índice y factor de tamaño (rueda del ratón)

    def __init__(self, parent=None):
        super().__init__(parent)
        _load_fonts()
        self.setMinimumSize(240, 320)
        self.meta: dict = {}
        self.data: dict | None = None
        self.items: list[dict] = []
        self.total = 0.0
        self.t = 0.0               # cabezal
        self.show_t = 0.0          # lo que se está viendo (puede ser donde apunta el ratón)
        self.playing = False
        self.idx = 0
        self.rate = 1.0            # velocidad de repaso (J / L)
        self.editable = False      # el editor deja mover los textos con el ratón
        self.ov_sel = -1
        self.fx: dict = {"beep": [], "zoom": [], "sfx": []}
        self.entries: dict = {"beep": [], "zoom": [], "sfx": []}
        self._sounds: dict = {}    # wav → QSoundEffect
        self._ev_t = 0.0           # hasta dónde se han disparado ya los sonidos
        self._muted_beep = None
        self._ovcache: dict = {}
        self._canvas_tr = None
        self._ovdrag = None
        self.frame: QImage | None = None
        self.message = "Elige un clip para verlo"
        self.fmt: dict | None = None
        self.words: list = []
        self._pending = None       # salto en curso: (desde, hasta)
        self._logo: tuple[str, QPixmap] | None = None
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.sink = QVideoSink(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoSink(self.sink)
        self.sink.videoFrameChanged.connect(self._frame)
        self.player.mediaStatusChanged.connect(self._status)
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._tick)
        self.clock = QElapsedTimer()
        self._last_ms = -1
        self._want = None          # salto pedido mientras se arrastra (se juntan para no atascar)
        self.seeker = QTimer(self)
        self.seeker.setSingleShot(True)
        self.seeker.setInterval(30)
        self.seeker.timeout.connect(self._do_seek)
        self.audio.setVolume(0.9)

    # ---------------- carga
    def set_message(self, text: str) -> None:
        self._silence()
        self.message = text
        self.data = None
        self.frame = None
        self.player.stop()
        self.player.setSource(QUrl())
        self.items, self.total, self.playing = [], 0.0, False
        self.state.emit(False)
        self.update()

    def load(self, meta: dict, settings, data: dict) -> None:
        self.data = data
        self.settings = settings
        self.message = ""
        self.t = self.show_t = 0.0
        self.playing = False
        self.player.setSource(QUrl.fromLocalFile(data["proxy"]))
        self.set_meta(meta)

    def release(self) -> None:
        self._silence()
        self.timer.stop()
        self.player.stop()
        self.player.setSource(QUrl())

    def set_meta(self, meta: dict) -> None:
        """Cambió algo del clip (cortes, formato, título…): se vuelve a calcular y se redibuja."""
        self.meta = meta
        if not self.data:
            return
        self.items = timeline_items(meta)
        self.total = sum(it["dur"] for it in self.items)
        self.t = min(self.t, self.total)
        self.show_t = min(self.show_t, self.total)
        self._format()
        self._effects()
        self.idx = min(self.idx, max(0, len(self.items) - 1))
        if self.playing:
            src, self.idx = self.src_at(self.t)
            self._jump(src)
        if not self.playing:
            self._seek_src(self.src_at(self.show_t)[0])
        self.update()

    def _format(self) -> None:
        from ..pipeline import _hook_text, editor_layout, make_look

        meta, d, s = self.meta, self.data, self.settings
        info, vis = d["info"], d["vis"]
        a, b = meta["start"], meta["end"]
        req, fmt_v = editor_layout(meta.get("layout_req", "auto"), d["game_style"], d["active"])
        lay = render.choose_layout(req, info, vis, a, b, meta["source"])
        if meta.get("cam_box") and lay != "vertical":
            lay = "split"
        squeeze = float(meta.get("squeeze", s.squeeze))
        canvas, out = (1080, 1920), None
        if lay == "lleno" and fmt_v:
            canvas = tuple(fmt_v.get("out_size") or fmt_v.get("canvas") or canvas)
            out = tuple(fmt_v["out_size"]) if fmt_v.get("out_size") else None
        if meta.get("canvas"):
            out = tuple(meta["canvas"])
            if lay == "lleno":
                canvas = out
        cw, ch = canvas
        profile = d["active"] if meta.get("mode") == "estilo" else None
        look = make_look(s, profile or d["active"] or d["game_style"], meta.get("mode", "improvisar"), "",
                         meta.get("sub_style"))
        look.hook = _hook_text(meta["title"], look.hook_style == "texto") if meta.get("hook_on", True) else ""
        look.censor = bool(meta.get("censor"))
        look.set_canvas(int(round(1080 * ch / cw)))
        if lay == "split":
            look.sub_y = render.CAM_H - 90 if look.font == "Bangers" else render.CAM_H + 70
        wm = None
        if meta.get("logo", True) and fmt_v and fmt_v.get("watermark") and not d["logo_baked"]:
            wm = fmt_v["watermark"]
        cam = game = None
        if lay == "split":
            cam, game = render.split_boxes(info, vis, a, b, meta["source"], meta.get("cam_box"), meta.get("game_box"))
        # el recorte que sigue a tu cara, suavizado como en el render
        follow = None
        if lay == "cara":
            crop_w = int(info.height * 9 / 16) // 2 * 2
            ok = ~np.isnan(vis.face_cx) if len(vis.times) else np.zeros(0, bool)
            if ok.any():
                i, j = np.searchsorted(vis.times, [a, b])
                ts, cx = vis.times[i:j], vis.face_cx[i:j].copy()
                if len(ts) and not np.isnan(cx).all():
                    cx[np.isnan(cx)] = float(np.nanmedian(cx))
                    if len(cx) >= 5:
                        cx = np.convolve(np.pad(cx, 2, mode="edge"), np.ones(5) / 5, mode="valid")
                    follow = (ts, np.clip(cx * info.width - crop_w / 2, 0, info.width - crop_w), crop_w)
            if follow is None:
                follow = (np.array([a, b]), np.array([(info.width - crop_w) / 2] * 2), crop_w)
        self.fmt = {"lay": lay, "canvas": (cw, ch), "out": out or (cw, ch), "squeeze": squeeze, "look": look,
                    "wm": wm, "cam": cam, "game": game, "follow": follow, "pan": float(meta.get("pan") or 0.0)}
        # las palabras en el tiempo del clip montado (la misma cuenta que hace el render)
        keep = [tuple(k) for k in (meta.get("keep") or [[a, b]])]
        hook = [(it["s"], it["e"]) for it in self.items if it["kind"] == "hook"]
        hsp = next((it["sp"] for it in self.items if it["kind"] == "hook"), 1.0)
        tm = TimeMap(keep, a, min(60.0, info.fps or 30.0), hook=hook or None,
                     keep_speeds=[it["sp"] for it in self.items if it["kind"] == "main"], hook_speed=hsp)
        moved = render._remap_words(edits.apply_words(d["words"], meta.get("word_edits")), a, b, tm)
        words = []
        for w in moved:
            n = Word(w.start - a, w.end - a, w.text)
            n.key = w.key
            words.append(n)
        self.words = sorted(words, key=lambda w: w.start)

    # ---------------- efectos
    def fx_entries(self, kind: str) -> list[dict]:
        """La lista de pitidos/zooms/sonidos del clip: la tuya si los tocaste, o la que pondría Chispa."""
        from ..pipeline import auto_fx

        own = self.meta.get("fx_" + kind)
        if own is not None:
            return own
        words = edits.visible_words(edits.apply_words(self.data["words"], self.meta.get("word_edits")))
        return auto_fx(self.meta, kind, words, self.data["energy"], self.data["hop"])

    def _effects(self) -> None:
        flags = {"beep": "censor", "zoom": "zoom_fx", "sfx": "sound_fx"}
        for kind, flag in flags.items():
            try:
                self.entries[kind] = self.fx_entries(kind) if self.meta.get(flag) else []
            except Exception as e:  # noqa: BLE001
                print(f"efectos ({kind}): {e}")
                self.entries[kind] = []
            self.fx[kind] = edits.place_fx(self.entries[kind], self.items)
        for _, _, i in self.fx["sfx"]:          # que estén cargados antes de que toquen
            self._sound_of(self.entries["sfx"][i])
        for _, d, _ in self.fx["beep"]:
            self._effect(_beep_wav(d))

    def _effect(self, wav: str) -> QSoundEffect:
        s = self._sounds.get(wav)
        if s is None:
            s = QSoundEffect(self)
            s.setSource(QUrl.fromLocalFile(wav))
            self._sounds[wav] = s
        return s

    def _sound_of(self, e: dict) -> QSoundEffect | None:
        try:
            return self._effect(edits.preview_wav(e["file"], float(e.get("off", 0.0)), float(e.get("dur", 0.0))))
        except Exception as err:  # noqa: BLE001
            print(f"sonido {e.get('file')}: {err}")
            return None

    def play_sound(self, e: dict) -> None:
        s = self._sound_of(e)
        if s is not None:
            s.setVolume(min(1.0, float(e.get("vol", 0.6))) * self.audio.volume())
            s.play()

    def _silence(self) -> None:
        for s in self._sounds.values():
            s.stop()
        self.audio.setMuted(False)
        self._muted_beep = None

    def _fire(self) -> None:
        """Sonidos y pitidos que tocan entre el último instante y este."""
        t0, t1 = self._ev_t, self.t
        self._ev_t = t1
        for at, _, i in self.fx["sfx"]:
            if t0 < at <= t1:
                self.play_sound(self.entries["sfx"][i])
        hit = next(((at, d) for at, d, _ in self.fx["beep"] if at <= t1 < at + d), None)
        if hit and self._muted_beep != hit:
            self._muted_beep = hit
            self.audio.setMuted(True)
            s = self._effect(_beep_wav(hit[1]))
            s.setVolume(self.audio.volume())
            s.play()
        elif not hit and self._muted_beep:
            self._muted_beep = None
            self.audio.setMuted(False)

    # ---------------- posiciones
    def src_at(self, t: float) -> tuple[float, int]:
        """Segundo del video original (y trozo) que se ve en el segundo `t` del clip."""
        for i, it in enumerate(self.items):
            if t < it["off"] + it["dur"] or i == len(self.items) - 1:
                return it["s"] + min(max(0.0, t - it["off"]) * it["sp"], it["e"] - it["s"] - 0.001), i
        return 0.0, 0

    def _seek_src(self, src: float) -> None:
        if not self.data:
            return
        self._want = max(0, int((src - self.data["w0"]) * 1000))
        if not self.seeker.isActive():
            self.seeker.start()

    def _do_seek(self) -> None:
        if self._want is not None:
            self.player.setPosition(self._want)
            self._want = None

    def seek(self, t: float) -> None:
        """Mueve el cabezal."""
        if not self.items:
            return
        self.t = self.show_t = min(max(0.0, t), self.total)
        self._silence()
        self._ev_t = self.t - 0.001
        src, self.idx = self.src_at(self.t)
        if self.playing:
            self._jump(src)
        else:
            self._seek_src(src)
        self.moved.emit(self.t)
        self.update()

    def peek(self, t: float | None) -> None:
        """Ver donde apunta el ratón sin mover el cabezal (None = volver al cabezal)."""
        if self.playing or not self.items:
            return
        self.show_t = self.t if t is None else min(max(0.0, t), self.total)
        self._seek_src(self.src_at(self.show_t)[0])
        self.update()

    def show_source(self, src: float) -> None:
        """Ver un segundo del video original (al estirar un trozo)."""
        self._seek_src(src)

    # ---------------- reproducción
    def toggle(self) -> None:
        self.pause() if self.playing else self.play()

    def play(self) -> None:
        if not self.items:
            return
        if self.t >= self.total - 0.05:
            self.t = 0.0
        src, self.idx = self.src_at(self.t)
        self.playing = True
        self._ev_t = self.t - 0.001
        self._jump(src)
        self.player.play()
        self.timer.start()
        self.state.emit(True)

    def pause(self) -> None:
        if not self.playing:
            return
        self.playing = False
        self.timer.stop()
        self.player.pause()
        self._silence()
        self.state.emit(False)

    def _jump(self, src: float) -> None:
        ms = max(0, int((src - self.data["w0"]) * 1000))
        self._pending = ms
        self._last_ms = -1
        self._want = None
        self._apply_rate()
        self.player.setPosition(ms)

    def _apply_rate(self) -> None:
        sp = self.items[self.idx]["sp"] if self.items else 1.0
        r = self.rate * sp
        if abs(self.player.playbackRate() - r) > 0.001:
            self.player.setPlaybackRate(r)

    def set_rate(self, rate: float) -> None:
        self.rate = rate
        self._apply_rate()

    def _tick(self) -> None:
        if not (self.playing and self.items):
            return
        ms = self.player.position()
        if self._pending is not None:
            if abs(ms - self._pending) > 600:
                return
            self._pending = None
        if ms != self._last_ms:
            self._last_ms = ms
            self.clock.restart()
        r = self.player.playbackRate()
        smooth = ms + min(100, self.clock.elapsed()) * r if self.clock.isValid() else ms
        src = self.data["w0"] + smooth / 1000
        it = self.items[self.idx]
        if src >= it["e"] - 0.02:
            if self.idx + 1 >= len(self.items):
                self.t = self.show_t = self.total
                self._fire()
                self.pause()
            else:
                self.idx += 1
                nxt = self.items[self.idx]
                self.t = nxt["off"]
                if abs(nxt["s"] - it["e"]) < 0.05:      # trozos seguidos: sin salto
                    self._apply_rate()
                else:
                    self._jump(nxt["s"])
        else:
            self.t = it["off"] + max(0.0, src - it["s"]) / it["sp"]
        self.show_t = self.t
        if self.playing:
            self._fire()
        self.moved.emit(self.t)
        self.update()

    def _status(self, st) -> None:
        if st == QMediaPlayer.LoadedMedia and self.playing and self._pending is not None:
            self.player.setPosition(self._pending)      # se dio play mientras el video aún se abría
            self.player.play()
        if st == QMediaPlayer.LoadedMedia and not self.playing:
            self.player.pause()
            if self.items:
                self._seek_src(self.src_at(self.show_t)[0])
        if st == QMediaPlayer.EndOfMedia:
            self.pause()

    def _frame(self, frame) -> None:
        img = frame.toImage()
        if not img.isNull():
            self.frame = img
            self.update()

    # ---------------- dibujo
    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
        p.fillRect(self.rect(), QColor("#17141F"))
        if not self.data or self.frame is None or not self.fmt:
            p.setPen(QColor("#CDB8F0"))
            p.drawText(self.rect().adjusted(16, 16, -16, -16), Qt.AlignCenter | Qt.TextWordWrap,
                       self.message or "Cargando…")
            return
        f = self.fmt
        ow, oh = f["out"]
        k = min(self.width() / ow, self.height() / oh)
        p.translate((self.width() - ow * k) / 2, (self.height() - oh * k) / 2)
        p.fillRect(QRectF(0, 0, ow * k, oh * k), QColor("#1E1A26"))
        cw, ch = f["canvas"]
        kc = min(ow / cw, oh / ch) * k          # el lienzo dentro de la resolución final, sin deformar
        p.translate((ow * k - cw * kc) / 2, (oh * k - ch * kc) / 2)
        p.scale(kc, kc)
        p.setClipRect(QRectF(0, 0, cw, ch))
        self._canvas_tr = p.transform()
        z, zx, zy = edits.zoom_view(self.show_t, self.fx["zoom"], self.entries.get("zoom") or [])
        p.save()
        if z > 1.001:                           # el zoom, como en el render (con su forma y hacia donde apunta)
            p.translate(cw * zx, ch * zy); p.scale(z, z); p.translate(-cw * zx, -ch * zy)
        self._video(p, cw, ch)
        p.restore()
        if f["wm"]:
            self._logo_draw(p, f["wm"], cw, ch)
        p.save()
        p.scale(cw / 1080, cw / 1080)
        self._texts(p, f["look"])
        p.restore()
        for i, img, rect in self._overlays(cw, ch):
            p.drawImage(rect, img)
            if self.editable and i == self.ov_sel:
                p.setPen(QPen(QColor("#FFD60A"), max(3.0, cw / 270), Qt.DashLine))
                p.setBrush(Qt.NoBrush)
                p.drawRect(rect)

    def _video(self, p: QPainter, cw: int, ch: int) -> None:
        f, img, info = self.fmt, self.frame, self.data["info"]
        fw, fh = img.width(), img.height()
        fx, fy = fw / info.width, fh / info.height
        full = QRectF(0, 0, fw, fh)
        lay = f["lay"]
        if lay == "lleno":
            sq = min(0.45, max(0.0, f["squeeze"]))
            sw = info.width * ch / info.height * (1 - sq)
            if sw >= cw:
                w2, h2 = sw, ch
            else:
                m = max(cw / info.width, ch / info.height)
                w2, h2 = info.width * m, info.height * m
            pan = max(-1.0, min(1.0, f["pan"]))
            p.drawImage(QRectF(-(w2 - cw) / 2 * (1 + pan), -(h2 - ch) / 2, w2, h2), img, full)
        elif lay == "split":
            x, y, bw, bh = f["cam"]
            p.drawImage(QRectF(0, 0, cw, render.CAM_H), img, QRectF(x * fx, y * fy, bw * fx, bh * fy))
            gx, gy, gw, gh = f["game"]
            p.drawImage(QRectF(0, render.CAM_H, cw, render.GAME_H), img, QRectF(gx * fx, gy * fy, gw * fx, gh * fy))
        elif lay == "cara":
            ts, xs, crop_w = f["follow"]
            x = float(np.interp(self.src_at(self.show_t)[0], ts, xs))
            p.drawImage(QRectF(0, 0, cw, ch), img, QRectF(x * fx, 0, crop_w * fx, fh))
        elif lay == "desenfoque":
            small = img.scaled(max(2, fw // 24), max(2, fh // 24), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            bw = fh * cw / ch * small.width() / fw
            p.drawImage(QRectF(0, 0, cw, ch), small, QRectF((small.width() - bw) / 2, 0, bw, small.height()))
            p.fillRect(QRectF(0, 0, cw, ch), QColor(0, 0, 0, 40))
            gw = cw * 1.18
            gh = gw * fh / fw
            p.drawImage(QRectF((cw - gw) / 2, (ch - gh) / 2 - 80, gw, gh), img, full)
        else:      # vertical
            m = min(cw / fw, ch / fh)
            p.drawImage(QRectF((cw - fw * m) / 2, (ch - fh * m) / 2, fw * m, fh * m), img, full)

    def _logo_draw(self, p: QPainter, wm: dict, cw: int, ch: int) -> None:
        path = profile_file(wm.get("path")) or ""
        if self._logo is None or self._logo[0] != path:
            pm = QPixmap()
            if Path(path).exists():
                pm.loadFromData(Path(path).read_bytes())
            self._logo = (path, pm)
        pm = self._logo[1]
        if not pm.isNull():
            w = wm["w"] * cw
            p.drawPixmap(QRectF(wm["x"] * cw, wm["y"] * ch, w, w * pm.height() / pm.width()), pm, QRectF(pm.rect()))

    def _overlays(self, cw: int, ch: int) -> list:
        """(índice, imagen, rectángulo en el lienzo) de los textos y stickers que se ven ahora."""
        out = []
        for i, item in enumerate(self.meta.get("overlays") or []):
            if not item.get("a", 0.0) - 0.001 <= self.show_t <= item.get("b", self.total) + 0.001:
                continue
            key = json.dumps(item, sort_keys=True) + f"{cw}x{ch}"
            if key not in self._ovcache:
                if len(self._ovcache) > 80:
                    self._ovcache.clear()
                self._ovcache[key] = overlays.draw(item, cw, ch)
            got = self._ovcache[key]
            if got:
                img, x, y = got
                out.append((i, img, QRectF(x, y, img.width(), img.height())))
        return out

    # ---------------- mover textos y stickers con el ratón
    def _canvas_pos(self, pos):
        inv, ok = self._canvas_tr.inverted()
        return inv.map(pos) if ok else pos

    def _ov_at(self, pos) -> tuple[int, QRectF] | None:
        if not (self.editable and self.fmt and self._canvas_tr):
            return None
        q = self._canvas_pos(pos)
        for i, _img, rect in reversed(self._overlays(*self.fmt["canvas"])):
            if rect.contains(q):
                return i, rect
        return None

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton or not self.editable:
            return
        hit = self._ov_at(e.position())
        self.ov_sel = hit[0] if hit else -1
        self.ov_pick.emit(self.ov_sel)
        if hit:
            self.pause()
            self._ovdrag = (hit[0], hit[1].center() - self._canvas_pos(e.position()))
            self.ov_drag_start.emit()
        self.update()

    def mouseMoveEvent(self, e):
        if self._ovdrag:
            i, d = self._ovdrag
            cw, ch = self.fmt["canvas"]
            c = self._canvas_pos(e.position()) + d
            self.ov_move.emit(i, round(min(max(c.x() / cw, 0.0), 1.0), 4), round(min(max(c.y() / ch, 0.0), 1.0), 4))

    def mouseReleaseEvent(self, _e):
        self._ovdrag = None

    def wheelEvent(self, e):
        hit = self._ov_at(e.position())
        if hit:
            self.ov_sel = hit[0]
            self.ov_pick.emit(hit[0])
            self.ov_drag_start.emit()
            self.ov_scale.emit(hit[0], 1.1 ** (e.angleDelta().y() / 120))
            e.accept()
        else:
            super().wheelEvent(e)

    @staticmethod
    def _font(name: str, size: float) -> QFont:
        """Mismo tamaño que en los subtítulos quemados: allí el tamaño es el alto total de la letra según el
        archivo de la fuente, no el cuadro de la letra que usa Qt."""
        f = QFont(name)
        f.setPixelSize(max(8, int(size * _em_ratio(name))))
        f.setBold(name != "Bangers")
        return f

    def _line(self, p: QPainter, parts: list, font: QFont, y: float, outline: QColor, width: float, max_w: float = 1000):
        """Una o varias líneas centradas en (540, y), con contorno. `parts` = [(texto, color, escala)]."""
        fm = QFontMetricsF(font)
        space = fm.horizontalAdvance(" ")
        lines, cur, used = [], [], 0.0
        for text, color, sc in parts:
            for word in text.split(" "):
                w = fm.horizontalAdvance(word) * sc
                if cur and used + space + w > max_w:
                    lines.append((cur, used))
                    cur, used = [], 0.0
                used += (space if cur else 0) + w
                cur.append((word, color, sc, w))
        if cur:
            lines.append((cur, used))
        top = y - fm.height() * len(lines) / 2
        for n, (words, total) in enumerate(lines):
            x = 540 - total / 2
            base = top + n * fm.height() + fm.ascent()
            for word, color, sc, w in words:
                f = QFont(font)
                f.setPixelSize(max(8, int(font.pixelSize() * sc)))
                path = QPainterPath()
                path.addText(QPointF(x, base), f, word)
                p.strokePath(path, QPen(outline, width * 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                p.fillPath(path, color)
                x += w + space

    def _texts(self, p: QPainter, look) -> None:
        t = self.show_t
        cz = mask_text if look.censor else (lambda s: s)
        white, outline = QColor("#FFFFFF"), _ass_color(look.outline)
        bangers = look.font == "Bangers"
        if look.hook and t <= min(3.5 if look.hook_style == "texto" else 3.8, self.total):
            if look.hook_style == "texto":
                self._line(p, [(cz(look.hook), white, 1.0)], self._font(look.font, look.size * 0.85), look.title_y,
                           QColor("#000000"), 5, 920)
            else:
                font = self._font("Arial Black", 64)
                fm = QFontMetricsF(font)
                rect = fm.boundingRect(QRectF(0, 0, 860, 600), Qt.AlignHCenter | Qt.TextWordWrap, cz(look.hook))
                box = QRectF(540 - rect.width() / 2 - 22, 170 - 22, rect.width() + 44, rect.height() + 44)
                p.fillRect(box, QColor("#FFC8DD"))
                p.setFont(font)
                p.setPen(QColor("#3A2B40"))
                p.drawText(QRectF(110, 170, 860, 600), Qt.AlignHCenter | Qt.TextWordWrap, cz(look.hook))
        if look.mode == "ninguno":
            return
        font = self._font(look.font, look.size)
        width = 5 if bangers else 7
        ws = edits.visible_words(self.words)
        if look.mode == "palabra":
            for i, w in enumerate(ws):
                end = ws[i + 1].start if i + 1 < len(ws) and ws[i + 1].start - w.end < 0.5 else w.end + 0.15
                if w.start <= t < max(end, w.start + 0.12):
                    cols = look.colors or ["#FFFFFF"]
                    self._line(p, [(cz(_clean_word(w.text)).upper(), QColor(cols[i % len(cols)]), 1.0)], font,
                               look.sub_y, outline, width)
                    break
            return
        chunks = _chunks(ws)
        for ci, chunk in enumerate(chunks):
            end = chunk[-1].end + 0.08
            if ci + 1 < len(chunks):
                end = min(end, chunks[ci + 1][0].start)
            if chunk[0].start <= t < end:
                k = max((i for i, w in enumerate(chunk) if w.start <= t), default=0)
                if bangers and look.colors != ["#FFFFFF"]:
                    hl = QColor(look.colors[ci % len(look.colors)])
                else:
                    hl = _ass_color(HIGHLIGHTS[ci % len(HIGHLIGHTS)])
                plain = look.mode == "limpio"
                self._line(p, [(cz(w.text).upper(), white if plain or i != k else hl,
                                1.0 if plain or i != k else 1.12) for i, w in enumerate(chunk)],
                           font, look.sub_y, outline, width)
                break

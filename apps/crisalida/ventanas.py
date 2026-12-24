"""
Ventanas auxiliares de Crisálida: comparador antes/después y resumen final.
"""
from __future__ import annotations

import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import customtkinter as ctk

import motor



def fmt_size(n: float) -> str:
    if n <= 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def fmt_time(sec: float) -> str:
    if sec <= 0:
        return "-"
    sec = int(round(sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _place(win, width: int, height: int):
    """Centra la ventana en la pantalla, sin pasarse del tamaño disponible."""
    sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
    w, h = min(width, sw - 60), min(height, sh - 110)
    win.geometry(f"{w}x{h}+{max((sw - w) // 2, 0)}+{max((sh - h) // 2 - 20, 0)}")


def _front(win, parent):
    try:
        win.transient(parent)
        win.after(50, lambda: (win.lift(), win.focus_force()))
    except Exception:
        pass


class Comparador(ctk.CTkToplevel):
    """Muestra el mismo fotograma del original y del convertido, lado a lado."""

    def __init__(self, parent, pal: dict, info: motor.MediaInfo, out_path: Path,
                 s: motor.Settings, vmaf: float | None = None):
        super().__init__(parent)
        self.pal, self.info, self.out_path, self.s = pal, info, Path(out_path), s
        self.title(f"Comparar — {info.path.name}")
        _place(self, 1360, 720)
        self.minsize(900, 560)
        self.configure(fg_color=pal["BG"])
        self._alive = True
        self._seq = 0
        self._after_id = None
        self.out_info = motor.probe(self.out_path)
        self.eff = max(motor.effective_duration(info, s), 0.0) or info.duration
        self.protocol("WM_DELETE_WINDOW", self._close)

        self.grid_columnconfigure((0, 1), weight=1, uniform="p")
        self.grid_rowconfigure(1, weight=1)
        f_h = ctk.CTkFont(family="Segoe UI", size=14, weight="bold")
        f_l = ctk.CTkFont(family="Segoe UI", size=12)

        def title_for(i: motor.MediaInfo, who: str, size: int) -> str:
            fmt = i.vcodec.upper() if i.vcodec else "?"
            return f"{who}   ·   {fmt}  {i.resolution}   ·   {fmt_size(size)}"

        self.lbl = []
        for col, (who, i, size) in enumerate((
                ("Original", info, info.size),
                ("Convertido", self.out_info, self.out_path.stat().st_size
                 if self.out_path.exists() else 0))):
            t = ctk.CTkLabel(self, text=title_for(i, who, size), font=f_h, text_color=pal["TEXT"],
                             anchor="w")
            t.grid(row=0, column=col, sticky="ew", padx=20, pady=(14, 4))
            card = ctk.CTkFrame(self, fg_color=pal["CARD"], corner_radius=14)
            card.grid(row=1, column=col, sticky="nsew", padx=(20 if col == 0 else 8,
                                                              8 if col == 0 else 20), pady=4)
            card.grid_columnconfigure(0, weight=1)
            card.grid_rowconfigure(0, weight=1)
            im = ctk.CTkLabel(card, text="Cargando…", text_color=pal["MUTED"], font=f_l)
            im.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
            self.lbl.append(im)

        ctl = ctk.CTkFrame(self, fg_color=pal["CARD"], corner_radius=14)
        ctl.grid(row=2, column=0, columnspan=2, sticky="ew", padx=20, pady=(8, 16))
        ctl.grid_columnconfigure(1, weight=1)
        self.time_lbl = ctk.CTkLabel(ctl, text="", font=f_l, text_color=pal["TEXT"], width=130,
                                     anchor="w")
        self.time_lbl.grid(row=0, column=0, padx=(16, 8), pady=(12, 2))
        self.slider = ctk.CTkSlider(ctl, from_=0, to=100, number_of_steps=200,
                                    command=self._on_slide, button_color=pal["ACCENT"],
                                    button_hover_color=pal["ACCENT_HOVER"],
                                    progress_color=pal["ACCENT"], fg_color=pal["BG"])
        self.slider.set(50)
        self.slider.grid(row=0, column=1, sticky="ew", padx=8, pady=(12, 2))
        self.zoom = ctk.CTkCheckBox(ctl, text="Ampliar el centro (ver detalles)",
                                    command=self._load, font=f_l, text_color=pal["TEXT"],
                                    fg_color=pal["ACCENT"], hover_color=pal["ACCENT_HOVER"])
        self.zoom.grid(row=0, column=2, padx=(8, 16), pady=(12, 2))

        extra = f"Calidad medida (VMAF): {vmaf:.0f} / 100" if vmaf is not None else ""
        pct = (self.out_path.stat().st_size / info.size * 100) if info.size and \
            self.out_path.exists() else 0
        sub = f"El convertido pesa el {pct:.0f}% del original.   {extra}".strip()
        ctk.CTkLabel(ctl, text=sub, font=f_l, text_color=pal["MUTED"], anchor="w").grid(
            row=1, column=0, columnspan=2, sticky="w", padx=16, pady=(0, 12))
        btns = ctk.CTkFrame(ctl, fg_color="transparent")
        btns.grid(row=1, column=2, sticky="e", padx=(8, 16), pady=(0, 10))
        for txt, cmd in (("Abrir original", lambda: self._open(info.path)),
                         ("Abrir convertido", lambda: self._open(self.out_path)),
                         ("Abrir carpeta", lambda: self._open(self.out_path.parent))):
            ctk.CTkButton(btns, text=txt, command=cmd, width=120, height=30, corner_radius=8,
                          fg_color=pal["CARD2"], hover_color="#2E323D", text_color=pal["TEXT"],
                          border_width=1, border_color="#30343F", font=f_l).pack(side="left", padx=3)

        self._imgs = [None, None]
        self._q: queue.Queue = queue.Queue()
        _front(self, parent)
        self.after(150, self._load)
        self.after(120, self._poll)

    # -------------------------------------------------------------
    def _open(self, p: Path):
        try:
            os.startfile(str(p))
        except OSError:
            pass

    def _close(self):
        self._alive = False
        self.destroy()

    def _pos(self) -> float:
        return max(min(self.slider.get() / 100 * self.eff, max(self.eff - 0.2, 0)), 0)

    def _on_slide(self, _v):
        self.time_lbl.configure(text=f"Momento: {fmt_time(self._pos())}")
        if self._after_id:
            self.after_cancel(self._after_id)
        self._after_id = self.after(350, self._load)

    def _load(self):
        self._after_id = None
        self.time_lbl.configure(text=f"Momento: {fmt_time(self._pos())}")
        self._seq += 1
        seq = self._seq
        # Tamaño de cada fotograma: el máximo que cabe en su panel, respetando la proporción
        ow, oh = motor.output_dims(self.info, self.s)
        aw = max(self.winfo_width() // 2 - 60, 240)
        ah = max(self.winfo_height() - 250, 160)
        k = min(aw / ow, ah / oh)
        disp = (max(int(ow * k) // 2 * 2, 2), max(int(oh * k) // 2 * 2, 2))
        threading.Thread(target=self._grab, args=(seq, self._pos(), bool(self.zoom.get()), disp),
                         daemon=True).start()

    def _frame(self, path: Path, t: float, zoom: bool, tmp: Path, ref_dims, disp) -> Path | None:
        ow, oh = ref_dims
        vf = f"scale={ow}:{oh}:flags=bicubic"
        if zoom:
            vf += ",crop=iw/3:ih/3:iw/3:ih/3"
        dw, dh = disp
        vf += f",scale={dw}:{dh}:flags=lanczos"
        r = subprocess.run([motor.FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                            "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1", "-vf", vf,
                            str(tmp)], capture_output=True, creationflags=motor.CREATE_NO_WINDOW,
                           stdin=subprocess.DEVNULL, timeout=60)
        return tmp if r.returncode == 0 and tmp.exists() else None

    def _grab(self, seq: int, t: float, zoom: bool, disp):
        from PIL import Image
        dims = motor.output_dims(self.info, self.s)
        tag = f"{os.getpid()}_{int(time.time() * 1000)}"
        results = []
        for k, (path, tt) in enumerate(((self.info.path, t + max(self.s.trim_start, 0.0)),
                                        (self.out_path, t))):
            tmp = Path(tempfile.gettempdir()) / f"crisalida_cmp_{tag}_{k}.png"
            try:
                p = self._frame(path, tt, zoom, tmp, dims, disp)
                img = Image.open(p).copy() if p else None
            except Exception:
                img = None
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            results.append(img)
        self._q.put((seq, results))  # la ventana lo recoge en su hilo (tkinter no es multihilo)

    def _poll(self):
        if not self._alive:
            return
        try:
            while True:
                seq, imgs = self._q.get_nowait()
                self._show(seq, imgs)
        except queue.Empty:
            pass
        self.after(120, self._poll)

    def _show(self, seq: int, imgs):
        if not self._alive or seq != self._seq:
            return
        for k, img in enumerate(imgs):
            if img is None:
                from PIL import Image
                self._blank = ctk.CTkImage(Image.new("RGB", (2, 2), (27, 29, 36)), size=(2, 2))
                self.lbl[k].configure(text="No se pudo leer el fotograma", image=self._blank)
                continue
            ci = ctk.CTkImage(light_image=img, dark_image=img, size=img.size)
            self._imgs[k] = ci
            self.lbl[k].configure(image=ci, text="")


class ResumenFinal(ctk.CTkToplevel):
    """Resumen al terminar un lote: espacio ahorrado, tiempos, errores y omitidos."""

    def __init__(self, parent, pal: dict, results: list[dict], elapsed: float, dest: str,
                 cancelled: bool = False):
        super().__init__(parent)
        self.title("Resumen")
        _place(self, 860, 620)
        self.minsize(700, 480)
        self.configure(fg_color=pal["BG"])
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        f_t = ctk.CTkFont(family="Segoe UI", size=20, weight="bold")
        f_l = ctk.CTkFont(family="Segoe UI", size=12)
        f_b = ctk.CTkFont(family="Segoe UI", size=13, weight="bold")

        done = [r for r in results if r["state"] == "ok"]
        fails = [r for r in results if r["state"] == "fail"]
        skips = [r for r in results if r["state"] == "skip"]
        src = sum(r["src"] for r in done)
        out = sum(r["out"] for r in done)
        saved = src - out

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        head = "Conversión cancelada" if cancelled else "¡Conversión terminada!"
        ctk.CTkLabel(self, text=head, font=f_t, text_color=pal["TEXT"], anchor="w").grid(
            row=0, column=0, sticky="ew", padx=24, pady=(20, 8))

        cards = ctk.CTkFrame(self, fg_color="transparent")
        cards.grid(row=1, column=0, sticky="ew", padx=24)
        cards.grid_columnconfigure((0, 1, 2, 3), weight=1, uniform="c")
        if saved >= 0:
            big = fmt_size(saved)
            sub = f"ahorrados ({saved / src * 100:.0f}% menos)" if src else "ahorrados"
        else:
            big = "+" + fmt_size(-saved)
            sub = "más que los originales"
        stats = [(big, sub, pal["OK"] if saved >= 0 else pal["WARN"]),
                 (f"{len(done)}", "convertidos", pal["TEXT"]),
                 (f"{len(fails)}", "con error", pal["ERR"] if fails else pal["MUTED"]),
                 (fmt_time(elapsed), "de trabajo", pal["TEXT"])]
        for i, (a, b, col) in enumerate(stats):
            c = ctk.CTkFrame(cards, fg_color=pal["CARD"], corner_radius=14)
            c.grid(row=0, column=i, sticky="ew", padx=4, pady=4)
            ctk.CTkLabel(c, text=a, font=ctk.CTkFont(family="Segoe UI", size=22, weight="bold"),
                         text_color=col).pack(padx=14, pady=(12, 0))
            ctk.CTkLabel(c, text=b, font=f_l, text_color=pal["MUTED"]).pack(padx=14, pady=(0, 12))
        if done:
            ctk.CTkLabel(self, text=f"Los originales pesaban {fmt_size(src)}; ahora los "
                                    f"convertidos pesan {fmt_size(out)}.",
                         font=f_l, text_color=pal["MUTED"], anchor="w").grid(
                row=3, column=0, sticky="ew", padx=28, pady=(6, 0))

        box = ctk.CTkTextbox(self, fg_color=pal["CARD"], text_color=pal["TEXT"], corner_radius=12,
                             font=ctk.CTkFont(family="Consolas", size=12), wrap="none")
        box.grid(row=2, column=0, sticky="nsew", padx=28, pady=(10, 4))
        lines = []
        if done:
            lines.append("CONVERTIDOS")
            for r in done:
                v = f"  calidad {r['vmaf']:.0f}" if r.get("vmaf") is not None else ""
                lines.append(f"  ✓ {r['name']}\n      {fmt_size(r['src'])} → {fmt_size(r['out'])} "
                             f"({r['out'] / r['src'] * 100:.0f}%)  ·  {fmt_time(r['secs'])}{v}"
                             if r["src"] else f"  ✓ {r['name']}")
        if fails:
            lines += ["", "CON ERROR"]
            for r in fails:
                lines.append(f"  ✗ {r['name']}\n      {r.get('msg', '')}")
        if skips:
            lines += ["", "OMITIDOS"]
            for r in skips:
                lines.append(f"  – {r['name']}   ({r.get('msg', '')})")
        box.insert("1.0", "\n".join(lines) if lines else "No se procesó ningún video.")
        box.configure(state="disabled")

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.grid(row=4, column=0, sticky="e", padx=24, pady=(8, 18))
        if dest and Path(dest).is_dir():
            ctk.CTkButton(btns, text="Abrir carpeta de destino", width=190, height=36,
                          corner_radius=10, fg_color=pal["ACCENT"],
                          hover_color=pal["ACCENT_HOVER"], font=f_b,
                          command=lambda: os.startfile(dest)).pack(side="left", padx=6)
        ctk.CTkButton(btns, text="Cerrar", width=110, height=36, corner_radius=10,
                      fg_color=pal["CARD2"], hover_color="#2E323D", text_color=pal["TEXT"],
                      font=f_l, command=self.destroy).pack(side="left")
        _front(self, parent)

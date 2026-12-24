"""Subtítulos animados estilo 'shorts' en formato ASS para quemarlos con ffmpeg.

Estilos:
- karaoke : bloques de 2-3 palabras, la que suena se ilumina (pastel)
- palabra : UNA palabra cada vez, colores que se alternan (lo que se aprende de tus clips)
- limpio  : bloques simples en blanco
- ninguno
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .transcribe import Word

W, H = 1080, 1920

WHITE = "&H00FFFFFF"
INK = "&H00402B3A"            # morado muy oscuro para contorno (estilo Chispa)
BLACK = "&H00000000"
PASTEL_YELLOW = "&H0079E6FF"
PASTEL_PINK = "&H00DDC8FF"
PASTEL_MINT = "&H00DCF0C1"
HIGHLIGHTS = [PASTEL_YELLOW, PASTEL_PINK, PASTEL_MINT]


def hex_to_ass(hx: str) -> str:
    hx = hx.lstrip("#")
    r, g, b = hx[0:2], hx[2:4], hx[4:6]
    return f"&H00{b}{g}{r}".upper()


@dataclass
class Look:
    mode: str = "karaoke"                 # karaoke | palabra | limpio | ninguno
    font: str = "Arial Black"
    size: int = 86
    sub_y: int = 1290                      # centro vertical en px (1920 de alto)
    colors: list = field(default_factory=lambda: ["#FFFFFF"])
    outline: str = INK
    hook: str = ""
    hook_style: str = "caja"              # caja (Chispa) | texto (título blanco con contorno, como el tuyo)
    title_y: int = 520
    ph: int = H                            # alto del lienzo de subtítulos (ancho siempre 1080): 1920 en 9:16, 1350 en 4:5
    censor: bool = False                  # tapar media palabra de las groserías

    def set_canvas(self, ph: int) -> "Look":
        """Pasa las posiciones (y el tamaño aprendido) al alto de otro lienzo, p. ej. 4:5 = 1350."""
        f = ph / self.ph
        self.sub_y = int(self.sub_y * f); self.title_y = int(self.title_y * f)
        if self.font == "Bangers":          # tamaño aprendido = fracción de la altura de tus clips
            self.size = int(self.size * f)
        self.ph = ph
        return self

    @classmethod
    def from_profile(cls, visual: dict, mode: str, hook: str) -> "Look":
        lk = cls(mode="karaoke" if mode == "mio" else mode, hook=hook)
        if visual and visual.get("sub_y"):
            lk.font = "Bangers"
            lk.sub_y = int(visual["sub_y"] * H)
            # en Bangers la altura de mayúscula (con contorno) ≈ 52 % del tamaño de fuente
            lk.size = int(min(220, max(80, visual.get("sub_h", 0.045) * H / 0.52)))
            lk.colors = visual.get("sub_colors") or ["#FFFFFF"]
            lk.outline = BLACK
            if mode == "mio":
                lk.mode = "palabra" if visual.get("one_word") else "karaoke"
            if visual.get("title_overlay"):
                lk.hook_style = "texto"
                lk.title_y = int(visual.get("title_y", 0.27) * H)
        return lk


def _ts(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600); m = int(t % 3600 // 60); s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _esc(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def _chunks(words: list[Word], max_chars: int = 16, max_words: int = 3, max_gap: float = 0.6) -> list[list[Word]]:
    out, cur = [], []
    for w in words:
        if cur and (len(" ".join(x.text for x in cur + [w])) > max_chars or len(cur) >= max_words
                    or w.start - cur[-1].end > max_gap or cur[-1].text.endswith((".", "?", "!"))):
            out.append(cur); cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return out


def _clean_word(t: str) -> str:
    return t.strip(" ,.;:¿?¡!\"'…")


def build_ass(words: list[Word], clip_start: float, clip_end: float, look: Look) -> str:
    bold = 0 if look.font == "Bangers" else -1
    outline_w = 5 if look.font == "Bangers" else 7
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {look.ph}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Sub,{look.font},{look.size},{WHITE},{WHITE},{look.outline},&H96000000,{bold},0,0,0,100,100,2,0,1,{outline_w},4,5,60,60,0,1
Style: Hook,Arial Black,64,{INK},{INK},{PASTEL_PINK},&H00402B3A,-1,0,0,0,100,100,1,0,3,22,0,8,90,90,170,1
Style: Title,{look.font},{int(look.size * 0.85)},{WHITE},{WHITE},{BLACK},&H96000000,{bold},0,0,0,100,100,1,0,1,{outline_w},3,5,80,80,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    dur = clip_end - clip_start
    from .censor import mask_text
    cz = mask_text if look.censor else (lambda s: s)
    if look.hook:
        if look.hook_style == "texto":
            lines.append(f"Dialogue: 2,{_ts(0)},{_ts(min(3.5, dur))},Title,,0,0,0,,"
                         f"{{\\pos({W // 2},{look.title_y})\\frz3\\fad(120,200)}}{_esc(cz(look.hook))}")
        else:
            lines.append(f"Dialogue: 2,{_ts(0)},{_ts(min(3.8, dur))},Hook,,0,0,0,,"
                         f"{{\\fad(150,250)\\t(0,180,\\fscx106\\fscy106)\\t(180,320,\\fscx100\\fscy100)}}{_esc(cz(look.hook))}")
    if look.mode == "ninguno":
        return header + "\n".join(lines) + "\n"

    ws = [w for w in words if w.end > clip_start and w.start < clip_end]
    pos = f"\\pos({W // 2},{look.sub_y})"
    if look.mode == "palabra":
        cols = [hex_to_ass(c) for c in look.colors] or [WHITE]
        for i, w in enumerate(ws):
            txt = _esc(cz(_clean_word(w.text)).upper())
            if not txt:
                continue
            s = w.start - clip_start
            e = (ws[i + 1].start - clip_start) if i + 1 < len(ws) and ws[i + 1].start - w.end < 0.5 else w.end - clip_start + 0.15
            e = max(e, s + 0.12)
            col = cols[i % len(cols)]
            lines.append(f"Dialogue: 1,{_ts(s)},{_ts(e)},Sub,,0,0,0,,{{{pos}\\c{col}\\fscx85\\fscy85"
                         f"\\t(0,70,\\fscx106\\fscy106)\\t(70,130,\\fscx100\\fscy100)}}{txt}")
        return header + "\n".join(lines) + "\n"

    chunks = _chunks(ws)
    for ci, ch in enumerate(chunks):
        c_start = ch[0].start - clip_start
        c_end = (ch[-1].end - clip_start) + 0.08
        if ci + 1 < len(chunks):  # nunca solapar con el siguiente bloque
            c_end = min(c_end, chunks[ci + 1][0].start - clip_start)
        texts = [_esc(cz(w.text).upper()) for w in ch]
        if look.mode == "limpio":
            lines.append(f"Dialogue: 1,{_ts(c_start)},{_ts(c_end)},Sub,,0,0,0,,{{{pos}\\fad(60,40)}}{' '.join(texts)}")
            continue
        hl = hex_to_ass(look.colors[ci % len(look.colors)]) if look.font == "Bangers" and look.colors != ["#FFFFFF"] \
            else HIGHLIGHTS[ci % len(HIGHLIGHTS)]
        for k, w in enumerate(ch):
            s = w.start - clip_start if k else c_start
            e = (ch[k + 1].start - clip_start) if k + 1 < len(ch) else c_end
            if e <= s:
                continue
            parts = []
            for m, t in enumerate(texts):
                if m == k:
                    parts.append(f"{{\\c{hl}\\fscx112\\fscy112}}{t}{{\\c{WHITE}\\fscx100\\fscy100}}")
                else:
                    parts.append(t)
            pop = "\\t(0,90,\\fscx108\\fscy108)\\t(90,160,\\fscx100\\fscy100)" if k == 0 else ""
            lines.append(f"Dialogue: 1,{_ts(s)},{_ts(e)},Sub,,0,0,0,,{{{pos}{pop}}}{' '.join(parts)}")
    return header + "\n".join(lines) + "\n"

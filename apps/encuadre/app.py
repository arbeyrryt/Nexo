"""Encuadre (antes «Selector de miniaturas») - aplicacion de escritorio (ventana propia, sin navegador).
FFmpeg + numpy: analisis en paralelo a 30 fps, HUD detectado en cada video, revision detallada (nitidez, sujeto,
composicion, color) y perfiles aprendidos de tus miniaturas; titulos y descripciones con voz (Whisper) y Qwen.
No necesita ningun otro programa abierto."""
import nexo_rutas  # noqa: F401  (carpetas de Nexo)
import base64, json, os, random, re, shutil, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
import nexo_rutas
import ia_local

AQUI = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
DATOS = os.path.join(tempfile.gettempdir(), "nexo_encuadre_datos")
CARPETA_APP = ia_local.CARPETA_APP
PERFIL_RUTA = os.path.join(CARPETA_APP, "perfil.npz")   # formato viejo (se migra)
PERFILES_DIR = os.path.join(CARPETA_APP, "perfiles")
CONFIG_RUTA = os.path.join(CARPETA_APP, "config.json")
W, H = 256, 144
SINVENTANA = getattr(subprocess, "CREATE_NO_WINDOW", 0)
JOBS, VENTANA, PERFIL = {}, [], {}
HILOS = max(2, (os.cpu_count() or 4) - 2)
EXT_IMG = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
DENSO_HASTA = 600  # segundos: hasta aqui se revisan varios fotogramas por segundo
N_OPCIONES = 20    # miniaturas que se muestran por formato
USAR_GPU = True    # decodificar parte del video con la tarjeta de video (si falla, se usa el procesador)
PERFIL_IA = "__ia__"   # ya no existe («El que crea mejor la IA»): si quedo guardado, se ignora


class Cancelado(Exception):
    pass


class Job:
    def __init__(s, ruta=""):
        s.id, s.ruta, s.t0, s.fin = uuid.uuid4().hex[:8], ruta, time.time(), None
        s.msg, s.pct, s.done, s.error, s.cancelado, s.result, s.procs = "Preparando...", 0, False, None, False, None, []
        s.av, s.info, s.aviso = [0.0, 0.0], {}, ""
        s.usa_audio, s.pct_base, s.pct_span, s._avance = False, 0, 100, [0.0]
        s.orden, s.imgdata, s.texto = {}, "", None
        s.pausado, s.pausa_ini, s.en_pausa = False, None, 0.0
        s.ia = ""   # que IA (o algoritmo) esta trabajando ahora, para mostrarlo junto a la tarea
        s.hud = None   # donde esta el HUD en este video (mapa 90x160), si se pudo detectar
        s.en_cola = False   # esperando su turno: todavia no usa la IA ni cuenta tiempo
        s.ligados = []      # trabajos que se hacen de paso (precalentar el siguiente video): se pausan y cancelan con este

    def _suspender(s, on):
        """Congela (o reanuda) de verdad los programas externos de este trabajo (ffmpeg, generador, Whisper) en Windows."""
        try:
            import ctypes
            k32, nt = ctypes.windll.kernel32, ctypes.windll.ntdll
            for p in list(s.procs):
                if p.poll() is not None:
                    continue
                h = k32.OpenProcess(0x0800, False, p.pid)   # PROCESS_SUSPEND_RESUME
                if h:
                    (nt.NtSuspendProcess if on else nt.NtResumeProcess)(h)
                    k32.CloseHandle(h)
        except Exception:
            pass

    def pausar(s, valor):
        for h in list(s.ligados):
            h.pausar(valor)
        if valor and not s.pausado:
            s.pausa_ini, s.pausado = time.time(), True
            s._suspender(True)
        elif not valor and s.pausado:
            s._suspender(False)
            s.en_pausa += time.time() - (s.pausa_ini or time.time())
            s.pausado, s.pausa_ini = False, None

    def elapsed(s):
        if s.en_cola:
            return 0.0
        ahora = s.fin or time.time()
        return ahora - s.t0 - s.en_pausa - ((ahora - s.pausa_ini) if (s.pausado and s.pausa_ini) else 0)

    def check(s):
        while s.pausado and not s.cancelado:   # en pausa: espera aqui hasta que lo reanuden o lo cancelen
            time.sleep(.2)
        if s.cancelado:
            raise Cancelado()

    def matar(s):
        s.cancelado = True
        for h in list(s.ligados):
            h.matar()
        if s.pausado:
            s._suspender(False)   # un programa congelado no muere hasta que se reanuda
        for p in list(s.procs):
            try:
                p.kill()
            except Exception:
                pass


def sel30(job):
    """Videos de mas de 45 fps: solo se leen los fotogramas pares (equivale a 30 fps) para ir mas rapido."""
    return "select='not(mod(n\\,2))'," if getattr(job, "f60", False) else ""


def fps_video(ruta):
    try:
        r = correr(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=avg_frame_rate", "-of",
                    "csv=p=0", ruta], capture_output=True, text=True)
        a, b = r.stdout.strip().split("/")
        return float(a) / float(b or 1)
    except Exception:
        return 0.0


def giro(job):
    """Videos verticales (Shorts ya editados): se giran 90 grados para analizarlos sin aplastarlos."""
    return "transpose=1," if getattr(job, "girar", False) else ""


def correr(cmd, **kw):
    return subprocess.run(cmd, creationflags=SINVENTANA, **kw)


def duracion(ruta):
    r = correr(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", ruta],
               capture_output=True, text=True)
    return float(r.stdout.strip())


def tiene_audio(ruta):
    r = correr(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", ruta],
               capture_output=True, text=True)
    return bool(r.stdout.strip())


# ----------------------------------------------------------------------------- caracteristicas de imagen
def perfil_viejo():
    """True si el perfil elegido se entreno con la version anterior (vector de 79 numeros)."""
    return bool(PERFIL) and PERFIL.get("ver", 1) < 2


def analiza_frame(a):
    """a: imagen RGB 144x256x3 uint8 -> (12 caracteristicas, vector para el perfil y para que las opciones sean distintas).
    El vector es el de la version 2 (rasgos2) salvo que el perfil elegido sea de la version anterior."""
    if not perfil_viejo():
        return caracteristicas(a), rasgos2(a)
    return analiza_frame_v1(a)


def caracteristicas(a):
    return analiza_frame_v1(a, solo_feats=True)


def _a128(a):
    """Imagen -> 72x128x3 float32 (promedio de bloques, asi da igual si viene de 256x144 o de 640x360)."""
    h, w = a.shape[:2]
    if (h, w) == (144, 256):
        return a.reshape(72, 2, 128, 2, 3).mean((1, 3), dtype=np.float32)
    if (h, w) == (360, 640):
        return a.reshape(72, 5, 128, 5, 3).mean((1, 3), dtype=np.float32)
    fy, fx = np.arange(72) * h // 72, np.arange(128) * w // 128
    return a[fy][:, fx].astype(np.float32)


def rasgos2(a):
    """Lo que aprende el perfil de una imagen (168 numeros): luz, contraste y color por zonas (3x3), colores dominantes,
    reparto de la luz, direccion y fuerza de los bordes por zonas, nitidez, viveza del color y donde esta lo que llama la
    atencion. Sirve igual para tus miniaturas y para los fotogramas del video."""
    f = _a128(a) / 255.0
    r, g, b = f[..., 0], f[..., 1], f[..., 2]
    y = .299 * r + .587 * g + .114 * b
    cb, cr = b - y, r - y
    mx, mn = f.max(2), f.min(2)
    s = (mx - mn) / np.maximum(mx, 1e-3)
    z = lambda c: c[:, :126].reshape(3, 24, 3, 42)
    Y3 = z(y)
    zonas = np.concatenate([Y3.mean((1, 3)).ravel(), Y3.std((1, 3)).ravel(), z(cb).mean((1, 3)).ravel(),
                            z(cr).mean((1, 3)).ravel(), z(s).mean((1, 3)).ravel()])                    # 45
    d = np.maximum(mx - mn, 1e-6)
    hh = np.where(mx == r, ((g - b) / d) % 6, np.where(mx == g, (b - r) / d + 2, (r - g) / d + 4)) / 6
    vivo = (s > .2) & (mx > .15)
    cod = np.minimum(11, (hh * 12).astype(int)) * 2 + (s > .5)
    tonos = np.bincount(cod[vivo], minlength=24).astype(np.float32) / y.size                           # 24
    luz = np.histogram(y, bins=8, range=(0, 1))[0].astype(np.float32) / y.size                         # 8
    gx, gy = np.zeros_like(y), np.zeros_like(y)
    gx[:, 1:-1] = y[:, 2:] - y[:, :-2]
    gy[1:-1] = y[2:] - y[:-2]
    mag = np.hypot(gx, gy)
    ang = (np.arctan2(gy, gx) % np.pi) / np.pi
    ori = np.bincount(np.minimum(7, (ang * 8).astype(int)).ravel(), weights=mag.ravel(), minlength=8).astype(np.float32)
    ori /= ori.sum() + 1e-6                                                                            # 8
    bordes = mag.reshape(4, 18, 8, 16).mean((1, 3)).ravel()                                           # 32
    reparto = y.reshape(4, 18, 8, 16).mean((1, 3)).ravel()
    reparto = reparto - reparto.mean()                                                                 # 32
    lap = 4 * y[1:-1, 1:-1] - y[1:-1, :-2] - y[1:-1, 2:] - y[:-2, 1:-1] - y[2:, 1:-1]
    rg, ybv = r - g, .5 * (r + g) - b
    yy = y.reshape(36, 2, 64, 2).mean((1, 3))
    Fq = np.fft.fft2(yy - yy.mean())
    A = np.log(np.abs(Fq) + 1e-6)
    Sm = np.abs(np.fft.ifft2(np.exp(A - _caja(A, 1) + 1j * np.angle(Fq)))) ** 2
    Sm = _caja(_caja(Sm, 2), 2)
    Sm /= Sm.sum() + 1e-12
    atencion = Sm[:, :63].reshape(3, 12, 3, 21).sum((1, 3)).ravel()                                   # 9
    est = np.array([s.mean(), s.std(), y.mean(), y.std(), np.log1p(lap.var() * 1e3),
                    np.hypot(rg.std(), ybv.std()) + .3 * np.hypot(rg.mean(), ybv.mean()), (y < .1).mean(), (y > .95).mean(),
                    mag.mean(), np.sort(Sm.ravel())[::-1][:Sm.size // 10].sum()], np.float32)              # 10
    return np.concatenate([zonas, tonos, luz, ori, bordes, reparto, atencion, est]).astype(np.float32)


def analiza_frame_v1(a, solo_feats=False):
    """a: imagen RGB HxWx3 uint8 -> (12 caracteristicas, vector de 79 dimensiones de los perfiles viejos)."""
    f = a.astype(np.float32)
    r, g, b = f[..., 0], f[..., 1], f[..., 2]
    y = .299 * r + .587 * g + .114 * b
    mx, mn = f.max(2), f.min(2)
    d = mx - mn
    s = d / np.maximum(mx, 1)
    lap = 4 * y[1:-1, 1:-1] - y[1:-1, :-2] - y[1:-1, 2:] - y[:-2, 1:-1] - y[2:, 1:-1]
    e = (np.abs(y[1:-1, 2:] - y[1:-1, :-2]) + np.abs(y[2:, 1:-1] - y[:-2, 1:-1])) > 40
    h, w = e.shape
    plano = y[:H // 8 * 8, :W // 8 * 8].reshape(H // 8, 8, W // 8, 8).var(axis=(1, 3))
    dd = np.maximum(d, 1e-6)
    hh = np.where(mx == r, ((g - b) / dd) % 6, np.where(mx == g, (b - r) / dd + 2, (r - g) / dd + 4))
    masc = (s > .25) & (mx > 60)
    hist = np.zeros(12, np.float32)
    ent = 0.0
    if masc.any():
        hist = np.bincount(np.minimum(11, (hh * 2).astype(int))[masc], minlength=12).astype(np.float32) / masc.sum()
        if masc.mean() > .05:
            p = hist[hist > 0]
            ent = float(-(p * np.log2(p)).sum() / 3.58)
    verde = float(((hh >= .85) & (hh <= 2.9) & (s > .2) & (mx > 30)).mean())
    fuego = float(((r > 225) & (g > 150) & (b < 190) & (r - b > 50)).mean())
    ym = float(y.mean())
    feats = np.array([lap.var(), s.mean(), y.std(), e.mean(),
                      e[int(h * .2):int(h * .8), int(w * .25):int(w * .75)].mean(), ent,
                      1 - min(1, abs(ym - 120) / 120), (y < 25).mean(), (y > 242).mean(), (plano < 6).mean(),
                      fuego, verde], np.float32)
    if solo_feats:
        return feats
    lum = y.reshape(4, H // 4, 8, W // 8).mean((1, 3)).ravel() / (ym + 1)
    bordes = e[:140, :248].reshape(4, 35, 8, 31).mean((1, 3)).ravel()
    vec = np.concatenate([lum, bordes, hist, [s.mean(), y.std() / 64, e.mean() * 4]]).astype(np.float32)
    return feats, vec


# ----------------------------------------------------------------------------- lectura de fotogramas clave en paralelo
def escanear(job, dur):
    """Videos cortos (hasta 10 min): se decodifican todos los fotogramas y se toman de 2 a 4 por segundo.
    Videos largos: un fotograma clave cada ~2 s. En ambos casos el video se reparte entre varios procesos de FFmpeg.
    -> (tiempos, caracteristicas, vectores, luz en chiquito para encontrar el HUD)"""
    denso = dur <= DENSO_HASTA
    if denso:
        fps = max(2.0, min(4.0, 1200.0 / max(dur, 1)))
        n = max(1, min(HILOS, int(dur / 4)))
        vf = giro(job) + "fps=%g,scale=%d:%d,showinfo" % (fps, W, H)
        previo = []
    else:
        fps = 0.5
        n = HILOS if dur > 90 else 1
        vf = "select='isnan(prev_selected_t)+gte(t-prev_selected_t\\,2)'," + giro(job) + "scale=%d:%d,showinfo" % (W, H)
        previo = ["-skip_frame", "nokey"]
    seg = dur / n
    parte = [None] * n
    nb = W * H * 3

    def uno(k, gpu=None):
        ini = k * seg
        if gpu is None:  # videos cortos: la mitad de los trozos los decodifica la tarjeta de video, la otra mitad el procesador
            gpu = denso and USAR_GPU and k % 2 == 0
        hw = ["-hwaccel", "auto"] if gpu else []
        cmd = (["ffmpeg", "-hide_banner", "-nostats"] + hw + previo + ["-ss", "%.3f" % ini, "-t", "%.3f" % seg,
               "-i", job.ruta, "-an", "-sn", "-vf", vf, "-fps_mode", "vfr", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=SINVENTANA)
        job.procs.append(p)
        tiempos, F, V, L = [], [], [], []

        def leer_err():
            for linea in p.stderr:
                m = re.search(rb"pts_time:\s*([0-9.]+)", linea)
                if m:
                    tiempos.append(float(m.group(1)))

        th = threading.Thread(target=leer_err, daemon=True)
        th.start()
        while True:
            job.check()
            buf = p.stdout.read(nb)
            if len(buf) < nb:
                break
            a = np.frombuffer(buf, np.uint8).reshape(H, W, 3)
            ft, vc = analiza_frame(a)
            F.append(ft); V.append(vc); L.append(luz_chica(a))
            if tiempos:
                job._avance[k] = min(1.0, tiempos[-1] / seg)
        p.wait()
        th.join(timeout=5)
        job.check()
        if gpu and p.returncode != 0 and len(F) < 0.9 * seg * fps:
            return uno(k, False)  # la tarjeta no pudo con este video: se repite con el procesador
        m = min(len(tiempos), len(F))
        job._avance[k] = 1.0
        bien = [j for j in range(m) if tiempos[j] + ini >= 0]
        parte[k] = ([tiempos[j] + ini for j in bien], [F[j] for j in bien], [V[j] for j in bien], [L[j] for j in bien])

    job._avance = [0.0] * n
    ts_all, F_all, V_all, L_all = [], [], [], []
    with ThreadPoolExecutor(n) as ex:
        futs = [ex.submit(uno, k) for k in range(n)]
        while not all(f.done() for f in futs):
            job.av[0] = sum(job._avance) / n
            job.pct = 55 * job.av[0]
            time.sleep(.3)
        for f in futs:
            f.result()
    job.av[0] = 1.0
    for ts, F, V, L in parte:
        k = min(len(ts), len(F))
        ts_all += ts[:k]; F_all += F[:k]; V_all += V[:k]; L_all += L[:k]
    if not ts_all:
        return np.array([]), np.zeros((0, 12)), np.zeros((0, 1)), []
    o = np.argsort(ts_all)
    return np.array(ts_all)[o], np.array(F_all)[o], np.array(V_all)[o], [L_all[i] for i in o]


def luz_chica(a):
    """144x256x3 -> 72x128 de luz (uint8): con esto se busca lo que nunca cambia en el video (el HUD)."""
    c = a[::2, ::2].astype(np.uint16)
    return ((c[..., 0] * 77 + c[..., 1] * 150 + c[..., 2] * 29) >> 8).astype(np.uint8)


def _dilatar(b, r=1):
    P = np.pad(b, r)
    out = np.zeros_like(b)
    for dy in range(2 * r + 1):
        for dx in range(2 * r + 1):
            out |= P[dy:dy + b.shape[0], dx:dx + b.shape[1]]
    return out


def mascara_hud(L):
    """El HUD (vida, mapa, marcador, textos fijos, tu avatar) casi no cambia en todo el video y tiene bordes marcados;
    el juego si cambia. Se buscan los pixeles quietos con bordes en cientos de fotogramas. -> mapa PHxPW (1 = HUD) o None."""
    if not L or len(L) < 24:
        return None
    idx = np.linspace(0, len(L) - 1, min(len(L), 500)).astype(int)
    A = np.stack([L[i] for i in idx]).astype(np.float32)
    sd, m = A.std(0), A.mean(0)
    g = np.zeros_like(m)
    g[:, 1:-1] = np.abs(m[:, 2:] - m[:, :-2])
    g[1:-1] = np.maximum(g[1:-1], np.abs(m[2:] - m[:-2]))
    hud = (sd < 10) & (g > 14)
    hud = _dilatar(_dilatar(hud))
    frac = float(hud.mean())
    if frac < .002 or frac > .30:     # nada fijo, o el video casi no se mueve (no se puede saber que es HUD)
        return None
    fy, fx = np.arange(PH) * 72 // PH, np.arange(PW) * 128 // PW
    return hud[fy][:, fx].astype(np.float32)


def frames_por_saltos(job, dur):
    """Plan B: video casi sin fotogramas clave -> saltos en paralelo."""
    n = min(1500, max(12, int(dur / 5)))
    pasos = [dur * (.02 + .96 * i / (n - 1)) for i in range(n)]

    def uno(t):
        out, _ = ffrun(job, ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", "%.3f" % t, "-i", job.ruta, "-frames:v", "1",
                             "-an", "-vf", giro(job) + "scale=%d:%d" % (W, H), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        if len(out) != W * H * 3:
            return None
        a = np.frombuffer(out, np.uint8).reshape(H, W, 3)
        return (t,) + analiza_frame(a) + (luz_chica(a),)

    ts, F, V, L = [], [], [], []
    with ThreadPoolExecutor(HILOS) as ex:
        for i, res in enumerate(ex.map(uno, pasos)):
            if res:
                ts.append(res[0]); F.append(res[1]); V.append(res[2]); L.append(res[3])
            job.av[0] = (i + 1) / n
            job.pct = 55 * job.av[0]
    return np.array(ts), np.array(F), np.array(V), L


# ----------------------------------------------------------------------------- disparos (pista interna, por sonido)
def eventos_audio(db, n_max=40):
    """db: nivel en dB cada 10 ms. Devuelve los disparos y explosiones (subidas bruscas y cortas del sonido).
    La voz (gritos, risas) ya no cuenta: elegia momentos sin nada que ver."""
    n = len(db)
    seg = 100
    m = n // seg
    if m < 3:
        return []
    bm = np.median(db[:m * seg].reshape(m, seg), axis=1)
    win = min(31, m if m % 2 == 1 else m - 1)
    pad = win // 2
    base = np.median(sliding_window_view(np.pad(bm, (pad, pad), mode="edge"), win), axis=1)
    base = np.pad(np.repeat(base, seg), (0, n - m * seg), mode="edge")
    pre = np.full(n, -200, np.float32)
    for s_ in range(5, 31):
        pre[s_:] = np.maximum(pre[s_:], db[:-s_])
    rapida = db - np.concatenate([np.full(2, db[0], np.float32), db[:-2]])
    cima = np.ones(n, bool)
    for s_ in range(1, 9):
        cima[s_:] &= db[s_:] >= db[:-s_]
        cima[:-s_] &= db[:-s_] >= db[s_:]
    disparo = (db - pre >= 12) & (rapida >= 9) & (db - base >= 12) & cima
    ev = [{"t": i / 100.0, "s": float(np.clip((db[i] - base[i]) / 35, 0, 1))} for i in np.flatnonzero(disparo)]
    ev.sort(key=lambda e: -e["s"])
    sel = []
    for e in ev:
        if all(abs(e["t"] - o["t"]) > 2.0 for o in sel):
            sel.append(e)
        if len(sel) >= n_max:
            break
    return sel


def escanear_audio(job, dur):
    HOP = 160
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", job.ruta, "-vn", "-ac", "1", "-ar", "16000",
           "-f", "s16le", "pipe:1"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=SINVENTANA)
    job.procs.append(p)
    rms, resto = [], b""
    while True:
        job.check()
        buf = p.stdout.read(32000 * 10)
        if not buf:
            break
        buf = resto + buf
        n = len(buf) // (2 * HOP) * (2 * HOP)
        resto = buf[n:]
        if n == 0:
            continue
        a = np.frombuffer(buf[:n], np.int16).astype(np.float32) / 32768
        rms.append(np.sqrt((a.reshape(-1, HOP) ** 2).mean(1) + 1e-12))
    p.wait()
    if not rms:
        return []
    db = (20 * np.log10(np.concatenate(rms) + 1e-6)).astype(np.float32)
    return eventos_audio(db)


# ----------------------------------------------------------------------------- perfil aprendido de tus miniaturas
def leer_imagen(ruta):
    r = correr(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", ruta, "-vf",
                "scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d" % (W, H, W, H),
                "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"], capture_output=True)
    return np.frombuffer(r.stdout, np.uint8).reshape(H, W, 3) if len(r.stdout) == W * H * 3 else None


def variaciones(a):
    """La imagen, su espejo y dos recortes al 88 % (arriba-izquierda y abajo-derecha): el perfil aprende lo que tienen
    en comun tus miniaturas y no un detalle exacto de cada una."""
    out = [a, np.ascontiguousarray(a[:, ::-1])]
    h, w = a.shape[:2]
    ch, cw = int(h * .88), int(w * .88)
    fy, fx = np.arange(h) * ch // h, np.arange(w) * cw // w
    for y0, x0 in ((0, 0), (h - ch, w - cw)):
        out.append(np.ascontiguousarray(a[y0:y0 + ch, x0:x0 + cw][fy][:, fx]))
    return out


def vectores_carpeta(job, carpeta, etiqueta, tope=1500):
    """-> (vectores de todas las variaciones, numero de imagen de cada vector)"""
    arch = []
    for raiz, _, nombres in os.walk(carpeta):
        arch += [os.path.join(raiz, x) for x in nombres if x.lower().endswith(EXT_IMG)]
    random.Random(0).shuffle(arch)
    arch = arch[:tope]
    X, grupo = [], []

    def uno(ruta):
        job.check()
        a = leer_imagen(ruta)
        return [rasgos2(v) for v in variaciones(a)] if a is not None else None

    with ThreadPoolExecutor(HILOS) as ex:
        for i, vs in enumerate(ex.map(uno, arch)):
            if vs is not None:
                X += vs
                grupo += [i] * len(vs)
            job.msg = "Leyendo %s: %d de %d" % (etiqueta, i + 1, len(arch))
            job.pct = job.pct_base + job.pct_span * (i + 1) / max(1, len(arch))
    return np.array(X, np.float32), np.array(grupo)


def ajustar_ridge(X, y, lam=5.0):
    wts = np.where(y > 0, .5 / max(1, (y > 0).sum()), .5 / max(1, (y < 0).sum())) * len(y)
    Xb = np.hstack([X, np.ones((len(X), 1))])
    A = Xb.T @ (Xb * wts[:, None]) + lam * np.eye(Xb.shape[1])
    return np.linalg.solve(A, Xb.T @ (wts * y))


def logistica(X, y, lam):
    """Regresion logistica con penalizacion L2 (metodo de Newton), con las dos clases pesando lo mismo. y: 0/1."""
    Xb = np.hstack([X, np.ones((len(X), 1))]).astype(np.float64)
    pesos = np.where(y > 0, .5 / max(1, (y > 0).sum()), .5 / max(1, (y <= 0).sum())) * len(y)
    R = lam * np.eye(Xb.shape[1])
    R[-1, -1] = 0
    w = np.zeros(Xb.shape[1])
    for _ in range(30):
        pr = 1 / (1 + np.exp(-np.clip(Xb @ w, -30, 30)))
        g = Xb.T @ (pesos * (pr - y)) + R @ w
        Hm = Xb.T @ (Xb * (pesos * pr * (1 - pr))[:, None]) + R + 1e-6 * np.eye(len(w))
        paso = np.linalg.solve(Hm, g)
        w -= paso
        if np.abs(paso).max() < 1e-6:
            break
    return w


def entrenar_perfil(job, buenas, descartes, nombre="Principal"):
    job.pct_base, job.pct_span = 0, 70 if descartes else 95
    P, gP = vectores_carpeta(job, buenas, "miniaturas buenas")
    nP = len(set(gP.tolist()))
    if nP < 5:
        raise RuntimeError("Necesito al menos 5 imagenes en la carpeta de buenas (encontre %d)." % nP)
    N, gN = np.zeros((0, P.shape[1]), np.float32), np.zeros(0, int)
    if descartes:
        job.pct_base, job.pct_span = 70, 25
        N, gN = vectores_carpeta(job, descartes, "fotogramas a descartar")
    nN = len(set(gN.tolist()))
    job.msg = "Entrenando..."
    X = np.vstack([P, N]) if len(N) else P
    mu = X.mean(0)
    sd = X.std(0)
    sd = np.maximum(sd, np.median(sd) * .3) + 1e-4       # que ningun numero casi constante pese de mas
    Z = (X - mu) / sd
    info = {"buenas": int(nP), "descartes": int(nN)}
    if nN >= 10:
        # clasificador: se prueba con 5 grupos de imagenes (todas las variaciones de una imagen van juntas) y se elige
        # la fuerza de la penalizacion que mejor acierta con imagenes que no vio
        y = np.concatenate([np.ones(len(P)), np.zeros(len(N))])
        gr = np.concatenate([gP, gN + 100000])
        ids = np.unique(gr)
        rnd = np.random.RandomState(0).permutation(len(ids))
        pliegue = {g: k % 5 for k, g in zip(rnd, ids)}
        f = np.array([pliegue[g] for g in gr])
        mejor = (-1.0, 10.0)
        for lam in (1.0, 3.0, 10.0, 30.0, 100.0):
            acc = []
            for k in range(5):
                te, tr = f == k, f != k
                if te.sum() == 0 or len(set(y[tr].tolist())) < 2:
                    continue
                w = logistica(Z[tr], y[tr], lam)
                pr = np.hstack([Z[te], np.ones((te.sum(), 1))]) @ w
                acc.append(float((((pr > 0) == (y[te] > 0)).astype(float) * np.where(y[te] > 0, .5 / max(1, y[te].sum()), .5 / max(1, (y[te] == 0).sum()))).sum()))
            if acc and np.mean(acc) > mejor[0]:
                mejor = (float(np.mean(acc)), lam)
        w = logistica(Z, y, mejor[1])
        datos = dict(modo="clasificador", mu=mu, sd=sd, w=w, P=np.zeros((0, Z.shape[1]), np.float32))
        info.update(modo="clasificador", precision=round(100 * max(0.0, mejor[0])))
    else:
        datos = dict(modo="similitud", mu=mu, sd=sd, w=np.zeros(1), P=Z[:len(P)].astype(np.float32))
        info.update(modo="similitud")
    os.makedirs(PERFILES_DIR, exist_ok=True)
    np.savez(ruta_perfil(nombre), ver=2, info_buenas=info["buenas"], info_desc=info["descartes"],
             info_prec=info.get("precision", -1), carpetas=json.dumps([buenas, descartes or ""]), **datos)
    ia_local.cambiar_config(perfil_activo=limpio_nombre(nombre))
    cargar_perfil()
    return info


def limpio_nombre(n):
    return re.sub(r'[\\/:*?"<>|]+', "_", (n or "Principal")).strip()[:60] or "Principal"


def ruta_perfil(n):
    return os.path.join(PERFILES_DIR, limpio_nombre(n) + ".npz")


def migrar_perfil_viejo():
    try:
        if os.path.isfile(PERFIL_RUTA) and not os.path.isdir(PERFILES_DIR):
            os.makedirs(PERFILES_DIR)
            shutil.move(PERFIL_RUTA, ruta_perfil("Principal"))
            ia_local.cambiar_config(perfil_activo="Principal")
    except Exception:
        pass


def listar_perfiles():
    out = []
    try:
        for f in sorted(os.listdir(PERFILES_DIR)):
            if f.lower().endswith(".npz"):
                try:
                    d = np.load(os.path.join(PERFILES_DIR, f), allow_pickle=False)
                    out.append({"nombre": f[:-4], "buenas": int(d["info_buenas"]), "descartes": int(d["info_desc"]),
                                "precision": int(d["info_prec"]), "modo": str(d["modo"]),
                                "ver": int(d["ver"]) if "ver" in d.files else 1})
                except Exception:
                    pass
    except OSError:
        pass
    return out


def cargar_perfil(nombre=None):
    """Carga el perfil activo (o el indicado). nombre '' = sin perfil."""
    PERFIL.clear()
    if nombre is None:
        nombre = ia_local.leer_config().get("perfil_activo")
        if nombre is None:
            nombre = "Principal" if os.path.isfile(ruta_perfil("Principal")) else ""
    if nombre == PERFIL_IA:      # el modo con IA se quito: se queda sin perfil
        ia_local.cambiar_config(perfil_activo="")
        return
    if not nombre:
        return
    try:
        d = np.load(ruta_perfil(nombre), allow_pickle=False)
        PERFIL.update(modo=str(d["modo"]), mu=d["mu"], sd=d["sd"], w=d["w"], P=d["P"], buenas=int(d["info_buenas"]),
                      descartes=int(d["info_desc"]), precision=int(d["info_prec"]), nombre=nombre,
                      ver=int(d["ver"]) if "ver" in d.files else 1,
                      carpetas=json.loads(str(d["carpetas"])) if "carpetas" in d.files else [])
    except Exception:
        PERFIL.clear()


def perfil_raw(V):
    """Que tanto se parece cada fotograma a tus miniaturas (mas alto = mas parecido)."""
    V = np.asarray(V, np.float32)
    if len(V) == 0:
        return np.zeros(0)
    Z = (V - PERFIL["mu"]) / PERFIL["sd"]
    if PERFIL["modo"] == "clasificador":
        return np.hstack([Z, np.ones((len(Z), 1))]) @ PERFIL["w"]
    P = PERFIL["P"]
    if PERFIL.get("ver", 1) >= 2:
        # cercania a las miniaturas buenas mas parecidas (promedio de las 5 mas cercanas)
        k = min(5, len(P))
        D = np.maximum((Z * Z).sum(1)[:, None] + (P * P).sum(1)[None] - 2 * Z @ P.T, 0)
        return -np.sqrt(np.sort(D, axis=1)[:, :k]).mean(1)
    Zn = Z / (np.linalg.norm(Z, axis=1, keepdims=True) + 1e-6)
    S = Zn @ P.T
    k = min(5, S.shape[1])
    return np.sort(S, axis=1)[:, -k:].mean(1)


def perfil_descarta(raw):
    """Con un perfil entrenado tambien con fotogramas que NO quieres: los que se parecen claramente a esos."""
    if PERFIL.get("modo") != "clasificador":
        return np.zeros(len(raw), bool)
    return raw < (-1.4 if PERFIL.get("ver", 1) >= 2 else -0.2)


# ----------------------------------------------------------------------------- puntuacion
class Puntuador:
    def __init__(self, F, V, opc):
        self.opc = opc
        self.ref = [np.sort(F[:, i]) for i in range(5)]
        self.perfil = bool(opc.get("perfil", True) and PERFIL)
        self.pref = np.sort(perfil_raw(V)) if self.perfil else None

    @staticmethod
    def _pr(ref, x):
        return np.searchsorted(ref, x, side="right") / max(1, len(ref))

    def __call__(self, F, V):
        c = F
        # la textura (pasto, ruido) no se premia tanto: una miniatura necesita un sujeto claro, no detalle por todas partes
        q = (.12 * self._pr(self.ref[0], c[:, 0]) + .20 * self._pr(self.ref[1], c[:, 1]) + .16 * self._pr(self.ref[2], c[:, 2])
             + .08 * self._pr(self.ref[3], c[:, 3]) + .14 * self._pr(self.ref[4], c[:, 4]) + .14 * c[:, 5] + .16 * c[:, 6])
        q = q * np.where(c[:, 3] > .35, np.maximum(.5, 1 - (c[:, 3] - .35) * 1.5), 1)
        q = q * np.where(c[:, 7] > .35, np.maximum(.3, 1 - (c[:, 7] - .35) * 2), 1)
        q = q * np.where(c[:, 8] > .2, np.maximum(.4, 1 - (c[:, 8] - .2) * 2), 1)
        q = q * np.where(c[:, 9] > .6, .75, 1)
        q = q + .15 * np.minimum(1, c[:, 10] * 30)
        descartar = np.zeros(len(c), bool)
        if self.perfil:
            raw = perfil_raw(V)
            q = q + .4 * self._pr(self.pref, raw)
            descartar |= perfil_descarta(raw)
        return q, descartar


# ----------------------------------------------------------------------------- busqueda fina alrededor de los mejores momentos
def decodificar(job, t0, largo):
    """Decodifica todos los fotogramas de una ventana corta (a 30 fps), ya reducidos. -> (fotogramas, tiempos)"""
    out, err = ffrun(job, ["ffmpeg", "-hide_banner", "-loglevel", "info", "-nostats", "-ss", "%.3f" % t0, "-t", "%.3f" % largo, "-i", job.ruta,
                           "-an", "-sn", "-vf", sel30(job) + giro(job) + "scale=%d:%d,showinfo" % (W, H), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
    n = len(out) // (W * H * 3)
    if n == 0:
        return np.zeros((0, H, W, 3), np.uint8), np.zeros(0)
    fr = np.frombuffer(out[:n * W * H * 3], np.uint8).reshape(n, H, W, 3)
    tm = [float(x) + t0 for x in re.findall(rb"pts_time:\s*([0-9.]+)", err)]
    n = min(n, len(tm))
    return fr[:n], np.array(tm[:n])


def refinar(job, ev, ps):
    """Alrededor de un disparo: busca el destello (fogonazo, explosion) y los fotogramas junto al disparo."""
    t0 = max(0.0, ev["t"] - 0.7)
    fr, tm = decodificar(job, t0, 1.7)
    if len(tm) == 0:
        return []
    c = fr[:, int(H * .2):int(H * .8), int(W * .2):int(W * .8)].astype(np.float32)
    rr, gg, bb = c[..., 0], c[..., 1], c[..., 2]
    frac = ((rr > 220) & (gg > 140) & (bb < 200) & (rr - bb > 45)).mean((1, 2))
    lum = (.299 * rr + .587 * gg + .114 * bb).mean((1, 2))
    # un destello es un cambio repentino: se mide contra el resto de fotogramas de la ventana
    flash = np.clip((frac - np.median(frac)) * 20, 0, 1) * .6 + np.clip((lum - np.median(lum)) / 35, 0, 1) * .4
    cand = list(np.argsort(-flash)[:3]) + [int(np.argmin(np.abs(tm - ev["t"] - .1)))]
    vistos, out = [], []
    for i in cand:
        if all(abs(tm[i] - tm[j]) > .15 for j in vistos):
            vistos.append(i)
            ft, vc = analiza_frame(fr[i])
            out.append((float(tm[i]), ft, vc, float(flash[i])))
    return out


def refinar_fino(job, t, ps, mitad=1.5, salto=2, n=3):
    """Busqueda fina: alrededor de un buen fotograma puntua los fotogramas vecinos y devuelve los n mejores."""
    fr, tm = decodificar(job, max(0.0, t - mitad), 2 * mitad)
    if len(tm) == 0:
        return []
    idx = list(range(0, len(tm), salto))
    FV = [analiza_frame(fr[i]) for i in idx]
    q, d = ps(np.array([x[0] for x in FV]), np.array([x[1] for x in FV]))
    orden = np.argsort(-q)
    out = []
    for k in orden:
        tt = float(tm[idx[k]])
        if all(abs(tt - o[0]) > .3 for o in out):
            out.append((tt, float(q[k]), bool(d[k])))
        if len(out) == n:
            break
    return out


# ----------------------------------------------------------------------------- segunda pasada: detalle a 640x360
DW, DH = 640, 360          # resolucion de la revision detallada
PW, PH = 160, 90           # vista pequena: asi se ve una miniatura en el movil
_FILAS = np.arange(H) * DH // H
_COLS = np.arange(W) * DW // W
_my = np.minimum(1, np.minimum(np.arange(PH), np.arange(PH)[::-1]) / (PH * .08))
_mx = np.minimum(1, np.minimum(np.arange(PW), np.arange(PW)[::-1]) / (PW * .08))
MARCO = .35 + .65 * np.outer(_my, _mx)   # los bordes (marcador, minimapa) cuentan menos


def luma(a):
    return a[..., 0] * .299 + a[..., 1] * .587 + a[..., 2] * .114


def pequena(a):
    """360x640x3 -> 90x160x3 (promedio de bloques 4x4)."""
    return a.reshape(PH, 4, PW, 4, 3).mean((1, 3))


def hud_a(hud, h, w):
    """Mapa del HUD (PHxPW) -> mascara de h x w (True = HUD), o None."""
    if hud is None:
        return None
    fy, fx = np.arange(h) * PH // h, np.arange(w) * PW // w
    return hud[fy][:, fx] > .5


def _agudeza(g):
    m = g > 4
    if m.sum() < 50:
        return 1e-3
    gg = g[m]
    return float((gg * gg).sum() / gg.sum())


def nitidez(y, quitar=None):
    """Que tan finos son los bordes (no cuantos hay): media del gradiente ponderada por si misma, en las dos
    direcciones. El desenfoque de movimiento ensancha los bordes y baja el valor. quitar: mascara del HUD, que siempre
    esta nitido y haria parecer nitido un fotograma movido."""
    gx = np.abs(y[:, 1:] - y[:, :-1])
    gy = np.abs(y[1:, :] - y[:-1, :])
    if quitar is not None:
        gx = np.where(quitar[:, 1:], 0, gx)
        gy = np.where(quitar[1:, :], 0, gy)
    rango = float(np.percentile(y, 99) - np.percentile(y, 1)) + 12
    return float(np.sqrt(_agudeza(gx) * _agudeza(gy)) / rango)


def _caja(A, r=1):
    k = 2 * r + 1
    P = np.pad(A, r, mode="edge")
    out = np.zeros_like(A)
    for dy in range(k):
        for dx in range(k):
            out += P[dy:dy + A.shape[0], dx:dx + A.shape[1]]
    return out / (k * k)


def prominencia(p, hud=None):
    """Mapa de lo que llama la atencion (residuo espectral en luz y en dos ejes de color). Suma 1.
    El HUD se tapa antes (con el color promedio) para que no se robe la atencion."""
    if hud is not None:
        m = hud > .5
        if m.any() and (~m).any():
            p = p.copy()
            p[m] = p[~m].mean(0)
    y = luma(p)
    S = np.zeros(y.shape)
    for c in (y, p[..., 0] - p[..., 1], .5 * (p[..., 0] + p[..., 1]) - p[..., 2]):
        if c.std() < 1:
            continue
        F = np.fft.fft2(c - c.mean())
        A = np.log(np.abs(F) + 1e-6)
        s = np.abs(np.fft.ifft2(np.exp(A - _caja(A, 1) + 1j * np.angle(F)))) ** 2
        S += s / (s.max() + 1e-12)
    S = _caja(_caja(S, 3), 3) * MARCO
    if hud is not None:
        S = S * (1 - .9 * hud)
    t = S.sum()
    return S / t if t > 0 else np.full(y.shape, 1.0 / y.size)


def _corridas(B, largo):
    """Pixeles que forman parte de una linea recta horizontal de al menos `largo` pixeles seguidos."""
    c = np.concatenate([np.zeros((B.shape[0], 1), np.int32), np.cumsum(B, axis=1, dtype=np.int32)], axis=1)
    lleno = (c[:, largo:] - c[:, :-largo]) == largo
    cub = np.zeros_like(B)
    for k in range(largo):
        cub[:, k:k + lleno.shape[1]] |= lleno
    return cub


def lineas_rectas(y, quitar=None, largo=28, umbral=22):
    """Fraccion de la imagen (180x320) cubierta por bordes rectos largos, horizontales o verticales. Los menus, mapas,
    inventarios, paginas web y pantallas de seleccion estan hechos de recuadros: tienen muchas; una escena 3D, muy pocas."""
    gy = np.abs(y[1:, :] - y[:-1, :]) > umbral
    gx = np.abs(y[:, 1:] - y[:, :-1]) > umbral
    if quitar is not None:
        gy &= ~quitar[1:, :]
        gx &= ~quitar[:, 1:]
    return float((_corridas(gy, largo).sum() + _corridas(gx.T, largo).sum()) / y.size)


def metricas(a, ancho_v=0.316, hud=None, otro=None):
    """a: fotograma 360x640x3 uint8. ancho_v: fraccion del ancho que ocupa un recorte 9:16. hud: mapa del HUD del video.
    otro: un fotograma de ~0.6 s antes o despues (para saber si la pantalla se mueve)."""
    f = a.astype(np.float32)
    y = luma(f)
    p = pequena(f)
    yp = luma(p)
    rg = p[..., 0] - p[..., 1]
    yb = .5 * (p[..., 0] + p[..., 1]) - p[..., 2]
    color = float(np.hypot(rg.std(), yb.std()) + .3 * np.hypot(rg.mean(), yb.mean()))
    gx = np.abs(np.diff(yp, axis=1))[:-1, :]
    gy = np.abs(np.diff(yp, axis=0))[:, :-1]
    borde = (gx + gy) > 30
    if hud is not None:
        borde &= hud[:-1, :-1] < .5
    densidad = float(borde.mean())
    if borde.sum() > 20:
        horiz = float(((gy > 3 * gx) & borde).sum() / borde.sum())
        vert = float(((gx > 3 * gy) & borde).sum() / borde.sum())
    else:
        horiz = vert = 0.0
    S = prominencia(p, hud)
    plano = np.sort(S.ravel())[::-1]
    conc = float(plano[:S.size // 10].sum())  # parte de la atencion en el 10 % de pixeles mas llamativos
    umbral = plano[S.size // 10]
    m = S >= umbral
    yy, xx = np.nonzero(m)
    peso = S[m]
    cx = float((xx * peso).sum() / peso.sum() / (PW - 1))
    cy = float((yy * peso).sum() / peso.sum() / (PH - 1))
    # que tan junto esta lo llamativo: un sujeto claro se concentra; muchas cosas sueltas se reparten por toda la imagen
    disp = float(np.sqrt((((xx / (PW - 1) - cx) ** 2 + (yy / (PH - 1) - cy) ** 2) * peso).sum() / peso.sum()))
    wv = max(1, min(PW, int(round(PW * ancho_v))))
    col = S.sum(0)
    acum = np.concatenate([[0], np.cumsum(col)])
    sumas = acum[wv:] - acum[:-wv]
    ini = int(np.argmax(sumas))
    masa_v = float(sumas[ini])
    pos_v = ini / (PW - wv) if PW > wv else 0.5
    ym = float(yp.mean())
    expo = 1 - min(90.0, max(0.0, abs(ym - 125) - 35)) / 90
    oscuro = float((yp < 25).mean())
    quemado = float((yp > 245).mean())
    menu = min(1.0, max(0.0, (max(horiz, vert) - .6) / .3)) * min(1.0, max(0.0, (25 - color) / 15))
    # zonas lisas (cielo, pared o piso sin nada): bloques de 10x10 con muy poca variacion (sin contar el HUD)
    B = yp.reshape(9, 10, 16, 10).std((1, 3))
    valido = (hud.reshape(9, 10, 16, 10).mean((1, 3)) < .5) if hud is not None else np.ones(B.shape, bool)
    liso = float(((B < 3.5) & valido).sum() / max(1, valido.sum()))
    # ¿se mueve algo? (en un menu o una pantalla quieta no pasa nada)
    mov = 1.0
    if otro is not None:
        d = np.abs(luma(pequena(otro.astype(np.float32))) - yp) > 6
        if hud is not None:
            d &= hud < .5
        mov = float(d.mean())
    rectas = lineas_rectas(y[::2, ::2], hud_a(hud, DH // 2, DW // 2))
    menu2 = min(1.0, max(0.0, (rectas - .010) / .012))
    if mov < .15:      # casi quieto (menu con fondo animado): con menos lineas ya es un menu
        menu2 = max(menu2, min(1.0, max(0.0, (rectas - .005) / .006)))
    return dict(nit=nitidez(y, hud_a(hud, DH, DW)), color=color, contraste=float(yp.std()), densidad=densidad, conc=conc,
                cx=cx, cy=cy, disp=disp, liso=liso, orilla=min(cx, 1 - cx, cy, 1 - cy), masa_v=masa_v, pos_v=float(pos_v),
                expo=expo, oscuro=oscuro, quemado=quemado, menu=max(menu, menu2), mov=mov, rectas=rectas)


def decodificar_detalle(job, t0, largo):
    """Decodifica una ventana corta a 640x360 (a 30 fps). Intenta con la tarjeta de video y, si falla, con el procesador."""
    for hw in ((["-hwaccel", "auto"],) if USAR_GPU else ()) + ([],):
        out, err = ffrun(job, ["ffmpeg", "-hide_banner", "-loglevel", "info", "-nostats"] + hw +
                         ["-ss", "%.3f" % max(0.0, t0), "-t", "%.3f" % largo, "-i", job.ruta, "-an", "-sn",
                          "-vf", sel30(job) + giro(job) + "scale=%d:%d,showinfo" % (DW, DH), "-fps_mode", "vfr", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        n = len(out) // (DW * DH * 3)
        tm = [float(x) + max(0.0, t0) for x in re.findall(rb"pts_time:\s*([0-9.]+)", err)]
        n = min(n, len(tm))
        if n:
            return np.frombuffer(out[:n * DW * DH * 3], np.uint8).reshape(n, DH, DW, 3), np.array(tm[:n])
    return np.zeros((0, DH, DW, 3), np.uint8), np.zeros(0)


def revisar(job, c, ancho_v):
    """Segunda pasada sobre un candidato: mira los fotogramas de alrededor (0.3 s antes y despues), se queda con el mas
    nitido (sin contar el HUD) y mide sujeto, composicion, color, desorden, zonas lisas, etc."""
    destello = c.get("flash", 0) > .35
    mitad = 0.3
    fr, tm = decodificar_detalle(job, c["t"] - mitad, 2 * mitad + 0.02)
    if len(tm) == 0:
        return None
    if destello:      # el destello dura muy poco: se queda ese fotograma exacto
        i = int(np.argmin(np.abs(tm - c["t"])))
    else:
        q = hud_a(job.hud, DH // 2, DW // 2)
        nits = np.array([nitidez(luma(x[::2, ::2].astype(np.float32)), q) for x in fr])
        cerca = 1 - .25 * np.minimum(1, np.abs(tm - c["t"]) / mitad)
        i = int(np.argmax(nits * cerca))
    otro = fr[0] if abs(tm[0] - tm[i]) >= abs(tm[-1] - tm[i]) else fr[-1]
    m = metricas(fr[i], ancho_v, job.hud, otro if len(fr) > 1 else None)
    vc = analiza_frame_v1(np.ascontiguousarray(fr[i][_FILAS][:, _COLS]))[1] if perfil_viejo() else rasgos2(fr[i])
    return dict(c, t=float(tm[i]), m=m, vec=vc, img=fr[i])


def rango_pct(x):
    x = np.asarray(x, np.float64)
    if len(x) < 2:
        return np.ones(len(x))
    return np.argsort(np.argsort(x, kind="stable"), kind="stable") / (len(x) - 1)


def puntuar_detalle(pool):
    """Combina la primera pasada con la revision detallada y, si elegiste uno, con tu perfil.
    -> (puntuacion 16:9, puntuacion 9:16)"""
    M = lambda k: np.array([p["m"][k] for p in pool])
    rp = rango_pct
    prior = rp([p["s"] for p in pool])
    desorden = np.clip((M("densidad") - .22) / .25, 0, 1)
    liso = np.clip((M("liso") - .45) / .35, 0, 1)
    junto = 1 - np.clip((M("disp") - .16) / .18, 0, 1)
    orilla = np.clip((.1 - M("orilla")) / .1, 0, 1)
    det = (.22 * rp(M("nit")) + .16 * rp(M("color")) + .10 * rp(M("contraste")) + .16 * rp(M("conc")) + .10 * M("expo")
           + .07 * (1 - desorden) + .07 * junto + .07 * (1 - liso) + .05 * (1 - orilla))
    if PERFIL:
        pf = rp(perfil_raw(np.array([p["vec"] for p in pool])))
        q = .22 * prior + .48 * det + .30 * pf
    else:
        q = .30 * prior + .70 * det
    q *= 1 - .75 * M("menu")                                 # menus, mapas, inventarios, paginas web
    mov = M("mov")
    q *= np.where(mov < .02, .7, np.where(mov < .08, .82, 1))   # pantalla quieta (carga, pausa): no esta pasando nada
    q *= 1 - .5 * np.clip((M("oscuro") - .3) / .4, 0, 1)
    q *= 1 - .4 * np.clip((M("quemado") - .15) / .3, 0, 1)
    nit = M("nit")
    q *= np.where(nit < .45 * np.median(nit), .7, 1)
    qv = q * (.75 + .25 * rp(M("masa_v")))
    return q, qv


def enlazar_arrastre():
    """Permite soltar videos sobre la ventana: pywebview entrega la ruta real de cada archivo."""
    try:
        from webview.dom import DOMEventHandler

        def soltar(e):
            ficheros = (e.get("dataTransfer") or {}).get("files") or []
            rutas = [f.get("pywebviewFullPath") for f in ficheros if f.get("pywebviewFullPath")]
            if rutas:
                VENTANA[0].evaluate_js("agregarRutas(%s)" % json.dumps(rutas))

        ev = VENTANA[0].dom.document.events
        ev.dragenter += DOMEventHandler(lambda e: None, True, True)
        ev.dragover += DOMEventHandler(lambda e: None, True, True)
        ev.drop += DOMEventHandler(soltar, True, True)
    except Exception as e:
        print("No se pudo activar arrastrar y soltar:", e)


def elegir_diversos(pool, puntos, n, sep):
    """Elige n fotogramas buenos y distintos entre si (por tiempo y por aspecto)."""
    if not pool:
        return []
    V = np.array([p["vec"] for p in pool], np.float64)
    V = (V - V.mean(0)) / (V.std(0) + 1e-6)
    V /= np.linalg.norm(V, axis=1, keepdims=True) + 1e-9
    puntos = np.asarray(puntos, np.float64)
    escala = (puntos.max() - puntos.min()) or 1.0
    orden, maxsim = [], np.full(len(pool), -1.0)
    libres = np.ones(len(pool), bool)
    while len(orden) < min(n, len(pool)):
        adj = puntos - .35 * escala * np.clip(maxsim - .5, 0, None) / .5
        cands = [int(i) for i in np.argsort(-adj, kind="stable") if libres[i]]
        i = next((i for i in cands if all(abs(pool[i]["t"] - pool[j]["t"]) > sep for j in orden)), cands[0])
        orden.append(i)
        libres[i] = False
        maxsim = np.maximum(maxsim, V @ V[i])
    return orden


def jpeg_de(img, calidad=3):
    r = correr(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s",
                "%dx%d" % (img.shape[1], img.shape[0]), "-i", "pipe:0", "-frames:v", "1", "-q:v", str(calidad),
                "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"], input=np.ascontiguousarray(img).tobytes(), capture_output=True)
    return r.stdout


def aspecto_video(ruta):
    r = correr(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:stream_side_data=rotation",
                "-of", "json", ruta], capture_output=True, text=True)
    try:
        s = json.loads(r.stdout)["streams"][0]
        w, h = float(s["width"]), float(s["height"])
        rot = 0
        for sd in s.get("side_data_list", []) or []:
            rot = int(sd.get("rotation", 0) or 0)
        if abs(rot) % 180 == 90:
            w, h = h, w
        return w / h if h else 16 / 9
    except Exception:
        return 16 / 9


# ----------------------------------------------------------------------------- analisis completo
def claves_escasas(ruta, dur, ts):
    """True si el video tiene muy pocos fotogramas clave (cada salto a un momento obliga a decodificar mucho)."""
    if dur <= DENSO_HASTA:
        r = correr(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,flags",
                    "-of", "csv=p=0", ruta], capture_output=True, text=True)
        k = []
        for linea in r.stdout.splitlines():
            partes = linea.split(",")
            if len(partes) >= 2 and "K" in partes[1]:
                try:
                    k.append(float(partes[0]))
                except ValueError:
                    pass
        if not k:
            return False
        k = sorted(k) + [dur]
        return max(np.diff(k)) > 12 if len(k) > 1 else False
    return len(ts) > 1 and float(np.max(np.diff(np.sort(ts)))) > 30


# Antes: 22 FFmpeg leian el video a la vez (en un disco duro se estorban entre si) y se volvia a decodificar muchisimo
# video alrededor de cada candidato. Ahora: UNA sola pasada que solo decodifica los fotogramas clave (el audio va al lado
# y el disco se lee una sola vez) y, despues, ventanas cortas que empiezan justo en un fotograma clave (no hay que
# decodificar nada de mas). Lo que se lee del video se guarda: volver a probar con otro perfil no lo vuelve a leer.
SEMILLAS_N = 40     # momentos (fotogramas clave) que se afinan
VENTANA_S = 1.0     # segundos que se decodifican desde cada fotograma clave
EVENTOS_N = 12      # disparos / explosiones (por sonido) que se miran de cerca
HILOS_V = 6         # ventanas que se leen a la vez (la mitad con la tarjeta de video, la mitad con el procesador)
PASO_PUNTUAR = 2    # de los fotogramas de una ventana se puntua 1 de cada tantos (el resto sirve para buscar el mas nitido)
HILOS_SACAR = 8     # capturas a resolucion completa que se sacan a la vez
VERSION_ALG = 3
VW = DW + W         # cuadro doble: la imagen grande (640x360) y, a su derecha, la chica (256x144), de un solo decodificado
ESCANEOS = {}       # lo ya leido de cada video (en memoria); tambien se guarda en disco


def ffrun(job, cmd):
    """Corre FFmpeg dentro del trabajo: «Pausar» lo congela al instante y «Cancelar» lo mata. -> (salida, errores)"""
    job.check()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=SINVENTANA)
    job.procs.append(p)
    try:
        out, err = p.communicate()
    finally:
        try:
            job.procs.remove(p)
        except ValueError:
            pass
    job.check()
    return out, err


def escanear_claves(job, dur, audio_tmp=None):
    """Una sola pasada de FFmpeg por todo el video que decodifica SOLO los fotogramas clave (uno cada ~2 s) y, en la
    misma pasada, saca el audio (para los disparos). El disco se lee de principio a fin UNA vez: con dos lectores a la vez
    (uno para el video y otro para el audio) el disco duro va y viene y tarda el doble. -> (tiempos, caract., vectores, luz)"""
    vf = "select='isnan(prev_selected_t)+gte(t-prev_selected_t\\,1.9)'," + giro(job) + "scale=%d:%d,showinfo" % (W, H)
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-skip_frame:v", "nokey", "-i", job.ruta, "-map", "0:v:0", "-an", "-sn", "-vf", vf,
           "-fps_mode", "vfr", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    if audio_tmp:
        cmd += ["-map", "0:a:0", "-vn", "-sn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-y", audio_tmp]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=SINVENTANA)
    job.procs.append(p)
    tiempos = []

    def leer_err():
        for linea in p.stderr:
            m = re.search(rb"pts_time:\s*([0-9.]+)", linea)
            if m:
                tiempos.append(float(m.group(1)))

    th = threading.Thread(target=leer_err, daemon=True)
    th.start()
    nb = W * H * 3
    futs = []
    with ThreadPoolExecutor(3) as ex:
        while True:
            job.check()
            buf = p.stdout.read(nb)
            if len(buf) < nb:
                break
            a = np.frombuffer(buf, np.uint8).reshape(H, W, 3)
            futs.append(ex.submit(lambda a: (analiza_frame(a), luz_chica(a)), a))
            if tiempos:
                job.av[0] = min(1.0, tiempos[-1] / max(dur, 1.0))
                job.pct = 55 * job.av[0]
        p.wait()
        th.join(timeout=5)
        job.check()
        res = [f.result() for f in futs]
    try:
        job.procs.remove(p)
    except ValueError:
        pass
    job.av[0] = 1.0
    m = min(len(tiempos), len(res))
    if m == 0:
        return np.array([]), np.zeros((0, 12)), np.zeros((0, 1)), []
    ts = np.array(tiempos[:m])
    o = np.argsort(ts)
    F = np.array([res[i][0][0] for i in o])
    V = np.array([res[i][0][1] for i in o])
    return ts[o], F, V, [res[i][1] for i in o]


def eventos_de_archivo(ruta, HOP=160):
    """Los disparos y explosiones de un audio crudo (16 bits, mono, 16 kHz) ya guardado en un archivo."""
    rms = []
    with open(ruta, "rb") as f:
        while True:
            buf = f.read(HOP * 2 * 6000)         # ~60 s por trozo (multiplo de un salto: no sobran bytes)
            n = len(buf) // (2 * HOP) * (2 * HOP)
            if n == 0:
                break
            a = np.frombuffer(buf[:n], np.int16).astype(np.float32) / 32768
            rms.append(np.sqrt((a.reshape(-1, HOP) ** 2).mean(1) + 1e-12))
    if not rms:
        return []
    return eventos_audio((20 * np.log10(np.concatenate(rms) + 1e-6)).astype(np.float32))


def clave_cache(ruta):
    st = os.stat(ruta)
    return (os.path.abspath(ruta), st.st_size, st.st_mtime_ns, VERSION_ALG, 1 if perfil_viejo() else 2)


def _archivo_cache(clave):
    import hashlib
    return os.path.join(CARPETA_APP, "cache", hashlib.sha1(repr(clave).encode("utf-8")).hexdigest()[:20] + ".npz")


def leer_cache_disco(clave):
    try:
        d = np.load(_archivo_cache(clave), allow_pickle=False)
        meta = json.loads(str(d["meta"]))
        return dict(ts=d["ts"], F=d["F"], V=d["V"], hud=(d["hud"] if d["hud"].size else None), ev=meta["ev"],
                    claves=bool(meta["claves"]))
    except Exception:
        return None


def guardar_cache_disco(clave, b):
    try:
        os.makedirs(os.path.join(CARPETA_APP, "cache"), exist_ok=True)
        np.savez(_archivo_cache(clave), ts=b["ts"], F=b["F"], V=b["V"],
                 hud=(b["hud"] if b["hud"] is not None else np.zeros(0, np.float32)),
                 meta=json.dumps({"ev": b["ev"], "claves": b["claves"]}))
        viejos = sorted((os.path.join(CARPETA_APP, "cache", f) for f in os.listdir(os.path.join(CARPETA_APP, "cache"))
                         if f.endswith(".npz")), key=os.path.getmtime)
        for f in viejos[:-40]:       # se guardan los 40 videos mas recientes
            os.remove(f)
    except Exception:
        pass


PRECALENTANDO = {}      # clave del video -> hilo que ya lo esta leyendo


def precalentar_video(padre, ruta):
    """Mientras se afinan los momentos de un video (procesador y tarjeta de video), se lee el SIGUIENTE de la cola (disco):
    cuando le toca, su lectura ya esta hecha."""
    try:
        if not os.path.isfile(ruta):
            return
        clave = clave_cache(ruta)
        if clave in ESCANEOS or clave in PRECALENTANDO or leer_cache_disco(clave):
            return
        hijo = Job(ruta)
        hijo.pausado = padre.pausado
        padre.ligados.append(hijo)
        PRECALENTANDO[clave] = threading.current_thread()
        try:
            asp = aspecto_video(ruta)
            hijo.girar = asp < 0.95
            fps = fps_video(ruta)
            hijo.f60 = fps > 45
            hijo.fps = fps if fps > 1 else 30.0
            cargar_base(hijo, duracion(ruta))
        finally:
            PRECALENTANDO.pop(clave, None)
            if hijo in padre.ligados:
                padre.ligados.remove(hijo)
    except BaseException:       # el precalentado nunca debe molestar al trabajo de verdad
        pass


def cargar_base(job, dur):
    """Lo que se lee del video una sola vez: fotogramas clave, audio (disparos) y HUD. Si ya se leyo, se reutiliza."""
    clave = clave_cache(job.ruta)
    h = PRECALENTANDO.get(clave)
    if h is not None and h is not threading.current_thread():
        job.msg = "Terminando de leer este video (ya se estaba preparando)..."
        while h.is_alive():
            job.check()
            h.join(.3)
    b = ESCANEOS.get(clave) or leer_cache_disco(clave)
    if b:
        ESCANEOS.pop(clave, None)
        ESCANEOS[clave] = b
        job.msg, job.pct = "Este video ya lo leí: solo elijo los momentos otra vez...", 56
        return b
    audio = {}
    th = None
    con_audio = tiene_audio(job.ruta)     # los disparos (por sonido) son una pista mas
    os.makedirs(DATOS, exist_ok=True)
    audio_tmp = os.path.join(DATOS, "audio_%s.raw" % job.id) if con_audio else None
    job.msg = "Leyendo el video (una sola pasada)..."
    ts, F, V, L, claves = np.array([]), None, None, [], False
    try:
        if dur > 60:
            ts, F, V, L = escanear_claves(job, dur, audio_tmp)
            claves = len(ts) >= max(12, dur / 20)
        if claves and audio_tmp and os.path.isfile(audio_tmp) and os.path.getsize(audio_tmp) > 0:
            job.msg = "Escuchando los disparos..."
            try:
                audio["ev"] = eventos_de_archivo(audio_tmp)
            except Exception:
                audio["ev"] = []
            con_audio = False
    finally:
        if audio_tmp and os.path.isfile(audio_tmp):
            try:
                os.remove(audio_tmp)
            except OSError:
                pass
    if con_audio:          # no salio el audio junto con el video (o hubo que leer de otra forma): se escucha aparte
        def tarea():
            try:
                audio["ev"] = escanear_audio(job, dur)
            except Cancelado:
                pass
            except Exception:
                audio["ev"] = []
        th = threading.Thread(target=tarea, daemon=True)
        th.start()
    if not claves:
        job.msg = "Leyendo fotogramas..."
        ts, F, V, L = escanear(job, dur) if dur <= DENSO_HASTA else (np.array([]), None, None, [])
        if len(ts) < max(12, dur / 20):
            job.msg = "Pocos fotogramas clave; usando saltos en paralelo..."
            ts, F, V, L = frames_por_saltos(job, dur)
    if len(ts) == 0:
        raise RuntimeError("No pude leer fotogramas de este video.")
    if th:
        job.msg = "Terminando de escuchar los disparos..."
        th.join()
    job.check()
    job.msg, job.pct = "Buscando el HUD del juego y puntuando fotogramas...", 56
    b = dict(ts=ts, F=F, V=V, hud=mascara_hud(L), ev=audio.get("ev") or [], claves=claves)
    ESCANEOS[clave] = b
    while len(ESCANEOS) > 6:
        ESCANEOS.pop(next(iter(ESCANEOS)))
    guardar_cache_disco(clave, b)
    return b


def decodificar_ventana(job, t0, largo, paso, gpu=False):
    """Un tramo corto del video, decodificado UNA vez y entregado en dos tamanos: grande (640x360, para medir) y chico
    (256x144, para puntuar). paso: se toma 1 de cada `paso` fotogramas. -> (grandes, chicos, tiempos)"""
    vf = (("select='not(mod(n\\,%d))'," % paso) if paso > 1 else "") + giro(job) + \
        "split=2[a][b];[a]scale=%d:%d[s];[b]scale=%d:%d,pad=%d:%d:0:0[l];[l][s]overlay=%d:0,showinfo" % (W, H, DW, DH, VW, DH, DW)
    for hw in ((["-hwaccel", "cuda" if nexo_rutas.NVIDIA else "d3d11va"],) if (gpu and USAR_GPU) else ()) + ([],):
        out, err = ffrun(job, ["ffmpeg", "-hide_banner", "-loglevel", "info", "-nostats"] + hw +
                         ["-ss", "%.6f" % max(0.0, t0), "-t", "%.3f" % largo, "-i", job.ruta, "-an", "-sn", "-vf", vf,
                          "-fps_mode", "vfr", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        n = len(out) // (VW * DH * 3)
        tm = [float(x) + max(0.0, t0) for x in re.findall(rb"pts_time:\s*([0-9.]+)", err)]
        n = min(n, len(tm))
        if n:
            fr = np.frombuffer(out[:n * VW * DH * 3], np.uint8).reshape(n, DH, VW, 3)
            return fr[:, :, :DW], fr[:, :H, DW:], np.array(tm[:n])
    return np.zeros((0, DH, DW, 3), np.uint8), np.zeros((0, H, W, 3), np.uint8), np.zeros(0)


def revisar_en(job, big, tm, i0, ancho_v, c, exacto=False, quitar=None):
    """Revision detallada de un fotograma ya decodificado: se queda con el mas nitido a +-0.3 s (sin contar el HUD; en un
    destello, ese fotograma exacto) y mide sujeto, composicion, color, desorden, zonas lisas, etc."""
    mitad = .3
    if exacto:
        i = i0
    else:
        cerca = np.flatnonzero(np.abs(tm - tm[i0]) <= mitad + 1e-6)
        nits = np.array([nitidez(luma(big[j][::2, ::2].astype(np.float32)), quitar) for j in cerca])
        prox = 1 - .25 * np.minimum(1, np.abs(tm[cerca] - tm[i0]) / mitad)
        i = int(cerca[int(np.argmax(nits * prox))])
    dist = np.abs(tm - tm[i])
    lejos = np.flatnonzero(dist <= .6)
    j = int(lejos[int(np.argmax(dist[lejos]))])      # un fotograma de hasta 0.6 s antes o despues: ¿se mueve la pantalla?
    img = np.ascontiguousarray(big[i])
    m = metricas(img, ancho_v, job.hud, np.ascontiguousarray(big[j]) if j != i else None)
    vc = analiza_frame_v1(np.ascontiguousarray(img[_FILAS][:, _COLS]))[1] if perfil_viejo() else rasgos2(img)
    return dict(c, t=float(tm[i]), m=m, vec=vc, img=img)


def paso_para(job, fps_objetivo):
    return max(1, int(round(job.fps / fps_objetivo)))


def ventana_fino(job, ps, c, ancho_v, gpu, largo):
    """Afina un momento: decodifica un tramo corto que EMPIEZA en su fotograma clave (no se decodifica nada de mas),
    puntua los fotogramas (a ~15 por segundo) y revisa en detalle los 3 mejores."""
    t0 = c["t"] if job.claves else max(0.0, c["t"] - .5 * largo)
    big, small, tm = decodificar_ventana(job, t0, largo, paso_para(job, 15), gpu)
    if len(tm) == 0:
        return []
    idx = list(range(0, len(tm), PASO_PUNTUAR))
    FV = [analiza_frame(np.ascontiguousarray(small[i])) for i in idx]
    q, d = ps(np.array([x[0] for x in FV]), np.array([x[1] for x in FV]))
    quitar = hud_a(job.hud, DH // 2, DW // 2)
    out, usados = [], []
    for k in np.argsort(-q):
        i = idx[int(k)]
        if all(abs(tm[i] - tm[j]) > .3 for j in usados):
            usados.append(int(i))
            cerca_clave = job.claves and abs(tm[i] - c["t"]) < .05
            out.append(revisar_en(job, big, tm, int(i), ancho_v,
                                  dict(t=float(tm[i]), s=float(q[k]), d=bool(d[k]), tag="" if cerca_clave else "🎯 afinado"),
                                  quitar=quitar))
        if len(out) == 3:
            break
    return out


def ventana_evento(job, ps, ev, ancho_v, gpu):
    """Alrededor de un disparo: busca el destello (fogonazo, explosion) y el fotograma junto al disparo."""
    t0 = max(0.0, ev["t"] - .5)
    big, small, tm = decodificar_ventana(job, t0, 1.4, paso_para(job, 30), gpu)
    if len(tm) == 0:
        return []
    c = small[:, int(H * .2):int(H * .8), int(W * .2):int(W * .8)].astype(np.float32)
    rr, gg, bb = c[..., 0], c[..., 1], c[..., 2]
    frac = ((rr > 220) & (gg > 140) & (bb < 200) & (rr - bb > 45)).mean((1, 2))
    lum = (.299 * rr + .587 * gg + .114 * bb).mean((1, 2))
    # un destello es un cambio repentino: se mide contra el resto de fotogramas del tramo
    flash = np.clip((frac - np.median(frac)) * 20, 0, 1) * .6 + np.clip((lum - np.median(lum)) / 35, 0, 1) * .4
    cand = list(np.argsort(-flash)[:3]) + [int(np.argmin(np.abs(tm - ev["t"] - .1)))]
    vistos = []
    for i in cand:
        if all(abs(tm[i] - tm[j]) > .15 for j in vistos):
            vistos.append(int(i))
    FV = [analiza_frame(np.ascontiguousarray(small[i])) for i in vistos]
    q, d = ps(np.array([x[0] for x in FV]), np.array([x[1] for x in FV]))
    quitar = hud_a(job.hud, DH // 2, DW // 2)
    out = []
    for k, i in enumerate(vistos):
        fl = float(flash[i])
        # el disparo solo trae al candidato: despues compite igual que los demas
        out.append(revisar_en(job, big, tm, i, ancho_v,
                              dict(t=float(tm[i]), s=float(q[k] + .25 * fl + .15 * ev["s"]), d=bool(d[k]), tag="💥 acción", flash=fl),
                              exacto=fl > .35, quitar=quitar))
    return out


def analizar(job, opc):
    job.ia = "Algoritmo propio" + (" + perfil «%s»" % PERFIL["nombre"] if PERFIL else "")
    dur = duracion(job.ruta)
    asp = aspecto_video(job.ruta)
    job.girar = asp < 0.95
    fps = fps_video(job.ruta)
    job.f60 = fps > 45
    job.fps = fps if fps > 1 else 30.0
    base = cargar_base(job, dur)
    if opc.get("siguiente"):
        threading.Thread(target=precalentar_video, args=(job, str(opc["siguiente"])), daemon=True).start()
    ts, F, V = base["ts"], base["F"], base["V"]
    job.hud, job.claves = base["hud"], base["claves"]
    ps = Puntuador(F, V, opc)
    q, desc = ps(F, V)
    cand = [dict(t=float(ts[i]), s=float(q[i]), d=bool(desc[i]), tag="") for i in range(len(ts))]

    excl = [float(x) for x in (opc.get("excluir") or [])]
    se = max(3.0, min(dur * .02, 30.0))

    def libre(t):      # "sacar otras": se descartan los momentos cercanos a los ya mostrados
        return all(abs(t - x) > se for x in excl)

    # ---- los momentos a mirar de cerca: los mejores fotogramas clave (separados entre si) y los disparos
    base_c = [c for c in cand if libre(c["t"])] or cand
    gap = float(np.median(np.diff(ts))) if len(ts) > 2 else 2.0
    largo = VENTANA_S if gap <= 4 else min(3.0, .35 * gap)
    sep0 = max(1.0, min(dur * .01, 25))
    semillas = []
    for lista in ([c for c in base_c if not c["d"]], [c for c in base_c if c["d"]]):
        for c in sorted(lista, key=lambda c: -c["s"]):
            if all(abs(c["t"] - x["t"]) > sep0 for x in semillas):
                semillas.append(c)
            if len(semillas) >= SEMILLAS_N:
                break
        if len(semillas) >= SEMILLAS_N // 2:
            break            # los que el perfil descarta solo entran si faltan momentos
    eventos = [e for e in (base["ev"] or []) if libre(e["t"])][:EVENTOS_N]

    ancho_v = min(1.0, (9 / 16) / asp) if not job.girar else min(1.0, asp * 9 / 16)
    tareas = [("f", c) for c in semillas]
    for k, e in enumerate(eventos):          # los disparos van repartidos entre los demas
        tareas.insert(min(len(tareas), 2 + k * 4), ("e", e))
    hechos = [0]

    def trabajar(k_t):
        k, (tipo, x) = k_t
        job.check()
        gpu = k % 2 == 0
        r = ventana_fino(job, ps, x, ancho_v, gpu, largo) if tipo == "f" else ventana_evento(job, ps, x, ancho_v, gpu)
        hechos[0] += 1
        job.msg = "Afinando los mejores momentos fotograma por fotograma: %d de %d" % (hechos[0], len(tareas))
        job.pct = 58 + 37 * hechos[0] / len(tareas)
        return r

    with ThreadPoolExecutor(HILOS_V) as ex:
        pool = [p for r in ex.map(trabajar, enumerate(tareas)) for p in r]
    job.check()
    if excl:
        pool = [p for p in pool if libre(p["t"])] or pool
    if not pool:
        raise RuntimeError("No pude revisar los fotogramas elegidos.")
    qh, qv = puntuar_detalle(pool)
    if job.girar:
        qh, qv = qv, qh  # en un video vertical lo dificil es sacar el 16:9
        for p in pool:
            p["img"] = np.ascontiguousarray(np.rot90(p["img"]))  # se endereza (por si hay que guardarlo)
    castigo = np.array([.5 if p["d"] else 1.0 for p in pool])
    qh, qv = qh * castigo, qv * castigo
    cxs = [.5 if job.girar else p["m"]["pos_v"] for p in pool]
    # en verticales la franja 16:9 se acerca al centro: arriba suelen estar el cielo y los titulos del video
    cys = [.5 + .5 * ((1 - p["m"]["pos_v"]) - .5) if job.girar else .5 for p in pool]
    sep = max(0.5, min(dur * .012, 30))

    # ---- 20 opciones por formato, buenas y distintas entre si
    job.msg, job.pct = "Eligiendo los mejores momentos...", 96
    formatos = opc.get("formatos") or "ambos"
    oh = elegir_diversos(pool, qh, N_OPCIONES, sep) if formatos != "v" else []
    ov = elegir_diversos(pool, qv, N_OPCIONES, sep) if formatos != "h" else []
    union = list(dict.fromkeys(oh + ov))
    pos = {i: k for k, i in enumerate(union)}
    carpeta = os.path.join(DATOS, job.id)
    os.makedirs(carpeta, exist_ok=True)

    def sacar(k_i):
        k, i = k_i
        job.check()
        c, ruta = pool[i], os.path.join(carpeta, "c%d.jpg" % k)
        try:
            ffrun(job, ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", "%.3f" % max(0.0, c["t"] - 0.002), "-i", job.ruta,
                        "-frames:v", "1", "-q:v", "1", "-qmin", "1", ruta])
        except Cancelado:
            raise
        except Exception:
            pass
        if not os.path.exists(ruta) or os.path.getsize(ruta) == 0:
            with open(ruta, "wb") as fh:
                fh.write(jpeg_de(c["img"], 2))
        return {"t": c["t"], "tag": c["tag"], "file": ruta, "cx": float(cxs[i]), "cy": float(cys[i])}

    with ThreadPoolExecutor(HILOS_SACAR) as ex:
        res = list(ex.map(sacar, enumerate(union)))
    job.orden = {"h": [pos[i] for i in oh], "v": [pos[i] for i in ov]}
    return res


def trabajo(job, opc):
    try:
        job.result = analizar(job, opc)
        job.pct, job.done = 100, True
    except Cancelado:
        job.cancelado, job.error = True, "Busqueda cancelada."
    except Exception as e:
        job.error = "No se pudo analizar este video (%s)." % e
    job.fin = time.time()


def trabajo_entrenar(job, buenas, descartes, nombre="Principal"):
    try:
        job.info = entrenar_perfil(job, buenas, descartes, nombre)
        job.pct, job.done = 100, True
    except Cancelado:
        job.cancelado, job.error = True, "Entrenamiento cancelado."
    except Exception as e:
        job.error = "No se pudo entrenar (%s)." % e
    job.fin = time.time()


def info_video(ruta):
    """Datos de un video para la cola: duracion, resolucion, fps, peso, audio y una miniatura pequena."""
    out = {"nombre": os.path.basename(ruta), "mb": round(os.path.getsize(ruta) / 1048576, 1) if os.path.exists(ruta) else 0}
    try:
        r = correr(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                    "stream=width,height,r_frame_rate:format=duration", "-of", "json", ruta], capture_output=True, text=True)
        j = json.loads(r.stdout)
        s = (j.get("streams") or [{}])[0]
        n, d = (s.get("r_frame_rate") or "0/1").split("/")
        out.update(dur=float((j.get("format") or {}).get("duration") or 0), w=int(s.get("width") or 0), h=int(s.get("height") or 0),
                   fps=round(float(n) / float(d or 1)) if float(d or 1) else 0, audio=tiene_audio(ruta))
        t = correr(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", "%.2f" % (out["dur"] * .1), "-i", ruta, "-frames:v", "1",
                    "-vf", "scale=320:-2", "-q:v", "5", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"], capture_output=True)
        if t.stdout[:3] == b"\xff\xd8\xff":
            out["thumb"] = "data:image/jpeg;base64," + base64.b64encode(t.stdout).decode()
    except Exception as e:
        out["error"] = str(e)
    return out


def fotogramas_contexto(job, ruta, dur, n=4):
    """n fotogramas repartidos por todo el video (saltando directo a cada momento), en JPEG de 768 px para la IA."""
    def uno(i):
        job.check()
        r = correr(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", "%.2f" % (dur * (i + .5) / n), "-i", ruta, "-frames:v", "1",
                    "-vf", "scale=768:768:force_original_aspect_ratio=decrease", "-q:v", "4", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
                   capture_output=True)
        return r.stdout if r.stdout[:3] == b"\xff\xd8\xff" else None
    frames = [f for f in map(uno, range(n)) if f]
    if not frames:
        raise RuntimeError("No pude sacar fotogramas del video.")
    return frames


# ----------------------------------------------------------------------------- modo rapido: solo la mejor miniatura
def muestrear_rapido(job, dur, muestras=90):
    """Unos 90 fotogramas clave repartidos, saltando directo a cada momento: no se lee el archivo entero. De uno en
    uno a proposito: en un disco duro, varios saltos a la vez son 3 veces mas lentos. -> (tiempos, caracteristicas, vectores)"""
    n = max(12, min(muestras, int(dur / 3)))
    pasos = [dur * .02 + (dur * .96) * i / (n - 1) for i in range(n)]

    def uno(t):
        job.check()
        r = correr(["ffmpeg", "-hide_banner", "-loglevel", "info", "-nostats", "-skip_frame", "nokey", "-ss", "%.3f" % t,
                    "-i", job.ruta, "-an", "-sn", "-frames:v", "1", "-vf", giro(job) + "scale=%d:%d,showinfo" % (W, H),
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"], capture_output=True)
        if len(r.stdout) != W * H * 3:
            return None
        m = re.search(rb"pts_time:\s*(-?[0-9.]+)", r.stderr)
        tt = t + max(0.0, float(m.group(1))) if m else t
        return (tt,) + analiza_frame(np.frombuffer(r.stdout, np.uint8).reshape(H, W, 3))

    ts, F, V = [], [], []
    for i, res in enumerate(map(uno, pasos)):
        if res:
            ts.append(res[0]); F.append(res[1]); V.append(res[2])
        job.av[0] = (i + 1) / n
    return np.array(ts), np.array(F), np.array(V)


def analizar_rapido(job, dur, n_final=6):
    """La busqueda de miniatura en version corta: muestreo por saltos, busqueda fina alrededor de los mejores momentos
    (a 30 fps: en videos de 60 fps se salta uno de cada dos fotogramas) y revision detallada solo de los finalistas.
    -> n_final candidatos [{t, img 640x360, ...}] del mejor al peor (luego la IA elige uno)."""
    job.girar = aspecto_video(job.ruta) < 0.95
    job.f60 = fps_video(job.ruta) > 45
    ts, F, V = muestrear_rapido(job, dur)
    if len(ts) < 3:
        raise RuntimeError("No pude leer fotogramas de este video.")
    ps = Puntuador(F, V, {"perfil": True})
    q, desc = ps(F, V)
    cand = [dict(t=float(ts[i]), s=float(q[i]), d=bool(desc[i]), tag="") for i in range(len(ts))]
    sep0 = max(15.0, min(dur * .02, 40))
    semillas = []
    for c in sorted([c for c in cand if not c["d"]], key=lambda c: -c["s"]):
        if all(abs(c["t"] - x["t"]) > sep0 for x in semillas):
            semillas.append(c)
        if len(semillas) == 6:
            break
    with ThreadPoolExecutor(2) as ex:
        # videos de 60 fps se leen a 30 fps (se salta uno de cada dos fotogramas) y se puntuan todos esos
        for res in ex.map(lambda c: refinar_fino(job, c["t"], ps, salto=1), semillas):
            for tt, qq, dd in res:
                cand.append(dict(t=tt, s=qq, d=dd, tag="🎯 afinado"))
    job.check()
    asp = aspecto_video(job.ruta)
    ancho_v = min(1.0, (9 / 16) / asp) if not job.girar else min(1.0, asp * 9 / 16)
    previos = []
    for c in sorted([c for c in cand if not c["d"]], key=lambda c: -c["s"]) + sorted([c for c in cand if c["d"]], key=lambda c: -c["s"]):
        if all(abs(c["t"] - e["t"]) > 3.0 for e in previos):
            previos.append(c)
        if len(previos) >= 14:
            break
    with ThreadPoolExecutor(2) as ex:
        pool = [r for r in ex.map(lambda c: revisar(job, c, ancho_v), previos) if r]
    if not pool:
        raise RuntimeError("No pude revisar los fotogramas elegidos.")
    qh, _ = puntuar_detalle(pool)
    qh = qh * np.array([.5 if p["d"] else 1.0 for p in pool])
    orden = elegir_diversos(pool, qh, n_final, max(10.0, min(dur * .03, 60)))
    return [pool[i] for i in orden]


def guardar_fotograma(ruta, t, destino):
    """El fotograma elegido a resolucion completa, en JPG de buena calidad y de menos de 2 MB (limite de YouTube)."""
    for q in (2, 3, 5):
        correr(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", "%.3f" % max(0.0, t - 0.002), "-i", ruta,
                "-frames:v", "1", "-q:v", str(q), destino], capture_output=True)
        if os.path.isfile(destino) and 0 < os.path.getsize(destino) < 2 * 1024 * 1024:
            return True
    return os.path.isfile(destino) and os.path.getsize(destino) > 0


def limpio_archivo(n):
    return re.sub(r'[\\/:*?"<>|]+', "_", os.path.splitext(os.path.basename(str(n or "video")))[0]).strip(" .") or "video"


def texto_carpeta(r):
    """Contenido de 'titulos y descripcion.txt'."""
    t = "TÍTULOS SUGERIDOS:\n" + "\n".join("%d. %s" % (i + 1, x) for i, x in enumerate(r.get("titulos") or [])) + "\n\n"
    t += "DESCRIPCIÓN:\n" + (r.get("descripcion") or "")
    if r.get("hashtags"):
        t += "\n\n" + " ".join(r["hashtags"])
    if r.get("cierre"):
        t += "\n\n" + r["cierre"]
    return t + "\n"


def preparar_rapido(job, ruta, usar_voz=True, con_mini=True):
    """Parte 1 de un video (sin la IA de texto): Whisper en la tarjeta de video y, al mismo tiempo, la busqueda de la
    miniatura en el procesador. -> dict con todo lo que necesita la IA."""
    t0 = time.time()
    dur = duracion(ruta)
    sub = Job(ruta)                       # trabajo hijo: comparte la cancelacion y los procesos con el principal
    sub.procs, sub.check = job.procs, job.check
    out = {"ruta": ruta, "dur": dur}

    audio_listo = threading.Event()     # el disco se usa por turnos: primero se saca el audio

    def miniatura():
        try:
            audio_listo.wait(120)
            out["frames"] = fotogramas_contexto(job, ruta, dur)
            if con_mini:
                out["cands"] = analizar_rapido(sub, dur)
        except Cancelado:
            raise
        except Exception as e:
            out["error_mini"] = str(e)

    th = threading.Thread(target=miniatura, daemon=True)
    th.start()
    tx = ""
    if usar_voz and tiene_audio(ruta) and ia_local.estado().get("voz", {}).get("listo"):
        try:
            voz = Job(ruta)
            voz.procs, voz.check = job.procs, job.check
            tx = ia_local.transcribir(voz, ruta, dur, audio_listo=audio_listo)
        except Cancelado:
            audio_listo.set()
            raise
        except Exception as e:
            out["aviso"] = "No pude transcribir la voz (%s)." % e
    audio_listo.set()
    out["tx"] = tx
    th.join()
    job.check()
    if not out.get("frames"):
        raise RuntimeError(out.get("error_mini") or "No pude sacar fotogramas del video.")
    out["t_prep"] = time.time() - t0
    return out


def escribir_rapido(job, prep, carpeta, modelo_texto):
    """Parte 2 de un video: la IA (ya encendida) escribe titulos y descripcion y elige la miniatura; se guarda la carpeta."""
    t0 = time.time()
    cands = prep.get("cands") or []
    jpgs = [jpeg_de(c["img"], 3) for c in cands]
    r = ia_local.descripcion_video(job, prep["frames"], "", os.path.basename(prep["ruta"]), int(prep["dur"]),
                                   ia_local.leer_config().get("yt_ejemplos", []), "", prep.get("tx", ""), modelo_texto,
                                   candidatas=jpgs, lote=True)
    destino = os.path.join(carpeta, limpio_archivo(prep["ruta"]))
    os.makedirs(destino, exist_ok=True)
    with open(os.path.join(destino, "titulos y descripcion.txt"), "w", encoding="utf-8-sig", newline="\r\n") as f:
        f.write(texto_carpeta(r))
    if cands:
        elegida = cands[r["miniatura"] or 0]
        guardar_fotograma(prep["ruta"], elegida["t"], os.path.join(destino, "miniatura.jpg"))
        r["t_miniatura"] = elegida["t"]
    r["carpeta"], r["t_ia"] = destino, time.time() - t0
    return r


def trabajo_rapido(job, rutas, carpeta, modelo_texto="qwen36", usar_voz=True, con_mini=True):
    """Para muchos videos: primero se escucha y se busca la miniatura de todos; despues la IA de texto se enciende UNA
    sola vez y escribe todos (encenderla tardaba casi tanto como escribir)."""
    job.rapido, n = [], len(rutas)
    grupo = (ia_local.MODELOS_TEXTO.get(modelo_texto) or ia_local.MODELOS_TEXTO["qwen36"])["grupo"]
    try:
        preps = []
        for k, ruta in enumerate(rutas):
            job.check()
            job.ia = "Whisper + algoritmo de miniaturas" if con_mini else "Whisper (voz)"
            que = "escuchando y buscando la mejor miniatura" if con_mini else "escuchando"
            job.msg, job.pct = "Video %d de %d: %s..." % (k + 1, n, que), 50 * k / n
            try:
                preps.append(preparar_rapido(job, ruta, usar_voz, con_mini))
            except Cancelado:
                raise
            except Exception as e:
                job.rapido.append({"video": os.path.basename(ruta), "error": str(e)})
        if preps:
            job.ia = ia_local.nombre_texto(grupo)
            ia_local.tomar_gpu(job, "otra IA esta usando la tarjeta de video")
            try:
                for k, prep in enumerate(preps):
                    job.check()
                    nombre = os.path.basename(prep["ruta"])
                    job.pct = 50 + 50 * k / len(preps)
                    try:
                        r = escribir_rapido(job, prep, carpeta, modelo_texto)
                        job.rapido.append({"video": nombre, "carpeta": r["carpeta"], "titulos": r["titulos"],
                                           "aviso": " ".join(x for x in (prep.get("aviso"), prep.get("error_mini")) if x),
                                           "segundos": round(prep["t_prep"] + r["t_ia"], 1)})
                    except Cancelado:
                        raise
                    except Exception as e:
                        job.rapido.append({"video": nombre, "error": str(e)})
                    job.msg = "Listo %d de %d: %s" % (k + 1, len(preps), nombre)
            finally:
                ia_local.JUEZ.detener()
                ia_local.GPU.release()
        job.pct, job.done = 100, True
    except Cancelado:
        job.cancelado, job.error = True, "Cancelado."
    except Exception as e:
        job.error = str(e) if isinstance(e, RuntimeError) else "No se pudo terminar (%s)." % e
    job.fin = time.time()


COLA_TEXTO = []                       # videos esperando para que la IA escriba su titulo y descripcion (en orden de llegada)
COLA_TEXTO_LOCK = threading.Lock()
COLA_TEXTO_ACTIVO = [None]            # el que esta usando la IA ahora


def esperar_turno(job):
    """Cola real: de uno en uno, hasta que el de adelante termina TODO (voz, titulos, descripcion y ortografia) no empieza
    el siguiente. Mientras espera no cuenta tiempo. Uno en pausa no frena a los demas; uno cancelado sale de la cola."""
    with COLA_TEXTO_LOCK:
        COLA_TEXTO.append(job)
    job.en_cola = True
    try:
        while True:
            if job.cancelado:
                raise Cancelado()
            with COLA_TEXTO_LOCK:
                if COLA_TEXTO_ACTIVO[0] is None or COLA_TEXTO_ACTIVO[0].fin or COLA_TEXTO_ACTIVO[0].cancelado:
                    COLA_TEXTO_ACTIVO[0] = None
                    candidatos = [j for j in COLA_TEXTO if not j.pausado and not j.cancelado]
                    if candidatos and candidatos[0] is job:
                        COLA_TEXTO_ACTIVO[0] = job
                        COLA_TEXTO.remove(job)
                        break
                antes = sum(1 for j in COLA_TEXTO[:COLA_TEXTO.index(job)] if not j.cancelado) + (1 if COLA_TEXTO_ACTIVO[0] else 0)
            job.msg = "⏳ En cola: " + ("esperando a que termine el anterior" if antes <= 1 else "hay %d videos antes" % antes) + (" (en pausa)" if job.pausado else "")
            time.sleep(.3)
    except BaseException:
        with COLA_TEXTO_LOCK:
            if job in COLA_TEXTO:
                COLA_TEXTO.remove(job)
        job.en_cola = False
        raise
    # empieza de verdad: desde aqui cuenta el tiempo
    job.t0, job.en_pausa, job.pausa_ini = time.time(), 0.0, (time.time() if job.pausado else None)
    job.en_cola = False


def _jpgs_de(minis):
    """Las miniaturas que manda la interfaz (data:image/jpeg;base64,...) -> bytes JPEG (maximo 6)."""
    out = []
    for m in (minis or [])[:6]:
        try:
            b = base64.b64decode(str(m).split(",", 1)[1])
            if b[:3] == b"\xff\xd8\xff":
                out.append(b)
        except Exception:
            pass
    return out


def trabajo_texto(job, ruta, titulo, notas, modelo_texto="qwen36", usar_voz=True, minis=None):
    try:
        esperar_turno(job)
        job.msg, job.pct = "Sacando fotogramas del video...", 3
        job.ia = "ffmpeg"
        dur = duracion(ruta)
        frames = fotogramas_contexto(job, ruta, dur)
        tx = ""
        if usar_voz and tiene_audio(ruta) and ia_local.estado().get("voz", {}).get("listo"):
            job.ia = "Whisper large-v3-turbo (voz)"
            try:
                tx = ia_local.transcribir(job, ruta, dur)
            except Cancelado:
                raise
            except Exception as e:
                job.aviso = "No pude transcribir la voz (%s); escribo solo con lo que se ve." % e
        job.ia = ia_local.nombre_texto((ia_local.MODELOS_TEXTO.get(modelo_texto) or ia_local.MODELOS_TEXTO["qwen36"])["grupo"])
        job.texto = ia_local.descripcion_video(job, frames, titulo or "", os.path.basename(ruta), int(dur),
                                               ia_local.leer_config().get("yt_ejemplos", []), notas or "", tx, modelo_texto,
                                               minis=minis or ())
        job.texto["transcripcion"] = bool(tx)
        job.pct, job.done = 100, True
    except Cancelado:
        job.cancelado, job.error = True, "Cancelado."
    except Exception as e:
        job.error = str(e) if isinstance(e, RuntimeError) else "No se pudo escribir la descripcion (%s)." % e
    job.fin = time.time()
    with COLA_TEXTO_LOCK:
        if COLA_TEXTO_ACTIVO[0] is job:
            COLA_TEXTO_ACTIVO[0] = None


def info_perfil():
    base = {"perfiles": listar_perfiles(), "activo": PERFIL.get("nombre", "") if PERFIL else ""}
    if not PERFIL:
        return dict(base, entrenado=False)
    return dict(base, entrenado=True, modo=PERFIL["modo"], buenas=PERFIL["buenas"], descartes=PERFIL["descartes"],
                precision=PERFIL["precision"], ver=PERFIL.get("ver", 1),
                carpetas=PERFIL.get("carpetas") or [])


class Api:
    """Lo que la interfaz puede pedirle a Python. Sin servidor ni puertos."""

    def elegir(self):
        import webview
        tipo = webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else webview.OPEN_DIALOG
        r = VENTANA[0].create_file_dialog(tipo, allow_multiple=True, file_types=(
            "Videos (*.mp4;*.mkv;*.mov;*.avi;*.webm;*.flv;*.ts)", "Todos (*.*)"))
        return list(r or [])

    def carpeta(self):
        import webview
        tipo = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
        r = VENTANA[0].create_file_dialog(tipo)
        return (r[0] if r else "")

    def perfil(self):
        return info_perfil()

    def elegir_perfil(self, nombre):
        ia_local.cambiar_config(perfil_activo=nombre or "")
        cargar_perfil(nombre or "")
        return info_perfil()

    def borrar_perfil(self, nombre):
        try:
            os.remove(ruta_perfil(nombre))
        except OSError:
            pass
        if (ia_local.leer_config().get("perfil_activo") or "") == limpio_nombre(nombre):
            ia_local.cambiar_config(perfil_activo="")
        cargar_perfil()
        return info_perfil()

    def elegir_modelo_texto(self, clave):
        if clave in ia_local.MODELOS_TEXTO:
            ia_local.cambiar_config(modelo_texto=clave)
        return ia_local.estado()

    def estado_ia(self):
        return ia_local.estado()

    # ---- estilo de titulos
    def titulos_buenos(self):
        return ia_local.titulos_buenos()

    def guardar_titulos(self, lista):
        return ia_local.guardar_titulos(lista)

    def aprender_titulo(self, titulo):
        return ia_local.aprender_titulo(titulo)

    # ---- la cola y las tarjetas sobreviven a un cierre
    def guardar_estado(self, datos):
        return bool(nexo_estado and nexo_estado.guardar("selector", "cola", datos))

    def cargar_estado(self):
        d = (nexo_estado.cargar("selector", "cola", None) if nexo_estado else None) or {}
        if not isinstance(d, dict):
            return {}
        d["cola"] = [p for p in d.get("cola", []) if isinstance(p, str) and os.path.isfile(p)]
        d["p2"] = [c for c in d.get("p2", []) if isinstance(c, dict) and isinstance(c.get("path"), str) and os.path.isfile(c["path"])]
        return d

    def bandeja(self):
        """Videos que otra app de Nexo (otra app) dejó para Encuadre: devuelve las rutas que existen y las saca de la bandeja.
        Los que aún no existen (se están terminando de guardar) esperan hasta 10 min; luego se descartan."""
        try:
            if not nexo_estado:
                return []
            datos = nexo_estado.cargar("bandeja", "selector", None)
            items = datos.get("items") if isinstance(datos, dict) else None
            if not items:
                return []
            listas, quedan, vistos, ahora = [], [], set(), time.time()
            for it in items:
                ruta = it.get("ruta") if isinstance(it, dict) else it if isinstance(it, str) else None
                if not isinstance(ruta, str) or not ruta:
                    continue
                if os.path.isfile(ruta):
                    if ruta.lower() not in vistos:
                        vistos.add(ruta.lower())
                        listas.append(ruta)
                else:
                    t = it.get("t") if isinstance(it, dict) else None
                    if isinstance(t, (int, float)) and 0 <= ahora - t < 600:
                        quedan.append(it)
            # lo que otra app haya añadido mientras tanto se conserva
            nuevos = nexo_estado.cargar("bandeja", "selector", None)
            for it in (nuevos.get("items") if isinstance(nuevos, dict) else None) or []:
                if it not in items:
                    quedan.append(it)
            nexo_estado.guardar("bandeja", "selector", {"items": quedan})
            return listas
        except Exception:
            return []

    def avisar(self, titulo, texto=""):
        if nexo_estado:
            nexo_estado.aviso(str(titulo), str(texto))

    def instalar_ia(self, grupo):
        if grupo not in ia_local.PIEZAS:
            return ""
        if ia_local.INSTALANDO.locked():
            return "ocupado"
        job = Job()
        JOBS[job.id] = job
        job.msg = "Preparando la descarga..."
        threading.Thread(target=ia_local.trabajo_instalar, args=(job, grupo), daemon=True).start()
        return job.id

    def carpeta_ia(self):
        """Deja elegir otra carpeta para la IA. Lo ya descargado se queda donde estaba."""
        import webview
        tipo = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
        r = VENTANA[0].create_file_dialog(tipo)
        c = (r[0] if isinstance(r, (list, tuple)) and r else r) or ""
        if not c:
            return ia_local.estado()
        c = os.path.join(c, "SelectorMiniaturas_IA") if os.path.basename(c.rstrip("\\/")) != "SelectorMiniaturas_IA" else c
        try:
            os.makedirs(c, exist_ok=True)
            prueba = os.path.join(c, ".prueba")
            open(prueba, "w").close()
            os.remove(prueba)
        except Exception as e:
            out = ia_local.estado()
            out["error"] = "No puedo escribir en esa carpeta (%s)." % e
            return out
        ia_local.cambiar_config(carpeta_ia=c)
        return ia_local.estado()

    def info_video(self, ruta):
        return info_video(ruta)

    def ejemplos_youtube(self):
        return [{"titulo": ((e.get("descripcion") or "").strip().split("\n")[0][:70]), "url": e.get("url", "")} for e in ia_local.leer_config().get("yt_ejemplos", [])]

    def aprender_youtube(self, texto):
        return ia_local.aprender_youtube(texto)

    def borrar_ejemplos(self):
        ia_local.cambiar_config(yt_ejemplos=None)
        return True

    def generar_descripcion(self, ruta, titulo, notas, modelo_texto="qwen36", usar_voz=True, minis=None):
        if modelo_texto in ia_local.MODELOS_TEXTO:
            ia_local.cambiar_config(modelo_texto=modelo_texto)
        job = Job(ruta)
        JOBS[job.id] = job
        threading.Thread(target=trabajo_texto, args=(job, ruta, titulo or "", notas or "", modelo_texto, bool(usar_voz),
                                                        _jpgs_de(minis)), daemon=True).start()
        return job.id

    def carpeta_rapida(self, elegir=False):
        """Carpeta donde el modo rapido deja una carpetita por video. Se recuerda; elegir=True la cambia."""
        c = ia_local.leer_config().get("carpeta_rapida") or ""
        if elegir is None:      # solo consultar
            return c
        if elegir or not c or not os.path.isdir(c):
            import webview
            tipo = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
            r = VENTANA[0].create_file_dialog(tipo, directory=c if os.path.isdir(c) else "")
            n = (r[0] if isinstance(r, (list, tuple)) and r else r) or ""
            if n:
                c = n
                ia_local.cambiar_config(carpeta_rapida=c)
            elif elegir or not os.path.isdir(c):
                return ""
        return c

    def sin_miniatura(self, valor=None):
        """La casilla «No elegir miniatura» del modo rapido; se recuerda. valor=None: solo consultar."""
        if valor is not None:
            ia_local.cambiar_config(rapido_sin_mini=bool(valor))
        return bool(ia_local.leer_config().get("rapido_sin_mini"))

    def rapido(self, rutas, carpeta, modelo_texto="qwen36", usar_voz=True, con_mini=True):
        """Para cada video: la mejor miniatura + 10 titulos + descripcion, en <carpeta>/<nombre del video>/."""
        if modelo_texto in ia_local.MODELOS_TEXTO:
            ia_local.cambiar_config(modelo_texto=modelo_texto)
        rutas = [r for r in (rutas or []) if os.path.isfile(r)]
        if not rutas or not carpeta:
            return ""
        os.makedirs(carpeta, exist_ok=True)
        job = Job(rutas[0])
        JOBS[job.id] = job
        threading.Thread(target=trabajo_rapido, args=(job, rutas, carpeta, modelo_texto, bool(usar_voz), bool(con_mini)), daemon=True).start()
        return job.id

    def resultado_rapido(self, id):
        j = JOBS.pop(id, None)
        return getattr(j, "rapido", None) if j else None

    def abrir_carpeta(self, ruta):
        if ruta and os.path.isdir(ruta):
            os.startfile(ruta)
        return True

    def guardar_texto(self, nombre, contenido):
        """Guarda un .txt (titulos + descripcion + hashtags); pide donde."""
        import webview
        tipo = webview.FileDialog.SAVE if hasattr(webview, "FileDialog") else webview.SAVE_DIALOG
        r = VENTANA[0].create_file_dialog(tipo, save_filename=nombre, file_types=("Texto (*.txt)",))
        if not r:
            return ""
        ruta = r if isinstance(r, str) else r[0]
        if not ruta.lower().endswith(".txt"):
            ruta += ".txt"
        with open(ruta, "w", encoding="utf-8-sig", newline="\r\n") as f:
            f.write(str(contenido or ""))
        return ruta

    def plataforma(self, valor=None):
        """Para que plataforma son los hashtags (youtube | facebook); se recuerda. valor=None: solo consultar."""
        if valor in ia_local.HASHTAGS_PLATAFORMA:
            ia_local.cambiar_config(plataforma_tags=valor)
        return {"elegida": ia_local.plataforma_tags(), "comunes": ia_local.HASHTAGS_PLATAFORMA}

    def hashtags_para(self, plataforma, del_video, texto=""):
        return ia_local.hashtags_para(plataforma, del_video or [], texto or "")

    def carpeta_descargas(self):
        """Una sola vez para «Descargar todas»: elige la carpeta donde va una carpetita por video."""
        import webview
        tipo = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
        c = ia_local.leer_config().get("carpeta_descargas") or ""
        r = VENTANA[0].create_file_dialog(tipo, directory=c if os.path.isdir(c) else "")
        base = (r[0] if isinstance(r, (list, tuple)) and r else r) or ""
        if base:
            ia_local.cambiar_config(carpeta_descargas=base)
        return base

    def descarga_total(self, nombre_video, texto, imagenes, base="", sufijo=""):
        """Pide una carpeta (o usa `base`) y dentro crea 'titulo, descripcion e imagenes de <video>' con el .txt y las
        miniaturas."""
        if not base:
            import webview
            tipo = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
            r = VENTANA[0].create_file_dialog(tipo)
            base = (r[0] if isinstance(r, (list, tuple)) and r else r) or ""
        if not base or not os.path.isdir(base):
            return ""
        limpio = re.sub(r'[\\/:*?"<>|]+', "_", os.path.splitext(os.path.basename(str(nombre_video or "video")))[0]).strip() or "video"
        suf = re.sub(r'[\\/:*?"<>|]+', "_", str(sufijo or "")).strip().strip(".")
        if suf:        # el mismo video con distintas IAs: una carpeta por cada una
            limpio = "%s [%s]" % (limpio, suf)
        carpeta = os.path.join(base, "titulo, descripcion e imagenes de %s" % limpio)
        os.makedirs(carpeta, exist_ok=True)
        if (texto or "").strip():
            with open(os.path.join(carpeta, "titulo y descripcion.txt"), "w", encoding="utf-8-sig", newline="\r\n") as f:
                f.write(texto)
        usados = set()
        for k, x in enumerate(imagenes or []):
            n = re.sub(r'[\\/:*?"<>|]+', "_", str(x.get("nombre") or "miniatura_%02d.png" % (k + 1)))
            while n in usados:
                n = "%d_%s" % (k + 1, n)
            usados.add(n)
            with open(os.path.join(carpeta, n), "wb") as f:
                f.write(base64.b64decode(str(x["data"]).split(",", 1)[1]))
        return carpeta

    def resultado_texto(self, id):
        j = JOBS.pop(id, None)
        return j.texto if j else None

    def cerrar(self, id):
        """Quita un video ya analizado: borra sus capturas temporales y lo olvida."""
        j = JOBS.pop(id, None)
        if j:
            j.matar()
            shutil.rmtree(os.path.join(DATOS, id), ignore_errors=True)
        return True

    def guardar_zip(self, nombre, archivos):
        """archivos: lista de {"nombre": "...png", "data": "data:image/png;base64,..."}. Pide donde guardar el .zip."""
        import webview, zipfile
        tipo = webview.FileDialog.SAVE if hasattr(webview, "FileDialog") else webview.SAVE_DIALOG
        r = VENTANA[0].create_file_dialog(tipo, save_filename=nombre, file_types=("Archivo ZIP (*.zip)",))
        if not r:
            return ""
        ruta = r if isinstance(r, str) else r[0]
        if not ruta.lower().endswith(".zip"):
            ruta += ".zip"
        with zipfile.ZipFile(ruta, "w", zipfile.ZIP_STORED) as z:
            usados = set()
            for k, x in enumerate(archivos or []):
                n = os.path.basename(str(x.get("nombre") or "miniatura_%02d.png" % (k + 1)))
                while n in usados:
                    n = "%d_%s" % (k + 1, n)
                usados.add(n)
                z.writestr(n, base64.b64decode(str(x["data"]).split(",", 1)[1]))
        return ruta

    def entrenar(self, buenas, descartes, nombre="Principal"):
        job = Job()
        JOBS[job.id] = job
        threading.Thread(target=trabajo_entrenar, args=(job, buenas, descartes or "", nombre or "Principal"), daemon=True).start()
        return job.id

    def analizar(self, path, opc=None):
        job = Job(path)
        JOBS[job.id] = job
        threading.Thread(target=trabajo, args=(job, opc or {}), daemon=True).start()
        return job.id

    def estado(self, id):
        j = JOBS.get(id)
        if not j:
            return {"error": "Trabajo desconocido.", "ia": "", "done": False, "msg": "", "pct": 0, "elapsed": 0, "ts": [], "tags": [], "aviso": "", "info": {}, "cx": [], "oh": [], "ov": []}
        return {"msg": j.msg, "pct": j.pct, "elapsed": j.elapsed(), "done": j.done, "error": j.error, "pausado": j.pausado, "en_cola": j.en_cola,
                "ts": [r["t"] for r in (j.result or [])], "tags": [r["tag"] for r in (j.result or [])],
                "ia": j.ia, "aviso": j.aviso, "info": j.info, "cx": [r.get("cx", .5) for r in (j.result or [])], "cy": [r.get("cy", .5) for r in (j.result or [])],
                "oh": j.orden.get("h", []), "ov": j.orden.get("v", [])}

    def cancelar(self, id):
        j = JOBS.get(id)
        if j:
            j.matar()

    def pausar(self, id, valor):
        j = JOBS.get(id)
        if j:
            j.pausar(bool(valor))
        return bool(j and j.pausado)

    def imagen(self, id, i):
        with open(JOBS[id].result[int(i)]["file"], "rb") as f:
            return "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()

    def guardar(self, nombre, dataurl):
        import webview
        tipo = webview.FileDialog.SAVE if hasattr(webview, "FileDialog") else webview.SAVE_DIALOG
        r = VENTANA[0].create_file_dialog(tipo, save_filename=nombre, file_types=("Imagen PNG (*.png)",))
        if not r:
            return ""
        ruta = r if isinstance(r, str) else r[0]
        if not ruta.lower().endswith(".png"):
            ruta += ".png"
        with open(ruta, "wb") as f:
            f.write(base64.b64decode(dataurl.split(",", 1)[1]))
        return ruta


try:   # estado y avisos comunes de Nexo (cola que sobrevive a un cierre, notificacion de Windows)
    import sys as _s2
    from pathlib import Path as _P2
    _s2.path += [str(p / "comun") for p in _P2(__file__).resolve().parents if (p / "comun" / "nexo_estado.py").exists()]
    import nexo_estado
except Exception:
    nexo_estado = None

try:   # registro de Nexo: qué se hizo, errores y cómo se cerró (NEXO\datos\logs)
    import sys as _s
    from pathlib import Path as _P
    _s.path += [str(p / "comun") for p in _P(__file__).resolve().parents if (p / "comun" / "nexo_registro.py").exists()]
    import nexo_registro
    nexo_registro.iniciar("selector")
except Exception:
    nexo_registro = None


TITULO_VENTANA = "Encuadre"


def reparar_dibujo():
    """Cuando Nexo muestra esta ventana por su cuenta (la abre oculta y luego la muestra con Windows), el motor de la pagina
    (WebView2) no se entera de que ya es visible y deja la pagina toda blanca. Durante los primeros segundos se vigila:
    si la ventana se ve pero la pagina no, se le avisa (window.show) y, si hace falta, se le da el tamano de la ventana.
    No hace nada si todo esta bien."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes as W
    u = ctypes.windll.user32
    u.FindWindowW.restype = W.HWND
    CB = ctypes.WINFUNCTYPE(ctypes.c_bool, W.HWND, W.LPARAM)

    def tam(h):
        r = W.RECT()
        u.GetClientRect(h, ctypes.byref(r))
        return r.right, r.bottom

    def clase(h):
        b = ctypes.create_unicode_buffer(64)
        u.GetClassNameW(h, b, 64)
        return b.value

    t0 = time.time()
    avisos = 0
    while time.time() - t0 < 120:
        time.sleep(0.4 if time.time() - t0 < 40 else 2.0)
        try:
            top = u.FindWindowW(None, TITULO_VENTANA)
            if not top or not u.IsWindowVisible(top):
                continue
            w, h = tam(top)
            if w < 50 or h < 50:
                continue
            hijos = []
            u.EnumChildWindows(top, CB(lambda c, _l: (hijos.append(c), True)[1]), 0)
            motor = [c for c in hijos if clase(c) == "Chrome_WidgetWin_1"]
            tapado = bool(motor) and not any(u.IsWindowVisible(c) for c in motor)
            if tapado and avisos < 6:
                avisos += 1
                if VENTANA:
                    VENTANA[0].show()
                if nexo_registro:
                    nexo_registro.anotar("NOTA", "la pagina estaba oculta aunque la ventana se veia: se le aviso (window.show)")
                time.sleep(0.5)
                if not any(u.IsWindowVisible(c) for c in motor):     # por si el aviso no basto: se muestran a la fuerza
                    for c in hijos:
                        u.ShowWindow(c, 8)
            cambio = False
            for c in hijos:
                if tam(c) != (w, h):
                    u.MoveWindow(c, 0, 0, w, h, True)
                    cambio = True
            if cambio:
                u.SetWindowPos(top, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)   # y que se redibuje
        except Exception:
            pass


def main():
    import webview
    if nexo_registro:
        nexo_registro.vigilar_webview()
    shutil.rmtree(DATOS, ignore_errors=True)
    os.makedirs(DATOS, exist_ok=True)
    migrar_perfil_viejo()
    cargar_perfil()
    VENTANA.append(webview.create_window("Encuadre", os.path.join(AQUI, "interfaz.html"),
                                         js_api=Api(), width=1560, height=940, min_size=(1000, 640)))
    threading.Thread(target=reparar_dibujo, daemon=True).start()
    webview.start(enlazar_arrastre)
    for j in JOBS.values():
        j.matar()
    ia_local.limpiar_al_salir()
    shutil.rmtree(DATOS, ignore_errors=True)
    os._exit(0)


if __name__ == "__main__":
    main()

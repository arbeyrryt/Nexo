"""IA integrada del Selector de miniaturas: funciona sola, sin Ollama, ComfyUI ni otros programas abiertos.

- Juez de fotogramas: llama.cpp (llama-server, CUDA) + Qwen3.6-35B-A3B con vision (Apache 2.0).
- Voz: whisper.cpp + Whisper large-v3-turbo.

La app descarga los motores y los modelos una sola vez (boton "Descargar"), los guarda en una carpeta propia
y los enciende y apaga ella misma cuando los necesita. Nunca hay dos modelos en la tarjeta de video a la vez."""
import base64, hashlib, json, os, random, re, shutil, socket, subprocess, sys, threading, time, unicodedata, uuid
import urllib.error, urllib.request, zipfile

SINVENTANA = getattr(subprocess, "CREATE_NO_WINDOW", 0)
import nexo_rutas
CARPETA_APP = str(nexo_rutas.DATOS / "encuadre")
CONFIG_RUTA = os.path.join(CARPETA_APP, "config.json")
AGENTE = "SelectorMiniaturas/0.7"
_CFG = threading.Lock()

# ----------------------------------------------------------------------------- configuracion compartida con app.py
def leer_config():
    with _CFG:
        try:
            with open(CONFIG_RUTA, "r", encoding="utf-8") as f:
                d = json.load(f)
                return d if isinstance(d, dict) else {}
        except Exception:
            return {}


def cambiar_config(**cambios):
    """Lee, cambia y guarda config.json de una vez (None borra la clave)."""
    with _CFG:
        try:
            with open(CONFIG_RUTA, "r", encoding="utf-8") as f:
                d = json.load(f)
                d = d if isinstance(d, dict) else {}
        except Exception:
            d = {}
        for k, v in cambios.items():
            if v is None:
                d.pop(k, None)
            else:
                d[k] = v
        os.makedirs(CARPETA_APP, exist_ok=True)
        tmp = CONFIG_RUTA + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, CONFIG_RUTA)
        return d


# ----------------------------------------------------------------------------- donde vive la IA
def carpeta_por_defecto():
    return str(nexo_rutas.IA)


def carpeta_ia():
    return carpeta_por_defecto()


def ruta(*partes):
    return os.path.join(carpeta_ia(), *partes)


# ----------------------------------------------------------------------------- lo que se descarga
# Versiones fijas y probadas de los motores. Si algun dia desaparecen de GitHub, se busca la mas nueva equivalente.
LLAMA_TAG = "b13072"
SD_TAG = "master-1204-682da3a"
MODELO_JUEZ = "Qwen 3.6 35B-A3B (vision)"
_LLAMA = (["llama-%s-bin-win-cuda-12.4-x64.zip" % LLAMA_TAG, "cudart-llama-bin-win-cuda-12.4-x64.zip"]
          if nexo_rutas.NVIDIA else ["llama-%s-bin-win-vulkan-x64.zip" % LLAMA_TAG])
_LLAMA_ZIPS = [("ggml-org/llama.cpp", LLAMA_TAG, n, "^%s$" % re.escape(n).replace(LLAMA_TAG, r"b\d+")) for n in _LLAMA]
PIEZAS = {
    "juez": [
        dict(id="motor_juez", nombre="motor del juez (llama.cpp)", carpeta="motores/llama", exe="llama-server.exe", gb=0.75,
             zips=_LLAMA_ZIPS),
        dict(id="modelo_qwen36", nombre="modelo de IA (Qwen 3.6 35B-A3B)", carpeta="modelos/qwen36", gb=20.2,
             hf=[("ggml-org/Qwen3.6-35B-A3B-GGUF", "Qwen3.6-35B-A3B-Q4_K_M.gguf", "modelo"),
                 ("ggml-org/Qwen3.6-35B-A3B-GGUF", "mmproj-Qwen3.6-35B-A3B-Q8_0.gguf", "vision")]),
    ],
}
WHISPER_TAG = "b5907"
_WHISPER = "whisper-bin-win-cuda-12.4.0-x64.zip" if nexo_rutas.NVIDIA else "whisper-bin-x64.zip"   # sin NVIDIA: procesador
PIEZAS["voz"] = [
    dict(id="motor_voz", nombre="motor de voz (whisper.cpp)", carpeta="motores/whisper", exe="whisper-cli.exe", gb=0.7,
         zips=[("ggml-org/whisper.cpp", WHISPER_TAG, _WHISPER, "^%s$" % re.escape(_WHISPER))]),
    dict(id="modelo_voz", nombre="modelo de voz (Whisper large-v3-turbo)", carpeta="modelos/voz", gb=1.51,
         hf=[("ggerganov/whisper.cpp", "ggml-large-v3-turbo.bin", "voz")]),
]
NOMBRE_GRUPO = {"juez": "modelo de texto y vision (Qwen 3.6)", "voz": "reconocimiento de voz (Whisper)"}
# IAs de texto/vision que se pueden elegir para escribir titulos y descripciones
MODELOS_TEXTO = {"qwen36": dict(grupo="juez", nombre="Qwen 3.6 35B-A3B")}
def nombre_texto(grupo):
    for m in MODELOS_TEXTO.values():
        if m["grupo"] == grupo:
            return m["nombre"]
    return grupo


def _marca(p):
    return ruta(p["carpeta"], ".instalado.json")


def info_pieza(p):
    """Devuelve el registro de instalacion si la pieza esta completa y sus archivos siguen ahi."""
    try:
        with open(_marca(p), "r", encoding="utf-8") as f:
            reg = json.load(f)
        for rel, tam in reg.get("archivos", {}).items():
            a = ruta(p["carpeta"], rel)
            if not os.path.isfile(a) or (tam and os.path.getsize(a) != tam):
                return None
        return reg
    except Exception:
        return None


def grupo_listo(g):
    return all(info_pieza(p) for p in PIEZAS[g])


def archivo_de(g, clave):
    """Ruta de un archivo instalado: clave 'exe' para el motor, o la etiqueta de un modelo ('modelo', 'vae'...)."""
    for p in PIEZAS[g]:
        reg = info_pieza(p)
        if not reg:
            continue
        if clave == "exe" and p.get("exe") and reg.get("exe"):
            return ruta(p["carpeta"], reg["exe"])
        for repo, rel, etiqueta in p.get("hf", []):
            if etiqueta == clave:
                return ruta(p["carpeta"], os.path.basename(rel))
    raise RuntimeError("Falta descargar el %s. Pulsa \"Descargar\" en la seccion IA integrada." % NOMBRE_GRUPO[g])


def libre_gb(carpeta):
    c = os.path.abspath(carpeta)
    while c and not os.path.exists(c):
        padre = os.path.dirname(c)
        if padre == c:
            break
        c = padre
    try:
        return shutil.disk_usage(c).free / 1024 ** 3
    except Exception:
        return -1.0


def estado():
    out = {"carpeta": carpeta_ia(), "libre_gb": round(libre_gb(carpeta_ia()), 1), "juez_modelo": MODELO_JUEZ}
    for g, piezas in PIEZAS.items():
        faltan = [p for p in piezas if not info_pieza(p)]
        out[g] = {"listo": not faltan, "faltan_gb": round(sum(p["gb"] for p in faltan), 1)}
    out["modelos_texto"] = {k: dict(nombre=m["nombre"], grupo=m["grupo"], **out[m["grupo"]]) for k, m in MODELOS_TEXTO.items()}
    out["modelo_texto_elegido"] = leer_config().get("modelo_texto", "qwen36")
    return out


# ----------------------------------------------------------------------------- descargas (con reanudacion y verificacion)
class _Red(Exception):
    pass


def _abrir(url, desde=0, timeout=60):
    h = {"User-Agent": AGENTE}
    if desde:
        h["Range"] = "bytes=%d-" % desde
    return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)


def _json_url(url, timeout=30):
    with _abrir(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _mb(x):
    return "%.1f GB" % (x / 1024 ** 3) if x >= 1024 ** 3 else "%.0f MB" % (x / 1024 ** 2)


def descargar(job, url, destino, etiqueta, tam=None, sha=None, avance=None):
    """Descarga url en destino. Reanuda si se corta, comprueba tamano y SHA-256. avance(hecho, total)."""
    parte = destino + ".part"
    os.makedirs(os.path.dirname(destino), exist_ok=True)
    for intento in range(12):
        job.check()
        h = hashlib.sha256() if sha else None
        hecho = os.path.getsize(parte) if os.path.exists(parte) else 0
        if tam and hecho > tam:
            os.remove(parte)
            hecho = 0
        if hecho and h:
            job.msg = "Revisando lo que ya estaba descargado de %s..." % etiqueta
            with open(parte, "rb") as f:
                while True:
                    job.check()
                    b = f.read(8 << 20)
                    if not b:
                        break
                    h.update(b)
        try:
            if tam and hecho == tam:
                pass  # ya estaba completo: solo falta verificar
            else:
                with _abrir(url, hecho) as r:
                    if hecho and getattr(r, "status", 200) != 206:  # el servidor no reanuda: se empieza de cero
                        hecho, h = 0, (hashlib.sha256() if sha else None)
                    largo = int(r.headers.get("Content-Length") or 0)
                    total = tam or (hecho + largo if largo else 0)
                    t0, b0 = time.time(), hecho
                    with open(parte, "ab" if hecho else "wb") as f:
                        while True:
                            job.check()
                            b = r.read(1 << 20)
                            if not b:
                                break
                            f.write(b)
                            if h:
                                h.update(b)
                            hecho += len(b)
                            if avance:
                                avance(hecho, total)
                            dt = time.time() - t0
                            vel = (hecho - b0) / dt if dt > 1 else 0
                            resto = ((total - hecho) / vel) if (vel and total) else 0
                            job.msg = "Descargando %s: %s de %s%s" % (
                                etiqueta, _mb(hecho), _mb(total) if total else "?",
                                (" · %.1f MB/s · faltan %d min" % (vel / 1024 ** 2, resto // 60 + 1)) if vel and total else "")
            if tam and hecho != tam:
                raise _Red("llegaron %d de %d bytes" % (hecho, tam))
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError, _Red) as e:
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403, 404, 410):
                raise RuntimeError("El servidor ya no ofrece %s (error %d)." % (etiqueta, e.code))
            if isinstance(e, urllib.error.HTTPError) and e.code == 416 and os.path.exists(parte):
                os.remove(parte)  # lo guardado no sirve: se vuelve a empezar
            job.msg = "Se corto la descarga de %s; reintentando (%d)..." % (etiqueta, intento + 1)
            for _ in range(min(30, 3 * (intento + 1))):
                job.check()
                time.sleep(1)
            continue
        if sha and h.hexdigest().lower() != sha.lower():
            os.remove(parte)
            if intento < 2:
                job.msg = "%s llego danado; se descarga otra vez..." % etiqueta
                continue
            raise RuntimeError("%s llega danado una y otra vez. Revisa tu conexion o tu disco." % etiqueta)
        os.replace(parte, destino)
        return destino
    raise RuntimeError("No pude descargar %s: la conexion se corta. Vuelve a intentarlo (se reanuda donde quedo)." % etiqueta)


def _asset_github(repo, tag, nombre, patron):
    """URL, tamano y SHA-256 (si GitHub lo da) del archivo de la version fija; si ya no existe, el mas nuevo equivalente."""
    directa = ("https://github.com/%s/releases/download/%s/%s" % (repo, tag, nombre), None, None)
    try:
        rel = _json_url("https://api.github.com/repos/%s/releases/tags/%s" % (repo, tag))
        for a in rel.get("assets", []):
            if a.get("name") == nombre:
                return a["browser_download_url"], a.get("size"), (a.get("digest") or "").replace("sha256:", "") or None
    except urllib.error.HTTPError as e:
        if e.code not in (404, 410):
            return directa  # API no disponible (limite de consultas, etc.): direccion directa de la version fija
    except Exception:
        return directa
    for rel in _json_url("https://api.github.com/repos/%s/releases?per_page=15" % repo):
        for a in rel.get("assets", []):
            if re.match(patron, a.get("name", "")):
                return a["browser_download_url"], a.get("size"), (a.get("digest") or "").replace("sha256:", "") or None
    raise RuntimeError("No encuentro en GitHub el archivo %s." % nombre)


def _datos_hf(repo, rel):
    """Tamano y SHA-256 de un archivo de Hugging Face (de su API)."""
    carpeta = os.path.dirname(rel)
    url = "https://huggingface.co/api/models/%s/tree/main%s" % (repo, ("/" + carpeta) if carpeta else "")
    for x in _json_url(url):
        if x.get("path") == rel:
            lfs = x.get("lfs") or {}
            return int(lfs.get("size") or x.get("size") or 0) or None, lfs.get("oid")
    raise RuntimeError("Hugging Face ya no tiene el archivo %s de %s." % (rel, repo))


def _hay_espacio(job, carpeta, gb):
    lib = libre_gb(carpeta)
    if 0 <= lib < gb + 2:
        raise RuntimeError("No hay espacio: hacen falta unos %.0f GB libres en %s y hay %.0f GB. "
                           "Libera espacio o elige otra carpeta para la IA." % (gb + 2, carpeta, lib))


def instalar_pieza(job, p, base_pct, span_pct):
    dest = ruta(p["carpeta"])
    reg = {"version": 1, "archivos": {}, "fecha": time.strftime("%Y-%m-%d %H:%M")}
    if p.get("zips"):
        _hay_espacio(job, carpeta_ia(), p["gb"] * 3)
        tmpdir = ruta("descargas")
        os.makedirs(tmpdir, exist_ok=True)
        zips = []
        for k, (repo, tag, nombre, patron) in enumerate(p["zips"]):
            job.msg = "Buscando %s..." % nombre
            url, tam, sha = _asset_github(repo, tag, nombre, patron)
            arch = os.path.join(tmpdir, os.path.basename(url.split("?")[0]))
            parte_pct = span_pct * .8 / len(p["zips"])
            avance = lambda h, t, k=k, pp=parte_pct: setattr(job, "pct", base_pct + k * pp + (pp * h / t if t else 0))
            if not os.path.exists(arch):
                descargar(job, url, arch, p["nombre"], tam, sha, avance)
            zips.append(arch)
        job.msg = "Instalando el %s..." % p["nombre"]
        nueva = dest + ".nuevo"
        shutil.rmtree(nueva, ignore_errors=True)
        os.makedirs(nueva)
        for arch in zips:
            job.check()
            try:
                with zipfile.ZipFile(arch) as z:
                    malo = z.testzip()
                    if malo:
                        raise zipfile.BadZipFile(malo)
                    for m in z.infolist():
                        destino_m = os.path.abspath(os.path.join(nueva, m.filename))
                        if not destino_m.startswith(os.path.abspath(nueva) + os.sep):
                            raise zipfile.BadZipFile("ruta insegura " + m.filename)
                    z.extractall(nueva)
            except zipfile.BadZipFile:
                os.remove(arch)
                shutil.rmtree(nueva, ignore_errors=True)
                raise RuntimeError("Un archivo del %s llego danado y lo borre. Pulsa Descargar otra vez." % p["nombre"])
        exe = None
        for raiz, _, nombres in os.walk(nueva):
            if p["exe"] in nombres:
                exe = os.path.relpath(os.path.join(raiz, p["exe"]), nueva)
                break
        if not exe:
            shutil.rmtree(nueva, ignore_errors=True)
            raise RuntimeError("El paquete descargado no trae %s." % p["exe"])
        # las bibliotecas de CUDA tienen que estar junto al programa
        dir_exe = os.path.dirname(os.path.join(nueva, exe))
        for raiz, _, nombres in os.walk(nueva):
            if os.path.abspath(raiz) == os.path.abspath(dir_exe):
                continue
            for n in nombres:
                if n.lower().endswith(".dll") and not os.path.exists(os.path.join(dir_exe, n)):
                    shutil.copy2(os.path.join(raiz, n), os.path.join(dir_exe, n))
        if os.path.isdir(dest):
            viejo = dest + ".viejo"
            shutil.rmtree(viejo, ignore_errors=True)
            os.replace(dest, viejo)
            shutil.rmtree(viejo, ignore_errors=True)
        os.replace(nueva, dest)
        reg["exe"] = exe
        for raiz, _, nombres in os.walk(dest):
            for n in nombres:
                a = os.path.join(raiz, n)
                reg["archivos"][os.path.relpath(a, dest)] = os.path.getsize(a)
        for arch in zips:
            try:
                os.remove(arch)
            except OSError:
                pass
    else:
        datos = []
        for repo, rel, _ in p["hf"]:
            job.msg = "Consultando %s..." % os.path.basename(rel)
            tam, sha = _datos_hf(repo, rel)
            datos.append((repo, rel, tam, sha))
        falta = sum((t or 0) - (os.path.getsize(ruta(p["carpeta"], os.path.basename(r)) + ".part")
                                 if os.path.exists(ruta(p["carpeta"], os.path.basename(r)) + ".part") else 0)
                    for _, r, t, _ in datos if not os.path.isfile(ruta(p["carpeta"], os.path.basename(r))))
        _hay_espacio(job, carpeta_ia(), falta / 1024 ** 3)
        total = sum(t or 0 for _, _, t, _ in datos) or 1
        previo = 0
        for repo, rel, tam, sha in datos:
            final = ruta(p["carpeta"], os.path.basename(rel))
            avance = lambda h, t, pr=previo: setattr(job, "pct", base_pct + span_pct * (pr + h) / total)
            if not (os.path.isfile(final) and tam and os.path.getsize(final) == tam):
                descargar(job, "https://huggingface.co/%s/resolve/main/%s" % (repo, rel), final, os.path.basename(rel), tam, sha, avance)
            reg["archivos"][os.path.basename(rel)] = os.path.getsize(final)
            previo += tam or 0
    with open(_marca(p), "w", encoding="utf-8") as f:
        json.dump(reg, f)


def instalar(job, grupo):
    piezas = PIEZAS[grupo]
    total = sum(p["gb"] for p in piezas)
    hecho = 0.0
    for p in piezas:
        span = 100 * p["gb"] / total
        if not info_pieza(p):
            instalar_pieza(job, p, 100 * hecho / total, span)
        hecho += p["gb"]
        job.pct = 100 * hecho / total
    job.msg = "Listo: el %s ya esta instalado." % NOMBRE_GRUPO[grupo]


def trabajo_instalar(job, grupo):
    try:
        with INSTALANDO:
            instalar(job, grupo)
        job.pct, job.done = 100, True
    except Exception as e:
        if getattr(job, "cancelado", False):
            job.error = "Descarga pausada. Pulsa Descargar otra vez y seguira donde quedo."
        else:
            job.error = str(e) if isinstance(e, RuntimeError) else "Error al descargar (%s)." % e
    job.fin = time.time()


INSTALANDO = threading.Lock()


# ----------------------------------------------------------------------------- tarjeta de video: un modelo a la vez
GPU = threading.Lock()


def tomar_gpu(job, quien):
    while not GPU.acquire(timeout=.5):
        job.check()
        job.msg = "Esperando a que la tarjeta de video quede libre (%s)..." % quien


def _puerto_libre():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _cola(archivo, n=3000):
    try:
        with open(archivo, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - n))
            return f.read().decode("utf-8", "replace")
    except Exception:
        return ""


def _sin_memoria(txt):
    t = txt.lower()
    return any(x in t for x in ("out of memory", "cudamalloc failed", "failed to allocate", "unable to allocate",
                                "not enough memory", "cuda error 2"))


LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # localhost sin proxy


def http_local(url, cuerpo=None, timeout=60):
    datos = json.dumps(cuerpo).encode("utf-8") if cuerpo is not None else None
    req = urllib.request.Request(url, data=datos, method="POST" if datos is not None else "GET",
                                 headers={"Content-Type": "application/json"} if datos is not None else {})
    with LOCAL.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "null")


class Juez:
    """llama-server con el modelo de vision. Se enciende para cada analisis con juez y se apaga al terminar."""

    def __init__(s):
        s.p, s.url, s.log, s.ctx, s.grupo = None, "", "", 0, "juez"

    def iniciar(s, job, ctx=8192, grupo="juez", fichas=1024):
        """fichas: minimo de fichas por imagen. 1024 para ubicar cosas con precision; para describir basta mucho menos
        (cada imagen se lee 3-4 veces mas rapido)."""
        s.grupo_pedido, s.fichas_pedidas = grupo, fichas
        try:
            return s._iniciar(job, MEMORIA_JUEZ[0], ctx)
        except RuntimeError as e:
            if "no cupo" not in str(e):
                raise
            job.msg = "No cupo todo en la tarjeta de video; vuelvo a encender el juez con mas partes en la RAM..."
            return s._iniciar(job, MEMORIA_JUEZ[1], ctx)

    def _iniciar(s, job, memoria, ctx):
        g, fichas = getattr(s, "grupo_pedido", "juez"), getattr(s, "fichas_pedidas", 1024)
        if s.p and s.p.poll() is None and s.ctx == ctx and s.grupo == g and getattr(s, "fichas", 1024) == fichas:
            return s.url
        if s.p and s.p.poll() is None:
            s.detener()
        s.ctx, s.grupo, s.fichas = ctx, g, fichas
        exe = archivo_de(g, "exe")
        modelo, vision = archivo_de(g, "modelo"), archivo_de(g, "vision")
        puerto = _puerto_libre()
        os.makedirs(ruta("registros"), exist_ok=True)
        s.log = ruta("registros", "juez.log")
        cmd = [exe, "-m", modelo, "--mmproj", vision, "--host", "127.0.0.1", "--port", str(puerto),
               "-c", str(ctx), "-np", "1", "--jinja", "--reasoning", "off", "--no-webui",
               "--image-min-tokens", str(fichas)] + LOTE_LECTURA + memoria  # Qwen-VL necesita >= 1024 fichas por imagen para ubicar bien
        with open(s.log, "wb") as lf:
            lf.write((" ".join('"%s"' % x if " " in x else x for x in cmd) + "\n\n").encode("utf-8", "replace"))
            s.p = subprocess.Popen(cmd, cwd=os.path.dirname(exe), stdout=lf, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, creationflags=SINVENTANA)
        s.url = "http://127.0.0.1:%d" % puerto
        t0 = time.time()
        while True:
            job.check()
            if s.p.poll() is not None:
                txt = _cola(s.log)
                s.p = None
                if _sin_memoria(txt):
                    raise RuntimeError("no cupo en la memoria. Cierra juegos, OBS y el navegador y vuelve a intentar.")
                raise RuntimeError("el motor del juez se cerro al arrancar (%s)" % (txt.strip().splitlines() or ["sin detalle"])[-1][:200])
            try:
                if http_local(s.url + "/health", timeout=3).get("status") == "ok":
                    return s.url
            except Exception:
                pass
            if time.time() - t0 > 420:
                s.detener()
                raise RuntimeError("el juez tardo mas de 7 minutos en cargar")
            job.msg = "Encendiendo la IA de texto y vision (%s)... %d s" % (nombre_texto(s.grupo), time.time() - t0)
            time.sleep(1)

    def apagar_luego(s, seg=120):
        """Deja la IA encendida un rato por si sigue otro video de la lista (encenderla tarda casi un minuto). Si nadie la
        vuelve a usar en `seg` segundos, se apaga sola. Mientras otro la usa (tiene la tarjeta de video), no se toca."""
        s.ultimo, s.espera = time.time(), seg
        if getattr(s, "_vig", None) and s._vig.is_alive():
            return

        def vigila():
            while True:
                time.sleep(3)
                if not s.p or s.p.poll() is not None:
                    return
                if time.time() - s.ultimo < s.espera:
                    continue
                if GPU.acquire(blocking=False):
                    try:
                        if time.time() - s.ultimo >= s.espera:
                            s.detener()
                            return
                    finally:
                        GPU.release()
        s._vig = threading.Thread(target=vigila, daemon=True)
        s._vig.start()

    def detener(s):
        s.ultimo = 0
        p, s.p = s.p, None
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(10)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass


# 1) llama.cpp reparte solo el modelo entre la tarjeta de video y la RAM segun la memoria libre (--fit, por defecto).
# 2) Si aun asi no cabe (otro programa ocupa la tarjeta), todos los "expertos" van a la RAM y el resto a la tarjeta.
MEMORIA_JUEZ = ([], ["-ngl", "999", "--cpu-moe"])
LOTE_LECTURA = ["-b", "2048", "-ub", "2048"]   # lee el texto y las imagenes en bloques mas grandes: ~20 % mas rapido
JUEZ = Juez()


# ----------------------------------------------------------------------------- titulos y descripciones
def leer_youtube(url):
    import html as _html
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})", url or "")
    if not m:
        raise RuntimeError("no parece un enlace de video de YouTube")
    req = urllib.request.Request("https://www.youtube.com/watch?v=" + m.group(1), headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
        "Accept-Language": "es-MX,es;q=0.9", "Cookie": "CONSENT=YES+1"})
    with urllib.request.urlopen(req, timeout=30) as r:
        pagina = r.read().decode("utf-8", "replace")
    vd = pagina.find('"videoDetails":{"videoId":"%s"' % m.group(1))
    d = re.search(r'"shortDescription":"((?:[^"\\]|\\.)*)"', pagina[vd:] if vd >= 0 else pagina)
    if not d:
        raise RuntimeError("YouTube no mostro la descripcion de ese video")
    return {"url": url, "descripcion": json.loads('"' + d.group(1) + '"')}   # el titulo no se aprende: lo elige la IA


def titulos_buenos():
    """Los titulos que el usuario marco como buenos (los mas nuevos al final)."""
    return [str(x) for x in (leer_config().get("titulos_buenos") or []) if str(x).strip()]


def guardar_titulos(lista, maximo=80):
    limpia, vistos = [], set()
    for x in lista or []:
        x = re.sub(r"\s+", " ", str(x)).strip()
        if 3 <= len(x) <= 160 and x.lower() not in vistos:
            vistos.add(x.lower())
            limpia.append(x)
    cambiar_config(titulos_buenos=limpia[-maximo:])
    return limpia[-maximo:]


def aprender_titulo(titulo):
    """Agrega un titulo bueno (si ya estaba, lo pasa al final: es el mas reciente)."""
    t = re.sub(r"\s+", " ", str(titulo or "")).strip()
    lista = [x for x in titulos_buenos() if x.lower() != t.lower()]
    return guardar_titulos(lista + [t]) if t else lista


def estilo_titulos(propios=None):
    """Texto para el prompt: tus titulos buenos mas recientes y lo que tienen en comun (largo, emojis, mayusculas)."""
    ts = [x for x in (propios if propios is not None else titulos_buenos()) if x.strip()][-25:]
    if len(ts) < 3:
        return ""
    largo = sorted(len(x) for x in ts)[len(ts) // 2]
    con_emoji = sum(1 for x in ts if re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", x))
    mayus = sum(1 for x in ts if sum(c.isupper() for c in x) > len(x) * .5)
    signos = sum(1 for x in ts if "!" in x or "?" in x)
    rasgos = ["usually about %d characters long" % largo]
    if con_emoji > len(ts) * .4:
        rasgos.append("often with emojis")
    elif con_emoji < len(ts) * .1:
        rasgos.append("almost never with emojis")
    if mayus > len(ts) * .4:
        rasgos.append("often with MANY words in CAPITAL LETTERS")
    if signos > len(ts) * .4:
        rasgos.append("often with ! or ?")
    return ("Here are REAL titles the creator picked for earlier videos (they are %s). Write the 5 titles in exactly THIS style "
            "(same length, tone, slang, emojis and capitalisation), about THIS video; they are about OTHER videos, so never copy "
            "them or their details:\n%s\n" % ("; ".join(rasgos), "\n".join("- " + x for x in ts)))


def aprender_youtube(texto):
    """Lee los enlaces de tus videos y guarda titulo + descripcion como ejemplos de tu estilo."""
    urls = re.findall(r"https?://[^\s]+", texto or "")
    por_url = {e["url"]: e for e in leer_config().get("yt_ejemplos", [])}
    errores = []
    for u in urls[:20]:
        try:
            por_url[u] = leer_youtube(u)
        except Exception as e:
            errores.append("%s: %s" % (u[:70], e))
    lista = list(por_url.values())[-12:]
    cambiar_config(yt_ejemplos=lista)
    return {"n": len(lista), "errores": errores, "titulos": [(e.get("descripcion") or "").strip().split("\n")[0][:70] for e in lista]}


ESQUEMA_DESC = {"type": "object", "properties": {
    "resumen": {"type": "string"}, "juego": {"type": "string"}, "servidor": {"type": "string"},
    "titulos": {"type": "array", "items": {"type": "string"}},
    "texto": {"type": "string"}, "hashtags": {"type": "array", "items": {"type": "string"}}},
    "required": ["resumen", "juego", "servidor", "titulos", "texto", "hashtags"]}
N_TITULOS = 10

# Estilo de titulos: fuertes, en mayusculas, con gancho y emojis.
TITULOS_ESTILO = (
    "TITLE STYLE (very important): LOUD, energetic and clickable: mostly in ALL CAPITALS, with ¡! or ¿?, usually 1-2 fitting "
    "emojis at the end, naming the game, and creating curiosity with a question, a doubt or a bold promise WITHOUT telling how "
    "things end. Make the 10 titles clearly different from each other (angle: the vehicle or weapon, the place, the challenge, "
    "the problem, the doubt, the funniest moment): about 6 fully in ALL CAPS and 4 in normal capitalisation with the key words "
    "in CAPS; at least 3 are questions or teasers; at most 75 characters each. ")

# Como se escribe la descripcion: con emojis, sin contar como termina y con preguntas que dejan con la duda.
REGLAS_DESC = (
    "DESCRIPTION STYLE: start with an energetic greeting in the creator's tone"
    ", use emojis naturally through the whole text (about 1-2 per paragraph, matching what is said: 🎮 🔥 🚛 💥 🎯 😱 🏆), "
    "and short paragraphs. NO SPOILERS (very important): never say how things turned out or what the result was (no 'al final "
    "logramos...', no kills, wins or losses, no whether they survived or whether the weapon worked). Describe only the starting "
    "point and what he sets out to try, and leave the outcome as a mystery that makes people want to watch: finish with 1 or 2 "
    "teaser questions that fit THIS video and are different every time (for example '¿Lograremos salir con vida?', '¿Será tan "
    "potente como dicen?', '¿Qué pasará cuando...?'; do not reuse those exact ones every time). The same rule applies to the "
    "titles: tease, never reveal. ")


def _json_suelto(txt):
    txt = (txt or "").strip()
    try:
        return json.loads(txt)
    except Exception:
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            return json.loads(m.group(0))
        raise


# ----------------------------------------------------------------------------- voz: lo que se dice en el video
JUEGOS_PISTA = ("Videojuegos: Arma Reforger, Roblox, Minecraft, Fortnite, GTA, servidor, experiencia, "
                "mapa, mod, ")


def partes_audio(dur):
    """Que pedazos se escuchan: 3 min del principio (ahi se dice el juego y el servidor), 3 min alrededor de la mitad y
    los ultimos 3 min. Escuchar todo un video de 35 min tardaba varios minutos y no mejoraba el texto. Si el video dura
    9 min o menos, se escucha completo. -> [(inicio, largo)]"""
    P = 180.0
    if dur <= 3 * P:
        return [(0.0, float(dur))]
    return [(0.0, P), (dur / 2 - P / 2, P), (dur - P, P)]


def transcribir(job, ruta_video, dur, pct0=5, pct1=45, audio_listo=None):
    """Transcribe con Whisper (en la tarjeta de video) solo el inicio, la mitad y el final del video.
    -> texto con marcas [mm:ss] del video original."""
    exe, modelo = archivo_de("voz", "exe"), archivo_de("voz", "voz")
    tmp = ruta("tmp", uuid.uuid4().hex[:10])
    os.makedirs(tmp, exist_ok=True)
    wav = os.path.join(tmp, "audio.wav")
    partes = partes_audio(dur)
    total = sum(l for _, l in partes)

    def al_video(t):
        """segundo del audio recortado -> segundo del video"""
        for ini, largo in partes:
            if t < largo:
                return ini + t
            t -= largo
        return partes[-1][0] + partes[-1][1]

    try:
        job.msg = "Sacando el audio del inicio, la mitad y el final..."
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        for ini, largo in partes:   # cada pedazo se lee saltando directo a el: no se recorre todo el archivo
            cmd += ["-ss", "%.2f" % ini, "-t", "%.2f" % largo, "-vn", "-i", ruta_video]
        cmd += ["-filter_complex", "".join("[%d:a:0]" % i for i in range(len(partes))) + "concat=n=%d:v=0:a=1[a]" % len(partes),
                "-map", "[a]", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav]
        r = subprocess.run(cmd, capture_output=True, creationflags=SINVENTANA)
        if audio_listo:
            audio_listo.set()
        if r.returncode != 0 or not os.path.isfile(wav):
            return ""       # video sin audio: no hay nada que transcribir
        tomar_gpu(job, "otra IA esta usando la tarjeta de video")
        JUEZ.detener()     # si la IA de vision se quedo encendida esperando otro video, se apaga: Whisper necesita la memoria
        try:
            cmd = [exe, "-m", modelo, "-f", wav, "-l", "es", "--prompt", JUEGOS_PISTA, "-t", str(max(2, (os.cpu_count() or 4) // 2))]
            job.msg = "Escuchando el video con Whisper..."
            p = subprocess.Popen(cmd, cwd=os.path.dirname(exe), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 stdin=subprocess.DEVNULL, creationflags=SINVENTANA)
            job.procs.append(p)
            lineas, pedazo = [], 0
            for raw in p.stdout:
                job.check()
                lin = raw.decode("utf-8", "replace").strip()
                m = re.match(r"\[(\d+):(\d+):(\d+)[.,]\d+\s*-->\s*[\d:.,]+\]\s*(.*)", lin)
                if not m:
                    continue
                ta = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
                t = int(al_video(ta))
                txt = m.group(4).strip()
                k = next((i for i, (ini, l) in enumerate(partes) if t < ini + l), len(partes) - 1)
                if k != pedazo and lineas:
                    lineas.append("[...]")   # aqui se salta una parte del video
                pedazo = k
                if txt:
                    lineas.append("[%d:%02d] %s" % (t // 60, t % 60, txt))
                job.pct = pct0 + (pct1 - pct0) * min(1.0, ta / max(1.0, total))
                job.msg = "Escuchando con Whisper el inicio, la mitad y el final: %d:%02d de %d:%02d" % (
                    ta // 60, ta % 60, total // 60, total % 60)
            p.wait()
        finally:
            GPU.release()
        return "\n".join(lineas)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def recortar_transcripcion(tx, limite=10000):
    """Los primeros minutos completos (ahi suele decir el juego y el servidor) y despues un muestreo del resto."""
    if len(tx) <= limite:
        return tx
    lin = tx.split("\n")
    cabeza, cuerpo, usado = [], [], 0
    for l in lin:
        m = re.match(r"\[(\d+):", l)
        if m and int(m.group(1)) < 4 and usado < limite * .55:
            cabeza.append(l)
            usado += len(l) + 1
        else:
            cuerpo.append(l)
    paso = max(1, int(len(cuerpo) * 60 / max(1, (limite - usado))))
    return "\n".join(cabeza + ["[...]"] + cuerpo[::paso])[:limite + 400]


def _clave_linea(l):
    return re.sub(r"\s+", " ", re.sub(r"[^\w#@:/.\s]", "", l.lower())).strip()


def partes_fijas(ejemplos):
    """De tus descripciones de ejemplo saca lo que SIEMPRE (o casi siempre) escribes igual -el aviso/disclaimer, tus
    links y redes, la despedida-, donde sea que este: cada linea que se repite en la mayoria de los ejemplos es obligatoria.
    Solo se lee la descripcion (el titulo no cuenta). Tambien devuelve los hashtags que mas usas.
    -> (inicio, cierre, hashtags): las lineas de la primera mitad van antes del texto nuevo y las de la segunda, despues."""
    from collections import Counter
    listas, tags = [], Counter()
    for e in ejemplos:
        d = (e.get("descripcion") or "").replace("\r", "")
        if not d.strip():
            continue
        ls = [l.rstrip() for l in d.split("\n")]
        for l in ls:
            for w in re.findall(r"#\w+", l):
                tags[w] += 1
        ls = [l for l in ls if l.strip() and not all(w.startswith("#") for w in l.split())]   # sin lineas vacias ni de hashtags
        listas.append(ls)
    if len(listas) < 2:
        return "", "", [t for t, _ in tags.most_common(12)]
    minimo = max(2, int(.6 * len(listas) + .5))
    cuenta, pos, forma = Counter(), {}, {}
    for ls in listas:
        vistas = set()
        for i, l in enumerate(ls):
            k = _clave_linea(l)
            if len(k) < 3 or k in vistas:
                continue
            vistas.add(k)
            cuenta[k] += 1
            pos.setdefault(k, []).append(i / max(1, len(ls) - 1))
            forma.setdefault(k, Counter())[l.strip()] += 1
    fijas = [k for k, n in cuenta.items() if n >= minimo]
    fijas.sort(key=lambda k: sum(pos[k]) / len(pos[k]))
    ini, fin = [], []
    for k in fijas:
        linea = forma[k].most_common(1)[0][0]
        (ini if sum(pos[k]) / len(pos[k]) < .5 else fin).append(linea)
    return "\n".join(ini), "\n".join(fin), [t for t, _ in tags.most_common(12)]


# ----------------------------------------------------------------------------- sin groserias
# (patron, cambio). Van de lo mas largo a lo mas corto para que "hijo de su puta madre" no se cambie a pedazos.
GROSERIAS = [
    (r"hij[oa]s? de (?:su )?(?:pinche |puta |reputa )*madre", "malandrines"), (r"de (?:la )?(?:puta|re)madre", "increíble"),
    (r"de poca madre", "increíble"), (r"a toda madre", "increíble"), (r"de (?:la )?verga", "increíble"),
    (r"pelen la verga", "ni modo"), (r"a la verga", "a lo loco"), (r"puta ?madre", "manera"),
    (r"vergu?azos?", "trancazos"), (r"verguer[oa]s?", "tremendo"), (r"vergas?", "rayos"),
    (r"chingadazos?", "trancazos"), (r"chingader[ao]s?", "cosas"), (r"chingad[ao]s?", "fregado"),
    (r"chingon(?:es|as)", "épicos"), (r"ching[oó]na", "épica"), (r"ching[oó]n", "épico"),
    (r"chingar(?:on|an|a|e|lo|la|les)?", "fregar"), (r"chingue", "friegue"), (r"chinga", "friega"),
    (r"putazos?", "trancazos"), (r"putiza", "paliza"), (r"put[oa]s?", "malandros"), (r"pendejadas?", "tonterías"),
    (r"pendej[oa]s", "mensos"), (r"pendej[oa]", "menso"), (r"cabron(?:es|as)", "compas"), (r"cabr[oó]na?", "compa"),
    (r"culer[oa]s?", "gachos"), (r"mierdas?", "porquería"), (r"jodid[oa]s?", "fregado"), (r"joder", "fregar"),
    (r"carajo", "caray"), (r"pinches", "mendigos"), (r"pinche", "mendigo"), (r"mamadas?", "locuras"),
    (r"mam[oó]n(?:es)?", "payasos"), (r"ojetes?", "gachos"), (r"madrazos?", "trancazos"), (r"desmadre", "relajo"),
    (r"culos?", "pompas"), (r"fuck\w*", ""), (r"shit", ""),
]
_GROS = [(re.compile(r"(?<![\w])" + p + r"(?![\w])", re.I), c) for p, c in GROSERIAS]


def sin_groserias(texto):
    """Cambia cada groseria por una palabra limpia (titulos, descripcion y hashtags)."""
    t = str(texto or "")
    for rx, cambio in _GROS:
        t = rx.sub(lambda m: (cambio[:1].upper() + cambio[1:]) if m.group(0)[:1].isupper() and cambio else cambio, t)
    t = re.sub(r"(?<=[a-záéíóúñ])(?=Incre[ií]ble\b)", ". ", t)   # la IA a veces pega esta palabra a la anterior
    return re.sub(r"[ \t]{2,}", " ", t).replace(" ,", ",").replace(" .", ".").strip(" ")


RAICES_GROSERAS = ("verga", "ching", "puta", "puto", "pendej", "cabron", "cabrón", "culer", "mierda", "pinche", "mamada",
                   "madraz", "joder", "fuck", "shit")


def es_grosera(palabra):
    """Para hashtags (palabras pegadas como #ArmaChingon): True si contiene una groseria."""
    p = (palabra or "").lower()
    return any(r in p for r in RAICES_GROSERAS)


REGLA_LIMPIA = ("NEVER use swear words, insults or vulgar slang in the titles, description or hashtags (for example verga, "
                "chingar, chingon, puta, pendejo, cabron, culero, mierda, pinche, madrazo, mamada), even if the creator says them "
                "in the transcript or in the examples: replace each one with a clean word with the same energy (épico, brutal, "
                "increíble, trancazo, fregado, compa, menso, locura). Write correct Spanish, with accents and a space after "
                "every punctuation mark, and never use Chinese, Japanese or Korean characters. ")

# Chino, japones y coreano (a veces Qwen los cuela a media frase). Los emojis no estan en estos rangos.
_CJK = re.compile(r"[⺀-⿟　-〿぀-ヿ㄀-ㇿ㐀-䶿一-鿿가-힯"
                  r"豈-﫿＀-￯]+")


def sin_cjk(texto):
    t = _CJK.sub(" ", str(texto or ""))
    return re.sub(r"[ \t]{2,}", " ", t).replace(" ,", ",").replace(" .", ".").strip(" ")


ESQUEMA_REVISION = {"type": "object", "properties": {"cambios": {"type": "array", "items": {
    "type": "object", "properties": {"mal": {"type": "string"}, "bien": {"type": "string"}}, "required": ["mal", "bien"]}}},
    "required": ["cambios"]}


def revisar_ortografia(url, titulos, texto, hashtags=()):
    """Revision final muy rapida con la IA ya encendida: solo faltas de ortografia, acentos, palabras pegadas y
    caracteres chinos. La IA no reescribe nada: devuelve solo la lista de cambios (casi siempre corta) y aqui se
    aplican. Si algo falla, se deja el texto como estaba. -> (titulos, texto, hashtags)"""
    titulos, texto = [str(x) for x in (titulos or [])], str(texto or "")
    hashtags = [str(h) for h in (hashtags or [])]
    try:
        bloque = "".join("TITLE %d: %s\n" % (i + 1, x) for i, x in enumerate(titulos)) + "DESCRIPTION:\n" + texto + \
            ("\nHASHTAGS: " + " ".join("#" + h.lstrip("#") for h in hashtags) if hashtags else "")
        prompt = ("You are a strict Spanish (Mexico) proofreader. In the text below find ONLY: spelling mistakes, missing or "
                  "wrong accents (tildes), words glued together, and any Chinese, Japanese or Korean characters. Do NOT change "
                  "style, slang, emojis, names of games or servers, or meaning, and do not rephrase (in hashtags only fix "
                  "misspelled words, like #Videjuegos -> #Videojuegos). For each mistake "
                  "give 'mal' = the exact wrong fragment copied from the text (a word or a few words) and 'bien' = the corrected "
                  "fragment (for foreign characters, 'bien' is the Spanish word that should be there, or empty). If everything "
                  "is correct, answer an empty list.\n<<<\n%s\n>>>" % bloque)
        cuerpo = {"messages": [{"role": "user", "content": prompt}], "temperature": 0, "max_tokens": 500,
                  "response_format": {"type": "json_schema", "json_schema": {"name": "rev", "strict": True,
                                                                             "schema": ESQUEMA_REVISION}},
                  "chat_template_kwargs": {"enable_thinking": False}}
        r = http_local(url + "/v1/chat/completions", cuerpo, timeout=120)
        d = _json_suelto(((r.get("choices") or [{}])[0].get("message") or {}).get("content"))
        for c in (d.get("cambios") or [])[:40]:
            mal, bien = str(c.get("mal") or ""), str(c.get("bien") or "")
            if not mal.strip() or mal == bien or len(bien) > 2 * len(mal) + 12:
                continue   # no es una correccion: seria reescribir
            if _CJK.search(bien):
                continue
            if mal.startswith("#") or (" " not in mal and any(h.lstrip("#").lower() == mal.lower() for h in hashtags)):
                m0, b0 = mal.lstrip("#").lower(), re.sub(r"\W+", "", bien.lstrip("#"))
                if b0:
                    hashtags = [("#" + b0) if h.lstrip("#").lower() == m0 else h for h in hashtags]
                if mal.startswith("#"):
                    continue
            rx = re.compile(r"(?<![\w])" + re.escape(mal) + r"(?![\w])") if mal[:1].isalnum() and mal[-1:].isalnum() \
                else re.compile(re.escape(mal))
            texto = rx.sub(lambda m: bien, texto)
            titulos = [rx.sub(lambda m: bien, x) for x in titulos]
    except Exception:
        pass
    return [sin_cjk(x) for x in titulos], "\n".join(sin_cjk(l) for l in texto.split("\n")), hashtags


# ----------------------------------------------------------------------------- hashtags por plataforma
# Los que mas se usan en cada plataforma para gaming en espanol; se suman a los del juego y del video.
HASHTAGS_PLATAFORMA = {
    "youtube": ["#gaming", "#gameplay", "#videojuegos", "#gamer", "#gamingenespañol", "#youtubegaming"],
    "facebook": ["#reels", "#fbreels", "#facebookreels", "#viral", "#gaming", "#gamer", "#videojuegos", "#facebookgaming"],
}


def plataforma_tags():
    p = leer_config().get("plataforma_tags") or "youtube"
    return p if p in HASHTAGS_PLATAFORMA else "youtube"


def hashtags_para(plataforma, del_video, ya=""):
    """YouTube: primero los del juego (YouTube muestra los 3 primeros arriba del titulo) y maximo 15 (con mas, los ignora
    todos). Facebook: primero #reels y los de reels, luego los del juego."""
    comunes = HASHTAGS_PLATAFORMA.get(plataforma) or HASHTAGS_PLATAFORMA["youtube"]
    if plataforma == "facebook":
        orden = comunes[:3] + list(del_video)[:8] + comunes[3:]
    else:
        orden = list(del_video)[:9] + comunes
    out, vistos, ya = [], set(), (ya or "").lower()
    for h in orden:
        k = h.lower()
        if k in vistos or k in ya:
            continue
        vistos.add(k)
        out.append(h)
    return out[:15]


def _fijar_juego(url, cuerpo, esquema):
    """Primero decide el resumen y QUE JUEGO es, sin azar (temperatura 0) y con la misma peticion; luego lo demas se escribe
    como siempre, con ese juego ya fijo. Con azar, a veces ponia otro juego en los clips donde nadie dice cual es (medido: acierta mas asi). Tarda ~4 s porque la IA ya leyo las imagenes. Si algo falla, todo sigue como
    antes. Se fijan los dos y en su orden: con el juego antes del resumen, a veces los titulos ya no decian el juego."""
    try:
        r = http_local(url + "/v1/chat/completions", dict(cuerpo, temperature=0, max_tokens=400, stop=['"servidor"']), timeout=600)
        txt = r["choices"][0]["message"]["content"] or ""
        val = {}
        for k in ("resumen", "juego"):
            m = re.search(r'"%s"\s*:\s*("(?:[^"\\]|\\.)*")' % k, txt)
            val[k] = json.loads(m.group(1)) if m else ""
        if val["resumen"].strip() and val["juego"].strip():
            for k, v in val.items():
                esquema["properties"][k] = {"const": v}
    except Exception:
        pass

def descripcion_video(job, frames, titulo, nombre, duracion, ejemplos, notas, transcripcion="", modelo_texto="qwen36",
                      candidatas=(), lote=False, minis=()):
    """candidatas: fotogramas para la miniatura; la IA elige el mejor (campo 'miniatura', 1..n).
    lote=True: quien llama ya tomo la tarjeta de video y apaga la IA al final (se carga una sola vez para muchos videos)."""
    """Ve unos fotogramas, lee lo que se dijo en el video y escribe resumen, titulos, descripcion y hashtags en tu estilo.
    El inicio (disclaimer) y el cierre (links) se copian tal cual de lo que se repite en tus descripciones de ejemplo."""
    grupo = (MODELOS_TEXTO.get(modelo_texto) or MODELOS_TEXTO["qwen36"])["grupo"]
    ini_fijo, cierre_fijo, tags_usuales = partes_fijas(ejemplos or [])
    ej = "".join("\n=== EXAMPLE ===\nDESCRIPTION:\n%s\n" % (e.get("descripcion") or "")[:1800]
                 for e in (ejemplos or [])[:3] if (e.get("descripcion") or "").strip())
    tx = recortar_transcripcion(transcripcion or "")
    nf, nc = len(frames), len(candidatas)
    minis = list(minis or [])[:6]
    nm = len(minis)
    prompt = (
        "You write YouTube titles and descriptions for a gaming creator. %s are frames spread evenly "
        "through ONE video (about %d minutes %d seconds long, file name: %s). " % (
            ("Images 1 to %d" % nf) if nc else ("The %d images" % nf), duracion // 60, duracion % 60, nombre) +
        (("Images %d to %d are %d candidate frames for the video THUMBNAIL (candidate 1 = image %d ... candidate %d = image %d). "
          "In 'miniatura' answer the candidate number (1 to %d, NOT the image number) of the best YouTube thumbnail: exciting "
          "gameplay or action with a clear main subject, sharp, well lit and colourful; never a map, menu, inventory, loadout or "
          "deploy screen, scoreboard, loading, death or black screen. " % (nf + 1, nf + nc, nc, nf + 1, nc, nf + nc, nc))
         if nc else "") +
        (("This is the TRANSCRIPT of what the creator says at the beginning, the middle and the end of the video (with "
          "[min:sec] marks; [...] marks skipped parts); the creator usually says at the very beginning which game, server or "
          "experience he is playing:\n<<<\n%s\n>>>\n" % tx) if tx else
         "There is no transcript (the video has no speech or audio). ") +
        "Work out the GAME NAME (for example Arma Reforger, Roblox, Minecraft...) and, when it is Roblox or a modded game, the "
        "exact SERVER / EXPERIENCE / MAP / MODE the creator names. Use the transcript first (the creator says it out loud), then the "
        "frames; if you truly cannot tell, answer an empty string and never invent it. " +
        ("The creator already chose this title: \"%s\". Base the description on it and keep it. " % titulo.strip()
         if (titulo or "").strip() else ("The creator has not chosen a title yet: propose %d DIFFERENT catchy titles that mention the "
                                         "game. " % N_TITULOS + TITULOS_ESTILO + estilo_titulos())) +
        (("The LAST %d images (image %d to image %d) are the THUMBNAILS the creator picked for this video (thumbnail 1 = image %d ... "
          "thumbnail %d = image %d). In 'titulos_mini' write 2 title options for EACH thumbnail: each title must match what THAT "
          "thumbnail shows (the subject, the action, the emotion) and work as a title + thumbnail pair on YouTube (a hook that adds "
          "to the image instead of repeating the obvious), using what you know of the whole video from the transcript and frames. "
          "'miniatura_n' = the thumbnail number (1 to %d, NOT the image number). Same loud title style, no spoilers. " %
          (nm, nf + nc + 1, nf + nc + nm, nf + nc + 1, nm, nf + nc + nm, nm)) if nm else "") +
        ("Extra notes from the creator: %s. " % notas.strip() if (notas or "").strip() else "") +
        ("Below are real descriptions the creator wrote for earlier videos; imitate their tone, length, slang, emojis and line "
         "breaks. They are about OTHER videos: never copy their sentences or details. %s " % ej if ej else
         "No examples of the creator's style were given: write a friendly, energetic description. ") +
        ("Do NOT write warnings, disclaimers, links, social networks or PC specs. ") +
        REGLAS_DESC + REGLA_LIMPIA +
        "Rules: write in Mexican Spanish; describe only what really happens in the video according to the transcript and frames "
        "and never invent names, scores or events. resumen = 2-3 plain sentences. juego = the game name. servidor = the "
        "server/experience/map/mode named (or empty). titulos = %d title options that include the game name (empty list if the "
        "creator already chose a title)." % N_TITULOS + " texto = NEW engaging writing about THIS video (3-6 sentences or short paragraphs) that "
        "clearly mentions the game and the server/experience, in the creator's tone. hashtags = between 6 and 9 hashtags about "
        "THIS game and video, the ones people search for this game: the game name, the server/experience, the genre and the "
        "topic of this video (each one word, no spaces; the program adds the general platform hashtags like #gaming by itself)"
        "%s. Answer only with the JSON." %
        ((", and reuse these the creator usually uses when they fit: " + " ".join(tags_usuales)) if tags_usuales else ""))
    imagenes = list(frames) + list(candidatas) + minis
    cont = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(f).decode()}} for f in imagenes]
    cont.append({"type": "text", "text": prompt})
    esquema = json.loads(json.dumps(ESQUEMA_DESC))
    if not (titulo or "").strip():
        esquema["properties"]["titulos"].update(minItems=N_TITULOS, maxItems=N_TITULOS)
    if nc:
        esquema["properties"]["miniatura"] = {"type": "integer"}
        esquema["required"].append("miniatura")
    if nm:
        esquema["properties"]["titulos_mini"] = {"type": "array", "minItems": 2 * nm, "maxItems": 2 * nm, "items": {
            "type": "object", "properties": {"miniatura_n": {"type": "integer"}, "titulo": {"type": "string"}},
            "required": ["miniatura_n", "titulo"]}}
        esquema["required"].append("titulos_mini")
    cuerpo = {"messages": [{"role": "user", "content": cont}], "temperature": 0.75, "max_tokens": 3800,
              "response_format": {"type": "json_schema", "json_schema": {"name": "desc", "strict": True, "schema": esquema}},
              "chat_template_kwargs": {"enable_thinking": False}}
    if not lote:
        tomar_gpu(job, "otra IA esta usando la tarjeta de video")
    try:
        # 256 fichas por imagen bastan para describir (con 1024 la IA tardaba ~35 s solo en mirar las imagenes)
        url = JUEZ.iniciar(job, 16384, grupo, fichas=256)
        job.msg = "%s esta viendo el video y escribiendo..." % nombre_texto(grupo)
        job.pct = max(job.pct, 55)
        _fijar_juego(url, cuerpo, esquema)
        job.check()
        r = http_local(url + "/v1/chat/completions", cuerpo, timeout=1200)
        d = _json_suelto(((r.get("choices") or [{}])[0].get("message") or {}).get("content"))
        if not isinstance(d, dict):
            raise RuntimeError("la IA no devolvio texto")
        # revision final de ortografia (rapida: la IA ya esta encendida y solo contesta los cambios)
        job.msg = "Revisando la ortografia..."
        t_rev = time.time()
        tit0 = [] if (titulo or "").strip() else [str(x) for x in d.get("titulos", [])]
        mini0 = [m for m in (d.get("titulos_mini") or []) if isinstance(m, dict)]
        rev, d["texto"], d["hashtags"] = revisar_ortografia(
            url, tit0 + [str(m.get("titulo", "")) for m in mini0], d.get("texto", ""), d.get("hashtags", []))
        d["titulos"] = rev[:len(tit0)]
        for m, x in zip(mini0, rev[len(tit0):]):
            m["titulo"] = x
        d["titulos_mini"] = mini0
        d["_t_rev"] = round(time.time() - t_rev, 1)
    except urllib.error.HTTPError as e:
        raise RuntimeError("la IA de texto respondio %d" % e.code)
    finally:
        if not lote:
            JUEZ.detener()
            GPU.release()
    etiquetas = []
    for x in d.get("hashtags", []):
        h = "#" + re.sub(r"\W+", "", sin_cjk(str(x).lstrip("#")))
        if len(h) > 2 and not es_grosera(h) and h.lower() not in [e.lower() for e in etiquetas]:
            etiquetas.append(h)
    for h in tags_usuales[:3]:   # tus hashtags de siempre, si todavia hay lugar
        if not es_grosera(h) and h.lower() not in [e.lower() for e in etiquetas] and len(etiquetas) < 12:
            etiquetas.append(h)
    # el inicio y el cierre fijos son tuyos y se copian tal cual; lo que escribe la IA se limpia de groserias
    partes = [ini_fijo.strip(), sin_groserias(d.get("texto", "")).strip()]
    texto = "\n\n".join(p for p in partes if p)      # el cierre fijo va despues de los hashtags (lo pone la interfaz)
    ya = texto.lower()
    del_video = [h for h in etiquetas if h.lower() not in ya]
    plat = plataforma_tags()
    nuevas = hashtags_para(plat, del_video, texto)
    try:
        mini = int(d.get("miniatura", 1))
    except (TypeError, ValueError):
        mini = 1
    return {"resumen": sin_cjk(sin_groserias(d.get("resumen", ""))), "juego": sin_cjk(d.get("juego", "")).strip(),
            "servidor": sin_groserias(d.get("servidor", "")).strip(),
            "titulos": [] if (titulo or "").strip() else [sin_groserias(x) for x in d.get("titulos", [])][:N_TITULOS],
            "titulos_mini": [{"n": min(max(1, int(m.get("miniatura_n") or 1)), nm) - 1, "titulo": sin_groserias(str(m.get("titulo", ""))).strip()}
                             for m in (d.get("titulos_mini") or []) if nm and str(m.get("titulo", "")).strip()],
            "descripcion": texto, "cierre": cierre_fijo.strip(), "hashtags": nuevas, "hashtags_video": del_video, "plataforma": plat,
            "t_revision": d.get("_t_rev"), "modelo": nombre_texto(grupo), "voz": bool(tx),
            "miniatura": min(max(1, mini), nc) - 1 if nc else None}


# ----------------------------------------------------------------------------- la IA califica las miniaturas
PROMPT_CALIFICAR = (
    "You are an expert at choosing YouTube thumbnails for a gaming channel (Arma Reforger, Roblox, GTA, Minecraft...). "
    "The %d images are frames from the SAME gameplay video (image 1 = frame 1, image 2 = frame 2, and so on). Score EACH frame "
    "from 1 to 10 for how good it would be as the video's YouTube thumbnail (before adding any text). "
    "High scores (8-10): an exciting or dramatic moment (shooting, explosion, fire, smoke, a chase, a crash, a fight, a big "
    "vehicle, a funny or surprising situation) with a clear main subject that is big and close to the camera (a character, "
    "soldier, vehicle, weapon or creature), sharp, well lit, with good colours and contrast, and easy to understand even when "
    "the image is shown small. Middle scores (4-7): clear and nice but calm or ordinary scenes, or the subject is small or far "
    "away. Low scores (1-3): menus, maps, inventory, loadout or deploy screens, scoreboards, loading, death or black screens, "
    "blurry, very dark or washed-out frames, the view blocked by a wall, the ground or the sky, nothing interesting happening, "
    "or most of the screen covered by interface. Be strict and use the whole scale so the frames do not all get the same "
    "score. Answer only with the JSON: 'puntos' is the list of the %d scores, in the same order as the images.")


def calificar_miniaturas(job, jpgs, modelo_texto="qwen36", lote=6, avance=None):
    """La IA de vision (la misma de los titulos) mira los fotogramas de `lote` en `lote` y le pone a cada uno de 1 a 10 como
    miniatura de YouTube. Al terminar se queda encendida un rato por si sigue otro video. -> lista de puntos (float)."""
    grupo = (MODELOS_TEXTO.get(modelo_texto) or MODELOS_TEXTO["qwen36"])["grupo"]
    if not grupo_listo(grupo):
        raise RuntimeError("falta descargar el %s (en «IA, descargas y modelos»)" % NOMBRE_GRUPO[grupo])
    tomar_gpu(job, "otra IA esta usando la tarjeta de video")
    try:
        url = JUEZ.iniciar(job, 16384, grupo, fichas=256)    # mismos ajustes que los titulos: si ya esta encendida, se reusa
        out = []
        for k in range(0, len(jpgs), lote):
            job.check()
            parte = jpgs[k:k + lote]
            n = len(parte)
            cont = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(f).decode()}}
                    for f in parte]
            cont.append({"type": "text", "text": PROMPT_CALIFICAR % (n, n)})
            esquema = {"type": "object", "properties": {"puntos": {"type": "array", "items": {"type": "integer"},
                                                                    "minItems": n, "maxItems": n}}, "required": ["puntos"]}
            cuerpo = {"messages": [{"role": "user", "content": cont}], "temperature": 0, "max_tokens": 120,
                      "response_format": {"type": "json_schema", "json_schema": {"name": "puntos", "strict": True, "schema": esquema}},
                      "chat_template_kwargs": {"enable_thinking": False}}
            try:
                r = http_local(url + "/v1/chat/completions", cuerpo, timeout=600)
                d = _json_suelto(((r.get("choices") or [{}])[0].get("message") or {}).get("content"))
                pts = d.get("puntos") if isinstance(d, dict) else None
            except urllib.error.HTTPError:
                pts = None
            if not isinstance(pts, list) or len(pts) != n:
                pts = [5] * n          # la IA no contesto bien este lote: quedan neutros y decide el algoritmo
            for x in pts:
                try:
                    out.append(float(min(10, max(1, int(x)))))
                except (TypeError, ValueError):
                    out.append(5.0)
            if avance:
                avance(len(out), len(jpgs))
        return out
    finally:
        GPU.release()
        JUEZ.apagar_luego()


def limpiar_al_salir():
    JUEZ.detener()

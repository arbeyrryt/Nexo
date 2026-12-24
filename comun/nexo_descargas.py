"""Lo pesado que no viene en el instalador: se descarga una sola vez, desde los sitios oficiales, a Nexo\\IA.

Usa el mismo descargador que Encuadre (reanuda si se corta y comprueba tamaño y SHA-256)."""
import json
import os
import shutil
import threading
import time
import uuid
import zipfile

import nexo_rutas
import ia_local

_CUDA_VERSIONES = {"nvidia-cublas-cu12": "12.9.2.10", "nvidia-cudnn-cu12": "9.29.0.40",
                   "nvidia-cuda-nvrtc-cu12": "12.9.86"}
_TURBO = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"

FFMPEG = dict(id="ffmpeg", nombre="FFmpeg", carpeta="motores/ffmpeg", exe="ffmpeg.exe", gb=0.2,
              zips=[("BtbN/FFmpeg-Builds", "latest", "ffmpeg-n8.1-latest-win64-gpl-8.1.zip",
                     r"^ffmpeg-n8\.1.*win64-gpl-8\.1\.zip$")])
CUDA = dict(id="cuda", nombre="bibliotecas de NVIDIA (CUDA)", carpeta="motores/cuda", gb=1.27, ruedas=_CUDA_VERSIONES)
VOZ_CHISPA = dict(id="voz_chispa", nombre="modelo de voz de Chispa (Whisper turbo)", carpeta="modelos/whisper-turbo", gb=1.51,
                  hf=[(_TURBO, f, f) for f in ("config.json", "model.bin", "preprocessor_config.json",
                                               "tokenizer.json", "vocabulary.json")])


def _pieza(grupo, ident):
    return next(p for p in ia_local.PIEZAS[grupo] if p["id"] == ident)


def componentes():
    """[(id, nombre, para qué, obligatorio, piezas)]"""
    lista = [
        ("basico", "FFmpeg", "Lo usan las 4 apps para leer y guardar audio y video.", True, [FFMPEG]),
        ("ia", "Inteligencia artificial (Qwen 3.6)", "Chispa y Encuadre: entiende tus videos y escribe títulos.", False,
         [_pieza("juez", "modelo_qwen36"), _pieza("juez", "motor_juez")]),
        ("voz", "Reconocimiento de voz (Whisper)", "Chispa y Encuadre: escucha lo que dices.", False,
         [VOZ_CHISPA, _pieza("voz", "motor_voz"), _pieza("voz", "modelo_voz")]),
    ]
    if nexo_rutas.NVIDIA:   # con AMD no hace falta: la IA va por Vulkan, que ya trae el controlador
        lista.append(("cuda", "Bibliotecas de NVIDIA (CUDA)", "Chispa: usa tu tarjeta de video.", False, [CUDA]))
    return lista


def _instalar_ruedas(job, p, base, span):
    """Paquetes oficiales de NVIDIA en PyPI (son zips): solo se sacan las DLL."""
    dest = ia_local.ruta(p["carpeta"])
    tmp = ia_local.ruta("descargas")
    os.makedirs(tmp, exist_ok=True)
    ia_local._hay_espacio(job, ia_local.carpeta_ia(), p["gb"] * 3)
    archivos = {}
    for k, (paquete, version) in enumerate(p["ruedas"].items()):
        job.check()
        info = ia_local._json_url("https://pypi.org/pypi/%s/%s/json" % (paquete, version))
        u = next(x for x in info["urls"] if x["filename"].endswith("win_amd64.whl"))
        arch = os.path.join(tmp, u["filename"])
        parte = span / len(p["ruedas"])
        avance = lambda h, t, k=k, parte=parte: setattr(job, "pct", base + k * parte + (parte * h / t if t else 0))
        if not (os.path.isfile(arch) and os.path.getsize(arch) == u["size"]):
            ia_local.descargar(job, u["url"], arch, paquete, u["size"], u["digests"]["sha256"], avance)
        job.msg = "Instalando %s..." % paquete
        with zipfile.ZipFile(arch) as z:
            for m in z.infolist():
                nombre = m.filename.replace("\\", "/")
                if ".." in nombre or not nombre.startswith("nvidia/") or m.is_dir():
                    continue
                z.extract(m, dest)
                archivos[os.path.normpath(nombre)] = m.file_size
        os.remove(arch)
    with open(ia_local._marca(p), "w", encoding="utf-8") as f:
        json.dump({"version": 1, "archivos": archivos, "fecha": time.strftime("%Y-%m-%d %H:%M")}, f)


class Trabajo:
    """Descarga en segundo plano lo elegido. `estado()` se puede pedir en cualquier momento."""

    def __init__(self):
        self.id = uuid.uuid4().hex
        self.pct, self.msg, self.error = 0.0, "", ""
        self.activo, self.cancelado = False, False

    def check(self):
        if self.cancelado:
            raise RuntimeError("Descarga pausada. Pulsa Descargar otra vez y seguirá donde quedó.")

    def empezar(self, ids):
        if self.activo:
            return
        self.pct, self.msg, self.error, self.activo, self.cancelado = 0.0, "Preparando...", "", True, False
        threading.Thread(target=self._correr, args=(set(ids),), daemon=True).start()

    def _correr(self, ids):
        try:
            piezas = [p for c in componentes() if c[0] in ids or c[3] for p in c[4] if not ia_local.info_pieza(p)]
            total, hecho = sum(p["gb"] for p in piezas) or 1, 0.0
            ia_local._hay_espacio(self, ia_local.carpeta_ia(), sum(p["gb"] for p in piezas) + 2)
            with ia_local.INSTALANDO:
                for p in piezas:
                    base, span = 100 * hecho / total, 100 * p["gb"] / total
                    if p.get("ruedas"):
                        _instalar_ruedas(self, p, base, span)
                    else:
                        ia_local.instalar_pieza(self, p, base, span)
                    hecho += p["gb"]
                    self.pct = 100 * hecho / total
            shutil.rmtree(ia_local.ruta("descargas"), ignore_errors=True)
            nexo_rutas.preparar()
            self.pct, self.msg = 100.0, "Listo."
        except Exception as e:  # noqa: BLE001
            self.error = str(e) if isinstance(e, RuntimeError) else "Error al descargar (%s)." % e
        self.activo = False


TRABAJO = Trabajo()


def estado():
    items = []
    for ident, nombre, para, obligatorio, piezas in componentes():
        faltan = [p for p in piezas if not ia_local.info_pieza(p)]
        items.append(dict(id=ident, nombre=nombre, para=para, obligatorio=obligatorio, listo=not faltan,
                          gb=round(sum(p["gb"] for p in faltan), 1), total=round(sum(p["gb"] for p in piezas), 1)))
    return dict(items=items, gpu="NVIDIA" if nexo_rutas.NVIDIA else "AMD", carpeta=ia_local.carpeta_ia(), libre_gb=round(ia_local.libre_gb(ia_local.carpeta_ia()), 1),
                activo=TRABAJO.activo, pct=round(TRABAJO.pct, 1), msg=TRABAJO.msg, error=TRABAJO.error)

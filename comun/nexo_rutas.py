"""Carpetas de Nexo. Todo vive dentro de la carpeta del programa (la marca es el archivo «nexo.raiz»):

    Nexo\\IA\\      componentes descargados la primera vez (modelos, motores, FFmpeg)
    Nexo\\datos\\   ajustes, estilos, historial y registros de cada app

Importar este módulo deja listas las variables de entorno para la app que lo importa y las que ella abra.
"""
import os
import sys
from pathlib import Path


def _raiz() -> Path:
    aqui = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve()
    for p in aqui.parents:
        if (p / "nexo.raiz").is_file():
            return p
    return aqui.parent


RAIZ = _raiz()
DATOS = RAIZ / "datos"
UBICACION = DATOS / "ubicacion_ia.txt"   # carpeta que la persona eligió para la IA (si eligió)


def _carpeta_ia() -> Path:
    try:
        elegida = UBICACION.read_text(encoding="utf-8").strip()
        if elegida:
            return Path(elegida)
    except OSError:
        pass
    return RAIZ / "IA"


IA = _carpeta_ia()


def elegir_ia(carpeta):
    global IA
    base = Path(carpeta)
    if base.name.lower() != "nexo ia" and any(base.iterdir()):
        base = base / "Nexo IA"      # nunca mezclado con otras cosas
    base.mkdir(parents=True, exist_ok=True)
    prueba = base / ".prueba"
    prueba.write_text("ok")          # falla aquí si no se puede escribir
    prueba.unlink()
    DATOS.mkdir(exist_ok=True)
    UBICACION.write_text(str(base), encoding="utf-8")
    IA = base
    preparar()
# Con tarjeta NVIDIA se usa CUDA; con AMD (u otra), Vulkan y AMF. NEXO_GPU=amd|nvidia obliga a uno de los dos.
NVIDIA = (os.environ.get("NEXO_GPU", "").lower() == "nvidia" if os.environ.get("NEXO_GPU")
          else (Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvcuda.dll").is_file())


def preparar():
    """Se puede llamar otra vez después de descargar algo."""
    os.environ["NEXO_LOGS"] = str(DATOS / "logs")
    os.environ["NEXO_ESTADO"] = str(DATOS / "estado")
    os.environ["CHISPA_DATA"] = str(DATOS / "chispa")
    motores = IA / "motores" / "ffmpeg"
    if motores.is_dir():
        for exe in motores.rglob("ffmpeg.exe"):
            carpeta = str(exe.parent)
            if carpeta not in os.environ.get("PATH", ""):
                os.environ["PATH"] = carpeta + os.pathsep + os.environ.get("PATH", "")
            os.environ["IMAGEIO_FFMPEG_EXE"] = str(exe)
            break


preparar()

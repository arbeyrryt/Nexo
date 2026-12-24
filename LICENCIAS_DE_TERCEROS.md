# Componentes de terceros

El código propio de Nexo es MIT. Lo siguiente pertenece a sus autores y conserva su licencia.

## Incluido en el programa

| Componente | Licencia | Origen |
|---|---|---|
| Python y su biblioteca estándar | PSF | python.org |
| PySide6 / Qt | LGPL-3.0 (bibliotecas aparte y reemplazables en `_internal`) | code.qt.io |
| llama.cpp (motor de Chispa) | MIT | github.com/ggml-org/llama.cpp |
| LLVM OpenMP | Apache-2.0 con excepciones LLVM | llvm.org |
| faster-whisper, CTranslate2 | MIT | github.com/SYSTRAN, github.com/OpenNMT |
| PyAV (incluye bibliotecas de FFmpeg) | BSD-3 (PyAV); LGPL/GPL (FFmpeg) | github.com/PyAV-Org/PyAV |
| OpenCV y YuNet | Apache-2.0 / MIT | opencv.org |
| NumPy, SciPy, scikit-learn | BSD-3 | |
| pywebview | BSD-3 | github.com/r0x0r/pywebview |
| pythonnet, clr_loader | MIT | github.com/pythonnet |
| CustomTkinter | MIT | github.com/TomSchimansky/CustomTkinter |
| tkinterdnd2 / tkDnD | MIT / BSD | |
| PyAudioWPatch / PortAudio | MIT | |
| Fuente Bangers | SIL OFL 1.1 | |
| PyInstaller (cargador) | GPL-2.0 con excepción para distribuir programas | pyinstaller.org |

Las licencias completas de los paquetes de Python acompañan a cada paquete en las carpetas `_internal`, cuando el paquete las trae.

## Se descarga la primera vez, desde su sitio oficial

| Componente | Licencia | Origen |
|---|---|---|
| Qwen 3.6 35B-A3B (GGUF) | Apache-2.0 | huggingface.co/ggml-org/Qwen3.6-35B-A3B-GGUF |
| Whisper large-v3-turbo | MIT | huggingface.co/ggerganov/whisper.cpp y huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo |
| llama.cpp y whisper.cpp (motores de Encuadre) | MIT | github.com/ggml-org |
| FFmpeg (compilación GPL) | GPL-3.0; código fuente en ffmpeg.org | github.com/BtbN/FFmpeg-Builds |
| CUDA, cuBLAS, cuDNN | Términos de NVIDIA (no son código abierto) | pypi.org (paquetes `nvidia-*`) |

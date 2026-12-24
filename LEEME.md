# Nexo

4 apps para creadores de contenido en una sola ventana: **Chispa**, **Encuadre**, **Crisálida** y **Grabadora**.
Gratis, de código abierto y todo corre en tu propia PC.

## Requisitos mínimos

| | |
|---|---|
| Sistema | Windows 10 u 11 de 64 bits (con Microsoft Edge WebView2, que Windows 11 ya trae) |
| Memoria RAM | **32 GB** |
| Tarjeta de video | **NVIDIA o AMD de 8 GB** |
| Disco | Unos 35 GB libres |
| Internet | Solo para descargar los componentes la primera vez |

Solo se ha probado en una PC con **RTX 4060 Ti de 8 GB**. El soporte para **AMD está incluido pero no se ha probado en ninguna tarjeta AMD**.

Con AMD, la IA y la codificación de video usan la tarjeta (Vulkan y AMF), pero el reconocimiento de voz (Whisper) usa el procesador, así que transcribir tarda más.

Si Nexo detecta mal tu tarjeta, crea la variable de entorno `NEXO_GPU` con `amd` o `nvidia`.

## Instalar

- **Instalador:** abre `Instalar-Nexo-1.0.0.exe` y sigue los pasos. No pide permisos de administrador. Puedes elegir otro disco.
- **Portable:** descomprime `Nexo-portable-1.0.0.zip` en una carpeta donde puedas escribir (no en «Archivos de programa») y abre `Nexo.exe`.

Como el programa no tiene firma digital, Windows puede decir «editor desconocido». Descárgalo solo del GitHub oficial y compara el SHA-256 del archivo con el publicado (en PowerShell: `Get-FileHash archivo`).

## La primera vez

Nexo muestra una ventana con lo que falta. Si quieres la IA en otro disco, pulsa **Cambiar carpeta…** antes de descargar (lo ya descargado no se mueve, y el desinstalador no borra carpetas que elijas aparte). Pulsa **Descargar** (unos 26 GB). Si se corta o la pausas, sigue donde quedó.
Puedes volver a abrirla con el botón **Componentes**. Cuando todo dice «instalado», Nexo ya no necesita internet.

| Componente | Para qué sirve | Tamaño aprox. |
|---|---|---|
| FFmpeg | Leer y guardar audio y video (las 4 apps) | 0.2 GB |
| Qwen 3.6 35B-A3B y su motor (llama.cpp) | Entender tus videos y escribir títulos (Chispa y Encuadre) | 21 GB |
| Whisper large-v3-turbo | Escuchar lo que dices (Chispa y Encuadre) | 3.8 GB |
| Bibliotecas CUDA de NVIDIA (solo con NVIDIA) | Que Chispa use la tarjeta de video | 1.3 GB |

La excepción a «sin internet»: las funciones que tú mismo pidas sobre enlaces (por ejemplo, aprender de tus videos de YouTube en Encuadre), o elegir en Chispa un modelo de voz distinto de «Turbo».

## Chispa: clips verticales automáticos

**Para qué sirve:** le das un directo o video largo y saca clips verticales de 1080×1920 con subtítulos, título y hashtags.

**Funciones:** IA que lee el directo completo y elige situaciones; modo «Mi estilo» (imita tus clips) o «Improvisar»; número y duración de clips automáticos; seguimiento de cara; subtítulos; censura de groserías; zooms y efectos de sonido; narrador; cortes de silencios; revisión y editor antes de exportar; «Mis clips» ordenados por puntuación; modo vigilante para la carpeta de OBS.

**Cómo usarla:**
1. **Crear clips:** arrastra el video, elige el modo y las opciones y pulsa «Crear clips».
2. **Mis clips:** mira, edita, pide otro título y califica con 👍/👎.
3. **Entrenar mi estilo:** elige una carpeta con clips que ya editaste. Cada quien crea sus propios estilos; Nexo no trae ninguno.
4. **Ajustes:** carpeta de salida, idioma, tarjeta de video y modo vigilante.

> ⚠️ **No cargues estilos (`.chispa`) de desconocidos:** ese tipo de archivo puede ejecutar código en tu computadora. Hacerlo es bajo tu responsabilidad.

## Encuadre: miniaturas, títulos y descripciones

**Para qué sirve:** elegir la mejor miniatura de un video y escribir sus títulos, descripción y hashtags.

**Funciones:** busca los mejores fotogramas y descarta menús y pantallas de carga; editor de miniaturas con texto y marcos; perfiles que aprenden qué miniaturas te gustan; modo rápido (miniatura + 10 títulos + descripción); aprende tu forma de escribir de tus ejemplos.

**Cómo usarla:**
1. Agrega uno o varios videos.
2. Elige las miniaturas que te gusten y ajústalas.
3. Pide títulos y descripción, y descárgalos.

Las descripciones no traen avisos ni redes de nadie. Si le das ejemplos tuyos, repite las líneas que tú siempre pones (tus redes, tu aviso).

## Crisálida: cambiar el formato de videos

**Para qué sirve:** convertir muchos videos a la vez sin tocar los originales.

**Funciones:** H.264, H.265, AV1, VP9 y ProRes; aceleración por tarjeta de video; tamaño aproximado antes de convertir; recorte del inicio y el final; perfiles; pausar y reanudar.

**Cómo usarla:** arrastra los videos, elige formato y calidad, elige la carpeta de destino y pulsa **Convertir**.

## Grabadora: grabar el audio de tu PC

**Para qué sirve:** grabar lo que suena en tus bocinas o audífonos y recortarlo.

**Funciones:** onda en vivo; guarda en MP3, FLAC, WAV, M4A, OGG u OPUS; recortador; convertidor de audios. El original no se toca salvo que marques «Reemplazar el original».

**Cómo usarla:** elige la salida de audio y el formato, pulsa **Grabar** (y **Parar**). Para recortar, abre la grabación y arrastra sobre la onda la parte que se queda.

## Dónde queda cada cosa

Dentro de la carpeta de Nexo: `IA\` (componentes descargados) y `datos\` (tus estilos, ajustes, historial y registros). Los clips y grabaciones van a tus carpetas de Videos y Música, o donde tú elijas.

## Aviso legal

- Nexo es **gratis y de código abierto** (licencia MIT, archivo `LICENSE`). **Cada componente conserva su propia licencia** (ver `LICENCIAS_DE_TERCEROS.md`); no todo es «libre de derechos».
- Se entrega **«tal cual», sin garantía de ningún tipo**. Sus autores no se hacen responsables de daños, pérdidas de archivos ni del uso que se le dé.
- **Tú eres completamente responsable** de lo que hagas con Nexo y con su código, y de lo que grabes, crees o publiques: respeta los derechos de autor, las reglas de cada plataforma y la privacidad de las personas.
- La inteligencia artificial puede equivocarse. Revisa lo que escribe antes de publicarlo.

## Compilarlo desde el código

Python 3.13, `pip install -r requisitos.txt`, pon el motor Vulkan de llama.cpp en `apps\chispa\bin\llama` y ejecuta `construir.ps1`. El instalador se crea con Inno Setup 6 usando `instalador.iss`.

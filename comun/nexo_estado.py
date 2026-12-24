"""Estado y avisos comunes de las apps de Nexo.

- guardar / cargar: guarda lo que una app tiene "a medias" (colas de videos, tarjetas, borradores) en
  NEXO\\datos\\estado\\<app>\\<nombre>.json, de forma segura: se escribe en un archivo temporal y se renombra (si se va la luz
  a mitad de guardar, el archivo anterior queda intacto) y se conserva una copia .bak.
  Si alguna vez falla, nunca rompe a la app: todo va protegido y en silencio.
- aviso: una notificacion de Windows (la que sale abajo a la derecha) para cuando termina algo largo.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

_candado = threading.RLock()


def carpeta(app: str) -> Path:
    if os.environ.get("NEXO_ESTADO"):
        base = Path(os.environ["NEXO_ESTADO"])
    else:
        ref = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve()
        base = None
        for p in ref.parents:
            if (p / "nexo.pyw").exists():
                base = p / "datos" / "estado"
                break
        if base is None:
            base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Nexo" / "estado"
    d = base / "".join(c for c in app if c.isalnum() or c in "-_")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ruta(app: str, nombre: str) -> Path:
    return carpeta(app) / ("".join(c for c in nombre if c.isalnum() or c in "-_") + ".json")


def guardar(app: str, nombre: str, datos) -> bool:
    """Guarda `datos` (algo que JSON entienda). -> True si se guardo."""
    try:
        with _candado:
            r = _ruta(app, nombre)
            tmp = r.with_suffix(".tmp")
            tmp.write_text(json.dumps({"guardado": time.strftime("%Y-%m-%d %H:%M:%S"), "datos": datos},
                                      ensure_ascii=False), encoding="utf-8")
            if r.exists():
                try:
                    os.replace(r, r.with_suffix(".bak"))
                except OSError:
                    pass
            os.replace(tmp, r)
        return True
    except Exception:
        return False


def cargar(app: str, nombre: str, defecto=None):
    """Lo ultimo que se guardo (o la copia .bak si el archivo quedo danado). -> `defecto` si no hay nada."""
    try:
        r = _ruta(app, nombre)
        for p in (r, r.with_suffix(".bak")):
            try:
                if p.exists():
                    return json.loads(p.read_text(encoding="utf-8"))["datos"]
            except Exception:
                continue
    except Exception:
        pass
    return defecto


def borrar(app: str, nombre: str) -> None:
    try:
        r = _ruta(app, nombre)
        for p in (r, r.with_suffix(".bak"), r.with_suffix(".tmp")):
            p.unlink(missing_ok=True)
    except Exception:
        pass


_PS = r"""
$ErrorActionPreference='Stop'
[void][Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime]
$x=New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml('<toast><visual><binding template="ToastGeneric"><text>'+$env:NX_T+'</text><text>'+$env:NX_X+'</text></binding></visual></toast>')
$id='{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""


def aviso(titulo: str, texto: str = "") -> None:
    """Notificacion de Windows, en segundo plano (no espera ni bloquea)."""
    def _a():
        try:
            esc = lambda s: (str(s).replace("&", "y").replace("<", "").replace(">", "").replace('"', "'"))[:200]
            env = dict(os.environ, NX_T=esc(titulo), NX_X=esc(texto))
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _PS],
                           env=env, capture_output=True, timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass
    if sys.platform == "win32":
        threading.Thread(target=_a, daemon=True).start()

"""Punto de entrada de Chispa."""
import nexo_rutas  # noqa: F401  (carpetas de Nexo)
try:   # registro de Nexo: qué se hizo, errores y cómo se cerró (NEXO\datos\logs)
    import sys as _s
    from pathlib import Path as _P
    _s.path += [str(p / "comun") for p in _P(__file__).resolve().parents if (p / "comun" / "nexo_registro.py").exists()]
    import nexo_registro
    nexo_registro.iniciar("chispa")
except Exception:
    nexo_registro = None
from chispa.ui.app import main

if __name__ == "__main__":
    main()

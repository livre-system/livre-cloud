"""Suite de demostración: misma aplicación, base propia y datos inventados.

Sólo se activa con LIVRE_DEMO=1. Sin esa variable nada de este paquete corre.
"""
import os


def enabled() -> bool:
    return os.getenv("LIVRE_DEMO", "").strip() == "1"

"""Suite de demostración: misma aplicación, base propia y datos inventados.

Sólo se activa con LIVRE_DEMO=1. Sin esa variable nada de este paquete corre.
"""
import os


def enabled() -> bool:
    return os.getenv("LIVRE_DEMO", "").strip() == "1"


def livi_without_ai() -> bool:
    """En la demo, sin clave de IA, Livi responde sólo con las consultas fijas."""
    return enabled() and not any(os.getenv(key) for key in ("OPENAI_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY"))


LIVI_OFFLINE_REPLY = ("En esta demostración respondo consultas básicas, por ejemplo: último viaje o viajes pendientes. "
                      "Para conversar libremente falta activar la inteligencia artificial.")

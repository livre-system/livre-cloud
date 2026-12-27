"""Al iniciar, le hace una pregunta mínima con herramienta a cada proveedor y deja el resultado en el log.

Así se nota enseguida si un modelo dejó de existir, también en los respaldos que casi no se usan.
"""
import threading
import time

from app.llm.chain import configured, run_tools

_SPECS = [{"name": "estado_viaje", "description": "Devuelve el estado de un viaje por su número.",
           "parameters": {"type": "OBJECT", "properties": {"numero": {"type": "INTEGER"}}, "required": ["numero"]}}]


def check_providers() -> None:
    for name, model, ready in configured():
        if not ready:
            print(f">>> [IA SALUD] {name} sin clave", flush=True)
            continue
        started = time.time()
        try:
            reply, used = run_tools(name, model, "Respondé en una frase usando la herramienta.",
                                    [{"role": "user", "content": "¿Cómo está el viaje 12?"}], _SPECS, lambda n, a: "Asignado")
            result = f"ok={bool(reply) and used == ['estado_viaje']}"
        except Exception as exc:  # noqa: BLE001
            result = f"ok=False error={str(exc)[:250]}"
        print(f">>> [IA SALUD] {name} {model} {result} ms={int((time.time() - started) * 1000)}", flush=True)


def start_check() -> None:
    threading.Thread(target=check_providers, daemon=True).start()

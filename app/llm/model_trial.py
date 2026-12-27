"""TEMPORAL: compara qué herramienta elige cada modelo con el prompt real del panel. No ejecuta nada."""
import time

CASES = [
    ("¿Dónde está Mariano?", {"ubicacion_chofer"}), ("¿Qué viajes hay en curso?", {"viajes_activos", "gestion_viajes"}),
    ("Cancelá el viaje 705", {"cancelar_viaje"}), ("¿Cuánto sale ir de Terrada 28 a Roca 100?", {"cotizar_viaje"}),
    ("Creame un viaje de Terrada 28 a Roca 100 para Sergio, en Express", {"proponer_viaje"}),
    ("¿Quién aceptó el viaje 705?", {"detalle_viaje"}), ("Listame los vehículos", {"listar"}),
    ("¿Cuánto hicimos de comisiones este mes?", {"resumen_comisiones_mes"}), ("¿Cómo viene la empresa esta semana?", {"diagnostico_empresa"}),
    ("Poné a Mariano como no disponible", {"cambiar_disponibilidad_chofer"}),
]


def run_trial() -> None:
    from app.chat.admin_lookup import TOOL_SPECS
    from app.chat.livi_admin_actions import EDIT_TOOL_SPECS
    from app.chat.router import TRIP_TOOL_SPECS, _build_system_prompt
    from app.llm.chain import run_tools
    specs = TOOL_SPECS + TRIP_TOOL_SPECS + EDIT_TOOL_SPECS
    prompt = _build_system_prompt("prueba-modelo", "", None, with_lookup=False)
    print(f">>> [PRUEBA] prompt_chars={len(prompt)}", flush=True)
    for name, model in (("openai", "gpt-6-luna"), ("gemini", "gemini-3.1-flash-lite"), ("groq", "openai/gpt-oss-120b")):
        good, took, notes = 0, [], []
        for question, expected in CASES:
            started = time.time()
            try:
                _, used = run_tools(name, model, prompt, [{"role": "user", "content": question}], specs, lambda n, a: "Hecho: resultado de prueba.")
                if used and used[0] in expected:
                    good += 1
                else:
                    notes.append(f"{sorted(expected)[0]}->{used}")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"{sorted(expected)[0]}: {str(exc)[:160]}")
            took.append(int((time.time() - started) * 1000))
        print(f">>> [PRUEBA] {model} bien={good}/{len(CASES)} ms_promedio={sum(took) // len(took)} max={max(took)} notas={notes}", flush=True)

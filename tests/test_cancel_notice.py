from pathlib import Path

from app.voice import elevenlabs_trip as trip


def test_prompt_handles_notice_in_transit():
    """El texto que devuelve la herramienta y el del guion tienen que coincidir."""
    prompt = Path("app/voice/whatsapp_prompt.txt").read_text()
    assert "AVISO EN CAMINO" in trip.CANCELLED_WITH_NOTICE_IN_TRANSIT
    assert "AVISO EN CAMINO" in prompt
    assert "ignoralo: ese viaje ya está cancelado" in prompt

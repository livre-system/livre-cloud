"""TEMPORAL: audio para el video de presentación (voz de Livi y música).

Solo para operadores de la central. Se borra cuando el video esté listo.
"""
import os

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Response

from app.crm.router import _require_crm_operator

router = APIRouter(prefix="/internal/promo", tags=["internal"])
API = "https://api.elevenlabs.io/v1"


def _key() -> str:
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not key:
        raise HTTPException(status_code=503, detail="Sin clave de voz")
    return key


@router.post("/tts")
def promo_tts(payload: dict = Body(...), user: dict = Depends(_require_crm_operator)):
    text = str(payload.get("text") or "").strip()[:600]
    if not text:
        raise HTTPException(status_code=422, detail="Falta el texto")
    voice = os.getenv("ELEVENLABS_VOICE_ID", "2KrcT8wE5IyKnWz2nknz")
    asked = str(payload.get("voice_id") or "")
    if asked.isalnum() and 10 <= len(asked) <= 40:
        voice = asked
    body = {
        "text": text,
        "model_id": str(payload.get("model_id") or "eleven_multilingual_v2"),
        "voice_settings": payload.get("voice_settings") or {"stability": 0.45, "similarity_boost": 0.8, "style": 0.35, "use_speaker_boost": True},
    }
    r = httpx.post(f"{API}/text-to-speech/{voice}?output_format=mp3_44100_192", headers={"xi-api-key": _key()}, json=body, timeout=90)
    if r.status_code >= 400:
        raise HTTPException(status_code=502, detail=r.text[:300])
    return Response(content=r.content, media_type="audio/mpeg")


@router.post("/music")
def promo_music(payload: dict = Body(...), user: dict = Depends(_require_crm_operator)):
    prompt = str(payload.get("prompt") or "").strip()[:2000]
    length = max(10000, min(120000, int(payload.get("music_length_ms") or 60000)))
    r = httpx.post(f"{API}/music?output_format=mp3_44100_192", headers={"xi-api-key": _key()}, json={"prompt": prompt, "music_length_ms": length}, timeout=240)
    if r.status_code >= 400:
        raise HTTPException(status_code=502, detail=r.text[:300])
    return Response(content=r.content, media_type="audio/mpeg")


@router.post("/sfx")
def promo_sfx(payload: dict = Body(...), user: dict = Depends(_require_crm_operator)):
    text = str(payload.get("text") or "").strip()[:400]
    seconds = max(0.5, min(10.0, float(payload.get("duration_seconds") or 1.5)))
    r = httpx.post(f"{API}/sound-generation", headers={"xi-api-key": _key()}, json={"text": text, "duration_seconds": seconds, "prompt_influence": 0.5}, timeout=90)
    if r.status_code >= 400:
        raise HTTPException(status_code=502, detail=r.text[:300])
    return Response(content=r.content, media_type="audio/mpeg")

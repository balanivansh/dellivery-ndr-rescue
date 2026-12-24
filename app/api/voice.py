import base64
import hashlib
import hmac
from typing import Literal
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from app.services import voice_call
from config.settings import settings

router = APIRouter()


class TriggerRequest(BaseModel):
    language: Literal["hi-IN", "en-IN"] | None = None


class SimulationRequest(BaseModel):
    digits: Literal["1", "2", "3", "no-answer"]


@router.post("/api/ops/shipments/{awb}/voice-call")
async def trigger(awb: str, payload: TriggerRequest | None = None):
    return await voice_call.trigger_call(awb, payload.language if payload else None)


@router.get("/api/ops/shipments/{awb}/voice-calls")
def list_attempts(awb: str):
    return voice_call.list_calls(awb)


async def _webhook(request, kind, call_id):
    voice_call.require_voice()
    call = voice_call.get_call(call_id)
    params = []
    if request.method == "POST":
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 16_384:
                raise HTTPException(413, "Voice webhook payload is too large")
        if body:
            if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
                raise HTTPException(415, "Expected form-encoded voice webhook")
            try:
                params = parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=128)
            except (UnicodeError, ValueError):
                raise HTTPException(400, "Invalid voice webhook payload") from None
    if call["provider"] == "twilio" and settings.voice_validate_twilio_signature:
        url = voice_call.callback_url(kind, call_id)
        if request.url.query:
            url += "?" + request.url.query
        signed = url + "".join(key + value for key, value in sorted(set(params)))
        expected = base64.b64encode(hmac.new(settings.twilio_auth_token.encode(), signed.encode(), hashlib.sha1).digest())
        signature = request.headers.get("X-Twilio-Signature", "").encode()
        if not settings.twilio_auth_token or not hmac.compare_digest(expected, signature):
            raise HTTPException(403, "Invalid Twilio signature")
    return call, dict(params)


@router.get("/api/voice/twiml/{call_id}")
@router.post("/api/voice/twiml/{call_id}")
async def twiml(call_id: str, request: Request):
    call, _ = await _webhook(request, "twiml", call_id)
    return Response(voice_call.menu_twiml(call), media_type="application/xml")


@router.post("/api/voice/gather/{call_id}")
async def gather(call_id: str, request: Request):
    _, form = await _webhook(request, "gather", call_id)
    body = await voice_call.gather_input(call_id, form.get("Digits"), form.get("SpeechResult"), form.get("CallSid"))
    return Response(body, media_type="application/xml")


@router.post("/api/voice/status/{call_id}")
async def status(call_id: str, request: Request):
    _, form = await _webhook(request, "status", call_id)
    duration = form.get("CallDuration") or None
    if duration is not None and (not duration.isascii() or not duration.isdecimal() or len(duration) > 8):
        raise HTTPException(422, "Invalid call duration")
    call = voice_call.record_status(call_id, form.get("CallStatus"), int(duration) if duration is not None else None,
                                    form.get("CallSid"))
    return {"status": call["status"]}


@router.post("/api/ops/voice-calls/{call_id}/simulate")
async def simulate(call_id: str, payload: SimulationRequest):
    voice_call.require_voice()
    if voice_call.get_call(call_id)["provider"] != "simulator":
        raise HTTPException(409, "Only simulator calls can be simulated")
    if payload.digits == "no-answer":
        return voice_call.record_status(call_id, "no-answer", 0)
    voice_call.record_status(call_id, "in-progress")
    await voice_call.gather_input(call_id, digits=payload.digits)
    return voice_call.record_status(call_id, "completed", 15)

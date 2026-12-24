import base64
import hashlib
import hmac
import json
from datetime import datetime
from urllib.parse import parse_qs
from xml.etree import ElementTree as ET

import httpx
import pytest
from fastapi.testclient import TestClient

from app.db.database import get_connection
from app.events import events
from app.main import app
from app.services import voice_call
from app.tms.ingestion import upsert_ndr_event
from app.tms.rate_limiter import RateLimiter
from config.settings import settings

AWB = "VOICE-5432"
SID = "CA" + "a" * 32
DESTINATION = "+12025550123"
OVERRIDE = "+12025550124"
TRIGGER = f"/api/ops/shipments/{AWB}/voice-call"
ATTEMPTS = f"/api/ops/shipments/{AWB}/voice-calls"


@pytest.fixture
def voice_api(tmp_path, monkeypatch, request):
    dialed, writes = [], []
    twilio_error = getattr(request, "param", None)

    def handle(request):
        if request.url.host == "api.twilio.com":
            dialed.append(request)
            if twilio_error is not None:
                return httpx.Response(400, **twilio_error)
            return httpx.Response(201, json={"sid": SID})
        writes.append(request)
        return httpx.Response(200, json={"ok": True})

    original = httpx.AsyncClient
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(voice_call.httpx, "AsyncClient", lambda **kwargs: original(**{**kwargs, "transport": transport}))
    monkeypatch.setattr("app.tms.client.rate_limiter", RateLimiter())
    monkeypatch.setattr(settings, "database_path", tmp_path / "voice.db")
    monkeypatch.setattr(settings, "public_base_url", "https://voice.example.test")
    monkeypatch.setattr(settings, "voice_provider", "simulator")
    monkeypatch.setattr(settings, "voice_enabled", True)
    monkeypatch.setattr(settings, "voice_validate_twilio_signature", False)
    monkeypatch.setattr(settings, "voice_send_status_callback", False)
    for field in ("voice_tts_hi", "voice_tts_en"):
        monkeypatch.setattr(settings, field, type(settings).model_fields[field].default)
    with TestClient(app) as api:
        with get_connection() as conn:
            upsert_ndr_event(conn, {
                "awb": AWB, "brand": "Demo & Co", "reason_code": "CUSTOMER_NOT_REACHABLE",
                "preferred_language": "hinglish", "customer_phone": DESTINATION,
            })
        yield api, dialed, writes


def twilio_mode(monkeypatch):
    monkeypatch.setattr(settings, "voice_provider", "twilio")
    monkeypatch.setattr(settings, "twilio_account_sid", "AC" + "b" * 32)
    monkeypatch.setattr(settings, "twilio_auth_token", "demo-token")
    monkeypatch.setattr(settings, "twilio_from_number", "+12025550125")
    monkeypatch.setattr(settings, "voice_demo_to_number", OVERRIDE)


def start(api, **kwargs):
    response = api.post(TRIGGER, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def test_twilio_uses_minimal_trial_payload_and_returns_valid_twiml(voice_api, monkeypatch):
    api, dialed, writes = voice_api
    twilio_mode(monkeypatch)
    monkeypatch.setattr(settings, "public_base_url", "https://voice.example.test/")
    call = start(api)
    assert call["provider"] == "twilio" and call["provider_call_sid"] == SID and call["language"] == "hi-IN"
    request, = dialed
    assert request.method == "POST"
    assert request.url.path == f"/2010-04-01/Accounts/{settings.twilio_account_sid}/Calls.json"
    form = parse_qs(request.content.decode())
    assert form == {
        "To": [OVERRIDE], "From": [settings.twilio_from_number],
        "Url": [f"https://voice.example.test/api/voice/twiml/{call['id']}"],
    }
    assert not writes
    for method in ("GET", "POST"):
        response = api.request(method, f"/api/voice/twiml/{call['id']}")
        assert response.status_code == 200 and response.headers["content-type"].startswith("application/xml")
        root = ET.fromstring(response.content)
        gather = root.find("Gather")
        assert gather.attrib == {
            "input": "dtmf speech", "numDigits": "1", "timeout": "6", "language": "en-IN",
            "hints": "reschedule, kal, tomorrow, cancel, return, agent",
            "action": f"https://voice.example.test/api/voice/gather/{call['id']}", "method": "POST",
        }
        prompt = gather.find("Say")
        assert prompt.attrib == {"voice": "Polly.Kajal-Neural", "language": "hi-IN"}
        assert prompt.text.startswith("नमस्ते। यह डिलीवरी की तरफ़ से कॉल है।")
        assert "Demo & Co" in prompt.text and "5432" in prompt.text and AWB not in prompt.text
        assert [element.tag for element in root] == ["Pause", "Gather", "Say", "Hangup"]
        assert root[0].attrib == {"length": "1"}
    assert api.post(f"/api/ops/voice-calls/{call['id']}/simulate", json={"digits": "1"}).status_code == 409
    assert DESTINATION not in api.get(ATTEMPTS).text and OVERRIDE not in api.get(ATTEMPTS).text


@pytest.mark.parametrize("language, voice, menu_start, closing_start", [
    ("hi-IN", "Google.hi-IN-Chirp3-HD-Aoede", "नमस्ते।", "आपकी बात डिलीवरी डेस्क तक"),
    ("en-IN", "Google.en-IN-Chirp3-HD-Aoede", "Hello. This is Dellivery.", "We've passed your request"),
])
def test_tts_env_overrides_are_used_in_menu_and_closing(voice_api, monkeypatch, language, voice, menu_start, closing_start):
    api, _, _ = voice_api
    monkeypatch.setenv("VOICE_TTS_HI", "Google.hi-IN-Chirp3-HD-Aoede")
    monkeypatch.setenv("VOICE_TTS_EN", "Google.en-IN-Chirp3-HD-Aoede")
    configured = type(settings)(_env_file=None)
    monkeypatch.setattr(settings, "voice_tts_hi", configured.voice_tts_hi)
    monkeypatch.setattr(settings, "voice_tts_en", configured.voice_tts_en)
    call_id = start(api, json={"language": language})["id"]

    menu = ET.fromstring(api.get(f"/api/voice/twiml/{call_id}").content)
    closing = ET.fromstring(api.post(f"/api/voice/gather/{call_id}", data={"Digits": "3"}).content)

    for response in (menu, closing):
        assert response[0].tag == "Pause" and response[0].attrib == {"length": "1"}
        assert all(say.attrib == {"voice": voice, "language": language} for say in response.iter("Say"))
    assert menu.find("Gather/Say").text.startswith(menu_start)
    assert AWB not in menu.find("Gather/Say").text
    assert closing.find("Say").text.startswith(closing_start)


def test_twilio_status_callbacks_are_opt_in(voice_api, monkeypatch):
    api, dialed, _ = voice_api
    twilio_mode(monkeypatch)
    monkeypatch.setattr(settings, "voice_send_status_callback", True)

    call = start(api)

    request, = dialed
    assert parse_qs(request.content.decode()) == {
        "To": [OVERRIDE], "From": [settings.twilio_from_number],
        "Url": [f"https://voice.example.test/api/voice/twiml/{call['id']}"],
        "Method": ["POST"], "StatusCallbackMethod": ["POST"],
        "StatusCallback": [f"https://voice.example.test/api/voice/status/{call['id']}"],
        "StatusCallbackEvent": ["initiated", "ringing", "answered", "completed"],
    }


@pytest.mark.parametrize("voice_api, expected_code, expected_message", [
    ({"json": {"code": 0, "message": f"Create rejected for {OVERRIDE}, +1 (202) 555-0170 and demo-token",
               "more_info": "unrelated response field"}}, 0, "Create rejected"),
    ({"text": "demo-token in a non-JSON upstream response"}, None, "unavailable"),
], indirect=["voice_api"])
def test_twilio_errors_log_only_redacted_diagnostics(voice_api, monkeypatch, caplog, expected_code, expected_message):
    api, _, _ = voice_api
    twilio_mode(monkeypatch)

    response = api.post(TRIGGER)

    assert response.status_code == 502
    assert response.json()["detail"] == (
        "Twilio could not start the call" + (f" (Twilio code {expected_code})" if expected_code is not None else "")
    )
    assert api.get(ATTEMPTS).json()["voice_calls"][0]["status"] == "failed"
    assert f"Twilio call create failed: status=400 twilio_code={expected_code}" in caplog.text
    assert expected_message in caplog.text
    for secret in (OVERRIDE, "+1 (202) 555-0170", "demo-token", "unrelated response field"):
        assert secret not in caplog.text and secret not in response.text


@pytest.fixture
def published_updates(monkeypatch):
    published = []
    original = events.publish

    def publish(updates):
        published.extend(updates)
        original(updates)

    monkeypatch.setattr(events, "publish", publish)
    return published


@pytest.mark.parametrize("form, action, status", [
    ({"Digits": "1"}, "reattempt", "rescued_reattempt"),
    ({"Digits": "2"}, "rto", "rto_confirmed"),
    ({"SpeechResult": "tomorrow."}, "reattempt", "rescued_reattempt"),
    ({"SpeechResult": "return"}, "rto", "rto_confirmed"),
])
def test_gather_updates_shipment_with_voice_idempotency_key(
    voice_api, monkeypatch, published_updates, form, action, status,
):
    api, _, writes = voice_api
    twilio_mode(monkeypatch)
    chat_id = api.get(f"/api/chat/{AWB}").json()["conversation_id"]
    call = start(api, json={"language": "en-IN"})
    url = f"/api/voice/gather/{call['id']}"
    keys = f"voice-{AWB}-{call['id']}-{action}"
    published_updates.clear()
    results = [api.post(url, data={**form, "CallSid": SID}) for _ in range(2)]
    assert all(r.status_code == 200 for r in results)
    assert results[0].content == results[1].content
    root = ET.fromstring(results[0].content)
    assert root.find("Say").attrib == {"voice": "Polly.Kajal-Neural", "language": "en-IN"}
    assert root.find("Hangup") is not None
    write, = writes
    assert write.url.path == f"/v1/shipments/{AWB}/{action}"
    assert write.headers["Idempotency-Key"] == keys
    if action == "reattempt":
        assert json.loads(write.content) == {"date": call["scheduled_date"], "slot": "morning", "note": "10:00-14:00 IST"}
    else:
        assert json.loads(write.content) == {"reason": "customer_refused"}
    detail = api.get(f"/api/ops/shipments/{AWB}").json()
    assert detail["shipment"]["status"] == status
    assert detail["conversation"]["id"] == chat_id and detail["conversation"]["state"] == "closed"
    assert detail["tms_write_audit"][0]["idempotency_key"] == keys
    voice = api.get(ATTEMPTS).json()["voice_calls"][0]
    assert voice["mapped_action"] == action and voice["tms_idempotency_key"] == keys
    assert voice["action_state"] == "applied"
    assert {("ops_updated", AWB), ("chat_updated", AWB)} <= set(published_updates)


@pytest.mark.parametrize("form, existing_chat", [
    ({"Digits": "3"}, False),
    ({"SpeechResult": "agent"}, True),
    ({"SpeechResult": "help"}, True),
])
def test_voice_agent_escalates_and_enables_takeover(voice_api, published_updates, form, existing_chat):
    api, _, writes = voice_api
    chat_id = api.get(f"/api/chat/{AWB}").json()["conversation_id"] if existing_chat else None
    call = start(api)
    published_updates.clear()
    response = api.post(f"/api/voice/gather/{call['id']}", data=form)
    assert response.status_code == 200
    assert not writes
    assert {("ops_updated", AWB), ("chat_updated", AWB)} <= set(published_updates)
    with get_connection() as conn:
        upsert_ndr_event(conn, {"awb": AWB, "brand": "Demo", "reason_code": "CUSTOMER_NOT_REACHABLE",
                                "status": "open"})
    assert api.get("/api/ops/shipments?escalated=true").json()["shipments"][0]["status"] == "escalated"
    assert AWB in api.get("/api/ops/escalations.csv").text
    assert api.get("/api/ops/metrics").json()["escalated"] == 1
    assert api.get(ATTEMPTS).json()["voice_calls"][0]["mapped_action"] == "agent"

    detail = api.get(f"/api/ops/shipments/{AWB}").json()
    assert detail["shipment"]["human_takeover"] == 1
    assert detail["conversation"]["escalated_to_ops"] == 1
    cid = detail["conversation"]["id"]
    if existing_chat:
        assert cid == chat_id
    else:
        assert detail["messages"] == []
    assert api.get(f"/api/chat/{AWB}").json()["human_takeover"] == 1
    history = {event["event_type"]: event for event in detail["timeline_events"]}
    assert history["human_takeover_toggled"]["conversation_id"] == cid
    assert json.loads(history["human_takeover_toggled"]["metadata_json"])["enabled"] is True
    assert history["voice_agent"]["summary"] == "Customer requested human agent via Voice IVR"

    reply = api.post(f"/api/chat/{cid}/messages", json={"text": "Can you help with my delivery?"})
    assert reply.status_code == 200 and reply.json()["messages"] == []
    manual = api.post(f"/api/ops/conversations/{cid}/agent-message", json={
        "text": "I can help with your delivery.", "agent_name": "Fatima",
    })
    assert manual.status_code == 200 and not writes


def test_status_no_answer_is_audited_without_phone_and_cannot_regress(voice_api, monkeypatch):
    api, _, writes = voice_api
    twilio_mode(monkeypatch)
    call = start(api)
    url = f"/api/voice/status/{call['id']}"
    form = {"CallStatus": "no-answer", "CallDuration": "0", "CallSid": SID, "To": OVERRIDE}
    for _ in range(2):
        assert api.post(url, data=form).json() == {"status": "no-answer"}
    assert api.post(url, data={"CallStatus": "ringing", "CallSid": SID}).json() == {"status": "no-answer"}
    history = api.get(f"/api/ops/shipments/{AWB}").json()["timeline_events"]
    assert [event["event_type"] for event in history].count("voice_call_no_answer") == 1
    assert OVERRIDE not in json.dumps(history) and not writes


def test_twilio_signature_and_prorated_duration(voice_api, monkeypatch):
    api, _, _ = voice_api
    twilio_mode(monkeypatch)
    monkeypatch.setattr(settings, "voice_validate_twilio_signature", True)
    call = start(api)
    path = f"/api/voice/status/{call['id']}"
    form = {"CallStatus": "completed", "CallDuration": "30", "CallSid": SID}
    signed = settings.public_base_url + path + "?test=1" + "".join(key + form[key] for key in sorted(form))
    signature = base64.b64encode(hmac.new(b"demo-token", signed.encode(), hashlib.sha1).digest()).decode()
    assert api.post(path + "?test=1", data=form).status_code == 403
    headers = {"X-Twilio-Signature": signature}
    assert api.post(path + "?test=1", data={**form, "CallDuration": "31"}, headers=headers).status_code == 403
    assert api.post(path + "?test=1", data=form, headers=headers).status_code == 200
    recorded = api.get(ATTEMPTS).json()["voice_calls"][0]
    assert recorded["duration_seconds"] == 30 and recorded["estimated_cost_inr"] == 0.6


@pytest.mark.parametrize("status, opted_out", [("open", 1), ("rescued_reattempt", 0), ("rto_confirmed", 0)])
def test_opted_out_and_resolved_shipments_are_blocked(voice_api, status, opted_out):
    api, dialed, writes = voice_api
    with get_connection() as conn:
        conn.execute("UPDATE shipments SET status=?, opted_out=? WHERE awb=?", (status, opted_out, AWB))
    assert api.post(TRIGGER).status_code == 409
    assert not api.get(ATTEMPTS).json()["voice_calls"]
    assert not (dialed or writes)


def test_unrecognized_speech_keeps_raw_input_out_of_storage(voice_api):
    api, _, writes = voice_api
    call = start(api)
    response = api.post(f"/api/voice/gather/{call['id']}", data={"SpeechResult": f"Call me at {DESTINATION}"})
    assert response.status_code == 200 and not writes
    attempts = api.get(ATTEMPTS)
    assert attempts.json()["voice_calls"][0]["dtmf_or_speech"] is None
    assert DESTINATION not in attempts.text


def test_opt_out_between_dial_and_gather_prevents_write(voice_api):
    api, _, writes = voice_api
    call = start(api)
    with get_connection() as conn:
        conn.execute("UPDATE shipments SET status='opted_out', opted_out=1 WHERE awb=?", (AWB,))
    response = api.post(f"/api/voice/gather/{call['id']}", data={"Digits": "1"})
    assert response.status_code == 200 and not writes
    assert api.get(ATTEMPTS).json()["voice_calls"][0]["mapped_action"] is None
    assert api.get(f"/api/ops/shipments/{AWB}").json()["shipment"]["status"] == "opted_out"


@pytest.mark.parametrize("digits, call_status, shipment_status, write_count", [
    ("1", "completed", "rescued_reattempt", 1), ("2", "completed", "rto_confirmed", 1),
    ("3", "completed", "escalated", 0), ("no-answer", "no-answer", "open", 0),
])
def test_simulator_pipeline(voice_api, digits, call_status, shipment_status, write_count):
    api, dialed, writes = voice_api
    call = start(api)
    assert call["provider"] == "simulator" and call["status"] == "queued"
    result = api.post(f"/api/ops/voice-calls/{call['id']}/simulate", json={"digits": digits})
    assert result.status_code == 200 and result.json()["status"] == call_status
    detail = api.get(f"/api/ops/shipments/{AWB}").json()
    assert detail["shipment"]["status"] == shipment_status
    assert not dialed and len(writes) == write_count


def test_next_delivery_date_skips_sunday(monkeypatch):
    class Saturday(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 26, 12, tzinfo=tz)

    monkeypatch.setattr(voice_call, "datetime", Saturday)
    assert voice_call._next_delivery_date().isoformat() == "2026-12-28"

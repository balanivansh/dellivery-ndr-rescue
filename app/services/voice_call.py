import json
import logging
import re
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlsplit
from uuid import uuid4
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import httpx
import yaml
from fastapi import HTTPException

from app.db.database import get_connection
from app.db.timeline import record_event
from app.safety.pii_masker import mask_text
from app.tms.client import TMSClient
from config.settings import PROJECT_ROOT, VOICE_SCRIPT, settings

logger = logging.getLogger(__name__)
_BASE_COPY = yaml.safe_load((PROJECT_ROOT / "config/voice.yaml").read_text(encoding="utf-8"))
_COPY = {language: {**templates, **VOICE_SCRIPT[language]} for language, templates in _BASE_COPY.items()}
_IST = ZoneInfo("Asia/Kolkata")
_TWILIO_SID = re.compile(r"CA[a-zA-Z0-9]{1,32}")
_LOG_PHONE = re.compile(r"(?<!\d)\+?(?:\(?\d\)?[ \t.()/\-]*){6,}\d")
_TERMINAL = {"completed", "no-answer", "busy", "failed"}
_PROGRESS = {"queued": 0, "ringing": 1, "in-progress": 2}
_DIGITS = {"1": "reattempt", "2": "rto", "3": "agent"}
_SPEECH = {"reschedule": "reattempt", "kal": "reattempt", "tomorrow": "reattempt", "कल": "reattempt",
           "cancel": "rto", "return": "rto", "रद्द": "rto", "agent": "agent", "help": "agent", "मदद": "agent"}
_RESOLUTION_STATUS = {"reattempt": "rescued_reattempt", "rto": "rto_confirmed"}


def require_voice():
    if not settings.voice_enabled:
        raise HTTPException(404, "Voice calling is disabled")


def callback_url(kind, call_id):
    return f"{settings.public_base_url.rstrip('/')}/api/voice/{kind}/{quote(call_id, safe='')}"


def _call(conn, call_id):
    row = conn.execute("SELECT * FROM voice_calls WHERE id=?", (call_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Voice call not found")
    return dict(row)


def get_call(call_id):
    with get_connection() as conn:
        return _call(conn, call_id)


def _shipment(conn, awb):
    row = conn.execute(
        """SELECT s.*, c.id AS conversation_id, c.state AS chat_state, c.language AS chat_language,
                  c.resolved_at, c.escalated_to_ops, c.outcome_action
           FROM shipments s LEFT JOIN conversations c ON c.rowid=(
               SELECT rowid FROM conversations WHERE awb=s.awb AND tms_api_key_override IS NULL
               ORDER BY rowid DESC LIMIT 1
           ) WHERE s.awb=?""", (awb,),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Shipment not found")
    return row


def _eligible(shipment):
    status = shipment["status"]
    if (shipment["opted_out"] or status in {"rto_confirmed", "opted_out"} or status.startswith("rescued_")
            or shipment["chat_state"] == "closed" or shipment["resolved_at"]):
        return False
    return (
        status == "escalated" or shipment["escalated_to_ops"] or shipment["outcome_action"] == "no_reply"
        or (status == "open" and shipment["reason_code"] == "CUSTOMER_NOT_REACHABLE")
    )


def list_calls(awb):
    with get_connection() as conn:
        shipment = _shipment(conn, awb)
        rows = conn.execute(
            "SELECT * FROM voice_calls WHERE awb=? ORDER BY created_at DESC, rowid DESC", (awb,),
        )
        return {"enabled": settings.voice_enabled, "eligible": bool(_eligible(shipment)),
                "voice_calls": [dict(row) for row in rows]}


def _event(conn, call, kind, *, chat=False, summary=None, conversation_id=None, **metadata):
    record_event(conn, call["awb"], conversation_id, kind, metadata={"call_id": call["id"], **metadata},
                 idempotency_key=call["tms_idempotency_key"])
    if summary:
        conn.execute("UPDATE timeline_events SET summary=? WHERE id=last_insert_rowid()", (summary,))
    conn.notify(call["awb"], chat=chat)


def _next_delivery_date():
    date = datetime.now(_IST).date() + timedelta(days=1)
    return date + timedelta(days=1) if date.weekday() == 6 else date


async def trigger_call(awb, language=None):
    require_voice()
    provider = settings.voice_provider
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        shipment = _shipment(conn, awb)
        if not _eligible(shipment):
            raise HTTPException(409, "Shipment is not eligible for a voice call")
        if conn.execute(
            """SELECT 1 FROM voice_calls WHERE awb=?
               AND (status IN ('queued', 'ringing', 'in-progress') OR action_state='processing')""", (awb,),
        ).fetchone():
            raise HTTPException(409, "A voice call is already active for this shipment")

        if provider == "twilio":
            base = urlsplit(settings.public_base_url)
            if not (base.scheme in {"http", "https"} and base.netloc and not (base.query or base.fragment)
                    and settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number):
                raise HTTPException(503, "Twilio calling is not configured")
            target = settings.voice_demo_to_number or shipment["customer_phone"]
            if not target:
                raise HTTPException(409, "No destination number is available for this shipment")
        preferred = shipment["chat_language"] or shipment["preferred_language"]
        language = language or ("hi-IN" if preferred in {"hi", "hinglish"} else "en-IN")
        call_id = str(uuid4())
        conn.execute(
            """INSERT INTO voice_calls (id, awb, provider, language, status, scheduled_date)
               VALUES (?, ?, ?, ?, 'queued', ?)""",
            (call_id, awb, provider, language, _next_delivery_date().isoformat()),
        )
        call = _call(conn, call_id)
        _event(conn, call, "voice_call_queued", provider=provider)
    if provider == "simulator":
        return call
    return await _dial_twilio(call, target)


async def _dial_twilio(call, target):
    call_id = call["id"]
    account = quote(settings.twilio_account_sid, safe="")
    endpoint = f"{settings.twilio_base_url.rstrip('/')}/2010-04-01/Accounts/{account}/Calls.json"
    data = {"To": target, "From": settings.twilio_from_number, "Url": callback_url("twiml", call_id)}
    if settings.voice_send_status_callback:
        data.update({
            "Method": "POST", "StatusCallback": callback_url("status", call_id), "StatusCallbackMethod": "POST",
            "StatusCallbackEvent": ["initiated", "ringing", "answered", "completed"],
        })
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.post(endpoint, data=data,
                                         auth=(settings.twilio_account_sid, settings.twilio_auth_token))
            response.raise_for_status()
            sid = response.json()["sid"]
            if not isinstance(sid, str) or not _TWILIO_SID.fullmatch(sid):
                raise ValueError("Invalid call SID")
    except httpx.HTTPStatusError as exc:
        code = _log_twilio_failure(exc.response, target)
        record_status(call_id, "failed")
        suffix = f" (Twilio code {code})" if code is not None else ""
        raise HTTPException(502, "Twilio could not start the call" + suffix) from None
    except (httpx.HTTPError, TypeError, ValueError, KeyError):
        record_status(call_id, "failed")
        raise HTTPException(502, "Twilio could not start the call") from None

    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        call = _call(conn, call_id)
        _bind_sid(conn, call, sid)
        return _call(conn, call_id)


def _log_twilio_failure(response, target):
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}

    code = body.get("code")
    if not (isinstance(code, (int, str)) and re.fullmatch(r"[0-9]{1,6}", str(code))):
        code = None
    message = body.get("message")
    if not isinstance(message, str):
        message = ""
    for value in (settings.twilio_auth_token, target, settings.twilio_from_number):
        if value:
            message = message.replace(value, "[REDACTED]").replace(quote(value, safe=""), "[REDACTED]")
    message = _LOG_PHONE.sub("[PHONE]", message)
    message = " ".join("".join(char if char.isprintable() else " " for char in message).split())[:300]
    logger.warning("Twilio call create failed: status=%s twilio_code=%s message=%s",
                   response.status_code, code, message or "unavailable")
    return code


def _bind_sid(conn, call, sid):
    if not sid:
        return
    if not _TWILIO_SID.fullmatch(sid) or call["provider"] != "twilio":
        raise HTTPException(422, "Invalid call SID")
    if call["provider_call_sid"] and call["provider_call_sid"] != sid:
        raise HTTPException(409, "Call SID does not match")
    if not call["provider_call_sid"]:
        conn.execute("UPDATE voice_calls SET provider_call_sid=? WHERE id=?", (sid, call["id"]))


def record_status(call_id, status, duration=None, sid=None):
    status = {"initiated": "queued", "answered": "in-progress", "canceled": "failed"}.get(status, status)
    if status not in _TERMINAL and status not in _PROGRESS:
        raise HTTPException(422, "Invalid call status")
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        call = _call(conn, call_id)
        _bind_sid(conn, call, sid)
        current = call["status"]
        if current in _TERMINAL and status != current:
            return _call(conn, call_id)
        if status in _PROGRESS and _PROGRESS[status] < _PROGRESS.get(current, 0):
            return _call(conn, call_id)
        seconds = call["duration_seconds"] if duration is None else duration
        cost = round(seconds * settings.voice_cost_per_minute_inr / 60, 4)
        if (status, seconds) != (current, call["duration_seconds"]):
            conn.execute(
                """UPDATE voice_calls SET status=?, duration_seconds=?, estimated_cost_inr=?,
                   updated_at=CURRENT_TIMESTAMP WHERE id=?""", (status, seconds, cost, call_id),
            )
            _event(conn, call, f"voice_call_{status.replace('-', '_')}", duration_seconds=seconds)
        return _call(conn, call_id)


def _say(root, call, key, **fields):
    language = call["language"]
    voice = settings.voice_tts_hi if language == "hi-IN" else settings.voice_tts_en
    ET.SubElement(root, "Say", voice=voice, language=language).text = _COPY[language][key].format(**fields)


def _spoken_day(call):
    scheduled = date.fromisoformat(call["scheduled_date"])
    today = datetime.now(_IST).date()
    copy = _COPY[call["language"]]
    if scheduled == today:
        return copy["today"]
    if scheduled == today + timedelta(days=1):
        return copy["tomorrow"].lower()
    return copy["weekdays"][scheduled.weekday()]


def _response():
    root = ET.Element("Response")
    ET.SubElement(root, "Pause", length="1")
    return root


def _xml(root):
    ET.SubElement(root, "Hangup")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def menu_twiml(call):
    with get_connection() as conn:
        shipment = _shipment(conn, call["awb"])
    if not _eligible(shipment) or call["status"] in _TERMINAL:
        return closing_twiml(call, "unavailable")
    brand = mask_text(shipment["brand"], shipment["customer_phone"], shipment["address_line1"])[0]
    last_four = call["awb"][-4:]
    reference = (_COPY[call["language"]]["reference"].format(last_four=last_four)
                 if len(last_four) == 4 and last_four.isdecimal() else "")
    root = _response()
    gather = ET.SubElement(root, "Gather", input="dtmf speech", numDigits="1", timeout="6",
                           language="en-IN", hints="reschedule, kal, tomorrow, cancel, return, agent",
                           action=callback_url("gather", call["id"]), method="POST")
    _say(gather, call, "menu", brand=brand, reference=reference, day=_spoken_day(call))
    _say(root, call, "no_input")
    return _xml(root)


def closing_twiml(call, result):
    root = _response()
    _say(root, call, result, day=_spoken_day(call))
    return _xml(root)


def _apply_action(conn, call, shipment):
    action = call["mapped_action"]
    awb = call["awb"]
    cid = shipment["conversation_id"]
    if action == "agent":
        if cid is None:
            # An unanswered shipment may have no chat. Give the desk a thread without sending an opener.
            cid = uuid4().hex
            language = shipment["preferred_language"]
            if language not in {"en", "hi", "hinglish", "ta"}:
                language = "hi" if call["language"] == "hi-IN" else "en"
            conn.execute("INSERT INTO conversations (id, awb, language) VALUES (?, ?, ?)", (cid, awb, language))
        conn.execute(
            "UPDATE shipments SET status='escalated', human_takeover=1, updated_at=CURRENT_TIMESTAMP WHERE awb=?",
            (awb,),
        )
        conn.execute("UPDATE conversations SET escalated_to_ops=1, updated_at=CURRENT_TIMESTAMP WHERE id=?", (cid,))
        record_event(conn, awb, cid, "human_takeover_toggled",
                     metadata={"enabled": True, "source": "voice_ivr", "call_id": call["id"]})
    else:
        conn.execute("UPDATE shipments SET status=?, updated_at=CURRENT_TIMESTAMP WHERE awb=?",
                     (_RESOLUTION_STATUS[action], awb))
        payload = ({"date": call["scheduled_date"], "slot": "morning"} if action == "reattempt"
                   else {"reason": "customer_refused"})
        conn.execute(
            """UPDATE conversations SET state='closed', resolved_at=CURRENT_TIMESTAMP, pending_action_json=NULL,
               outcome_action=?, outcome_payload_json=?, escalated_to_ops=0, updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (action, json.dumps(payload), cid),
        )
    conn.execute("UPDATE voice_calls SET action_state='applied', updated_at=CURRENT_TIMESTAMP WHERE id=?", (call["id"],))
    summary = "Customer requested human agent via Voice IVR" if action == "agent" else None
    _event(conn, call, f"voice_{action}", chat=True, action=action, summary=summary, conversation_id=cid)


async def gather_input(call_id, digits=None, speech=None, sid=None):
    word = (speech or "").strip().casefold().strip(" .!,?।")
    action = _DIGITS.get(digits or "") if digits else _SPEECH.get(word)
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        call = _call(conn, call_id)
        _bind_sid(conn, call, sid)
        shipment = _shipment(conn, call["awb"])
        if call["action_state"] == "applied":
            return closing_twiml(call, call["mapped_action"])
        if call["action_state"] == "processing":
            return closing_twiml(call, "processing")
        if not _eligible(shipment) or call["status"] in (_TERMINAL - {"completed"}) or call["action_state"]:
            return closing_twiml(call, "unavailable")
        if action is None:
            return closing_twiml(call, "no_input")

        key = f"voice-{call['awb']}-{call_id}-{action}" if action != "agent" else None
        conn.execute(
            """UPDATE voice_calls SET dtmf_or_speech=?, mapped_action=?, tms_idempotency_key=?,
               action_state='processing', updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (digits or word, action, key, call_id),
        )
        call = _call(conn, call_id)
        if action == "agent":
            _apply_action(conn, call, shipment)
            return closing_twiml(call, action)

    succeeded = False
    try:
        async with TMSClient(db_path=settings.database_path, conversation_id=shipment["conversation_id"]) as tms:
            if action == "reattempt":
                await tms.schedule_reattempt(call["awb"], call["scheduled_date"], "morning", note="10:00-14:00 IST",
                                             idempotency_key=key)
            else:
                await tms.confirm_rto(call["awb"], reason="customer_refused", idempotency_key=key)
        succeeded = True
    except (httpx.HTTPError, ValueError):
        pass

    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        shipment = _shipment(conn, call["awb"])
        if succeeded and _eligible(shipment):
            _apply_action(conn, call, shipment)
            return closing_twiml(call, action)
        conn.execute(
            "UPDATE voice_calls SET action_state='failed', updated_at=CURRENT_TIMESTAMP WHERE id=?", (call_id,),
        )
        _event(conn, call, "voice_action_failed")
    return closing_twiml(call, "unavailable")

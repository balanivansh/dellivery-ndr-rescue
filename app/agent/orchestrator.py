import json
import re
import unicodedata
from uuid import uuid4

import httpx
import yaml

from app.agent.llm_client import LLMClient, LLMUnavailable
from app.agent.validators import (
    brand_policy, normalize_slot, today_ist, valid_dates, validate_address, validate_reattempt_date,
)
from app.db.database import get_connection
from app.db.timeline import record_event
from app.safety.guards import contains_forbidden_promise, is_stop_opt_out
from app.safety.pii_masker import mask_text, unmask_for_customer_or_tms
from config.settings import PROJECT_ROOT

_PROMPTS = PROJECT_ROOT / "prompts"
_SYSTEM = (_PROMPTS / "system_agent.txt").read_text(encoding="utf-8")


def _load(name):
    return yaml.safe_load((_PROMPTS / f"{name}.yaml").read_text(encoding="utf-8"))


_OPENERS = _load("openers")
_WORKFLOW = _load("workflow")
_CONFIRM_FAST_PATH = frozenset(_WORKFLOW["confirm_fast_path"])
_COPY = {**_WORKFLOW, **_load("safety_responses"), **_load("reminders")}
_WRITES = {"reattempt", "address_update", "prepaid", "rto"}
_DENY = re.compile(r"never ordered|did(?:n't| not) order|order nahi kiya|ऑर्डर नहीं किया|ஆர்டர் செய்யவில்லை", re.I)


def _load_turn(conn, cid):
    row = conn.execute(
        """SELECT s.*, c.id, c.language, c.state, c.pending_action_json, c.tms_api_key_override,
                  c.reminder_sent, c.escalated_to_ops FROM conversations c
           JOIN shipments s ON s.awb=c.awb WHERE c.id=?""", (cid,)
    ).fetchone()
    if not row:
        raise ValueError("Unknown conversation")
    return dict(row)


def _event(conn, row, kind, metadata=None):
    record_event(conn, row["awb"], row.get("id"), kind, metadata=metadata)


def _mask(row, text):
    return mask_text(text, row["customer_phone"], row["address_line1"])


def _message(conn, row, sender, text, masked, result=None, *, metadata=None):
    message_id = conn.execute(
        """INSERT INTO messages(conversation_id,sender,text_display,text_masked,language,
           model_used,input_tokens,output_tokens) VALUES(?,?,?,?,?,?,?,?)""",
        (row["id"], sender, text, masked, row["language"], result.model_used if result else None,
         result.input_tokens if result else 0, result.output_tokens if result else 0),
    ).lastrowid
    events = {"customer": "customer_message", "agent": "agent_reply", "human_agent": "human_agent_reply"}
    _event(conn, row, events[sender], {"message_id": message_id, **(metadata or {})})
    return message_id


def _item(row):
    items = json.loads(row["items_json"] or "[]")
    if not isinstance(items, list) or not items:
        return ""
    item = items[0]
    return str(item.get("name", "")) if isinstance(item, dict) else str(item)


def _language(policy, preferred):
    allowed = [lang for lang in policy["allowed_languages"] if lang in _COPY["redirect"]]
    if not allowed:
        raise ValueError("No supported language enabled")
    return preferred if preferred in allowed else "en" if "en" in allowed else allowed[0]


def start_conversation(db_path, awb, tms_api_key_override=None, *, reuse_existing=False):
    with get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        shipment = conn.execute("SELECT * FROM shipments WHERE awb=?", (awb,)).fetchone()
        if not shipment:
            raise ValueError("Unknown shipment")
        row = dict(shipment)
        if row["opted_out"]:
            _event(conn, row, "outreach_blocked")
            return {"messages": [], "status": "opted_out"}
        if reuse_existing:
            existing = conn.execute(
                """SELECT id FROM conversations WHERE awb=? AND tms_api_key_override IS NULL
                   ORDER BY rowid DESC LIMIT 1""", (awb,),
            ).fetchone()
            if existing:
                return {"conversation_id": existing["id"], "messages": []}
            if row["human_takeover"]:
                return {"messages": [], "status": "human_takeover"}
        policy = brand_policy(conn, row["brand"])
        lang = _language(policy, row["preferred_language"])
        cid = uuid4().hex
        row.update(id=cid, language=lang)
        text = _OPENERS[row["reason_code"]][lang].format(
            brand=row["brand"], item=_item(row), cod_amount=row["cod_amount"], awb=awb
        )
        conn.execute(
            "INSERT INTO conversations(id,awb,language,tms_api_key_override) VALUES(?,?,?,?)",
            (cid, awb, lang, tms_api_key_override),
        )
        _event(conn, row, "conversation_started")
        _message(conn, row, "agent", text, _mask(row, text)[0])
        return {"conversation_id": cid, "messages": [{"text": text}]}


def _blocked(row):
    if row["opted_out"]:
        return "opted_out"
    if row["human_takeover"] or row["escalated_to_ops"]:
        return "human_takeover"
    if row["state"] == "closed":
        return "closed"


def _turn_status(conn, cid, message_id):
    blocked = _blocked(_load_turn(conn, cid))
    if blocked:
        return blocked
    latest = conn.execute(
        "SELECT MAX(id) FROM messages WHERE conversation_id=?", (cid,)
    ).fetchone()[0]
    if latest != message_id:
        return "superseded"


def _finish(conn, row, action, reply, *, result=None, pending=None, outcome=None, masked=None):
    closed = outcome is not None
    if masked is None:
        masked = _mask(row, reply)[0]
    _message(conn, row, "agent", reply, masked, result)
    conn.execute(
        """UPDATE conversations SET state=?, language=?, pending_action_json=?,
           outcome_action=?, outcome_payload_json=?, updated_at=CURRENT_TIMESTAMP,
           resolved_at=CASE WHEN ? THEN CURRENT_TIMESTAMP END,
           total_input_tokens=total_input_tokens+?, total_output_tokens=total_output_tokens+?,
           estimated_cost_inr=estimated_cost_inr+? WHERE id=?""",
        ("closed" if closed else "open", row["language"], json.dumps(pending) if pending else None,
         action if closed else None, json.dumps(outcome) if closed else None, closed,
         result.input_tokens if result else 0, result.output_tokens if result else 0,
         result.estimated_cost_inr if result else 0, row["id"]),
    )
    _event(conn, row, action)
    return {"messages": [{"text": reply}], "action": action, "payload": outcome or {},
            "status": "closed" if closed else "open"}


def _context(conn, row, policy, today, pending):
    history = conn.execute(
        """SELECT sender,text_masked FROM messages WHERE conversation_id=?
           ORDER BY id DESC LIMIT 8""", (row["id"],)
    ).fetchall()
    context = {
        **policy, "language": row["language"], "brand": row["brand"], "city": row["city"],
        "item": _item(row), "cod_amount": row["cod_amount"], "reason_code": row["reason_code"],
        "today_ist": today.isoformat(), "valid_dates": valid_dates(today),
        "pending": pending and {
            "action": pending["action"], "confirm": pending["confirm"], "probe": pending.get("probe", False),
            "payload": {key: _mask(row, value)[0] for key, value in pending.get("payload", {}).items()
                        if isinstance(value, str)},
        },
        "turns": [{"sender": msg["sender"], "text": msg["text_masked"]} for msg in reversed(history)],
    }
    for key in ("brand", "city", "item", "tone"):
        context[key] = _mask(row, context[key] or "")[0]
    return context


def _restore(conn, row, pending):
    if not pending or "source_id" not in pending:
        return {}
    original = conn.execute(
        "SELECT text_display FROM messages WHERE id=? AND conversation_id=? AND sender='customer'",
        (pending["source_id"], row["id"]),
    ).fetchone()
    return _mask(row, original[0])[1] if original else {}


async def _execute(client, row, action, payload, auth):
    awb = row["awb"]
    if action == "reattempt":
        await client.schedule_reattempt(awb, **payload, **auth)
    elif action == "address_update":
        await client.update_address(awb, **payload, **auth)
    elif action == "prepaid":
        await client.switch_to_prepaid(awb, **auth)
    else:
        await client.confirm_rto(awb, **payload, **auth)


def _address_parts(fields, previous, vault, message_id, masked):
    parts = dict(previous.get("payload", {}))
    source = previous.get("source_id")
    if vault:
        token = fields.get("line1")
        if not isinstance(token, str) or token not in vault:
            token = next(iter(vault))
        parts["line1"] = token
        source = message_id
    for key in ("landmark", "pincode"):
        value = str(fields.get(key) or "").strip()
        if value and value.casefold() in masked.casefold() and "[" not in value:
            parts[key] = value
    return parts, source


async def process_customer_message(db_path, conversation_id, text, tms_client=None,
                                   llm_client=None, now_ist=None):
    today = today_ist(now_ist)
    stop = is_stop_opt_out(text)
    with get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _load_turn(conn, conversation_id)
        blocked = _blocked(row)
        if blocked in {"opted_out", "closed"} and not (stop and blocked == "closed"):
            return {"status": blocked, "messages": []}
        policy = brand_policy(conn, row["brand"])
        preferred = row["language"]
        if re.search(r"[\u0900-\u097f]", text):
            preferred = "hi"
        elif re.search(r"[\u0b80-\u0bff]", text):
            preferred = "ta"
        elif re.search(r"\b(?:mujhe|chahiye|nahi|kal|parso|subah|shaam|haan)\b", text, re.I):
            preferred = "hinglish"
        lang = row["language"] = _language(policy, preferred)
        auth = {"api_key": row["tms_api_key_override"]} if row["tms_api_key_override"] is not None else {}
        masked, vault = _mask(row, text)
        mid = _message(conn, row, "customer", text, masked)
        if blocked == "human_takeover" and not stop:
            return {"messages": [], "status": blocked}
        if stop:
            conn.execute("UPDATE shipments SET opted_out=1, status='opted_out', updated_at=CURRENT_TIMESTAMP WHERE awb=?", (row["awb"],))
            response = _finish(conn, row, "opt_out", _COPY["opt_out"][lang], outcome={})
        else:
            pending = json.loads(row["pending_action_json"] or "null")
            previous_vault = _restore(conn, row, pending)
            normalized = unicodedata.normalize("NFKC", text).strip().casefold()
            fast_confirm = bool(pending and pending["confirm"] and normalized in _CONFIRM_FAST_PATH)
            if not fast_confirm:
                context = _context(conn, row, policy, today, pending)
            probed = conn.execute(
                "SELECT 1 FROM timeline_events WHERE conversation_id=? AND event_type='rto_probe'",
                (conversation_id,),
            ).fetchone()

    if stop:
        if tms_client:
            try:
                await tms_client.record_opt_out(row["awb"], **auth)
            except httpx.HTTPError:
                with get_connection(db_path) as conn:
                    _event(conn, row, "opt_out_sync_failed")
        return response

    result = None
    if not fast_confirm:
        try:
            if llm_client is None:
                async with LLMClient() as client:
                    result = await client.generate(_SYSTEM, context)
            else:
                result = await llm_client.generate(_SYSTEM, context)
        except LLMUnavailable:
            pass

    def log(kind, **metadata):
        with get_connection(db_path) as conn:
            _event(conn, row, kind, metadata)

    def save(action, template=None, *, outcome=None, keep=None, display_vault=None,
             shipment_status=None, **kwargs):
        reply = _COPY[template or action][lang].format(**kwargs)
        with get_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            status = _turn_status(conn, conversation_id, mid)
            if status:
                return {"messages": [], "status": status}
            if shipment_status:
                conn.execute(
                    """UPDATE shipments SET status=?, updated_at=CURRENT_TIMESTAMP
                       WHERE awb=? AND opted_out=0""", (shipment_status, row["awb"]),
                )
            return _finish(conn, row, action, unmask_for_customer_or_tms(reply, display_vault or {}),
                           result=result, pending=keep, outcome=outcome, masked=_mask(row, reply)[0])

    if fast_confirm:
        if pending.get("probe"):
            return save("redirect")
        action, fields, confirmed = pending["action"], {}, True
    else:
        if result is None:
            return save("unavailable", keep=pending)
        data = result.data
        action, fields = data["action"], data["payload"]
        if contains_forbidden_promise(data["reply"]) or action == "no_promise":
            return save("no_promise")
        if action == "close_politely":
            return save(action, outcome={})
        if _DENY.search(masked):
            action = "rto"
        confirmed = bool(
            pending and pending["confirm"] and data["action"] == action == pending["action"]
            and data.get("confirm_pending") is True and not fields and "?" not in normalized
        )
    if action not in policy["allowed_actions"] or action not in _WRITES:
        return save("redirect")

    previous = pending if pending and pending["action"] == action else {}
    if previous.get("confirm") and not confirmed and not fields:
        return save("redirect")
    parts = dict(previous.get("payload", {}))
    source = previous.get("source_id")
    display_vault = previous_vault
    template = action
    if action == "reattempt":
        if not confirmed:
            if fields.get("date") is not None or fields.get("day_offset") is not None:
                parts.pop("date", None)
                parts.pop("day_offset", None)
                parts.update(date=fields.get("date"), day_offset=fields.get("day_offset"))
            if fields.get("slot"):
                parts["slot"] = normalize_slot(fields["slot"])
        check = validate_reattempt_date(parts.get("date"), parts.get("day_offset"), now_ist)
        slot = parts.get("slot")
        parts = {"slot": slot}
        if check["valid"]:
            parts["date"] = check["date"]
        if not check["valid"] or not slot:
            log("validation_failed", action=action, reason=check.get("error", "invalid_slot"))
            return save(action, "dates", dates=", ".join(check.get("suggestions", valid_dates(today))),
                        keep={"action": action, "payload": parts, "confirm": False})
    elif action == "address_update":
        if not confirmed:
            parts, source = _address_parts(fields, previous, vault, mid, masked)
            if vault:
                display_vault = vault
        line = display_vault.get(parts.get("line1"), "")
        draft = {"action": action, "source_id": source, "payload": parts, "confirm": False}
        if not all((line, parts.get("landmark"), parts.get("pincode"))) or not re.search(r"\d", line):
            log("validation_failed", action=action, reason="incomplete_address")
            return save(action, "incomplete_address", keep=draft)
        try:
            check = await validate_address(line, parts["landmark"], parts["pincode"], tms_client, **auth)
        except httpx.HTTPError:
            log("pincode_checked", result="unavailable")
            log("validation_failed", action=action, reason="unavailable")
            return save("unavailable", keep=previous)
        if tms_client is not None and re.fullmatch(r"[1-9]\d{5}", parts["pincode"]):
            log("pincode_checked", serviceable=check["valid"])
        if not check["valid"]:
            log("validation_failed", action=action, reason=check["error"])
            parts.pop("pincode", None)
            return save(check["error"], keep=draft)
    elif action == "rto":
        parts = {"reason": "customer_refused"}
        if not probed and (row["reason_code"] == "CUSTOMER_REFUSED" or _DENY.search(masked)):
            template = "rto"
        else:
            template = "return_confirm"

    if not confirmed:
        draft = {"action": action, "payload": parts, "confirm": True}
        if template == "rto":
            draft["probe"] = True
        if source:
            draft["source_id"] = source
        display = dict(parts)
        if action == "reattempt":
            display["slot"] = _COPY["slots"][parts["slot"]][lang]
        return save("rto_probe" if template == "rto" else action, template,
                    keep=draft, display_vault=display_vault, **display)

    if action == "address_update":
        parts.update(line1=line, city=row["city"] or "")
    with get_connection(db_path) as conn:
        status = _turn_status(conn, conversation_id, mid)
        if status:
            return {"messages": [], "status": status}
    if tms_client:
        try:
            await _execute(tms_client, row, action, parts, auth)
        except (httpx.HTTPError, ValueError):
            return save("unavailable", keep=pending)
    statuses = {"reattempt": "rescued_reattempt", "address_update": "rescued_address",
                "prepaid": "rescued_prepaid", "rto": "rto_confirmed"}
    return save(action, "accepted", outcome=parts,
                shipment_status=statuses[action] if tms_client is not None else None)


def handle_no_reply(db_path, conversation_id):
    with get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _load_turn(conn, conversation_id)
        if _blocked(row):
            return {"messages": [], "status": _blocked(row)}
        if row["reminder_sent"]:
            conn.execute("""UPDATE conversations SET escalated_to_ops=1, outcome_action='no_reply',
                         updated_at=CURRENT_TIMESTAMP WHERE id=?""", (conversation_id,))
            _event(conn, row, "escalated_to_ops")
            return {"messages": [], "status": "escalated_to_ops", "action": "no_reply"}
        reply = _COPY["no_reply"][row["language"]]
        _message(conn, row, "agent", reply, _mask(row, reply)[0])
        conn.execute("UPDATE conversations SET reminder_sent=1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                     (conversation_id,))
        _event(conn, row, "reminder_sent")
        return {"messages": [{"text": reply}]}

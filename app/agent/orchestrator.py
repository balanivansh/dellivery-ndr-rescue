import json
import re
import unicodedata
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import yaml

from app.agent.llm_client import LLMClient, LLMUnavailable, pending_confirmation_decision
from app.agent.validators import (
    brand_policy, current_ist, normalize_slot, valid_dates, valid_slots, validate_address,
    validate_reattempt_date,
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
_COPY = {**_WORKFLOW, **_load("safety_responses"), **_load("reminders")}
_WRITES = {"reattempt", "address_update", "prepaid", "rto"}
_EARLIEST = re.compile(
    r"\b(?:asap|earliest|urgent(?:ly)?|fast(?:er|est)?|quick(?:ly|est)?|jaldi|jald)\b"
    r"|as soon as possible|जल्दी|जल्द|तुरंत|விரைவாக|சீக்கிரம்", re.I
)


def _load_turn(conn, cid):
    row = conn.execute(
        """SELECT s.*, c.id, c.language, c.state, c.pending_action_json, c.tms_api_key_override,
                  c.reminder_sent, c.escalated_to_ops FROM conversations c
           JOIN shipments s ON s.awb=c.awb WHERE c.id=?""", (cid,)
    ).fetchone()
    if not row:
        raise ValueError("Unknown conversation")
    return dict(row)


def _event(conn, row, kind, metadata=None, *, idempotency_key=None):
    record_event(conn, row["awb"], row.get("id"), kind, metadata=metadata,
                 idempotency_key=idempotency_key)


def _mask(row, text):
    return mask_text(text, row["customer_phone"], row["address_line1"])


def _message(conn, row, sender, text, masked, result=None, *, metadata=None, idempotency_key=None):
    message_id = conn.execute(
        """INSERT INTO messages(conversation_id,sender,text_display,text_masked,language,
           model_used,input_tokens,output_tokens) VALUES(?,?,?,?,?,?,?,?)""",
        (row["id"], sender, text, masked, row["language"], result.model_used if result else None,
         result.input_tokens if result else 0, result.output_tokens if result else 0),
    ).lastrowid
    events = {"customer": "customer_message", "agent": "agent_reply", "human_agent": "human_agent_reply"}
    _event(conn, row, events[sender], {"message_id": message_id, **(metadata or {})},
           idempotency_key=idempotency_key)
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


def _script_language(text):
    letters = "".join(char for char in text if char.isalpha())
    if re.search(r"[\u0900-\u097f]", letters):
        return "hi"
    if re.search(r"[\u0b80-\u0bff]", letters):
        return "ta"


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


def _context(conn, row, policy, now, pending, *, rto_checked):
    history = conn.execute(
        """SELECT sender,text_masked FROM messages WHERE conversation_id=?
           AND id > COALESCE((
               SELECT json_extract(metadata_json, '$.after_message_id') FROM timeline_events
               WHERE conversation_id=? AND event_type='conversation_reopened' ORDER BY id DESC LIMIT 1
           ), 0)
           ORDER BY id DESC LIMIT 8""", (row["id"], row["id"])
    ).fetchall()
    context = {
        "tone": policy["tone"], "allowed_actions": policy["allowed_actions"],
        "language": row["language"], "brand": row["brand"], "city": row["city"],
        "item": _item(row), "cod_amount": row["cod_amount"], "reason_code": row["reason_code"],
        "today_ist": now.date().isoformat(), "valid_dates": valid_dates(now.date(), now),
        "today_slots": valid_slots(now.date().isoformat(), now),
        "rto_checked": rto_checked,
        "pending": pending and {
            "action": pending["action"], "confirm": pending["confirm"], "probe": pending.get("probe", False),
            "payload": {key: mask_text(value, row["customer_phone"], row["address_line1"],
                                       detect_addresses=False)[0]
                        for key, value in pending.get("payload", {}).items()
                        if isinstance(value, str)},
        },
        "turns": [{"sender": msg["sender"], "text": msg["text_masked"]}
                  for msg in reversed(history)],
    }
    for key in ("brand", "city", "item", "reason_code", "tone"):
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
        return await client.switch_to_prepaid(awb, **auth)
    else:
        await client.confirm_rto(awb, **payload, **auth)


def _payment_link(response):
    if not isinstance(response, dict):
        return None
    for data in (response, response.get("data")):
        if not isinstance(data, dict):
            continue
        for key in ("payment_link", "url"):
            link = data.get(key)
            if not isinstance(link, str):
                continue
            link = link.strip()
            if any(char.isspace() for char in link):
                continue
            try:
                parsed = urlsplit(link)
                if parsed.scheme in {"https", "http"} and parsed.hostname:
                    return link
            except ValueError:
                continue
    return None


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


def _same_pending_payload(pending, fields, now, vault, previous_vault):
    # These writes have fixed parameters. An echoed reason cannot change the return.
    if pending["action"] == "prepaid":
        return fields.get("mode") in (None, "prepaid")
    if pending["action"] == "rto":
        return True
    saved = pending["payload"]
    fields = dict(fields)
    if pending["action"] == "reattempt":
        if "date" in fields or "day_offset" in fields:
            date = validate_reattempt_date(fields.pop("date", None), fields.pop("day_offset", None), now)
            fields["date"] = date.get("date")
        if "slot" in fields:
            fields["slot"] = normalize_slot(fields["slot"])
    elif pending["action"] == "address_update" and vault:
        token = fields.get("line1", saved.get("line1"))
        if not isinstance(token, str) or vault.get(token) != previous_vault.get(saved.get("line1")):
            return False
    return all(key in saved and saved[key] == value for key, value in fields.items())


async def process_customer_message(db_path, conversation_id, text, tms_client=None,
                                   llm_client=None, now_ist=None, *, client_message_id=None):
    now = current_ist(now_ist)
    normalized = unicodedata.normalize("NFKC", text).strip().casefold()
    script_language = _script_language(normalized)
    stop = is_stop_opt_out(text)
    with get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _load_turn(conn, conversation_id)
        if client_message_id and conn.execute(
            """SELECT 1 FROM timeline_events WHERE conversation_id=?
               AND event_type='customer_message' AND idempotency_key=?""",
            (conversation_id, client_message_id),
        ).fetchone():
            return {"status": "duplicate", "messages": []}
        blocked = _blocked(row)
        if blocked in {"opted_out", "closed"} and not (stop and blocked == "closed"):
            return {"status": blocked, "messages": []}
        policy = brand_policy(conn, row["brand"])
        lang = row["language"] = script_language or row["language"] or "en"
        conn.execute(
            "UPDATE conversations SET language=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (lang, conversation_id),
        )
        auth = {"api_key": row["tms_api_key_override"]} if row["tms_api_key_override"] is not None else {}
        masked, vault = _mask(row, text)
        mid = _message(conn, row, "customer", text, masked, idempotency_key=client_message_id)
        if blocked == "human_takeover" and not stop:
            return {"messages": [], "status": blocked}
        if stop:
            conn.execute("UPDATE shipments SET opted_out=1, status='opted_out', updated_at=CURRENT_TIMESTAMP WHERE awb=?", (row["awb"],))
            response = _finish(conn, row, "opt_out", _COPY["opt_out"][lang], outcome={})
        else:
            pending = json.loads(row["pending_action_json"] or "null")
            previous_vault = _restore(conn, row, pending)
            probed = conn.execute(
                "SELECT 1 FROM timeline_events WHERE conversation_id=? AND event_type='rto_probe'",
                (conversation_id,),
            ).fetchone() is not None
            context = _context(conn, row, policy, now, pending, rto_checked=probed)

    if stop:
        if tms_client:
            try:
                await tms_client.record_opt_out(row["awb"], **auth)
            except httpx.HTTPError:
                with get_connection(db_path) as conn:
                    _event(conn, row, "opt_out_sync_failed")
        return response

    try:
        if llm_client is None:
            async with LLMClient(db_path=db_path, conversation_id=conversation_id) as client:
                result = await client.generate(_SYSTEM, context)
        elif isinstance(llm_client, LLMClient):
            result = await llm_client.generate(_SYSTEM, context, db_path=db_path,
                                               conversation_id=conversation_id)
        else:
            result = await llm_client.generate(_SYSTEM, context)
    except LLMUnavailable:
        result = None
    model_language = result.data.get("language") if result else None
    if (not script_language and any(char.isalpha() for char in normalized)
            and isinstance(model_language, str) and model_language in _COPY["redirect"]):
        lang = row["language"] = model_language

    def log(kind, **metadata):
        with get_connection(db_path) as conn:
            _event(conn, row, kind, metadata)

    def save(action, template=None, *, outcome=None, keep=None, display_vault=None,
             shipment_status=None, delivered_address=None, confirmation_address=None, **kwargs):
        reply = _COPY[template or action][lang].format(**kwargs)
        display = unmask_for_customer_or_tms(reply, display_vault or {})
        masked_reply = (
            mask_text(display, row["customer_phone"], confirmation_address, detect_addresses=False)[0]
            if confirmation_address else _mask(row, reply)[0]
        )
        with get_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if delivered_address:
                conn.execute(
                    """UPDATE shipments SET address_line1=?, pincode=?, updated_at=CURRENT_TIMESTAMP
                       WHERE awb=?""", (*delivered_address, row["awb"]),
                )
            status = _turn_status(conn, conversation_id, mid)
            if status:
                return {"messages": [], "status": status}
            if shipment_status:
                conn.execute(
                    """UPDATE shipments SET status=?, updated_at=CURRENT_TIMESTAMP
                       WHERE awb=? AND opted_out=0""", (shipment_status, row["awb"]),
                )
            conn.execute("UPDATE messages SET language=? WHERE id=?", (lang, mid))
            return _finish(conn, row, action, display, result=result, pending=keep, outcome=outcome,
                           masked=masked_reply)

    if result is None:
        return save("unavailable", keep=pending)
    data = result.data
    action = data["action"]
    fields = {key: value for key, value in data["payload"].items() if key != "pending_decision"}
    if contains_forbidden_promise(data["reply"]) or action == "no_promise":
        return save("no_promise", keep=pending)
    if action == "close_politely":
        return save(action, outcome={})
    decision = pending_confirmation_decision(data)
    awaiting_confirmation = pending and pending["confirm"]
    if awaiting_confirmation and decision == "reject":
        return save("pending_rejected")
    same_action = awaiting_confirmation and action == pending["action"]
    unchanged = same_action and _same_pending_payload(pending, fields, now, vault, previous_vault)
    can_confirm_return = pending is None and action == "rto" and (probed or row["reason_code"] == "CUSTOMER_REFUSED")
    confirmed = decision == "confirm" and (unchanged or can_confirm_return)
    earliest_requested = action == "reattempt" and not confirmed and _EARLIEST.search(normalized)
    reask = unchanged and decision != "modify" and not confirmed and not earliest_requested
    if awaiting_confirmation and action == "redirect":
        return save("redirect", keep=pending)
    if action not in policy["allowed_actions"] or action not in _WRITES:
        partial_reattempt = pending and pending["action"] == "reattempt" and not pending["confirm"]
        return save("redirect", keep=pending if partial_reattempt else None)

    previous = pending if pending and pending["action"] == action else {}
    if previous.get("confirm") and not confirmed and not fields and not earliest_requested and not reask:
        return save("redirect")
    parts = dict(previous.get("payload", {}))
    source = previous.get("source_id")
    display_vault = previous_vault
    template = action
    if action == "reattempt":
        validation_now = current_ist(now_ist)
        if earliest_requested:
            earliest_date = valid_dates(validation_now.date(), validation_now)[0]
            parts = {"date": earliest_date, "slot": valid_slots(earliest_date, validation_now)[0]}
            template = "earliest_reattempt"
        elif not confirmed and not reask:
            if fields.get("date") is not None or fields.get("day_offset") is not None:
                parts.pop("date", None)
                parts.pop("day_offset", None)
                parts.update(date=fields.get("date"), day_offset=fields.get("day_offset"))
            if fields.get("slot"):
                parts["slot"] = normalize_slot(fields["slot"])
        check = validate_reattempt_date(parts.get("date"), parts.get("day_offset"), validation_now)
        slot = parts.get("slot")
        draft = {"action": action, "payload": {}, "confirm": False}
        if not check["valid"]:
            log("validation_failed", action=action, reason=check["error"])
            dates = ", ".join(check["suggestions"])
            if slot:
                draft["payload"]["slot"] = slot
                return save(action, "date_required", dates=dates, slot=_COPY["slots"][slot][lang], keep=draft)
            return save(action, "dates", dates=dates, keep=draft)
        date = check["date"]
        slots = valid_slots(date, validation_now)
        if slot not in slots:
            if slot:
                log("validation_failed", action=action, reason="expired_slot")
            draft["payload"]["date"] = date
            return save(action, "slot_required", date=date, keep=draft,
                        slots=" / ".join(_COPY["slots"][value][lang] for value in slots))
        parts = {"date": date, "slot": slot}
    elif action == "address_update":
        if not confirmed and not reask:
            parts, source = _address_parts(fields, previous, vault, mid, masked)
            if vault:
                display_vault = vault
        token = parts.get("line1")
        line = unmask_for_customer_or_tms(token, display_vault) if token in display_vault else ""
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
        template = "rto" if not probed and decision is None and not reask else "return_confirm"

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
                    keep=pending if reask else draft, display_vault=display_vault,
                    confirmation_address=line if action == "address_update" else None, **display)

    if action == "address_update":
        parts.update(line1=line, city=row["city"] or "")
    with get_connection(db_path) as conn:
        status = _turn_status(conn, conversation_id, mid)
        if status:
            return {"messages": [], "status": status}
    template, reply_fields = "accepted", {}
    if tms_client:
        try:
            tms_result = await _execute(tms_client, row, action, parts, auth)
        except (httpx.HTTPError, ValueError):
            return save("unavailable", keep=pending)
        if action == "prepaid":
            link = _payment_link(tms_result)
            if link:
                template, reply_fields = "prepaid_link", {"link": link}
            else:
                template = "prepaid_link_pending"
                log("prepaid_link_pending")
    statuses = {"reattempt": "rescued_reattempt", "address_update": "rescued_address",
                "prepaid": "rescued_prepaid", "rto": "rto_confirmed"}
    delivered_address = (line, parts["pincode"]) if tms_client is not None and action == "address_update" else None
    return save(action, template, outcome=parts, delivered_address=delivered_address,
                shipment_status=statuses[action] if tms_client is not None else None, **reply_fields)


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

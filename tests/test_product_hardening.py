import asyncio
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent import llm_client
from app.agent.llm_client import LLMClient, LLMResult, pending_confirmation_decision
from app.agent.orchestrator import process_customer_message, start_conversation
from app.agent.validators import IST, valid_slots, validate_reattempt_date
from app.db.database import get_connection, init_db
from app.main import app
from app.safety.pii_masker import mask_text
from app.tms.client import TMSClient
from app.tms.ingestion import poll_open_ndrs, upsert_ndr_event
from app.tms.rate_limiter import RateLimiter
from config.settings import settings


MORNING = datetime(2026, 12, 22, 9, tzinfo=IST)
STREET = "Flat 12B, Palm Grove, Phase 2"
LANDMARK = "Metro Station ke paas"
PINCODE = "411014"
PHONE = "9876543210"


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_path", tmp_path / "hardening.db")
    monkeypatch.setattr(settings, "tms_api_key", "test-key")
    with TestClient(app) as client:
        yield client


def shipment(awb, language="en"):
    return {"awb": awb, "brand": "Plum", "reason_code": "COD_NOT_READY",
            "preferred_language": language, "cod_amount": 450}


def seed(awb="A", language="en"):
    with get_connection() as conn:
        upsert_ndr_event(conn, shipment(awb, language))


def decision(action, *, language=None, pending_decision=None, **payload):
    return LLMResult({"action": action, "reply": "", "payload": payload,
                      "language": language, "pending_decision": pending_decision},
                     "mock", "offline", 0, 0, 0, False)


def turn(cid, text, action, *, now=MORNING, **payload):
    llm = AsyncMock()
    llm.generate.return_value = decision(action, **payload)
    return asyncio.run(process_customer_message(
        settings.database_path, cid, text, llm_client=llm, now_ist=now,
    ))


def pending(cid):
    with get_connection() as conn:
        return json.loads(conn.execute(
            "SELECT pending_action_json FROM conversations WHERE id=?", (cid,),
        ).fetchone()[0])


@pytest.mark.parametrize("language, script", [("ta", "க"), ("hi", "क")])
def test_model_language_switch_is_persisted_after_decision(api, language, script):
    seed(language=language)
    chat = api.get("/api/chat/A").json()
    cid = chat["conversation_id"]
    assert script in chat["messages"][0]["text_display"]

    for text in ("411014", "१२३४५६", "PIN code: 411014", "OK"):
        turn(cid, text, "redirect")
        with get_connection() as conn:
            assert conn.execute("SELECT language FROM conversations").fetchone()[0] == language

    class ClosingModel:
        async def generate(self, system, context):
            assert context["language"] == language
            with get_connection() as conn:
                assert conn.execute("SELECT language FROM conversations").fetchone()[0] == language
            return decision("close_politely", language="en")

    result = asyncio.run(process_customer_message(
        settings.database_path, cid, "You people are useless idiots, stop wasting my time",
        llm_client=ClosingModel(),
    ))
    assert result["action"] == "close_politely"
    assert result["messages"][0]["text"].isascii()
    assert "support" in result["messages"][0]["text"].lower()
    with get_connection() as conn:
        assert conn.execute("SELECT language FROM conversations").fetchone()[0] == "en"


def test_confirmation_follows_latest_language(api):
    seed(language="ta")
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    result = turn(cid, "Kal shaam delivery kijiye", "reattempt", day_offset=1, slot="shaam", language="hinglish")
    assert "shaam delivery dobara" in result["messages"][0]["text"]
    result = turn(cid, "Change it to the morning", "reattempt", slot="morning", language="en")
    assert result["messages"][0]["text"] == "Try delivery again on 2026-12-23 in the morning?"


@pytest.mark.parametrize("text, fields, date", [
    ("tomorrow", {"day_offset": 1}, "2026-12-23"),
    ("22-12", {"date": "22-12"}, "2026-12-22"),
    ("2026-12-23", {"date": "2026-12-23"}, "2026-12-23"),
])
def test_partial_date_then_slot(api, text, fields, date):
    seed()
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    result = turn(cid, text, "reattempt", **fields)
    assert result["messages"][0]["text"] == f"I've noted {date}. Which slot works for you? morning / afternoon / evening"
    assert pending(cid) == {"action": "reattempt", "payload": {"date": date}, "confirm": False}
    turn(cid, "evening", "reattempt", slot="evening")
    assert pending(cid) == {"action": "reattempt", "payload": {"date": date, "slot": "evening"},
                            "confirm": True}


def test_partial_slot_then_date(api):
    seed()
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    result = turn(cid, "Sunday evening", "reattempt", date="2026-12-27", slot="evening")
    assert result["messages"][0]["text"].startswith("I've noted the evening slot. Which date works for you?")
    turn(cid, "ok", "redirect")
    assert pending(cid)["payload"] == {"slot": "evening"}
    turn(cid, "tomorrow", "reattempt", day_offset=1)
    assert pending(cid)["payload"] == {"date": "2026-12-23", "slot": "evening"}
    assert pending(cid)["confirm"]


@pytest.mark.parametrize("slot, hour", [("morning", 11), ("afternoon", 15), ("evening", 18)])
def test_same_day_slot_cutoff_in_ist(slot, hour):
    date = "2026-12-22"
    cutoff = MORNING.replace(hour=hour).astimezone(timezone.utc)
    assert slot in valid_slots(date, cutoff)
    assert slot not in valid_slots(date, cutoff + timedelta(seconds=1))
    assert slot in valid_slots("2026-12-23", cutoff + timedelta(seconds=1))


def test_expired_slot_reprompts_and_late_cutoff_excludes_today(api):
    seed()
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    turn(cid, "Today morning", "reattempt", day_offset=0, slot="morning")
    result = turn(cid, "yes", "reattempt", now=MORNING.replace(hour=12), pending_decision="confirm")
    assert result["messages"][0]["text"].endswith("afternoon / evening")
    assert pending(cid)["payload"] == {"date": "2026-12-22"}
    late = MORNING.replace(hour=23, minute=20)
    assert validate_reattempt_date(day_offset=0, now_ist=late) == {
        "valid": False, "error": "invalid_date", "suggestions": ["2026-12-23", "2026-12-24", "2026-12-25"],
    }


def mock_tms(monkeypatch, module, handler):
    limiter = RateLimiter()
    monkeypatch.setattr(module + ".TMSClient", lambda **kwargs: TMSClient(
        **kwargs, transport=httpx.MockTransport(handler), limiter=limiter,
    ))


def mock_chat_model(monkeypatch, action):
    llm = AsyncMock()
    llm.__aenter__.return_value = llm
    llm.generate.return_value = decision(action)
    monkeypatch.setattr("app.api.chat.LLMClient", lambda: llm)
    return llm


@pytest.mark.parametrize("link_field", ["payment_link", "url", None])
def test_prepaid_link_or_ops_pending_event(api, monkeypatch, link_field):
    seed()
    link = "https://pay.example.invalid/delivery/txn"

    def handler(request):
        assert request.url.path == "/v1/shipments/A/payment-mode"
        assert json.loads(request.content) == {"mode": "prepaid"}
        assert request.headers.get("Idempotency-Key")
        return httpx.Response(200, json={link_field: link} if link_field else {"mode": "prepaid"})

    mock_tms(monkeypatch, "app.api.chat", handler)
    model = mock_chat_model(monkeypatch, "prepaid")
    cid = api.get("/api/chat/A").json()["conversation_id"]
    url = f"/api/chat/{cid}/messages"
    api.post(url, json={"text": "Switch to prepaid"})
    model.generate.return_value = decision("prepaid", pending_decision="confirm")
    response = api.post(url, json={"text": "yes"}).json()
    reply = response["chat"]["messages"][-1]["text_display"]
    detail = api.get("/api/ops/shipments/A").json()
    assert detail["shipment"]["status"] == "rescued_prepaid"
    pending_events = [event for event in detail["timeline_events"] if event["event_type"] == "prepaid_link_pending"]
    if link_field:
        assert link in reply
        assert not pending_events
    else:
        assert "official link by SMS or WhatsApp shortly" in reply
        assert "http" not in reply
        assert len(pending_events) == 1


def test_reopen_chat_and_opt_out_guard(api):
    seed()
    seed("STOPPED")
    cid = api.get("/api/chat/A").json()["conversation_id"]
    stopped = api.get("/api/chat/STOPPED").json()["conversation_id"]
    turn(cid, "Please leave me alone, idiot", "close_politely")
    with get_connection() as conn:
        conn.execute("UPDATE shipments SET status='rescued_prepaid' WHERE awb='A'")
        conn.execute("UPDATE shipments SET status='opted_out', opted_out=1 WHERE awb='STOPPED'")
        conn.execute("UPDATE conversations SET state='closed', resolved_at=CURRENT_TIMESTAMP WHERE id=?", (stopped,))

    response = api.post("/api/chat/A/reopen")
    assert response.status_code == 200
    reopened = response.json()
    assert reopened["conversation_id"] == cid
    assert reopened["status"] == "open"
    assert reopened["conversation"] == {"state": "open", "resolved_at": None}
    assert len(reopened["messages"]) == 3
    assert api.post("/api/chat/A/reopen").status_code == 200
    assert api.post("/api/chat/STOPPED/reopen").status_code == 400
    assert api.get("/api/chat/STOPPED").json()["conversation"]["state"] == "closed"
    detail = api.get("/api/ops/shipments/A").json()
    assert [event["event_type"] for event in detail["timeline_events"]].count("conversation_reopened") == 1
    assert turn(cid, "Can you try tomorrow?", "reattempt", day_offset=1)["status"] == "open"


def test_chat_retry_returns_one_canonical_customer_transcript(api, monkeypatch):
    seed()
    llm = mock_chat_model(monkeypatch, "redirect")
    cid = api.get("/api/chat/A").json()["conversation_id"]
    url = f"/api/chat/{cid}/messages"
    body = {"text": "Call me on 9876543210", "client_message_id": "a" * 32}
    response = api.post(url, json=body).json()
    retry = api.post(url, json=body).json()
    assert response["chat"] == retry["chat"] == api.get("/api/chat/A").json()
    messages = retry["chat"]["messages"]
    assert [message["sender"] for message in messages] == ["agent", "customer", "agent"]
    assert messages[1]["text_display"] == body["text"]
    assert "9876543210" not in api.get("/api/ops/shipments/A").text
    assert len({message["id"] for message in messages}) == 3
    llm.generate.assert_awaited_once()


def test_bounded_polling_and_full_pagination(api, monkeypatch):
    seen = []

    def handler(request):
        page = int(request.url.params["page"])
        seen.append(page)
        return httpx.Response(200, json={
            "items": [shipment(str(page))], "next_page": page + 1 if page < 3 else None,
        })

    async def poll():
        async with TMSClient(transport=httpx.MockTransport(handler), limiter=RateLimiter()) as client:
            return await poll_open_ndrs(client, max_pages=2)

    assert asyncio.run(poll()) == {"fetched": 2, "newly_ingested": 2, "skipped_duplicates": 0}
    assert seen == [1, 2]
    seen.clear()
    mock_tms(monkeypatch, "app.api.ops", handler)
    assert api.post("/api/ops/poll-tms", params={"max_pages": 2}).json()["fetched"] == 2
    assert seen == [1, 2]
    seen.clear()
    assert api.post("/api/ops/poll-tms").json()["fetched"] == 3
    assert seen == [1, 2, 3]
    assert api.post("/api/ops/poll-tms", params={"max_pages": 0}).status_code == 422


def test_ops_shipments_sort_activity_before_ingestion(api):
    for awb in ("AWB-CONVERSATION", "AWB-AUDIT", "AWB-UNTOUCHED"):
        seed(awb)
    api.get("/api/chat/AWB-CONVERSATION")
    with get_connection() as conn:
        conn.execute("UPDATE shipments SET updated_at='2026-12-25 09:00:00' WHERE awb='AWB-UNTOUCHED'")
        conn.execute("UPDATE conversations SET updated_at='2026-12-22 09:00:00'")
        conn.execute(
            """INSERT INTO tms_write_audit(awb, action, idempotency_key, created_at)
               VALUES ('AWB-AUDIT', 'reattempt', 'audit-key', '2026-12-23 09:00:00')""",
        )
    result = api.get("/api/ops/shipments").json()["shipments"]
    assert [row["awb"] for row in result] == ["AWB-AUDIT", "AWB-CONVERSATION", "AWB-UNTOUCHED"]
    filtered = api.get("/api/ops/shipments", params={"q": "audit"}).json()["shipments"]
    assert [row["awb"] for row in filtered] == ["AWB-AUDIT"]


@pytest.mark.parametrize("street, known_address", [
    (STREET, None), (STREET, "Flat 12B"), ("F lat 12B, Palm Grove, Phase 2", None),
    ("12B, Palm Grove, Phase 2", None), ("12, Palm Grove, Phase 2", None),
    ("12B Palm Grove, Phase 2", None),
])
def test_mask_keeps_landmark_and_pincode_after_full_address(street, known_address):
    remainder = f"{LANDMARK}, pincode {PINCODE}. Mera number"
    masked, vault = mask_text(f"{street}, {remainder} {PHONE} hai", known_address=known_address)
    assert masked == f"[ADDR_LINE_1], {remainder} [PHONE_1] hai"
    assert vault == {"[ADDR_LINE_1]": street}


def test_address_is_raw_in_customer_chat_and_tms_only(api, monkeypatch):
    with get_connection() as conn:
        upsert_ndr_event(conn, {**shipment("A"), "reason_code": "ADDRESS_ISSUE",
                               "address_line1": "Flat 12B", "pincode": "110001", "customer_phone": PHONE,
                               "courier_remark": f"Customer gave {STREET}, near {LANDMARK}, phone {PHONE}"})
    submitted = f"{STREET}, {LANDMARK}, pincode {PINCODE}. Mera number {PHONE} hai"
    llm = mock_chat_model(monkeypatch, "address_update")
    llm.generate.return_value = decision("address_update", line1="[ADDR_LINE_1]", landmark=LANDMARK,
                                         pincode=PINCODE)
    writes = []

    def handler(request):
        if request.method == "GET":
            assert request.url.path == f"/v1/pincodes/{PINCODE}"
            return httpx.Response(200, json={"serviceable": True})
        assert request.url.path == "/v1/shipments/A/address"
        assert request.headers["Idempotency-Key"]
        writes.append(json.loads(request.content))
        return httpx.Response(200, json={"updated": True, "address": writes[-1]})

    mock_tms(monkeypatch, "app.api.chat", handler)
    cid = api.get("/api/chat/A").json()["conversation_id"]
    url = f"/api/chat/{cid}/messages"
    preview = api.post(url, json={"text": submitted})
    assert preview.status_code == 200 and preview.headers["Cache-Control"] == "no-store"
    assert not writes
    wire = json.dumps(llm.generate.await_args.args[1], ensure_ascii=False)
    assert STREET not in wire and "Palm Grove" not in wire and PHONE not in wire
    assert "[ADDR_LINE_1]" in wire and "[PHONE_1]" in wire and LANDMARK in wire and PINCODE in wire
    assert preview.json()["chat"]["messages"][-2]["text_display"] == submitted
    assert f"{STREET}, {LANDMARK}, {PINCODE}" in preview.json()["messages"][0]["text"]

    llm.generate.return_value = decision("address_update", pending_decision="confirm")
    assert api.post(url, json={"text": "ok"}).json()["conversation"]["state"] == "closed"
    assert writes == [{"line1": STREET, "landmark": LANDMARK, "pincode": PINCODE, "city": ""}]
    customer = api.get("/api/chat/A")
    assert customer.headers["Cache-Control"] == "no-store"
    assert submitted == customer.json()["messages"][1]["text_display"]
    assert STREET in customer.text and PHONE in customer.text
    assert "[ADDR_LINE_1]" not in customer.text and "[PHONE_1]" not in customer.text
    with get_connection() as conn:
        db_shipment = conn.execute("SELECT address_line1, pincode, status FROM shipments").fetchone()
        assert tuple(db_shipment) == (STREET, PINCODE, "rescued_address")
        customer, confirmation = conn.execute(
            "SELECT text_display,text_masked FROM messages ORDER BY id LIMIT 2 OFFSET 1",
        ).fetchall()
    assert customer["text_display"] == submitted
    assert "[ADDR_LINE_1]" in customer["text_masked"] and "[PHONE_1]" in customer["text_masked"]
    assert STREET in confirmation["text_display"] and "[ADDR_LINE_1]" in confirmation["text_masked"]
    detail = api.get("/api/ops/shipments/A")
    assert all(raw not in detail.text for raw in ("Palm Grove", PHONE))
    assert detail.json()["messages"][1]["text_display"] == customer["text_masked"]
    audit = detail.json()["tms_write_audit"][0]
    assert json.loads(audit["request_payload_json"])["line1"] == "[ADDR_LINE_1]"
    assert json.loads(audit["response_body_json"])["address"]["line1"] == "[ADDR_LINE_1]"


def test_reopen_discards_previous_reschedule_state_and_model_history(api, monkeypatch):
    seed()
    cid = api.get("/api/chat/A").json()["conversation_id"]
    turn(cid, "tomorrow", "reattempt", day_offset=1)
    assert pending(cid)["payload"]["date"] == "2026-12-23"
    with get_connection() as conn:
        conn.execute("UPDATE conversations SET state='closed', resolved_at=CURRENT_TIMESTAMP WHERE id=?", (cid,))
    opened = api.post("/api/chat/A/reopen")
    assert opened.status_code == 200
    assert any(message["text_display"] == "tomorrow" for message in opened.json()["messages"])
    with get_connection() as conn:
        assert conn.execute("SELECT pending_action_json FROM conversations WHERE id=?", (cid,)).fetchone()[0] is None

    model = mock_chat_model(monkeypatch, "reattempt")
    model.generate.return_value = decision("reattempt", slot="evening")
    result = api.post(f"/api/chat/{cid}/messages", json={"text": "evening"})
    assert result.status_code == 200
    context = model.generate.await_args.args[1]
    assert context["pending"] is None
    assert context["turns"] == [{"sender": "customer", "text": "evening"}]
    assert pending(cid)["payload"] == {"slot": "evening"}


@pytest.mark.parametrize("now, text, date, slot", [
    (MORNING.replace(hour=12), "I need the earliest delivery ASAP", "2026-12-22", "afternoon"),
    (MORNING.replace(hour=23), "Jaldi delivery kijiye", "2026-12-23", "morning"),
    (MORNING.replace(day=27), "Can you deliver as soon as possible?", "2026-12-28", "morning"),
])
def test_urgent_reschedule_offers_earliest_standard_slot(api, now, text, date, slot):
    seed()
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    result = turn(cid, text, "reattempt", now=now, day_offset=2, slot="evening", language="en")
    assert "standard delivery" in result["messages"][0]["text"]
    assert pending(cid) == {"action": "reattempt", "payload": {"date": date, "slot": slot}, "confirm": True}


@pytest.mark.parametrize("text, language, terms", [
    ("Can I get a refund?", "en", ("refunds", "discounts", "free", "express", "standard delivery")),
    ("Mujhe jaldi chahiye", "hinglish", ("refund", "discount", "free delivery", "express delivery", "standard delivery")),
    ("जल्दी डिलीवरी चाहिए", "hi", ("रिफ़ंड", "छूट", "मुफ़्त", "एक्सप्रेस", "मानक डिलीवरी")),
    ("சீக்கிரம் டெலிவரி வேண்டும்", "ta", ("பணத்தைத் திருப்புதல்", "தள்ளுபடி", "இலவச", "விரைவு", "வழக்கமான டெலிவரி")),
])
def test_no_promise_copy_offers_standard_delivery(api, text, language, terms):
    seed()
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    reply = turn(cid, text, "no_promise", language=language)["messages"][0]["text"]
    assert all(term in reply for term in terms)


def test_model_cannot_confirm_express_delivery(api, monkeypatch):
    seed()
    cid = api.get("/api/chat/A").json()["conversation_id"]
    model = mock_chat_model(monkeypatch, "reattempt")
    model.generate.return_value.data["reply"] = "Express delivery is confirmed."
    response = api.post(f"/api/chat/{cid}/messages", json={"text": "Can I get express delivery?"})
    assert response.json()["messages"][0]["text"].endswith("earliest available standard delivery slot.")
    with get_connection() as conn:
        assert conn.execute("SELECT pending_action_json FROM conversations WHERE id=?", (cid,)).fetchone()[0] is None


def test_tier_telemetry_survives_app_restart_and_counter_reset(api, monkeypatch):
    seed()
    monkeypatch.setattr(settings, "gemini_api_key", "fixture")
    monkeypatch.setattr(llm_client, "_usage", Counter())
    configured = llm_client._CONFIG["models"]
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(200, json={
                "candidates": [{"content": {"parts": [{"text": "invalid JSON"}]}}],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
            })
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": json.dumps(decision("redirect").data)}]}}],
            "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 20, "thoughtsTokenCount": 10},
        })

    monkeypatch.setattr("app.api.chat.LLMClient", lambda: LLMClient(httpx.MockTransport(handler)))
    cid = api.get("/api/chat/A").json()["conversation_id"]
    response = api.post(f"/api/chat/{cid}/messages", json={"text": "Hello"})
    assert response.status_code == 200
    assert len(calls) == 2
    with get_connection() as conn:
        records = conn.execute("SELECT * FROM llm_call_audit ORDER BY id").fetchall()
    assert len(records) == 2
    assert [(row["conversation_id"], row["tier_index"], row["succeeded"], row["error_reason"])
            for row in records] == [(cid, 0, 0, "invalid_response"), (cid, 1, 1, None)]
    assert all(row["latency_ms"] >= 0 and row["created_at"] for row in records)
    assert llm_client.usage_snapshot()
    llm_client._usage.clear()

    with TestClient(app) as restarted:
        models = restarted.get("/api/ops/metrics").json()["llm_model_telemetry"]
    for index, (inputs, outputs, succeeded) in enumerate(((10, 5, 0), (120, 30, 1))):
        tier = configured[index]
        cost = (inputs * tier["input_inr_per_million"] + outputs * tier["output_inr_per_million"]) / 1_000_000
        assert models[index] == {
            "tier_index": index, "tier": tier["tier"], "provider": tier["provider"], "model": tier["model"],
            "calls": 1, "attempts": 1, "skipped": 0, "successes": succeeded, "failures": 1 - succeeded,
            "input_tokens": inputs, "output_tokens": outputs, "estimated_cost_inr": pytest.approx(cost),
        }
    assert all(model["calls"] == 0 for model in models[2:])
    assert not llm_client.usage_snapshot()


def test_init_db_adds_llm_audit_to_existing_database(api):
    seed()
    with get_connection() as conn:
        conn.execute("DROP TABLE llm_call_audit")
    init_db()
    init_db()
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_call_audit").fetchone()[0] == 0
        assert conn.execute("SELECT awb FROM shipments").fetchone()[0] == "A"


@pytest.mark.parametrize("text, fields", [
    ("ha", {}),
    ("ha sahi hai", {"date": "2026-12-23", "slot": "evening"}),
    ("ha sahi hai", {"day_offset": 1, "slot": "shaam"}),
])
def test_confirmation_executes_with_an_unchanged_payload_and_preserves_language(api, text, fields):
    seed(language="hi")
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    turn(cid, "कल शाम", "reattempt", day_offset=1, slot="evening")
    model = AsyncMock()
    model.generate.return_value = decision("reattempt", pending_decision="confirm", **fields)
    tms = AsyncMock()
    result = asyncio.run(process_customer_message(settings.database_path, cid, text, tms, model, MORNING))
    assert result["status"] == "closed"
    assert result["messages"] == [{"text": "धन्यवाद। आपका अनुरोध दर्ज कर लिया है।"}]
    model.generate.assert_awaited_once()
    context = model.generate.await_args.args[1]
    assert context["language"] == "hi"
    assert context["pending"] == {
        "action": "reattempt", "payload": {"date": "2026-12-23", "slot": "evening"},
        "confirm": True, "probe": False,
    }
    tms.schedule_reattempt.assert_awaited_once_with("A", date="2026-12-23", slot="evening")
    with get_connection() as conn:
        row = conn.execute("SELECT language, pending_action_json FROM conversations").fetchone()
        assert tuple(row) == ("hi", None)


def test_pending_modify_requires_confirmation_and_reject_discards_it(api):
    seed()
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    turn(cid, "Tomorrow evening", "reattempt", day_offset=1, slot="evening")
    tms, model = AsyncMock(), AsyncMock()
    model.generate.return_value = decision("reattempt", pending_decision="modify", slot="morning")
    result = asyncio.run(process_customer_message(
        settings.database_path, cid, "Make it morning", tms, model, MORNING,
    ))
    assert result["status"] == "open"
    assert pending(cid)["payload"] == {"date": "2026-12-23", "slot": "morning"}
    model.generate.return_value = decision("reattempt", pending_decision="reject")
    result = asyncio.run(process_customer_message(
        settings.database_path, cid, "Neither works", tms, model, MORNING,
    ))
    assert result["action"] == "pending_rejected"
    tms.schedule_reattempt.assert_not_awaited()
    with get_connection() as conn:
        assert conn.execute("SELECT pending_action_json FROM conversations").fetchone()[0] is None


def test_mask_does_not_start_an_address_in_a_landmark_clause():
    assert mask_text(f"Phase 2, {LANDMARK}") == (f"Phase 2, {LANDMARK}", {})
    text = f"Delivery ke liye {STREET}, {LANDMARK}, {PINCODE} sahi hai?"
    assert mask_text(text) == (
        f"Delivery ke liye [ADDR_LINE_1], {LANDMARK}, {PINCODE} sahi hai?",
        {"[ADDR_LINE_1]": STREET},
    )
    date_preview = '{"text": "Try delivery again on 2026-12-23 in the afternoon?", "sender": "agent"}'
    assert mask_text(date_preview) == (date_preview, {})


@pytest.mark.parametrize("language, request_text, approval, proposal, echo", [
    ("en", "Could you send me a link to pay by card?", "Please go ahead", {}, {}),
    ("hinglish", "Main UPI se payment kar doon?", "Haan, prepaid kar dijiye",
     {"mode": "prepaid"}, {"mode": "prepaid"}),
])
def test_cod_willingness_creates_prepaid_proposal_and_approval_executes(
    api, language, request_text, approval, proposal, echo,
):
    seed(language=language)
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    tms, model = AsyncMock(), AsyncMock()
    model.generate.return_value = decision("prepaid", language=language, **proposal)
    proposed = asyncio.run(process_customer_message(settings.database_path, cid, request_text, tms, model, MORNING))
    assert proposed["status"] == "open" and proposed["action"] == "prepaid"
    assert pending(cid) == {"action": "prepaid", "confirm": True, "payload": {}}
    tms.switch_to_prepaid.assert_not_awaited()

    model.generate.return_value = decision("prepaid", pending_decision="confirm", **echo)
    confirmed = asyncio.run(process_customer_message(settings.database_path, cid, approval, tms, model, MORNING))
    assert confirmed["status"] == "closed" and confirmed["action"] == "prepaid"
    assert model.generate.await_args.args[1]["pending"]["action"] == "prepaid"
    tms.switch_to_prepaid.assert_awaited_once_with("A")


@pytest.mark.parametrize("language, refusal, echo", [
    ("en", "Yes, I refused this delivery. Please cancel it.", {}),
    ("hi", "हाँ, मैंने डिलीवरी लेने से मना किया था। इसे रद्द कर दीजिए।", {"reason": "delivery declined"}),
])
def test_explicit_refusal_confirms_customer_refused_opener(api, language, refusal, echo):
    with get_connection() as conn:
        upsert_ndr_event(conn, {**shipment("A", language), "reason_code": "CUSTOMER_REFUSED"})
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    tms, model = AsyncMock(), AsyncMock()
    model.generate.return_value = decision("rto", language=language, pending_decision="confirm", **echo)
    result = asyncio.run(process_customer_message(settings.database_path, cid, refusal, tms, model, MORNING))
    assert result["status"] == "closed" and result["action"] == "rto"
    tms.confirm_rto.assert_awaited_once_with("A", reason="customer_refused")
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM timeline_events WHERE event_type='rto_probe'").fetchone()[0] == 0


@pytest.mark.parametrize("language, denial, continued_denial, echo", [
    ("en", "That order isn't mine.", "I checked with everyone, and nobody placed it.", {}),
    ("hinglish", "Yeh mera order nahi hai.", "Ghar mein pooch liya, kisi ne bhi nahi mangaya.",
     {"reason": "nobody in the family ordered it"}),
])
def test_repeated_denial_confirms_rto_after_one_family_check(api, language, denial, continued_denial, echo):
    with get_connection() as conn:
        upsert_ndr_event(conn, {**shipment("A", language), "reason_code": "CUSTOMER_REFUSED"})
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    tms, model = AsyncMock(), AsyncMock()
    model.generate.return_value = decision("rto", language=language)
    proposed = asyncio.run(process_customer_message(settings.database_path, cid, denial, tms, model, MORNING))
    assert proposed["status"] == "open" and proposed["action"] == "rto_probe"
    assert pending(cid) == {
        "action": "rto", "confirm": True, "payload": {"reason": "customer_refused"}, "probe": True,
    }
    tms.confirm_rto.assert_not_awaited()

    response = decision("rto", **echo)
    response.data["pending_confirmation_decision"] = "confirm"
    model.generate.return_value = response
    result = asyncio.run(process_customer_message(settings.database_path, cid, continued_denial, tms, model, MORNING))
    assert result["status"] == "closed" and result["action"] == "rto"
    context = model.generate.await_args.args[1]
    assert context["rto_checked"] and context["pending"]["probe"]
    tms.confirm_rto.assert_awaited_once_with("A", reason="customer_refused")
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM timeline_events WHERE event_type='rto_probe'").fetchone()[0] == 1


@pytest.mark.parametrize("data, expected", [
    ({"pending_decision": "reject", "pending_confirmation_decision": "confirm"}, "reject"),
    ({"pending_decision": None, "pending_confirmation_decision": "confirm"}, "confirm"),
    ({"pending_decision": None, "pending_confirmation_decision": None,
      "payload": {"pending_decision": "confirm"}}, "confirm"),
    ({"pending_decision": None, "pending_confirmation_decision": None,
      "payload": {"pending_decision": None}, "confirm_pending": True}, "confirm"),
    ({"pending_decision": None, "payload": {}, "confirm_pending": False}, None),
])
def test_confirmation_signal_uses_first_non_null_field(data, expected):
    assert pending_confirmation_decision(data) == expected


@pytest.mark.parametrize("action, request_text, prompt", [
    ("prepaid", "Can I pay online?", "Switch to prepaid?"),
    ("rto", "I didn't place that order.", "Should we return this shipment"),
])
def test_null_same_action_reasks_without_redirect(api, action, request_text, prompt):
    seed()
    cid = start_conversation(settings.database_path, "A")["conversation_id"]
    turn(cid, request_text, action)
    proposal = pending(cid)
    tms, model = AsyncMock(), AsyncMock()
    model.generate.return_value = decision(action, pending_decision=None)

    result = asyncio.run(process_customer_message(
        settings.database_path, cid, "I see", tms, model, MORNING,
    ))

    assert result["status"] == "open" and result["action"] == action
    assert prompt in result["messages"][0]["text"]
    assert pending(cid) == proposal
    tms.confirm_rto.assert_not_awaited()
    tms.switch_to_prepaid.assert_not_awaited()
    with get_connection() as conn:
        assert conn.execute("SELECT outcome_action FROM conversations WHERE id=?", (cid,)).fetchone()[0] is None
        assert not conn.execute(
            "SELECT 1 FROM timeline_events WHERE conversation_id=? AND event_type='redirect'", (cid,),
        ).fetchone()

import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from app.agent.llm_client import LLMClient, LLMResult, LLMUnavailable, usage_snapshot
from app.agent.orchestrator import handle_no_reply, process_customer_message, start_conversation
from app.agent.validators import IST, normalize_slot, validate_reattempt_date
from app.db.database import get_connection, init_db
from app.db.seed import seed_brands
from app.safety.pii_masker import assert_no_raw_pii, mask_text, unmask_for_customer_or_tms
from app.tms.client import TMSClient
from app.tms.ingestion import upsert_ndr_event
from app.tms.rate_limiter import RateLimiter
from config.settings import PROJECT_ROOT, settings

PHONE = "9876543210"
STREET = "Flat 302, Shanti Apartments, Sector 21"
NOW = datetime(2026, 12, 19, 23, 55, tzinfo=IST)
OPENERS = yaml.safe_load((PROJECT_ROOT / "prompts/openers.yaml").read_text())


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "agent.db"
    init_db(path)
    seed_brands(path)
    monkeypatch.setattr(settings, "gemini_api_key", "mock")
    monkeypatch.setattr(settings, "groq_api_key", "mock")
    with get_connection(path) as conn:
        upsert_ndr_event(conn, dict(awb="A", brand="Plum", reason_code="ADDRESS_ISSUE",
                                   city="Delhi", customer_phone=PHONE, address_line1="Old Street 55"))
    return path


def begin(db):
    return start_conversation(db, "A", "override")["conversation_id"]


def query(db, sql):
    with get_connection(db) as conn:
        return conn.execute(sql).fetchall()


def decision(action, reply="", **payload):
    return {"action": action, "reply": reply, "payload": payload}


def turn(db, cid, text, data, tms=None, *, model_calls=1):
    llm = AsyncMock()
    llm.generate.return_value = LLMResult(data, "mock", "offline", 20, 6, 0.003, False)
    result = asyncio.run(process_customer_message(db, cid, text, tms, llm, NOW))
    assert llm.generate.await_count == model_calls
    return result


@pytest.mark.parametrize("street", [STREET, "H.No 14, ABC Nagar", "Plot 12, Lake View",
                                    "Makan no 22, Dwarka", "मकान नंबर ४, दिल्ली", "வீடு எண் 12"])
def test_mask(street):
    text = f"{street}, near Metro, 110001. +91 98765 43210, 09876543210, {PHONE}"
    masked, vault = mask_text(text)
    assert vault == {"[ADDR_LINE_1]": street}
    assert "near Metro, 110001" in masked
    assert masked.count("[PHONE_") == 3
    assert_no_raw_pii(masked, PHONE, street)
    assert unmask_for_customer_or_tms(masked, vault) == masked.replace("[ADDR_LINE_1]", street)
    with pytest.raises(AssertionError):
        assert_no_raw_pii(text)


def test_wire_and_masked_history(db):
    cid = begin(db)
    requests = []
    tms = AsyncMock()
    tms.check_pincode.return_value = {"serviceable": True}

    def handler(request):
        wire = request.content.decode()
        assert_no_raw_pii(wire, PHONE, STREET)
        assert "Old Street 55" not in wire
        assert "[ADDR_LINE_1]" in wire and "[PHONE_1]" in wire
        requests.append(wire)
        data = decision("address_update", line1="[ADDR_LINE_1]", landmark="Metro", pincode="110001")
        if len(requests) == 2:
            data = {**decision("address_update"), "confirm_pending": True}
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": json.dumps(data)}]}}],
            "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10},
        })

    async def run():
        async with LLMClient(httpx.MockTransport(handler)) as llm:
            first = await process_customer_message(db, cid, f"{STREET}, near Metro, 110001, {PHONE}", tms, llm)
            assert STREET in first["messages"][0]["text"]
            tms.update_address.assert_not_awaited()
            assert STREET not in query(db, "SELECT pending_action_json FROM conversations")[0][0]
            return await process_customer_message(db, cid, "Yes, correct", tms, llm)

    result = asyncio.run(run())
    assert len(requests) == 2
    assert result["payload"]["line1"] == STREET
    tms.update_address.assert_awaited_once_with("A", line1=STREET, landmark="Metro", pincode="110001",
                                                city="Delhi", api_key="override")
    for row in query(db, "SELECT text_masked FROM messages"):
        assert_no_raw_pii(row[0], PHONE, STREET)
    totals = query(db, "SELECT total_input_tokens,total_output_tokens,estimated_cost_inr FROM conversations")[0]
    assert tuple(totals) == pytest.approx((200, 20, 0.0136))


def test_stop(db):
    cid = begin(db)
    llm = AsyncMock()
    calls = []

    def handler(request):
        calls.append(request.url.path)
        assert request.headers["X-API-Key"] == "override"
        return httpx.Response(200, json={})

    async def run():
        async with TMSClient(db_path=db, limiter=RateLimiter(), transport=httpx.MockTransport(handler)) as tms:
            assert (await process_customer_message(db, cid, "STOP", tms, llm))["action"] == "opt_out"
            assert (await process_customer_message(db, cid, "hello", tms, llm))["messages"] == []

    asyncio.run(run())
    assert calls == ["/v1/shipments/A/opt-out"]
    llm.generate.assert_not_awaited()
    assert query(db, "SELECT opted_out FROM shipments")[0][0] == 1
    assert start_conversation(db, "A")["messages"] == []
    assert handle_no_reply(db, cid)["messages"] == []


def test_takeover(db):
    cid = begin(db)
    with get_connection(db) as conn:
        conn.execute("UPDATE shipments SET human_takeover=1")
    llm = AsyncMock()
    response = asyncio.run(process_customer_message(db, cid, PHONE, llm_client=llm))
    assert response == {"messages": [], "status": "human_takeover"}
    assert query(db, "SELECT text_masked FROM messages ORDER BY id DESC")[0][0] == "[PHONE_1]"
    llm.generate.assert_not_awaited()


@pytest.mark.parametrize("malformed", [False, True])
def test_fallback(db, malformed):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) <= 2:
            return httpx.Response([429, 503][len(calls)-1])
        content = json.dumps(decision("redirect"))
        if malformed and len(calls) == 3:
            content = "{"
        return httpx.Response(200, json={
            "choices": [{"message": {"content": f"```json\n{content}\n```"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
        })

    async def run():
        async with LLMClient(httpx.MockTransport(handler)) as llm:
            return await llm.generate("test", {})

    result = asyncio.run(run())
    assert result.fallback_used and result.provider == "groq"
    assert len(calls) == (4 if malformed else 3)
    assert result.model_used == ("openai/gpt-oss-120b" if malformed else "qwen/qwen3.8-27b")
    assert result.estimated_cost_inr == pytest.approx(0.0034085 if malformed else 0.0102)
    assert usage_snapshot()["groq.backup_2.attempts"] >= 1


def test_missing_keys(db, monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "groq_api_key", "")

    async def run():
        async with LLMClient(httpx.MockTransport(lambda request: pytest.fail("Unexpected HTTP"))) as llm:
            with pytest.raises(LLMUnavailable):
                await llm.generate("test", {})

    asyncio.run(run())


def test_dates_and_slots():
    morning = NOW.replace(hour=9)
    for offset in (-1, 1, 4):
        invalid = validate_reattempt_date(day_offset=offset, now_ist=morning)
        assert not invalid["valid"]
        assert invalid["suggestions"] == ["2026-12-19", "2026-12-21", "2026-12-22"]
    for offset in (0, 2, 3):
        assert validate_reattempt_date(day_offset=offset, now_ist=morning)["valid"]
    assert validate_reattempt_date("2026-12-20", now_ist=morning)["error"] == "sunday"
    assert [normalize_slot(s) for s in ("subah", "दोपहर", "shaam", "kaalai", "மாலை", "night")] == [
        "morning", "afternoon", "evening", "morning", "evening", None]


def test_bad_pin_then_correction(db):
    cid = begin(db)
    tms = AsyncMock()
    tms.check_pincode.side_effect = [{"serviceable": False}, {"serviceable": True}]
    data = decision("address_update", line1="[ADDR_LINE_1]", landmark="Metro", pincode="999999")
    rejected = turn(db, cid, f"{STREET}, near Metro, 999999", data, tms)
    assert rejected["action"] == "unserviceable_pincode"
    assert "999999" not in query(db, "SELECT pending_action_json FROM conversations")[0][0]
    response = turn(db, cid, "110001", decision("address_update", pincode="110001"), tms)
    assert STREET in response["messages"][0]["text"]
    tms.update_address.assert_not_awaited()


@pytest.mark.parametrize("reason", OPENERS)
def test_openers(db, reason):
    with get_connection(db) as conn:
        conn.execute("UPDATE shipments SET reason_code=?, preferred_language='ta'", (reason,))
    assert start_conversation(db, "A")["messages"][0]["text"] == OPENERS[reason]["ta"]


def test_promises_redirect_and_abuse(db):
    cid = begin(db)
    for data in (decision("no_promise"), decision("prepaid", "Enjoy 20% off!")):
        result = turn(db, cid, "discount?", data)
        assert result["action"] == "no_promise" and "20%" not in result["messages"][0]["text"]
    assert turn(db, cid, "weather", decision("redirect"))["action"] == "redirect"
    tms = AsyncMock()
    assert turn(db, cid, "angry", decision("close_politely"), tms)["status"] == "closed"
    tms.confirm_rto.assert_not_awaited()


def test_rto_probe_once(db):
    cid = begin(db)
    tms = AsyncMock()
    assert "family" in turn(db, cid, "never ordered", decision("rto"), tms)["messages"][0]["text"]
    tms.confirm_rto.assert_not_awaited()
    assert turn(db, cid, "I never ordered this", {**decision("rto"), "confirm_pending": True}, tms)["status"] == "closed"
    tms.confirm_rto.assert_awaited_once()
    assert len(query(db, "SELECT id FROM timeline_events WHERE event_type='rto_probe'")) == 1


def test_no_reply(db):
    cid = begin(db)
    assert len(handle_no_reply(db, cid)["messages"]) == 1
    assert handle_no_reply(db, cid)["action"] == "no_reply"
    assert handle_no_reply(db, cid)["messages"] == []
    assert tuple(query(db, "SELECT reminder_sent,escalated_to_ops,outcome_action FROM conversations")[0]) == (1, 1, "no_reply")
    assert len(query(db, "SELECT id FROM messages")) == 2


def test_brand_and_confirmation(db):
    with get_connection(db) as conn:
        conn.execute("UPDATE brand_configs SET allowed_actions_json=?,allowed_languages_json=? WHERE brand_name='Plum'",
                     ('["reattempt"]', '["hi"]'))
    cid = begin(db)
    assert query(db, "SELECT language FROM conversations")[0][0] == "hi"
    assert turn(db, cid, "pay", decision("prepaid"))["action"] == "redirect"
    tms = AsyncMock()
    data = decision("reattempt", day_offset=2, slot="subah", confirmed=True)
    assert turn(db, cid, "parso", data, tms)["status"] == "open"
    tms.schedule_reattempt.assert_not_awaited()
    turn(db, cid, "हाँ", {**decision("reattempt"), "pending_decision": "confirm"}, tms)
    tms.schedule_reattempt.assert_awaited_once_with("A", date="2026-12-21", slot="morning", api_key="override")


def test_prepaid(db):
    cid = begin(db)
    tms = AsyncMock()
    assert "link" in turn(db, cid, "pay now", decision("prepaid"), tms)["messages"][0]["text"]
    tms.switch_to_prepaid.assert_not_awaited()
    assert turn(db, cid, "yes", {**decision("prepaid"), "pending_decision": "confirm"}, tms)["status"] == "closed"
    tms.switch_to_prepaid.assert_awaited_once()


def test_ambiguous_rto_replies_do_not_authorize_return(db):
    cid = begin(db)
    tms = AsyncMock()
    data = decision("rto")
    turn(db, cid, "never ordered", data, tms)
    assert turn(db, cid, "yes", data, tms)["status"] == "open"
    assert "family" not in turn(db, cid, "return it", data, tms)["messages"][0]["text"]
    assert turn(db, cid, "no", data, tms)["status"] == "open"
    tms.confirm_rto.assert_not_awaited()


def test_superseded_turn_cannot_write(db):
    cid = begin(db)
    tms = AsyncMock()
    turn(db, cid, "prepay", decision("prepaid"), tms)
    llm = AsyncMock()

    async def late_response(*args):
        await process_customer_message(db, cid, "stop", tms, llm)
        return LLMResult({**decision("prepaid"), "confirm_pending": True}, "mock", "offline", 1, 1, 0, False)

    llm.generate.side_effect = late_response
    result = asyncio.run(process_customer_message(db, cid, "Yes, correct", tms, llm))
    assert result == {"messages": [], "status": "opted_out"}
    tms.switch_to_prepaid.assert_not_awaited()
    assert query(db, "SELECT outcome_action FROM conversations")[0][0] == "opt_out"


def test_timeout_and_invalid_json_exhaustion(db):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(200, content=b"bad json")

    async def run():
        async with LLMClient(httpx.MockTransport(handler)) as llm:
            return await process_customer_message(db, begin(db), "hello", llm_client=llm)

    assert asyncio.run(run())["action"] == "unavailable"
    assert len(calls) == 4


@pytest.mark.parametrize(("street", "landmark", "pincode"), [
    ("Flat 12B, Palm Grove, Phase 2", "Metro Station ke paas", "pincode 411014"),
    ("House 9, 4th Main, Indiranagar", "landmark City Hospital", "pin 560038"),
])
def test_address_mask_preserves_landmark_and_pincode(street, landmark, pincode):
    raw = f"{street}, {landmark}, {pincode}. Phone +91 98765 43210"
    masked, vault = mask_text(raw)
    assert vault == {"[ADDR_LINE_1]": street}
    assert masked == f"[ADDR_LINE_1], {landmark}, {pincode}. Phone [PHONE_1]"
    assert_no_raw_pii(masked, known_address=street)
    restored = unmask_for_customer_or_tms(masked, {**vault, "[PHONE_1]": "+91 98765 43210"})
    assert restored == f"{street}, {landmark}, {pincode}. Phone [PHONE_1]"


@pytest.mark.parametrize("marker", ["LANDMARK", "near", "opp", "opposite", "behind", "next to",
                                     "beside", "ke paas", "paas"])
def test_landmark_marker_starts_a_visible_clause(marker):
    masked, vault = mask_text(f"Plot 8, Sector 3, {marker} Library, 411014")
    assert masked == f"[ADDR_LINE_1], {marker} Library, 411014"
    assert vault == {"[ADDR_LINE_1]": "Plot 8, Sector 3"}


@pytest.mark.parametrize("suffix", ["411014", "PIN CODE 411014", "PIN 411014", "PINCODE 411014"])
def test_address_mask_stops_before_pincode(suffix):
    assert mask_text(f"House 45, Sector 2, {suffix}")[0] == f"[ADDR_LINE_1], {suffix}"


@pytest.mark.parametrize("command", ["STOP", "unsubscribe", "opt out", "stop messaging me"])
def test_explicit_opt_out_commands(command):
    from app.safety.guards import is_stop_opt_out

    assert is_stop_opt_out(command)


@pytest.mark.parametrize("complaint", ["You are useless, stop wasting my time", "stop calling me stupid"])
def test_turn_one_hostility_is_not_an_opt_out(db, complaint):
    from app.safety.guards import is_stop_opt_out

    assert not is_stop_opt_out(complaint)
    cid = begin(db)
    tms = AsyncMock()
    llm = AsyncMock()
    llm.generate.return_value = LLMResult(decision("close_politely"), "mock", "offline", 1, 1, 0, False)
    result = asyncio.run(process_customer_message(db, cid, complaint, tms, llm, NOW))
    llm.generate.assert_awaited_once()
    assert "including the first" in llm.generate.await_args.args[0]
    assert result["status"] == "closed" and result["action"] == "close_politely"
    assert "delivery support" in result["messages"][0]["text"]
    tms.record_opt_out.assert_not_awaited()
    tms.confirm_rto.assert_not_awaited()
    assert query(db, "SELECT opted_out FROM shipments")[0][0] == 0

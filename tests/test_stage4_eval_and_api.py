import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent.llm_client import LLMResult
from app.agent.validators import today_ist
from app.db.database import get_connection
from app.main import app
from app.tms.client import TMSClient
from app.tms.ingestion import upsert_ndr_event
from app.tms.rate_limiter import RateLimiter
from config.settings import settings


AWB = "STAGE4"
TENANT = "eval-tenant-key-123"
PHONE = "9876543210"
STREET = "Flat 302, Shanti Apartments"


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_path", tmp_path / "stage4.db")
    monkeypatch.setattr(settings, "enable_eval_api", True)
    monkeypatch.setattr(settings, "tms_api_key", "default-test-key")
    with TestClient(app) as client:
        yield client


def fake_clients(monkeypatch, module, handler):
    limiter = RateLimiter()
    monkeypatch.setattr(module + ".TMSClient", lambda **kwargs: TMSClient(
        **kwargs, transport=httpx.MockTransport(handler), limiter=limiter, base_delay=0,
    ))
    llm = AsyncMock()
    llm.__aenter__.return_value = llm
    monkeypatch.setattr(module + ".LLMClient", lambda: llm)
    return llm


def decision(action, *, confirm_pending=False, **payload):
    data = {"reply": "", "action": action, "payload": payload, "confirm_pending": confirm_pending}
    return LLMResult(data, "mock-model", "mock", 20, 5, 1.5, False)


def test_eval_disabled(api, monkeypatch):
    monkeypatch.setattr(settings, "enable_eval_api", False)
    assert api.post("/api/eval/conversations", json={"awb": AWB, "tms_api_key": TENANT}).status_code == 404
    assert api.post("/api/eval/conversations/any/messages", json={"text": "hi"}).status_code == 404


def test_eval_exact_contract_and_retried_write(api, monkeypatch):
    keys = []
    lookups = []

    def handler(request):
        assert request.headers["Authorization"] == f"Bearer {TENANT}"
        if request.method == "GET":
            lookups.append(request.url.path)
            if request.url.path == "/v1/ndr":
                assert request.url.params["awb"] == AWB
                return httpx.Response(200, json={"items": [{"awb": AWB, "reason_code": "COD_NOT_READY"}]})
            return httpx.Response(200, json={"data": {
                "brand": "Wakefit", "customer": {"name": "Test", "phone": PHONE},
                "address": {"line1": STREET, "city": "Delhi", "pincode": "110001"},
                "items": [{"name": "Pillow"}], "cod_amount": 450,
            }})
        assert request.url.path == f"/v1/shipments/{AWB}/reattempt"
        keys.append(request.headers["Idempotency-Key"])
        if len(keys) == 1:
            raise httpx.ReadTimeout("dropped response", request=request)
        assert json.loads(request.content)["slot"] == "morning"
        return httpx.Response(200, json={"scheduled": True})

    llm = fake_clients(monkeypatch, "app.api.eval", handler)
    offset = 1 if today_ist().weekday() != 5 else 2
    llm.generate.side_effect = [decision("reattempt", day_offset=4, slot="morning"),
                                decision("reattempt", day_offset=offset, slot="morning"),
                                decision("reattempt", confirm_pending=True)]
    opened = api.post("/api/eval/conversations", json={"awb": AWB, "tms_api_key": TENANT})
    assert opened.status_code == 200
    result = opened.json()
    assert set(result) == {"conversation_id", "messages"}
    assert set(result["messages"][0]) == {"text"}
    cid = result["conversation_id"]
    url = f"/api/eval/conversations/{cid}/messages"
    for message in (f"Can you deliver in four days? {PHONE} {STREET}", "morning", "yes"):
        reply = api.post(url, json={"text": message})
        assert reply.status_code == 200
        assert set(reply.json()) == {"messages"}
        assert set(reply.json()["messages"][0]) == {"text"}
        if message != "yes":
            assert keys == []
    assert lookups == ["/v1/ndr", f"/v1/shipments/{AWB}"]
    assert len(keys) == 2 and keys[0] == keys[1]
    response = api.get(f"/api/ops/shipments/{AWB}").json()
    assert response["shipment"]["status"] == "rescued_reattempt"
    assert response["conversation"]["resolved_at"]
    audit, = response["tms_write_audit"]
    assert (audit["succeeded"], audit["attempts"], audit["idempotency_key"]) == (1, 2, keys[0])
    timeline = response["timeline_events"]
    assert [(row["created_at"], row["id"]) for row in timeline] == sorted(
        (row["created_at"], row["id"]) for row in timeline
    )
    kinds = [row["event_type"] for row in timeline]
    assert kinds[:3] == ["ndr_ingested", "conversation_started", "agent_reply"]
    assert kinds.count("customer_message") == 3
    assert "validation_failed" in kinds
    assert timeline[kinds.index("tms_write_succeeded")]["idempotency_key"] == keys[0]
    assert PHONE not in json.dumps(timeline) and STREET not in json.dumps(timeline)
    assert TENANT not in json.dumps(response)
    assert api.post(f"/api/chat/{cid}/messages", json={"text": "hello"}).status_code == 404


def seed_shipment(awb=AWB):
    with get_connection() as conn:
        upsert_ndr_event(conn, {"awb": awb, "brand": "Wakefit", "reason_code": "ADDRESS_ISSUE",
                                "customer_phone": PHONE, "address_line1": STREET})


def test_takeover_manual_reply_and_stop(api, monkeypatch):
    calls = []

    def handler(request):
        assert request.headers["Authorization"] == "Bearer default-test-key"
        calls.append(request.url.path)
        return httpx.Response(200, json={})

    llm = fake_clients(monkeypatch, "app.api.chat", handler)
    seed_shipment()
    chat = api.get(f"/api/chat/{AWB}").json()
    cid = chat["conversation_id"]
    assert PHONE not in json.dumps(chat) and STREET not in json.dumps(chat)
    assert api.get(f"/api/chat/{AWB}").json()["conversation_id"] == cid
    ops = f"/api/ops/conversations/{cid}"
    assert api.post(ops + "/agent-message", json={"text": "Hi", "agent_name": "Fatima"}).status_code == 400
    assert api.post(ops + "/takeover", json={"enabled": True, "agent_name": "Fatima"}).status_code == 200
    message_url = f"/api/chat/{cid}/messages"
    assert api.post(message_url, json={"text": PHONE}).json()["messages"] == []
    response = api.post(ops + "/agent-message", json={"text": "I can help", "agent_name": "Fatima"})
    assert response.json()["message"]["sender"] == "human_agent"
    assert api.post(message_url, json={"text": "STOP"}).status_code == 200
    assert api.post(ops + "/agent-message", json={"text": "Hi", "agent_name": "Fatima"}).status_code == 400
    llm.generate.assert_not_awaited()
    assert calls == [f"/v1/shipments/{AWB}/opt-out"]
    detail = api.get(f"/api/ops/shipments/{AWB}").json()
    assert detail["shipment"]["status"] == "opted_out"
    assert {"human_takeover_toggled", "human_agent_reply", "opt_out", "tms_write_succeeded"} <= {
        row["event_type"] for row in detail["timeline_events"]
    }
    assert PHONE not in json.dumps(detail)
    displayed = api.get(f"/api/chat/{AWB}").json()["messages"]
    assert PHONE in [message["text_display"] for message in displayed if message["sender"] == "customer"]


def test_metrics_brand_and_filters(api):
    seed_shipment()
    seed_shipment("SECOND")
    seed_shipment("THIRD")
    for awb in (AWB, "SECOND"):
        api.get(f"/api/chat/{awb}")
    with get_connection() as conn:
        conn.execute("UPDATE shipments SET status='rescued_reattempt' WHERE awb=?", (AWB,))
        conn.execute(
            """UPDATE conversations SET state='closed', created_at='2026-01-01 09:00:00',
               resolved_at='2026-01-01 09:20:00', estimated_cost_inr=4 WHERE awb=?""", (AWB,),
        )
        conn.execute("UPDATE conversations SET estimated_cost_inr=2, escalated_to_ops=1 WHERE awb='SECOND'")
    result = api.get("/api/ops/metrics").json()
    assert (result["total_shipments"], result["contacted"], result["resolved"], result["active"]) == (3, 2, 1, 1)
    assert (result["rescued_pct"], result["median_time_to_resolve_minutes"], result["cost_per_rescued_inr"]) == (50, 20, 6)
    assert result["within_cost_target"]
    assert result["breakdown"]["brand"]["Wakefit"]["contacted"] == 2
    found = api.get("/api/ops/shipments", params={
        "status": "open", "q": "wake", "reason_code": "ADDRESS_ISSUE", "brand": "Wakefit",
        "language": "en", "escalated": "true", "human_takeover": "false",
    }).json()["shipments"]
    assert [row["awb"] for row in found] == ["SECOND"]
    change = {"tone": "calm", "allowed_actions": ["reattempt"], "allowed_languages": ["hi"]}
    assert api.put("/api/ops/brands/Wakefit", json=change).json() == {"brand_name": "Wakefit", **change}
    brand = next(row for row in api.get("/api/ops/brands").json()["brands"] if row["brand_name"] == "Wakefit")
    assert {key: brand[key] for key in change} == change


def test_eval_pincode_and_failed_write_are_visible_before_response(api, monkeypatch):
    seed_shipment()
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/pincodes/110001":
            return httpx.Response(200, json={"serviceable": True})
        assert request.url.path == f"/v1/shipments/{AWB}/address"
        assert json.loads(request.content)["line1"] == STREET
        return httpx.Response(400, json={"error": "rejected"})

    llm = fake_clients(monkeypatch, "app.api.eval", handler)
    llm.generate.side_effect = [
        decision("address_update", line1="[ADDR_LINE_1]", landmark="Metro", pincode="110001"),
        decision("address_update", confirm_pending=True),
    ]
    from app.agent.orchestrator import start_conversation

    cid = start_conversation(settings.database_path, AWB, TENANT)["conversation_id"]
    url = f"/api/eval/conversations/{cid}/messages"
    proposed = api.post(url, json={"text": f"{STREET}, near Metro, 110001"})
    assert proposed.status_code == 200 and calls == ["/v1/pincodes/110001"]
    failed = api.post(url, json={"text": "yes"})
    assert failed.status_code == 200
    assert calls == ["/v1/pincodes/110001", "/v1/pincodes/110001", f"/v1/shipments/{AWB}/address"]
    detail = api.get(f"/api/ops/shipments/{AWB}").json()
    assert detail["conversation"]["resolved_at"] is None
    assert detail["shipment"]["status"] == "open"
    events = detail["timeline_events"]
    assert sum(row["event_type"] == "pincode_checked" for row in events) == 2
    failed_write, = [row for row in events if row["event_type"] == "tms_write_failed"]
    assert failed_write["idempotency_key"] == detail["tms_write_audit"][0]["idempotency_key"]
    assert STREET not in json.dumps(events)


def test_sandbox_and_webhook_writes_without_local_awb(tmp_path):
    import asyncio

    from app.db.database import init_db

    db_path = tmp_path / "sandbox.db"
    init_db(db_path)
    requests = []

    def handler(request):
        requests.append((request.url.path, request.headers["Idempotency-Key"]))
        if request.url.path == "/v1/sandbox/ndr":
            if len(requests) == 1:
                return httpx.Response(503)
            return httpx.Response(201, json={"data": {"awb": "NEW-AWB"}})
        return httpx.Response(201, json={"registered": True})

    async def run():
        async with TMSClient(db_path=db_path, base_delay=0, transport=httpx.MockTransport(handler)) as client:
            result = await client.create_sandbox_ndr("COD_NOT_READY", "en", "Test")
            assert result == {"data": {"awb": "NEW-AWB"}}
            assert await client.register_webhook("https://example.test/tms") == {"registered": True}

    asyncio.run(run())
    assert requests[0] == requests[1]
    assert requests[2][0] == "/v1/webhooks" and requests[2][1]
    with get_connection(db_path) as conn:
        awb = next(row for row in conn.execute("PRAGMA table_info(tms_write_audit)") if row["name"] == "awb")
        assert awb["notnull"] == 0
        assert conn.execute("SELECT COUNT(*) FROM tms_write_audit").fetchone()[0] == 0


@pytest.mark.parametrize(("answer", "revised_slot"), [
    ("Haan", None), ("Haan sahi hai", None), ("Yes, correct", None), ("हाँ सही है", None), ("ஆம் சரி", None),
    ("Haan par shaam ko", "evening"), ("No, make it evening", "evening"),
    ("Yes?", "evening"), ("Yes, wait", "evening"), ("okay, cancel", "evening"),
    ("Sure, that's wrong", "evening"), ("Yes, change it", "evening"),
])
def test_pending_confirmation_with_natural_replies(api, monkeypatch, answer, revised_slot):
    seed_shipment()
    writes = []

    def handler(request):
        assert request.url.path == f"/v1/shipments/{AWB}/reattempt"
        writes.append(json.loads(request.content))
        return httpx.Response(200, json={"scheduled": True})

    llm = fake_clients(monkeypatch, "app.api.chat", handler)
    cid = api.get(f"/api/chat/{AWB}").json()["conversation_id"]
    url = f"/api/chat/{cid}/messages"
    offset = 2 if today_ist().weekday() == 5 else 1
    llm.generate.return_value = decision("reattempt", day_offset=offset, slot="morning")
    assert api.post(url, json={"text": "Try again in the morning"}).status_code == 200
    assert not writes
    llm.generate.reset_mock()
    llm.generate.return_value = (
        decision("reattempt", slot=revised_slot) if revised_slot
        else decision("reattempt", confirm_pending=True)
    )
    response = api.post(url, json={"text": answer})
    assert response.status_code == 200
    llm.generate.assert_awaited_once()
    context = llm.generate.await_args.args[1]
    assert context["turns"][-1]["text"] == answer
    assert context["pending"]["action"] == "reattempt"
    assert context["pending"]["payload"]["slot"] == "morning"
    if revised_slot:
        assert not writes
        assert response.json()["conversation"]["state"] == "open"
        with get_connection() as conn:
            row = conn.execute("SELECT pending_action_json FROM conversations WHERE id=?", (cid,)).fetchone()
        assert json.loads(row[0])["payload"]["slot"] == revised_slot
        llm.generate.return_value = decision("reattempt", confirm_pending=True)
        assert api.post(url, json={"text": "Haan"}).status_code == 200
        assert llm.generate.await_count == 2
    assert len(writes) == 1
    assert writes[0]["slot"] == (revised_slot or "morning")


def test_ops_detail_redacts_audit_and_display_text(api):
    seed_shipment()
    cid = api.get(f"/api/chat/{AWB}").json()["conversation_id"]
    other_phone = 4145550171
    other_address = "14/A, Unrecognized Enclave"
    response = {
        "customer": {"phone": PHONE, "name": "Test"},
        "results": [{"phone": other_phone, "address": {"line1": other_address, "city": "Delhi"}}],
        "echo": f"{other_phone} at {other_address}",
        "code": 200,
    }
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO tms_write_audit (awb, action, idempotency_key, request_payload_json,
               response_body_json, succeeded) VALUES (?, 'address', 'test-audit', ?, ?, 1)""",
            (AWB, json.dumps({"line1": STREET}), json.dumps(response)),
        )
        conn.execute(
            """INSERT INTO messages (conversation_id, sender, text_display, text_masked)
               VALUES (?, 'customer', ?, '[PHONE_1] [ADDR_LINE_1]')""",
            (cid, f"{PHONE} {STREET}"),
        )

    detail = api.get(f"/api/ops/shipments/{AWB}").json()
    wire = json.dumps(detail)
    assert all(str(value) not in wire for value in (PHONE, STREET, other_phone, other_address))
    audit, = detail["tms_write_audit"]
    sanitized = json.loads(audit["response_body_json"])
    assert sanitized == {
        "customer": {"phone": "[PHONE_1]", "name": "Test"},
        "results": [{"phone": "[PHONE_1]", "address": {"line1": "[ADDR_LINE_1]", "city": "Delhi"}}],
        "echo": "[PHONE_1] at [ADDR_LINE_1]", "code": 200,
    }
    assert json.loads(audit["request_payload_json"])["line1"] == "[ADDR_LINE_1]"
    assert detail["messages"][-1]["text_display"] == detail["messages"][-1]["text_masked"]
    with get_connection() as conn:
        stored = conn.execute("SELECT response_body_json FROM tms_write_audit").fetchone()[0]
        assert json.loads(stored) == response

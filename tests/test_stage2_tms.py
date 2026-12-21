import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from app.db.database import get_connection, init_db
from app.main import app
from app.tms.client import TMSClient
from app.tms.ingestion import poll_open_ndrs, upsert_ndr_event
from app.tms.rate_limiter import RateLimiter
from config.settings import settings


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "stage2.db"
    monkeypatch.setattr(settings, "database_path", path)
    init_db(path)
    return path


def client_for(handler, **kwargs):
    return TMSClient(transport=httpx.MockTransport(handler), limiter=RateLimiter(), base_delay=0.001, **kwargs)


def event(awb):
    return {"awb": awb, "brand": "Plum", "reason_code": "COD_NOT_READY"}


def test_pagination():
    seen = []

    def handler(request):
        assert request.url.path == "/v1/ndr"
        assert request.url.params["status"] == "open"
        assert request.headers["X-API-Key"] == "eval-key"
        page = int(request.url.params["page"])
        seen.append(page)
        return httpx.Response(200, json={"items": [event(str(page))], "next_page": page + 1 if page < 3 else None})

    async def run():
        async with client_for(handler) as client:
            return [record["awb"] async for record in client.iter_all_ndrs(api_key="eval-key")]

    assert asyncio.run(run()) == ["1", "2", "3"]
    assert seen == [1, 2, 3]


def test_429_retry_after(monkeypatch):
    retries = []
    requests = 0

    async def sleep(seconds):
        retries.append(seconds)

    monkeypatch.setattr("app.tms.client.asyncio.sleep", sleep)

    def handler(request):
        nonlocal requests
        requests += 1
        if requests == 1:
            return httpx.Response(429, headers={"Retry-After": "0.05"})
        return httpx.Response(200, json=[])

    async def run():
        async with client_for(handler) as client:
            assert await client.list_ndrs(api_key="pilot-key") == []
            assert await client.list_ndrs(api_key="eval-key") == []
            return client.limiter.snapshot()

    telemetry = list(asyncio.run(run()).values())
    assert requests == 3
    assert retries == [0.05]
    assert [(row["total_requests"], row["http_429"]) for row in telemetry] == [(2, 1), (1, 0)]


def test_server_retries(monkeypatch):
    delays = []
    statuses = iter([500, 500, 200])

    async def sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr("app.tms.client.asyncio.sleep", sleep)
    monkeypatch.setattr("app.tms.client.random.uniform", lambda start, end: 0)

    def handler(request):
        return httpx.Response(next(statuses), json={"awb": "123"})

    async def run():
        async with client_for(handler) as client:
            assert await client.get_shipment("123") == {"awb": "123"}
            return next(iter(client.limiter.snapshot().values()))

    assert asyncio.run(run())["server_retries"] == 2
    assert delays == [0.001, 0.002]


def test_dropped_response_and_cached_write(db_path):
    awb = "123"
    with get_connection(db_path) as conn:
        upsert_ndr_event(conn, event(awb))
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    date = today + timedelta(days=1) if today.weekday() == 6 else today
    keys = []

    def handler(request):
        keys.append(request.headers["Idempotency-Key"])
        assert request.url.path == "/v1/shipments/123/reattempt"
        assert json.loads(request.content) == {"date": date.isoformat(), "slot": "morning", "note": ""}
        if len(keys) == 1:
            raise httpx.ReadTimeout("response dropped", request=request)
        return httpx.Response(200, json={"scheduled": True})

    async def run():
        async with client_for(handler, db_path=db_path) as client:
            assert await client.schedule_reattempt(awb, date, "morning") == {"scheduled": True}
            assert await client.schedule_reattempt(awb, date.isoformat(), "morning") == {"scheduled": True}
            return next(iter(client.limiter.snapshot().values()))

    assert asyncio.run(run())["connection_retries"] == 1
    assert len(keys) == 2 and keys[0] == keys[1]
    assert keys[0].startswith("ndr-123-reattempt-")
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT awb, succeeded, attempts, response_status FROM tms_write_audit").fetchall()
        assert [tuple(row) for row in rows] == [(awb, 1, 2, 200)]


@pytest.mark.parametrize(("pincode", "serviceable"), [("122001", True), ("999999", False)])
def test_pincode_serviceability(pincode, serviceable):
    raw = {"pincode": pincode, "serviceable": serviceable}

    def handler(request):
        assert request.url.path == f"/v1/pincodes/{pincode}"
        return httpx.Response(200, json=raw)

    async def run():
        async with client_for(handler) as client:
            return await client.check_pincode(pincode)

    assert asyncio.run(run()) == {**raw, "raw": raw}


def test_webhook_and_poller_deduplicate(db_path):
    awb = "123"
    with TestClient(app) as api:
        response = api.post("/api/webhooks/tms", json={"event": "ndr.created", "data": event(awb)})
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "awb": awb}
        assert api.get("/api/tms/health").status_code == 200

    with get_connection(db_path) as conn:
        conn.execute("UPDATE shipments SET opted_out=1, human_takeover=1 WHERE awb=?", (awb,))

    def handler(request):
        return httpx.Response(200, json=[{**event(awb), "courier_remark": "Updated"}])

    async def run():
        async with client_for(handler) as client:
            return await poll_open_ndrs(client, db_path)

    assert asyncio.run(run()) == {"fetched": 1, "newly_ingested": 0, "skipped_duplicates": 1}
    with get_connection(db_path) as conn:
        shipments = conn.execute("SELECT awb, opted_out, human_takeover, courier_remark FROM shipments").fetchall()
        assert [tuple(row) for row in shipments] == [(awb, 1, 1, "Updated")]
        timeline = conn.execute("SELECT awb, metadata_json FROM timeline_events WHERE event_type='ndr_ingested'").fetchall()
        assert [(row[0], json.loads(row[1])) for row in timeline] == [(awb, {"source": "webhook"})]


def test_sliding_window_is_independent_per_key(monkeypatch):
    from types import SimpleNamespace

    now = 0.0
    waits = []

    async def sleep(seconds):
        nonlocal now
        waits.append(seconds)
        now += seconds

    monkeypatch.setattr("app.tms.rate_limiter.time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr("app.tms.rate_limiter.asyncio.sleep", sleep)

    async def run():
        limiter = RateLimiter(limit=1)
        await limiter.acquire("pilot-key")
        await limiter.acquire("eval-key")
        assert waits == []
        await limiter.acquire("pilot-key")
        return list(limiter.snapshot().values())

    pilot, evaluation = asyncio.run(run())
    assert waits == [60]
    assert (pilot["total_requests"], pilot["requests_last_60s"]) == (2, 1)
    assert (evaluation["total_requests"], evaluation["requests_last_60s"]) == (1, 0)


def test_failed_write_is_audited_and_can_be_retried(db_path):
    keys = []
    with get_connection(db_path) as conn:
        upsert_ndr_event(conn, event("123"))

    def handler(request):
        keys.append(request.headers["Idempotency-Key"])
        assert request.url.path == "/v1/shipments/123/opt-out"
        status = 503 if len(keys) == 1 else 200
        return httpx.Response(status, json={"opted_out": status == 200})

    async def run():
        async with client_for(handler, db_path=db_path, max_retries=0) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await client.record_opt_out("123")
            with get_connection(db_path) as conn:
                row = conn.execute("SELECT attempts, response_status, succeeded FROM tms_write_audit").fetchone()
                assert tuple(row) == (1, 503, 0)
            assert await client.record_opt_out("123") == {"opted_out": True}

    asyncio.run(run())
    assert len(keys) == 2 and keys[0] == keys[1]
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT awb, attempts, response_status, succeeded FROM tms_write_audit").fetchall()
        assert [tuple(row) for row in rows] == [("123", 1, 200, 1)]


def test_stage1_audit_migration_preserves_rows(db_path):
    from app.db.database import AUDIT_SCHEMA

    with get_connection(db_path) as conn:
        upsert_ndr_event(conn, event("123"))
        conn.execute("DROP TABLE tms_write_audit")
        conn.execute(AUDIT_SCHEMA.replace("awb TEXT REFERENCES", "awb TEXT NOT NULL REFERENCES"))
        conn.execute(
            "INSERT INTO tms_write_audit (awb, action, idempotency_key, succeeded) VALUES (?, ?, ?, ?)",
            ("123", "reattempt", "stage1-key", 1),
        )
    init_db(db_path)
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT awb, idempotency_key, succeeded FROM tms_write_audit").fetchone()
        assert tuple(row) == ("123", "stage1-key", 1)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

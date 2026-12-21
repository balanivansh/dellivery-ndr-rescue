import csv
import io

import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.agent.orchestrator import start_conversation
from app.db.database import get_connection
from app.sheets import sync
from app.tms.ingestion import upsert_ndr_event
from config.settings import settings

PHONE = "9876543210"
STREET = "Flat 302, Orchid Apartments"


@pytest.fixture
def browser(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_path", tmp_path / "stage5.db")
    monkeypatch.setattr(settings, "google_sheets_spreadsheet_id", "")
    monkeypatch.setattr(settings, "google_sheets_webhook_url", "")
    monkeypatch.setattr(settings, "google_sheets_webhook_token", "")
    with TestClient(main.app) as client:
        yield client


def put_shipment(awb, **fields):
    with get_connection() as conn:
        upsert_ndr_event(conn, {
            "awb": awb, "brand": "Wakefit", "reason_code": "ADDRESS_ISSUE",
            "cod_amount": 250, "customer_phone": PHONE, "address_line1": STREET, **fields,
        })


def seed_queue():
    for awb in ("ESCALATED", "REMINDER", "OPTEDOUT", "UNTOUCHED"):
        put_shipment(awb)
    for awb in ("ESCALATED", "REMINDER", "OPTEDOUT"):
        start_conversation(settings.database_path, awb)
    with get_connection() as conn:
        conn.execute("UPDATE conversations SET escalated_to_ops=1 WHERE awb IN ('ESCALATED','OPTEDOUT')")
        conn.execute("UPDATE conversations SET reminder_sent=1 WHERE awb='REMINDER'")
        conn.execute("UPDATE shipments SET opted_out=1 WHERE awb='OPTEDOUT'")


def test_csv_contains_only_escalations_and_open_attention(browser):
    seed_queue()
    response = browser.get("/api/ops/escalations.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert 'filename="ndr-escalations.csv"' in response.headers["content-disposition"]
    reader = csv.DictReader(io.StringIO(response.text))
    assert reader.fieldnames == [
        "awb", "brand", "reason_code", "language", "status", "cod_amount",
        "escalated_to_ops", "reminder_sent", "updated_at",
    ]
    rows = {row["awb"]: row for row in reader}
    assert set(rows) == {"ESCALATED", "REMINDER"}
    assert rows["ESCALATED"]["escalated_to_ops"] == "1"
    assert rows["REMINDER"]["reminder_sent"] == "1"
    assert PHONE not in response.text and STREET not in response.text


def test_sheets_fallback_matches_csv_row_count(browser):
    seed_queue()
    response = browser.post("/api/ops/sheets/sync")
    assert response.status_code == 200
    assert response.json() == {
        "mode": "csv_fallback", "synced_rows": 2,
        "message": "Google Sheets not configured; use CSV download.",
    }


def test_configured_sheets_sends_only_export_columns(browser, monkeypatch):
    import json

    seed_queue()
    monkeypatch.setattr(settings, "google_sheets_spreadsheet_id", "test-id")
    monkeypatch.setattr(settings, "google_sheets_webhook_url", "https://example.test/escalations")
    monkeypatch.setattr(settings, "google_sheets_webhook_token", "test-token")
    async_client = httpx.AsyncClient
    sent = []

    def webhook(request):
        assert request.headers["Authorization"] == "Bearer test-token"
        assert request.url.path == "/escalations"
        content = request.content.decode()
        assert PHONE not in content and STREET not in content
        sent.append(json.loads(content))
        return httpx.Response(200)

    monkeypatch.setattr(sync.httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(webhook), **kwargs,
    ))
    assert browser.post("/api/ops/sheets/sync").json()["synced_rows"] == 2
    payload, = sent
    assert payload["spreadsheet_id"] == "test-id"
    assert payload["headers"] == list(sync.COLUMNS)
    assert {row[0] for row in payload["rows"]} == {"ESCALATED", "REMINDER"}


def test_spa_fallback_keeps_backend_paths(browser, tmp_path, monkeypatch):
    index = tmp_path / "index.html"
    index.write_text("<!doctype html><title>Stage 5 fixture</title>", encoding="utf-8")
    monkeypatch.setattr(main, "FRONTEND_DIST", tmp_path)
    for path in ("/", "/ops", "/chat/TESTAWB"):
        response = browser.get(path)
        assert response.status_code == 200
        assert response.text == index.read_text()
    for method in ("GET", "POST"):
        missing = browser.request(method, "/api/nonexistent")
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Not found"}
    assert browser.get("/health").json()["status"] == "ok"
    assert browser.get("/api/chat/TESTAWB").status_code == 404


def test_customer_reload_exposes_resolved_state_without_pii(browser):
    put_shipment("TESTAWB")
    cid = browser.get("/api/chat/TESTAWB").json()["conversation_id"]
    with get_connection() as conn:
        conn.execute("UPDATE conversations SET state='closed', resolved_at=CURRENT_TIMESTAMP WHERE id=?", (cid,))
    response = browser.get("/api/chat/TESTAWB")
    assert response.json()["conversation"]["state"] == "closed"
    assert response.json()["conversation"]["resolved_at"]
    assert PHONE not in response.text and STREET not in response.text

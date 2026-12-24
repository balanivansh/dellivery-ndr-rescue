import pytest
from fastapi.testclient import TestClient

from app.db.database import get_connection, init_db
from app.main import app
from config.settings import settings


@pytest.fixture
def demo_paths(tmp_path, monkeypatch):
    source = tmp_path / "demo_seed.db"
    target = tmp_path / "active.db"
    monkeypatch.setattr(settings, "demo_seed_db_path", source)
    monkeypatch.setattr(settings, "database_path", target)
    init_db(source)
    with get_connection(source) as conn:
        insert_shipment(conn, "DEMO-AWB")
        conn.execute("INSERT INTO conversations (id, awb, language) VALUES ('demo-chat', 'DEMO-AWB', 'en')")
        conn.execute("""
            INSERT INTO messages (conversation_id, sender, text_display, text_masked)
            VALUES ('demo-chat', 'agent', 'Demo opener', 'Demo opener')
        """)
    return source, target


def insert_shipment(conn, awb):
    conn.execute("INSERT INTO shipments (awb, brand, reason_code) VALUES (?, 'default', 'ADDRESS_ISSUE')", (awb,))


def test_startup_seeds_empty_database(demo_paths, monkeypatch):
    source, target = demo_paths
    original = source.read_bytes()
    monkeypatch.setattr(settings, "auto_seed_demo_on_empty", True)
    init_db(target)

    with TestClient(app) as client:
        assert client.get("/api/ops/metrics").json()["total_shipments"] == 1
        chat = client.get("/api/chat/DEMO-AWB").json()
        assert chat["conversation_id"] == "demo-chat"
        assert chat["messages"][0]["text_display"] == "Demo opener"

    assert source.read_bytes() == original


def test_startup_preserves_nonempty_database(demo_paths, monkeypatch):
    _, target = demo_paths
    monkeypatch.setattr(settings, "auto_seed_demo_on_empty", True)
    init_db(target)
    with get_connection(target) as conn:
        insert_shipment(conn, "LIVE-AWB")

    with TestClient(app) as client:
        shipments = client.get("/api/ops/shipments").json()["shipments"]
        assert [shipment["awb"] for shipment in shipments] == ["LIVE-AWB"]
        assert client.get("/api/chat/DEMO-AWB").status_code == 404


def test_startup_leaves_test_database_empty_by_default(demo_paths, monkeypatch):
    monkeypatch.setattr(settings, "auto_seed_demo_on_empty", None)

    with TestClient(app) as client:
        assert client.get("/api/ops/metrics").json()["total_shipments"] == 0

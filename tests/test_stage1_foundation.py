from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from app.db.database import get_connection, init_db
from app.db.seed import seed_brands
from app.main import app
from config.settings import PROJECT_ROOT, settings


def test_schema_and_seed(tmp_path: Path):
    db_path = tmp_path / "foundation.db"
    init_db(db_path)
    init_db(db_path)
    seed_brands(db_path)
    seed_brands(db_path)
    with get_connection(db_path) as connection:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"shipments", "conversations", "messages", "timeline_events", "tms_write_audit", "brand_configs"} <= names
        assert connection.execute("SELECT COUNT(*) FROM brand_configs").fetchone()[0] == 5
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_yaml_and_opener_coverage():
    paths = [PROJECT_ROOT / "config/models.yaml", PROJECT_ROOT / "config/brands.yaml", *(PROJECT_ROOT / "prompts").glob("*.yaml")]
    for path in paths:
        with path.open(encoding="utf-8") as source:
            assert yaml.safe_load(source)
    with (PROJECT_ROOT / "prompts/openers.yaml").open(encoding="utf-8") as source:
        openers = yaml.safe_load(source)
    assert set(openers) == {"ADDRESS_ISSUE", "COD_NOT_READY", "CUSTOMER_NOT_REACHABLE", "CUSTOMER_REFUSED", "FUTURE_DELIVERY_REQUESTED"}
    assert all(set(messages) == {"en", "hinglish", "hi", "ta"} for messages in openers.values())


def test_health(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "database_path", tmp_path / "health.db")
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "model_chain_count": 4, "db_ready": True}

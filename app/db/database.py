import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.events import events
from config.settings import settings


class Connection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.updates = set()

    def notify(self, awb=None, *, chat=False):
        self.updates.add(("ops_updated", awb))
        if chat:
            self.updates.add(("chat_updated", awb))


@contextmanager
def get_connection(db_path: Path | str | None = None) -> Iterator[Connection]:
    path = Path(db_path or settings.database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, factory=Connection, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        yield connection
        connection.commit()
        events.publish(connection.updates)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS tms_write_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, awb TEXT REFERENCES shipments(awb) DEFAULT NULL,
    action TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
    request_payload_json TEXT, response_status INTEGER, response_body_json TEXT,
    attempts INTEGER NOT NULL DEFAULT 0, succeeded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


SCHEMA = """
CREATE TABLE IF NOT EXISTS shipments (
    awb TEXT PRIMARY KEY, ndr_id TEXT, brand TEXT NOT NULL, reason_code TEXT NOT NULL,
    courier_remark TEXT, attempt_no INTEGER, attempted_at TEXT, payment_mode TEXT,
    cod_amount NUMERIC, items_json TEXT, customer_name TEXT, customer_phone TEXT,
    preferred_language TEXT, address_line1 TEXT, city TEXT, pincode TEXT,
    status TEXT NOT NULL DEFAULT 'open', opted_out INTEGER NOT NULL DEFAULT 0,
    human_takeover INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, awb TEXT NOT NULL REFERENCES shipments(awb),
    tms_api_key_override TEXT, language TEXT, state TEXT NOT NULL DEFAULT 'open',
    pending_action_json TEXT, outcome_action TEXT, outcome_payload_json TEXT,
    reminder_sent INTEGER NOT NULL DEFAULT 0, escalated_to_ops INTEGER NOT NULL DEFAULT 0,
    total_input_tokens INTEGER NOT NULL DEFAULT 0,
    total_output_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_inr NUMERIC NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, resolved_at TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id), sender TEXT NOT NULL,
    text_display TEXT NOT NULL, text_masked TEXT NOT NULL, language TEXT,
    model_used TEXT, input_tokens INTEGER, output_tokens INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS llm_call_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    tier_index INTEGER NOT NULL, tier_label TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
    succeeded INTEGER NOT NULL CHECK (succeeded IN (0, 1)), error_reason TEXT,
    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
    estimated_cost_inr REAL NOT NULL, latency_ms REAL NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS timeline_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, awb TEXT NOT NULL REFERENCES shipments(awb),
    conversation_id TEXT REFERENCES conversations(id), event_type TEXT NOT NULL,
    summary TEXT NOT NULL, metadata_json TEXT, idempotency_key TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS brand_configs (
    brand_name TEXT PRIMARY KEY, tone TEXT NOT NULL, allowed_actions_json TEXT NOT NULL,
    allowed_languages_json TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS voice_calls (
    id TEXT PRIMARY KEY, awb TEXT NOT NULL REFERENCES shipments(awb),
    provider TEXT NOT NULL CHECK (provider IN ('twilio', 'simulator')),
    provider_call_sid TEXT,
    language TEXT NOT NULL CHECK (language IN ('hi-IN', 'en-IN')),
    status TEXT NOT NULL CHECK (status IN ('queued', 'ringing', 'in-progress', 'completed',
                                           'no-answer', 'busy', 'failed')),
    dtmf_or_speech TEXT, mapped_action TEXT, tms_idempotency_key TEXT,
    duration_seconds INTEGER NOT NULL DEFAULT 0, estimated_cost_inr REAL NOT NULL DEFAULT 0,
    scheduled_date TEXT NOT NULL,
    action_state TEXT CHECK (action_state IN ('processing', 'applied', 'failed')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS voice_calls_awb_idx ON voice_calls(awb, created_at);
""" + AUDIT_SCHEMA


def init_db(db_path: Path | str | None = None) -> None:
    with get_connection(db_path) as connection:
        connection.executescript(SCHEMA)
        connection.execute("BEGIN IMMEDIATE")
        columns = connection.execute("PRAGMA table_info(tms_write_audit)").fetchall()
        if any(column["name"] == "awb" and column["notnull"] for column in columns):
            # Rebuild legacy tables with the same nullable foreign key as fresh databases.
            connection.execute("ALTER TABLE tms_write_audit RENAME TO tms_write_audit_stage1")
            connection.execute(AUDIT_SCHEMA)
            connection.execute("""INSERT INTO tms_write_audit
                (id, awb, action, idempotency_key, request_payload_json, response_status,
                 response_body_json, attempts, succeeded, created_at)
                SELECT id, awb, action, idempotency_key, request_payload_json, response_status,
                       response_body_json, attempts, succeeded, created_at
                FROM tms_write_audit_stage1""")
            connection.execute("DROP TABLE tms_write_audit_stage1")

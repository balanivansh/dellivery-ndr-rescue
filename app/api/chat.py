from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from app.agent.llm_client import LLMClient
from app.agent.orchestrator import _item, process_customer_message, start_conversation
from app.db.database import get_connection
from app.db.timeline import record_event
from app.safety.pii_masker import mask_text
from app.tms.client import TMSClient
from config.settings import settings

def _no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/chat", dependencies=[Depends(_no_store)])


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1)


class ChatMessageRequest(MessageRequest):
    client_message_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


def _chat_snapshot(conn, shipment, cid):
    safe = {key: shipment[key] for key in ("brand", "cod_amount", "reason_code", "status", "opted_out", "human_takeover")}
    for key in ("brand", "reason_code"):
        safe[key] = mask_text(safe[key], shipment["customer_phone"], shipment["address_line1"])[0]
    safe["item"] = mask_text(_item(shipment), shipment["customer_phone"], shipment["address_line1"])[0]
    messages = conn.execute(
        """SELECT id, text_display, sender, created_at FROM messages
           WHERE conversation_id=? ORDER BY id""", (cid,),
    ).fetchall()
    conversation = conn.execute(
        "SELECT state, resolved_at FROM conversations WHERE id=?", (cid,),
    ).fetchone()
    return {**safe, "conversation_id": cid,
            "conversation": dict(conversation) if conversation else None,
            "messages": [dict(message) for message in messages]}


@router.get("/{awb}")
def get_chat(awb: str):
    path = settings.database_path
    with get_connection(path) as conn:
        row = conn.execute("SELECT * FROM shipments WHERE awb=?", (awb,)).fetchone()
        if row is None:
            raise HTTPException(404, "Shipment not found")
        existing = conn.execute(
            """SELECT id FROM conversations WHERE awb=? AND tms_api_key_override IS NULL
               ORDER BY rowid DESC LIMIT 1""", (awb,),
        ).fetchone()
    cid = existing["id"] if existing else start_conversation(path, awb, reuse_existing=True).get("conversation_id")
    with get_connection(path) as conn:
        conn.execute("BEGIN")
        shipment = conn.execute("SELECT * FROM shipments WHERE awb=?", (awb,)).fetchone()
        return _chat_snapshot(conn, shipment, cid)


@router.post("/{awb}/reopen")
def reopen_chat(awb: str):
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        shipment = conn.execute("SELECT * FROM shipments WHERE awb=?", (awb,)).fetchone()
        if shipment is None:
            raise HTTPException(404, "Shipment not found")
        if shipment["opted_out"]:
            raise HTTPException(400, "Customer has opted out")
        conversation = conn.execute(
            """SELECT id, state, resolved_at FROM conversations
               WHERE awb=? AND tms_api_key_override IS NULL ORDER BY rowid DESC LIMIT 1""", (awb,),
        ).fetchone()
        if conversation is None:
            raise HTTPException(404, "Conversation not found")
        cid = conversation["id"]
        if conversation["state"] == "closed" or conversation["resolved_at"]:
            conn.execute(
                """UPDATE conversations SET state='open', resolved_at=NULL, pending_action_json=NULL,
                   outcome_action=NULL, outcome_payload_json=NULL, reminder_sent=0, escalated_to_ops=0,
                   updated_at=CURRENT_TIMESTAMP WHERE id=?""", (cid,),
            )
            conn.execute(
                "UPDATE shipments SET status='open', updated_at=CURRENT_TIMESTAMP WHERE awb=?", (awb,),
            )
            last_message_id = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM messages WHERE conversation_id=?", (cid,),
            ).fetchone()[0]
            record_event(conn, awb, cid, "conversation_reopened", metadata={"after_message_id": last_message_id})
            shipment = conn.execute("SELECT * FROM shipments WHERE awb=?", (awb,)).fetchone()
        return _chat_snapshot(conn, shipment, cid)


@router.post("/{conversation_id}/messages")
async def send_message(conversation_id: str, payload: ChatMessageRequest):
    path = settings.database_path
    with get_connection(path) as conn:
        exists = conn.execute(
            "SELECT 1 FROM conversations WHERE id=? AND tms_api_key_override IS NULL", (conversation_id,),
        ).fetchone()
    if not exists:
        raise HTTPException(404, "Conversation not found")
    async with TMSClient(db_path=path, conversation_id=conversation_id) as tms, LLMClient() as llm:
        result = await process_customer_message(
            path, conversation_id, payload.text, tms, llm, client_message_id=payload.client_message_id,
        )
    with get_connection(path) as conn:
        conn.execute("BEGIN")
        row = conn.execute(
            """SELECT id, awb, state, language, outcome_action, reminder_sent, escalated_to_ops,
                      created_at, updated_at, resolved_at
               FROM conversations WHERE id=?""", (conversation_id,),
        ).fetchone()
        shipment = conn.execute("SELECT * FROM shipments WHERE awb=?", (row["awb"],)).fetchone()
        snapshot = _chat_snapshot(conn, shipment, conversation_id)
    return {"messages": result["messages"], "conversation": dict(row), "chat": snapshot}

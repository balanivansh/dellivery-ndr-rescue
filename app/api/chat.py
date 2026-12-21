from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.agent.llm_client import LLMClient
from app.agent.orchestrator import _item, process_customer_message, start_conversation
from app.db.database import get_connection
from app.safety.pii_masker import mask_text
from app.tms.client import TMSClient
from config.settings import settings

router = APIRouter(prefix="/api/chat")


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1)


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
    safe = {key: row[key] for key in ("brand", "cod_amount", "reason_code", "status", "opted_out", "human_takeover")}
    for key in ("brand", "reason_code"):
        safe[key] = mask_text(safe[key], row["customer_phone"], row["address_line1"])[0]
    safe["item"] = mask_text(_item(row), row["customer_phone"], row["address_line1"])[0]
    with get_connection(path) as conn:
        messages = conn.execute(
            """SELECT text_masked AS text_display, sender, created_at FROM messages
               WHERE conversation_id=? ORDER BY id""", (cid,),
        ).fetchall()
        conversation = conn.execute(
            "SELECT state, resolved_at FROM conversations WHERE id=?", (cid,),
        ).fetchone()
    return {**safe, "conversation_id": cid,
            "conversation": dict(conversation) if conversation else None,
            "messages": [dict(message) for message in messages]}


@router.post("/{conversation_id}/messages")
async def send_message(conversation_id: str, payload: MessageRequest):
    path = settings.database_path
    with get_connection(path) as conn:
        exists = conn.execute(
            "SELECT 1 FROM conversations WHERE id=? AND tms_api_key_override IS NULL", (conversation_id,),
        ).fetchone()
    if not exists:
        raise HTTPException(404, "Conversation not found")
    async with TMSClient(db_path=path, conversation_id=conversation_id) as tms, LLMClient() as llm:
        result = await process_customer_message(path, conversation_id, payload.text, tms, llm)
    with get_connection(path) as conn:
        row = conn.execute(
            """SELECT id, awb, state, language, outcome_action, reminder_sent, escalated_to_ops,
                      created_at, updated_at, resolved_at
               FROM conversations WHERE id=?""", (conversation_id,),
        ).fetchone()
    return {"messages": result["messages"], "conversation": dict(row)}

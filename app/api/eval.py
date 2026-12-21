import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.agent.llm_client import LLMClient
from app.agent.orchestrator import process_customer_message, start_conversation
from app.api.chat import MessageRequest
from app.db.database import get_connection
from app.tms.client import TMSClient
from app.tms.ingestion import upsert_ndr_event
from config.settings import settings


def require_eval():
    if not settings.enable_eval_api:
        raise HTTPException(404, "Not found")


router = APIRouter(prefix="/api/eval", dependencies=[Depends(require_eval)])


class EvalStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    awb: str = Field(min_length=1)
    tms_api_key: str = Field(min_length=1)


def _shipment_fields(raw):
    fields = {**_unwrap(raw.get("shipment")), **raw}
    for section, aliases in {
        "customer": {"name": "customer_name", "phone": "customer_phone", "language": "preferred_language"},
        "address": {"line1": "address_line1", "city": "city", "pincode": "pincode"},
    }.items():
        block = fields.get(section)
        if isinstance(block, dict):
            for name, target in aliases.items():
                if fields.get(target) in (None, "") and block.get(name) is not None:
                    fields[target] = block[name]
    if isinstance(fields.get("brand"), dict):
        fields["brand"] = fields["brand"].get("name")
    return fields


def _unwrap(raw):
    if isinstance(raw, dict):
        for key in ("shipment", "data"):
            if isinstance(raw.get(key), dict):
                return _unwrap(raw[key])
        return raw
    return {}


@router.post("/conversations")
async def create_conversation(payload: EvalStart):
    path = settings.database_path
    try:
        async with TMSClient(api_key=payload.tms_api_key, db_path=path) as tms:
            try:
                ndr = await tms.get_ndr_by_awb(payload.awb) or {}
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                ndr = {}
            event = _shipment_fields(ndr)
            if not all(event.get(key) not in (None, "") for key in (
                "reason_code", "brand", "customer_name", "customer_phone", "address_line1", "items", "cod_amount"
            )):
                try:
                    shipment = _shipment_fields(_unwrap(await tms.get_shipment(payload.awb)))
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:
                        raise
                    shipment = {}
                event = {**shipment, **{key: value for key, value in event.items() if value not in (None, "")}}
    except httpx.HTTPError:
        raise HTTPException(502, "TMS lookup failed") from None

    if not event or not event.get("reason_code"):
        raise HTTPException(404, "NDR not found")
    try:
        with get_connection(path) as conn:
            upsert_ndr_event(conn, {**event, "awb": payload.awb}, source="eval")
        result = start_conversation(path, payload.awb, tms_api_key_override=payload.tms_api_key)
    except (ValueError, KeyError):
        raise HTTPException(502, "TMS returned an invalid NDR") from None
    if "conversation_id" not in result:
        raise HTTPException(409, "Shipment has opted out")
    return {"conversation_id": result["conversation_id"], "messages": result["messages"]}


@router.post("/conversations/{conversation_id}/messages")
async def send_message(conversation_id: str, payload: MessageRequest):
    path = settings.database_path
    with get_connection(path) as conn:
        row = conn.execute(
            "SELECT tms_api_key_override FROM conversations WHERE id=?", (conversation_id,),
        ).fetchone()
    if row is None or row[0] is None:
        raise HTTPException(404, "Conversation not found")
    async with (TMSClient(api_key=row[0], db_path=path, conversation_id=conversation_id) as tms,
                LLMClient() as llm):
        result = await process_customer_message(path, conversation_id, payload.text, tms, llm)
    return {"messages": result["messages"]}

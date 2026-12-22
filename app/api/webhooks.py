from fastapi import APIRouter, HTTPException

from app.db.database import get_connection
from app.tms.ingestion import upsert_ndr_event
from app.tms.rate_limiter import rate_limiter

router = APIRouter()


@router.post("/api/webhooks/tms")
def receive_tms_webhook(payload: dict):
    event_type = payload.get("event_type", payload.get("event", payload.get("type")))
    if event_type != "ndr.created":
        raise HTTPException(status_code=422, detail="Expected an ndr.created event")
    event = payload.get("data", payload.get("payload", payload))
    if not isinstance(event, dict):
        raise HTTPException(status_code=422, detail="Expected an NDR object")
    with get_connection() as conn:
        try:
            upsert_ndr_event(conn, event, source="webhook")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        conn.notify(event["awb"], chat=True)
    return {"status": "ok", "awb": event["awb"]}


@router.get("/api/tms/health")
def tms_health():
    with get_connection() as conn:
        recent = conn.execute(
            """SELECT action, response_status, attempts, succeeded, created_at
            FROM tms_write_audit ORDER BY id DESC LIMIT 20"""
        ).fetchall()
    return {"rate_limiter": rate_limiter.snapshot(), "recent_writes": [dict(row) for row in recent]}

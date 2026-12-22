from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.events import events

router = APIRouter(prefix="/api/events")


@router.get("/stream")
async def stream(awb: str | None = None):
    return StreamingResponse(
        events.stream(awb), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

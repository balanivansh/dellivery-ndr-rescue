import asyncio
from contextlib import aclosing

from fastapi.testclient import TestClient

from app.db.database import get_connection
from app.events import EventBroadcaster, events
from app.main import app
from app.tms.ingestion import upsert_ndr_event
from config.settings import settings


async def next_chunk(stream):
    return await asyncio.wait_for(anext(stream), timeout=2)


def test_sse_filter_batches_invalidations_and_sends_keepalives():
    async def run():
        broker = EventBroadcaster()
        async with aclosing(broker.stream("A", keepalive=0.02)) as stream:
            assert await next_chunk(stream) == ": connected\n\n"
            broker.publish({("chat_updated", "B"), ("ops_updated", None)})
            assert await next_chunk(stream) == ": keepalive\n\n"
            for _ in range(5):
                broker.publish({("chat_updated", "A"), ("ops_updated", "A")})
            assert await next_chunk(stream) == "event: chat_updated\ndata: {}\n\n"
            assert await next_chunk(stream) == "event: ops_updated\ndata: {}\n\n"
            assert await next_chunk(stream) == ": keepalive\n\n"
        assert not broker._listeners

    asyncio.run(run())


def test_sse_endpoint_streams_committed_changes_and_disconnects(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_path", tmp_path / "events.db")
    with TestClient(app) as client:
        with get_connection() as conn:
            upsert_ndr_event(conn, {"awb": "A", "brand": "Plum", "reason_code": "COD_NOT_READY"})
        cid = client.get("/api/chat/A").json()["conversation_id"]

        async def run():
            incoming, outgoing = asyncio.Queue(), asyncio.Queue()
            scope = {
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                "method": "GET", "path": "/api/events/stream", "query_string": b"awb=A",
                "headers": [], "scheme": "http", "root_path": "",
            }
            await incoming.put({"type": "http.request", "body": b"", "more_body": False})
            request = asyncio.create_task(app(scope, incoming.get, outgoing.put))

            async def receive():
                return await asyncio.wait_for(outgoing.get(), timeout=2)

            try:
                headers = await receive()
                assert headers["status"] == 200
                assert dict(headers["headers"])[b"content-type"].startswith(b"text/event-stream")
                assert (await receive())["body"] == b": connected\n\n"
                updated = await asyncio.to_thread(client.post, f"/api/ops/conversations/{cid}/takeover",
                                                 json={"enabled": True, "agent_name": "Fatima"})
                assert updated.status_code == 200
                for event in (b"chat_updated", b"ops_updated"):
                    assert (await receive())["body"] == b"event: " + event + b"\ndata: {}\n\n"
                with get_connection() as conn:
                    assert conn.execute("SELECT human_takeover FROM shipments WHERE awb='A'").fetchone()[0] == 1
                await incoming.put({"type": "http.disconnect"})
                await asyncio.wait_for(request, timeout=2)
                assert not events._listeners
            finally:
                if not request.done():
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)

        asyncio.run(run())

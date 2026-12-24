import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from app.db.database import get_connection
from app.events import events

if TYPE_CHECKING:
    from app.tms.client import TMSClient


def upsert_ndr_event(
    conn: sqlite3.Connection, event_dict: dict, source: str = "poller"
) -> bool:
    """Return True when the AWB receives its first ingestion timeline entry."""
    if source not in {"poller", "webhook", "eval", "dummy_e2e"}:
        raise ValueError("Invalid NDR source")

    fields = (
        "awb", "ndr_id", "brand", "reason_code", "courier_remark", "attempt_no",
        "attempted_at", "payment_mode", "cod_amount", "items_json", "customer_name",
        "customer_phone", "preferred_language", "address_line1", "city", "pincode",
        "status",
    )
    values = {field: event_dict[field] for field in fields if event_dict.get(field) is not None}
    if "ndr_id" not in values and event_dict.get("id") is not None:
        values["ndr_id"] = str(event_dict["id"])
    if "items_json" not in values and "items" in event_dict:
        values["items_json"] = json.dumps(event_dict["items"], ensure_ascii=False)
    elif "items_json" in values and not isinstance(values["items_json"], str):
        values["items_json"] = json.dumps(values["items_json"], ensure_ascii=False)
    if "preferred_language" not in values and event_dict.get("language"):
        values["preferred_language"] = event_dict["language"]
    if not all(isinstance(values.get(field), str) and values[field].strip()
               for field in ("awb", "brand", "reason_code")):
        raise ValueError("NDR requires a nonempty awb, brand, and reason_code")
    if any(not isinstance(value, (str, int, float)) for value in values.values()):
        raise ValueError("NDR fields must be scalar values except for items")

    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    updates = ", ".join(f"{column}=excluded.{column}" for column in values if column != "awb")
    if "status" in values:
        updates = updates.replace(
            "status=excluded.status",
            """status=CASE
               WHEN shipments.status IN ('rescued_reattempt','rescued_address','rescued_prepaid','rto_confirmed','opted_out')
                 OR (shipments.status='escalated' AND excluded.status='open')
               THEN shipments.status ELSE excluded.status END""",
        )
    conn.execute(
        f"""INSERT INTO shipments ({columns}) VALUES ({placeholders})
        ON CONFLICT(awb) DO UPDATE SET {updates}, updated_at=CURRENT_TIMESTAMP""",
        tuple(values.values()),
    )
    # The shipment upsert holds SQLite's writer lock through this insert.
    cursor = conn.execute(
        """INSERT INTO timeline_events (awb, event_type, summary, metadata_json)
        SELECT ?, 'ndr_ingested', 'NDR ingested', ?
        WHERE NOT EXISTS (
            SELECT 1 FROM timeline_events WHERE awb=? AND event_type='ndr_ingested'
        )""",
        (values["awb"], json.dumps({"source": source}), values["awb"]),
    )
    return cursor.rowcount == 1


async def poll_open_ndrs(
    client: "TMSClient", db_path: Path | str | None = None, max_pages: int | None = None
) -> dict:
    fetched = newly_ingested = 0
    updated_awbs = set()
    try:
        async for event in client.iter_all_ndrs(status="open", max_pages=max_pages):
            with get_connection(db_path) as conn:
                newly_ingested += upsert_ndr_event(conn, event, source="poller")
            updated_awbs.add(event["awb"])
            fetched += 1
    finally:
        events.publish({(kind, awb) for awb in updated_awbs for kind in ("chat_updated", "ops_updated")})
    return {
        "fetched": fetched,
        "newly_ingested": newly_ingested,
        "skipped_duplicates": fetched - newly_ingested,
    }

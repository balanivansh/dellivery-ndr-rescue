"""Export the operations queue to CSV or an authenticated Sheets webhook."""
import csv
import io
from itertools import chain

import httpx

from app.db.database import get_connection
from app.safety.pii_masker import mask_text
from config.settings import settings

COLUMNS = (
    "awb", "brand", "reason_code", "language", "status", "cod_amount",
    "escalated_to_ops", "reminder_sent", "updated_at",
)


def escalation_rows():
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT s.awb, s.brand, s.reason_code, COALESCE(c.language, s.preferred_language, 'en') AS language,
                   s.status, s.cod_amount, (COALESCE(c.escalated_to_ops, 0) OR s.status='escalated') AS escalated_to_ops,
                   COALESCE(c.reminder_sent, 0) AS reminder_sent,
                   MAX(s.updated_at, COALESCE(c.updated_at, s.updated_at)) AS updated_at,
                   s.customer_phone, s.address_line1
            FROM shipments s LEFT JOIN conversations c ON c.rowid=(
                SELECT rowid FROM conversations WHERE awb=s.awb ORDER BY rowid DESC LIMIT 1
            )
            WHERE s.opted_out=0 AND (c.escalated_to_ops=1 OR s.status='escalated' OR (
                s.status='open' AND (s.human_takeover=1 OR (c.state='open' AND c.reminder_sent=1))
            ))
            ORDER BY updated_at DESC, s.awb
        """).fetchall()
    result = []
    for row in rows:
        values = []
        for column in COLUMNS:
            value = row[column]
            if isinstance(value, str) and column != "updated_at":
                value = mask_text(value, row["customer_phone"], row["address_line1"])[0]
                if value.lstrip().startswith(("=", "+", "-", "@")):
                    value = "'" + value
            values.append(value)
        result.append(values)
    return result


def csv_lines(rows):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    for row in chain((COLUMNS,), rows):
        writer.writerow(row)
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate()


async def sync_escalations(rows):
    if not all((settings.google_sheets_spreadsheet_id, settings.google_sheets_webhook_url,
                settings.google_sheets_webhook_token)):
        return {"mode": "csv_fallback", "synced_rows": len(rows),
                "message": "Google Sheets not configured; use CSV download."}
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            settings.google_sheets_webhook_url,
            headers={"Authorization": f"Bearer {settings.google_sheets_webhook_token}"},
            json={"spreadsheet_id": settings.google_sheets_spreadsheet_id,
                  "headers": list(COLUMNS), "rows": rows},
        )
        response.raise_for_status()
    return {"mode": "google_sheets", "synced_rows": len(rows), "message": "Escalations synced."}

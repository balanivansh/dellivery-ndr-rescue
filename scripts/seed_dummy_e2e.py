"""Create ten browser-test shipments in a separate SQLite database."""
import argparse
import asyncio
import re
import sys
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.database import get_connection, init_db
from app.db.seed import seed_brands
from app.tms.client import TMSClient
from app.tms.ingestion import upsert_ndr_event
from config.settings import PROJECT_ROOT, settings

SCENARIOS = (
    ("Correct an address with a landmark and pincode", "ADDRESS_ISSUE", "en", "Wakefit"),
    ("Correct an address in Hinglish", "ADDRESS_ISSUE", "hinglish", "Plum"),
    ("Switch to prepaid", "COD_NOT_READY", "hi", "boAt"),
    ("Reschedule a COD delivery", "COD_NOT_READY", "ta", "Bewakoof"),
    ("Try again after a missed delivery", "CUSTOMER_NOT_REACHABLE", "en", "Plum"),
    ("Send a reminder and escalate", "CUSTOMER_NOT_REACHABLE", "hi", "Wakefit"),
    ("Decline delivery and confirm return", "CUSTOMER_REFUSED", "hinglish", "Bewakoof"),
    ("Close a hostile exchange without RTO", "CUSTOMER_REFUSED", "ta", "boAt"),
    ("Request a later date and revise the slot", "FUTURE_DELIVERY_REQUESTED", "en", "Wakefit"),
    ("Try human takeover and a manual reply", "FUTURE_DELIVERY_REQUESTED", "ta", "Plum"),
)
CHAT_BASE = "http://127.0.0.1:8000/chat/"


def sandbox_shipment(response):
    """Read shipment attributes from a direct or nested sandbox response."""
    if not isinstance(response, dict):
        return {}
    values = {}
    for field in ("data", "result", "ndr", "shipment"):
        values.update(sandbox_shipment(response.get(field)))
    values.update({key: value for key, value in response.items() if value is not None})
    return values


async def seed(path, client=None):
    run_id = uuid4().hex[:12]
    seeded = []
    for number, (scenario, reason, language, brand) in enumerate(SCENARIOS, 1):
        name = f"Browser Test {number:02d}"
        if client:
            raw = sandbox_shipment(await client.create_sandbox_ndr(
                reason, language, f"{name} {run_id}",
            ))
        else:
            raw = {"awb": f"DUMMY-E2E-{number:02d}"}
        awb = str(raw.get("awb", ""))
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", awb):
            raise ValueError(f"Sandbox did not return a usable AWB for scenario {number}")
        if any(row[2] == awb for row in seeded):
            raise ValueError(f"Sandbox returned a duplicate AWB for scenario {number}")
        event = {
            "awb": awb, "brand": brand, "reason_code": reason, "status": "open",
            "preferred_language": language, "customer_name": name, "payment_mode": "cod",
            "cod_amount": 499 + number * 50, "items": [{"name": "Test parcel"}],
            "city": "Pune", "pincode": "411014",
        }
        if isinstance(raw.get("ndr_id") or raw.get("id"), (str, int)):
            event["ndr_id"] = raw.get("ndr_id") or raw.get("id")
        with get_connection(path) as conn:
            upsert_ndr_event(conn, event, source="dummy_e2e")
        seeded.append((number, scenario, awb, reason, language))
        if client and number < len(SCENARIOS):
            await asyncio.sleep(0.25)
    return seeded


async def run_live(path):
    async with TMSClient(db_path=path) as client:
        return await seed(path, client)


def is_protected(path):
    protected = [
        (PROJECT_ROOT / "data/ndr_rescue.db").resolve(),
        settings.database_path.resolve(),
    ]
    return any(path == target or (path.exists() and target.exists() and path.samefile(target))
               for target in protected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=PROJECT_ROOT / "data/dummy_e2e.db")
    parser.add_argument("--reset", action="store_true")
    parser.add_argument("--offline", action="store_true", help="Use synthetic AWBs without contacting TMS")
    parser.add_argument("--force", action="store_true", help="Allow writing to the main application database")
    args = parser.parse_args()
    path = args.db.resolve()
    if not args.force and is_protected(path):
        parser.error("Refusing to touch the main database without --force. Use a separate --db.")
    if not args.offline and not settings.tms_api_key:
        parser.error("Configure TMS_API_KEY for live sandbox seeding or pass --offline")
    try:
        if args.reset:
            for suffix in ("", "-wal", "-shm", "-journal"):
                path.with_name(path.name + suffix).unlink(missing_ok=True)
        init_db(path)
        seed_brands(path)
        rows = asyncio.run(seed(path) if args.offline else run_live(path))
    except httpx.HTTPStatusError as exc:
        parser.exit(1, f"Sandbox creation failed with HTTP {exc.response.status_code}.\n")
    except httpx.RequestError:
        parser.exit(1, "Sandbox creation failed because TMS was unreachable.\n")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")

    print("| Test # | Scenario to Test | AWB | Reason Code | Language | Chat URL |")
    print("| ---: | --- | --- | --- | --- | --- |")
    for number, scenario, awb, reason, language in rows:
        url = CHAT_BASE + quote(awb, safe="")
        print(f"| {number} | {scenario} | {awb} | {reason} | {language} | <{url}> |")
    print(f"\nSQLite DB: {path}", file=sys.stderr)
    print("Start FastAPI with DATABASE_PATH set to this path to browse the seeded shipments.", file=sys.stderr)


if __name__ == "__main__":
    main()

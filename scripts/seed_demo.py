"""Seed a live Dellivery app with real sandbox shipments and demo conversations."""
import argparse
import asyncio
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tms.client import TMSClient
from config.settings import settings
from scripts.seed_dummy_e2e import sandbox_shipment


@dataclass(frozen=True)
class Scenario:
    name: str
    reason: str
    language: str
    status: str
    audit_action: str | None = None
    turns: tuple[str, ...] = ()


SCENARIOS = (
    Scenario("Reschedule", "FUTURE_DELIVERY_REQUESTED", "ta", "rescued_reattempt", "reattempt",
             ("{date} அன்று காலை மீண்டும் டெலிவரி செய்யுங்கள்.", "ஆம், அந்தத் தேதி மற்றும் நேரத்தை உறுதிசெய்யுங்கள்.")),
    Scenario("Address correction", "ADDRESS_ISSUE", "en", "rescued_address", "address",
             ("My updated address is Flat 52, Demo Apartments, near Central Library, pincode {pincode}.",
              "Yes, please use the updated address you just quoted.")),
    Scenario("Prepaid switch", "COD_NOT_READY", "hi", "rescued_prepaid", "payment-mode",
             ("मैं UPI से ऑनलाइन भुगतान करना चाहता हूँ। भुगतान लिंक भेजिए।", "हाँ, प्रीपेड में बदल दीजिए।")),
    Scenario("Return to sender", "CUSTOMER_REFUSED", "hinglish", "rto_confirmed", "rto",
             ("Haan, maine delivery lene se mana kiya tha. Parcel sender ko wapas bhej dijiye.",
              "Main return confirm karta hoon. Parcel wapas bhej dijiye.")),
    Scenario("Opt out", "CUSTOMER_NOT_REACHABLE", "en", "opted_out", "opt-out", ("STOP",)),
    Scenario("No reply escalation", "CUSTOMER_NOT_REACHABLE", "hi", "escalated"),
    Scenario("Open address chat", "ADDRESS_ISSUE", "hinglish", "open"),
    Scenario("Open takeover chat", "CUSTOMER_NOT_REACHABLE", "en", "open"),
)


async def request(app, method, path, **kwargs):
    response = await app.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()


async def create_shipment(app, tms, scenario, name):
    created = sandbox_shipment(await tms.create_sandbox_ndr(scenario.reason, scenario.language, name))
    awb = str(created.get("awb") or "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", awb):
        raise ValueError("Sandbox returned no usable AWB")

    details = created
    if not created.get("brand") or created.get("cod_amount") is None:
        try:
            details = {**created, **sandbox_shipment(await tms.get_shipment(awb))}
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
    customer = details.get("customer")
    customer = customer if isinstance(customer, dict) else {}
    address = details.get("address")
    address = address if isinstance(address, dict) else {}
    brand = details.get("brand")
    brand = brand.get("name") if isinstance(brand, dict) else brand
    event = {
        "awb": awb, "ndr_id": created.get("ndr_id") or created.get("id"),
        "brand": brand or "default", "reason_code": scenario.reason,
        "preferred_language": scenario.language, "customer_name": name, "status": "open",
        "payment_mode": details.get("payment_mode"), "cod_amount": details.get("cod_amount"),
        "items": details.get("items"), "customer_phone": details.get("customer_phone") or customer.get("phone"),
        "address_line1": details.get("address_line1") or address.get("line1"),
        "city": details.get("city") or address.get("city"),
        "pincode": details.get("pincode") or address.get("pincode"),
    }
    await request(app, "POST", "/api/webhooks/tms", json={
        "event": "ndr.created", "data": {key: value for key, value in event.items() if value is not None},
    })
    return awb


async def complete_scenario(app, tms, awb, scenario, date):
    encoded = quote(awb, safe="")
    chat_path = f"/api/chat/{encoded}"
    detail_path = f"/api/ops/shipments/{encoded}"
    chat = await request(app, "GET", chat_path)
    cid = chat["conversation_id"]
    if not cid:
        raise ValueError("No customer conversation is available")

    if scenario.status == "escalated":
        detail = await request(app, "GET", detail_path)
        conversation = detail["conversation"]
        if not conversation["escalated_to_ops"]:
            remaining = 1 if conversation["reminder_sent"] else 2
            for _ in range(remaining):
                await request(app, "POST", f"/api/ops/conversations/{cid}/remind")
        detail = await request(app, "GET", detail_path)
        if not (detail["conversation"]["escalated_to_ops"] and detail["conversation"]["outcome_action"] == "no_reply"):
            raise ValueError("Escalation was not recorded")
        return

    pincode = None
    if scenario.audit_action == "address" and chat["conversation"]["state"] == "open":
        detail = await request(app, "GET", detail_path)
        candidates = dict.fromkeys((detail["shipment"]["pincode"], "411014", "110020"))
        for candidate in candidates:
            if candidate and (await tms.check_pincode(candidate))["serviceable"]:
                pincode = candidate
                break
        if pincode is None:
            raise ValueError("No serviceable sandbox pincode was found")

    turns = tuple(turn.format(date=date, pincode=pincode) for turn in scenario.turns)
    script_id = uuid5(NAMESPACE_URL, f"{cid}:{turns}").hex
    previous_id = 0
    for step, text in enumerate(turns, 1):
        if chat["opted_out"] or chat["conversation"]["state"] == "closed":
            break
        sent = next((message for message in reversed(chat["messages"])
                     if message["sender"] == "customer" and message["text_display"] == text
                     and message["id"] > previous_id), None)
        if sent is None:
            result = await request(app, "POST", f"/api/chat/{cid}/messages", json={
                "text": text, "client_message_id": uuid5(NAMESPACE_URL, f"{script_id}:{step}").hex,
            })
            chat = result["chat"]
            sent = next(message for message in reversed(chat["messages"]) if message["sender"] == "customer")
        previous_id = sent["id"]
    if chat["status"] != scenario.status or (scenario.status == "open" and chat["conversation"]["state"] != "open"):
        raise ValueError(f"Expected {scenario.status}, found {chat['status']} ({chat['conversation']['state']})")
    if scenario.audit_action:
        detail = await request(app, "GET", detail_path)
        if not any(entry["action"] == scenario.audit_action and entry["succeeded"] and entry["idempotency_key"]
                   for entry in detail["tms_write_audit"]):
            raise ValueError("No successful TMS write with an Idempotency-Key was recorded")


async def seed(app, tms, base_url, batch):
    suite = uuid5(NAMESPACE_URL, f"{base_url}/{batch}").hex[:12]
    existing = await request(app, "GET", "/api/ops/shipments")
    awbs = {row["customer_name"]: row["awb"] for row in existing["shipments"]}
    now = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    date = now + timedelta(days=2 if now.weekday() == 5 else 1)
    open_chats, failures = [], []
    for index, scenario in enumerate(SCENARIOS, 1):
        name = f"Dellivery Demo {suite} {index:02d}"
        awb = awbs.get(name)
        try:
            if awb is None:
                awb = await create_shipment(app, tms, scenario, name)
            await complete_scenario(app, tms, awb, scenario, date.isoformat())
        except httpx.HTTPStatusError as exc:
            failures.append((scenario.name, awb, f"HTTP {exc.response.status_code} on {exc.request.url.path}"))
        except httpx.RequestError as exc:
            failures.append((scenario.name, awb, f"Request failed on {exc.request.url.path} ({type(exc).__name__})"))
        except ValueError as exc:
            failures.append((scenario.name, awb, str(exc)))
        else:
            print(f"{scenario.name}: {awb} [{scenario.status}]")
            if scenario.status == "open":
                open_chats.append((scenario.name, f"{base_url}/chat/{quote(awb, safe='')}"))
    return open_chats, failures


async def run(base_url, batch):
    async with httpx.AsyncClient(base_url=base_url, timeout=90) as app, TMSClient() as tms:
        return await seed(app, tms, base_url, batch)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="Live app URL")
    parser.add_argument("--batch", default="default", help="Reuse a batch label to resume the same set of shipments")
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment:
        parser.error("--base-url must be an HTTP(S) app URL")
    if not settings.tms_api_key:
        parser.error("TMS_API_KEY must be the same sandbox key used by the target app")
    try:
        open_chats, failures = asyncio.run(run(base_url, args.batch))
    except httpx.HTTPError:
        parser.exit(1, "Could not read the target app's live shipment list. Check --base-url.\n")
    for name, awb, failure in failures:
        print(f"{name} ({awb or 'no AWB'}): {failure}", file=sys.stderr)
    if open_chats:
        print("\nOpen demo chats")
        for name, url in open_chats:
            print(f"{name}: {url}")
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())

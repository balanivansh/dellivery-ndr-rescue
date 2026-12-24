import asyncio
import json
import math
import random
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from app.db.database import get_connection
from app.db.timeline import record_event
from app.tms.rate_limiter import RateLimiter, rate_limiter
from config.settings import settings

RETRYABLE_STATUS = {500, 502, 503, 504}


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _retry_after(response: httpx.Response) -> float:
    try:
        seconds = float(response.headers["Retry-After"])
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    except (KeyError, ValueError):
        pass
    return 2.0


def _body(response: httpx.Response):
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return response.text


class TMSClient:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        conversation_id: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        limiter: RateLimiter | None = None,
        db_path: Path | str | None = None,
        max_retries: int = 3,
        base_delay: float = 0.25,
    ):
        if max_retries < 0 or not math.isfinite(base_delay) or base_delay < 0:
            raise ValueError("Invalid TMS retry settings")
        self.limiter = limiter if limiter is not None else rate_limiter
        self.db_path = db_path
        self.api_key = api_key
        self.conversation_id = conversation_id
        self.max_retries = max_retries
        self.base_delay = base_delay
        self._http = httpx.AsyncClient(
            base_url=settings.tms_base_url, transport=transport, timeout=10.0
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    async def aclose(self):
        await self._http.aclose()

    def _backoff(self, retry_index: int) -> float:
        delay = self.base_delay * 2**retry_index
        return delay + random.uniform(0, delay / 2)

    def _effective_key(self, override):
        if override is not None:
            return override
        return settings.tms_api_key if self.api_key is None else self.api_key

    async def _request(self, method, path, *, api_key, params=None, payload=None,
                       idempotency_key=None, record_outcome=None):
        key = self._effective_key(api_key)
        headers = {"X-API-Key": key, "Authorization": f"Bearer {key}" if key else "Bearer"}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        for retry_index in range(self.max_retries + 1):
            await self.limiter.acquire(key)
            can_retry = retry_index < self.max_retries
            attempts = retry_index + 1
            try:
                response = await self._http.request(
                    method, path, headers=headers, params=params, json=payload
                )
            except httpx.TransportError:
                if not can_retry:
                    if record_outcome:
                        record_outcome(attempts, None, None, False)
                    raise
                self.limiter.record(key, "connection_retries")
                await asyncio.sleep(self._backoff(retry_index))
                continue

            if response.status_code == 429:
                self.limiter.record(key, "http_429")
                if can_retry:
                    await asyncio.sleep(_retry_after(response))
                    continue
            if response.status_code in RETRYABLE_STATUS and can_retry:
                self.limiter.record(key, "server_retries")
                await asyncio.sleep(self._backoff(retry_index))
                continue
            body = _body(response)
            if record_outcome:
                record_outcome(attempts, response.status_code, body, response.is_success)
            response.raise_for_status()
            return body

    async def _write(self, path, action, payload, api_key, awb=None, *, idempotency_key=None):
        key = idempotency_key
        if key is None:
            # Non-shipment writes use a credential scope because they have no AWB.
            credential = sha256(self._effective_key(api_key).encode()).hexdigest()
            scope = awb or credential[:16]
            key_parts = [scope, action, payload]
            if self._effective_key(api_key) != settings.tms_api_key:
                key_parts.append(credential)
            digest = sha256(_json(key_parts).encode()).hexdigest()[:16]
            key = f"ndr-{quote(scope, safe='')}-{action}-{digest}"
        if awb is None:
            # These endpoints have no local shipment to audit. TMS still deduplicates retries.
            return await self._request("POST", path, api_key=api_key, payload=payload,
                                       idempotency_key=key)
        with get_connection(self.db_path) as conn:
            cached = conn.execute(
                "SELECT response_body_json FROM tms_write_audit WHERE idempotency_key=? AND succeeded=1",
                (key,),
            ).fetchone()
        if cached is not None:
            if self.conversation_id:
                with get_connection(self.db_path) as conn:
                    record_event(conn, awb, self.conversation_id, "tms_write_succeeded",
                                 metadata={"action": action, "cached": True}, idempotency_key=key)
            return json.loads(cached[0])

        def record_outcome(attempts, status, body, succeeded):
            with get_connection(self.db_path) as conn:
                conn.execute(
                    """INSERT INTO tms_write_audit
                    (awb, action, idempotency_key, request_payload_json, response_status,
                     response_body_json, attempts, succeeded)
                    VALUES ((SELECT awb FROM shipments WHERE awb=?), ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(idempotency_key) DO UPDATE SET
                        awb=COALESCE(excluded.awb, tms_write_audit.awb),
                        response_status=excluded.response_status,
                        response_body_json=excluded.response_body_json,
                        attempts=excluded.attempts, succeeded=excluded.succeeded
                    WHERE tms_write_audit.succeeded=0""",
                    (awb, action, key, _json(payload), status, _json(body), attempts, succeeded),
                )

                if awb and conn.execute("SELECT 1 FROM shipments WHERE awb=?", (awb,)).fetchone():
                    record_event(
                        conn, awb, self.conversation_id,
                        "tms_write_succeeded" if succeeded else "tms_write_failed",
                        metadata={"action": action, "attempts": attempts, "response_status": status},
                        idempotency_key=key,
                    )

        return await self._request(
            "POST", path, api_key=api_key, payload=payload, idempotency_key=key,
            record_outcome=record_outcome,
        )

    async def list_ndrs(self, status="open", page=1, per_page=50, awb=None, *, api_key=None):
        params = {"status": status, "page": page, "per_page": per_page}
        if awb is not None:
            params["awb"] = awb
        return await self._request("GET", "/v1/ndr", api_key=api_key, params=params)

    @staticmethod
    def _ndr_page(payload):
        if isinstance(payload, list):
            return payload, None
        if isinstance(payload, dict):
            pagination = payload.get("pagination")
            next_page = pagination.get("next_page") if isinstance(pagination, dict) else None
            next_page = payload.get("next_page", next_page)
            for field in ("ndrs", "items", "results", "data", "records"):
                if isinstance(payload.get(field), list):
                    return payload[field], next_page
            if isinstance(payload.get("data"), dict):
                records, nested_next_page = TMSClient._ndr_page(payload["data"])
                return records, next_page if "next_page" in payload or isinstance(pagination, dict) else nested_next_page
            if "awb" in payload:
                return [payload], None
        raise ValueError("Invalid TMS NDR response")

    async def iter_all_ndrs(self, status="open", per_page=50, *, api_key=None,
                            max_pages: int | None = None):
        if max_pages is not None and max_pages < 1:
            raise ValueError("max_pages must be positive")
        page = 1
        visited = set()
        while page is not None and (max_pages is None or len(visited) < max_pages):
            page = int(page)
            if page < 1 or page in visited:
                raise ValueError("Invalid or repeated TMS page")
            visited.add(page)
            payload = await self.list_ndrs(status, page, per_page, api_key=api_key)
            records, page = self._ndr_page(payload)
            for record in records:
                yield record

    async def get_ndr_by_awb(self, awb, *, api_key=None):
        payload = await self._request("GET", "/v1/ndr", api_key=api_key, params={"awb": awb})
        records, _ = self._ndr_page(payload)
        return next((record for record in records if str(record.get("awb")) == str(awb)), None)

    @staticmethod
    def _shipment_path(awb):
        return f"/v1/shipments/{quote(str(awb), safe='')}"

    async def get_shipment(self, awb, *, api_key=None):
        return await self._request("GET", self._shipment_path(awb), api_key=api_key)

    async def schedule_reattempt(self, awb, date, slot, note="", *, api_key=None, idempotency_key=None):
        delivery_date = _parse_date(date)
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        if not today <= delivery_date <= today + timedelta(days=3) or delivery_date.weekday() == 6:
            raise ValueError("Re-attempt date must be today through +3 days in IST, excluding Sundays")
        if slot not in {"morning", "afternoon", "evening"}:
            raise ValueError("Invalid re-attempt slot")
        payload = {"date": delivery_date.isoformat(), "slot": slot, "note": note}
        return await self._write(f"{self._shipment_path(awb)}/reattempt", "reattempt", payload, api_key, awb,
                                 idempotency_key=idempotency_key)

    async def update_address(self, awb, line1, landmark, city, pincode, *, api_key=None):
        payload = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        return await self._write(f"{self._shipment_path(awb)}/address", "address", payload, api_key, awb)

    async def switch_to_prepaid(self, awb, *, api_key=None):
        return await self._write(f"{self._shipment_path(awb)}/payment-mode", "payment-mode",
                                 {"mode": "prepaid"}, api_key, awb)

    async def confirm_rto(self, awb, reason, *, api_key=None, idempotency_key=None):
        return await self._write(f"{self._shipment_path(awb)}/rto", "rto", {"reason": reason}, api_key, awb,
                                 idempotency_key=idempotency_key)

    async def record_opt_out(self, awb, *, api_key=None):
        return await self._write(f"{self._shipment_path(awb)}/opt-out", "opt-out", {}, api_key, awb)

    async def check_pincode(self, pincode, *, api_key=None):
        pincode = str(pincode)
        raw = await self._request("GET", f"/v1/pincodes/{quote(pincode, safe='')}", api_key=api_key)
        value = raw.get("serviceable") if isinstance(raw, dict) else raw
        serviceable = value is True or str(value).strip().lower() in {"true", "1"}
        return {"pincode": pincode, "serviceable": serviceable, "raw": raw}

    async def register_webhook(self, url, *, api_key=None):
        return await self._write("/v1/webhooks", "webhook", {"url": url}, api_key)

    async def create_sandbox_ndr(self, reason_code, language, customer_name, *, api_key=None):
        payload = {"reason_code": reason_code, "language": language, "customer_name": customer_name}
        return await self._write("/v1/sandbox/ndr", "sandbox-ndr", payload, api_key)


def _parse_date(value: date | str) -> date:
    return date.fromisoformat(value) if isinstance(value, str) else value

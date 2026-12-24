import json
from collections import Counter
from datetime import datetime
from statistics import median
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.llm_client import model_usage_snapshot
from app.agent.orchestrator import _load_turn, _mask, _message, handle_no_reply
from app.db.database import get_connection
from app.db.timeline import record_event
from app.safety.pii_masker import mask_text
from app.sheets.sync import csv_lines, escalation_rows, sync_escalations
from app.tms.client import TMSClient
from app.tms.ingestion import poll_open_ndrs
from app.tms.rate_limiter import rate_limiter
from config.settings import settings

router = APIRouter(prefix="/api/ops")

_CONVERSATION = """id, awb, language, state, outcome_action, reminder_sent, escalated_to_ops,
                   total_input_tokens, total_output_tokens, estimated_cost_inr,
                   created_at, updated_at, resolved_at"""
_LATEST = """LEFT JOIN conversations c ON c.rowid=(
    SELECT rowid FROM conversations WHERE awb=s.awb ORDER BY rowid DESC LIMIT 1
)"""
_RESCUED = {"rescued_reattempt", "rescued_address", "rescued_prepaid"}


def _safe_shipment(row):
    shipment = dict(row)
    if shipment["courier_remark"]:
        shipment["courier_remark"] = mask_text(
            shipment["courier_remark"], shipment["customer_phone"], shipment["address_line1"],
        )[0]
    for key, token in (("customer_phone", "[PHONE_1]"), ("address_line1", "[ADDR_LINE_1]")):
        if shipment.get(key):
            shipment[key] = token
    return shipment


_AUDIT_PII_KEYS = {
    "phone": "[PHONE_1]", "customerphone": "[PHONE_1]", "phonenumber": "[PHONE_1]",
    "mobile": "[PHONE_1]", "mobilenumber": "[PHONE_1]",
    "line1": "[ADDR_LINE_1]", "addressline1": "[ADDR_LINE_1]",
    "streetaddress": "[ADDR_LINE_1]",
}


def _pii_token(key):
    return _AUDIT_PII_KEYS.get(key.casefold().replace("_", "").replace("-", ""))


def _audit_secrets(value, secrets):
    if isinstance(value, dict):
        for key, child in value.items():
            token = _pii_token(key)
            if token and child and isinstance(child, (str, int)):
                secrets[str(child)] = token
            else:
                _audit_secrets(child, secrets)
    elif isinstance(value, list):
        for child in value:
            _audit_secrets(child, secrets)


def _scrub_audit_payload(value, secrets):
    if isinstance(value, dict):
        return {
            key: _pii_token(key) if child is not None and _pii_token(key)
            else _scrub_audit_payload(child, secrets)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_scrub_audit_payload(child, secrets) for child in value]
    if isinstance(value, str):
        for raw, token in secrets:
            value = value.replace(raw, token)
        return mask_text(value)[0]
    if isinstance(value, int) and not isinstance(value, bool):
        return next((token for raw, token in secrets if str(value) == raw), value)
    return value


def _safe_audit(row, shipment):
    audit = dict(row)
    payloads = {}
    secrets = {}
    for field, token in (("customer_phone", "[PHONE_1]"), ("address_line1", "[ADDR_LINE_1]")):
        if shipment[field]:
            secrets[str(shipment[field])] = token
    for field in ("request_payload_json", "response_body_json"):
        if audit[field] is None:
            continue
        try:
            payloads[field] = json.loads(audit[field])
        except ValueError:
            audit[field] = json.dumps("[REDACTED]")
            continue
        _audit_secrets(payloads[field], secrets)
    ordered = sorted(secrets.items(), key=lambda pair: len(pair[0]), reverse=True)
    for field, value in payloads.items():
        audit[field] = json.dumps(_scrub_audit_payload(value, ordered), ensure_ascii=False)
    return audit


def _turn_or_404(conn, conversation_id):
    try:
        return _load_turn(conn, conversation_id)
    except ValueError:
        raise HTTPException(404, "Conversation not found") from None


@router.get("/shipments")
def list_shipments(status: str | None = None, reason_code: str | None = None,
                   brand: str | None = None, language: str | None = None,
                   escalated: bool | None = None, human_takeover: bool | None = None,
                   q: str | None = None):
    conditions, params = [], []
    for column, value in (
        ("s.status", status), ("s.reason_code", reason_code), ("s.brand", brand),
        ("COALESCE(c.language, s.preferred_language)", language),
        ("(COALESCE(c.escalated_to_ops, 0) OR s.status='escalated')", escalated),
        ("s.human_takeover", human_takeover),
    ):
        if value is not None:
            conditions.append(f"{column}=?")
            params.append(value)
    if q:
        conditions.append("(instr(lower(s.awb), lower(?))>0 OR instr(lower(s.brand), lower(?))>0)")
        params.extend((q, q))
    where = " AND ".join(conditions) or "1=1"
    with get_connection() as conn:
        rows = conn.execute(
            f"""WITH activity AS (
                    SELECT awb, MAX(activity_at) AS latest FROM (
                        SELECT awb, MAX(updated_at) AS activity_at FROM conversations GROUP BY awb
                        UNION ALL
                        SELECT awb, MAX(created_at) AS activity_at
                        FROM tms_write_audit WHERE awb IS NOT NULL GROUP BY awb
                        UNION ALL
                        SELECT awb, MAX(updated_at) AS activity_at FROM voice_calls GROUP BY awb
                    ) GROUP BY awb
                )
                SELECT s.*, c.id AS conversation_id, c.language, c.state, c.outcome_action,
                       c.resolved_at, (COALESCE(c.escalated_to_ops, 0) OR s.status='escalated') AS escalated_to_ops
                FROM shipments s {_LATEST} LEFT JOIN activity a ON a.awb=s.awb
                WHERE {where}
                ORDER BY a.latest IS NULL, a.latest DESC, s.updated_at DESC, s.awb""", params,
        ).fetchall()
    return {"shipments": [_safe_shipment(row) for row in rows]}


@router.get("/shipments/{awb}")
def shipment_detail(awb: str):
    with get_connection() as conn:
        shipment = conn.execute("SELECT * FROM shipments WHERE awb=?", (awb,)).fetchone()
        if shipment is None:
            raise HTTPException(404, "Shipment not found")
        conversations = conn.execute(
            f"SELECT {_CONVERSATION} FROM conversations WHERE awb=? ORDER BY rowid DESC", (awb,),
        ).fetchall()
        messages = conn.execute(
            """SELECT m.* FROM messages m JOIN conversations c ON c.id=m.conversation_id
               WHERE c.awb=? ORDER BY m.created_at, m.id""", (awb,),
        ).fetchall()
        timeline = conn.execute(
            "SELECT * FROM timeline_events WHERE awb=? ORDER BY created_at, id", (awb,),
        ).fetchall()
        audit = conn.execute("SELECT * FROM tms_write_audit WHERE awb=? ORDER BY id", (awb,)).fetchall()
    return {
        "shipment": _safe_shipment(shipment),
        "conversation": dict(conversations[0]) if conversations else None,
        "conversations": [dict(row) for row in conversations],
        "messages": [dict(row, text_display=row["text_masked"]) for row in messages],
        "timeline_events": [dict(row) for row in timeline],
        "tms_write_audit": [_safe_audit(row, shipment) for row in audit],
    }


class TakeoverRequest(BaseModel):
    enabled: bool
    agent_name: str = Field(min_length=1)


class AgentMessage(BaseModel):
    text: str = Field(min_length=1)
    agent_name: str = Field(min_length=1)


@router.post("/conversations/{conversation_id}/takeover")
def takeover(conversation_id: str, payload: TakeoverRequest):
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _turn_or_404(conn, conversation_id)
        conn.execute("UPDATE shipments SET human_takeover=?, updated_at=CURRENT_TIMESTAMP WHERE awb=?",
                     (payload.enabled, row["awb"]))
        record_event(conn, row["awb"], conversation_id, "human_takeover_toggled",
                     metadata={"enabled": payload.enabled, "agent_name": _mask(row, payload.agent_name)[0]})
    return {"human_takeover": payload.enabled}


@router.post("/conversations/{conversation_id}/agent-message")
def agent_message(conversation_id: str, payload: AgentMessage):
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _turn_or_404(conn, conversation_id)
        if row["opted_out"]:
            raise HTTPException(400, "Customer has opted out")
        if not row["human_takeover"]:
            raise HTTPException(400, "Enable takeover before sending a reply")
        message_id = _message(
            conn, row, "human_agent", payload.text, _mask(row, payload.text)[0],
            metadata={"agent_name": _mask(row, payload.agent_name)[0]},
        )
        conn.execute("UPDATE conversations SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (conversation_id,))
        message = conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
    return {"message": dict(message, text_display=message["text_masked"])}


@router.post("/conversations/{conversation_id}/remind")
def remind(conversation_id: str):
    with get_connection() as conn:
        _turn_or_404(conn, conversation_id)
    return handle_no_reply(settings.database_path, conversation_id)


def _counts(rows):
    counts = {
        "total_shipments": len(rows),
        "contacted": sum(row["contacted"] for row in rows),
        "resolved": sum(row["resolved"] for row in rows),
        "rescued": sum(row["status"] in _RESCUED for row in rows),
        "rto_confirmed": sum(row["status"] == "rto_confirmed" for row in rows),
        "opted_out": sum(bool(row["opted_out"]) for row in rows),
        "escalated": sum(bool(row["escalated"]) for row in rows),
        "active": sum(not row["resolved"] and not row["opted_out"] and row["state"] == "open" for row in rows),
    }
    durations = [row["minutes"] for row in rows if row["minutes"] is not None]
    cost = sum((row["cost"] for row in rows), 0.0)
    return {
        **counts,
        "rescued_pct": counts["rescued"] * 100 / counts["contacted"] if counts["contacted"] else 0.0,
        "median_time_to_resolve_minutes": median(durations) if durations else None,
        "total_estimated_cost_inr": cost,
        "cost_per_rescued_inr": cost / counts["rescued"] if counts["rescued"] else None,
    }


@router.get("/metrics")
def metrics():
    with get_connection() as conn:
        rows = [dict(row) for row in conn.execute(f"""
            WITH activity AS (
                SELECT awb, MIN(resolved_at) AS resolved_at, MAX(escalated_to_ops) AS escalated,
                       SUM(estimated_cost_inr) AS cost,
                       MIN(CASE WHEN EXISTS(SELECT 1 FROM messages m WHERE m.conversation_id=conversations.id
                                            AND m.sender IN ('agent','human_agent'))
                                THEN created_at END) AS contacted_at
                FROM conversations GROUP BY awb
            ), voice_activity AS (
                SELECT awb, SUM(estimated_cost_inr) AS cost,
                       MIN(CASE WHEN status IN ('in-progress','completed') OR action_state='applied'
                                THEN created_at END) AS contacted_at,
                       MIN(CASE WHEN action_state='applied' AND mapped_action IN ('reattempt','rto')
                                THEN updated_at END) AS resolved_at
                FROM voice_calls GROUP BY awb
            )
            SELECT s.status, s.opted_out, s.brand, s.reason_code, c.state,
                   COALESCE(c.language,s.preferred_language,'unknown') AS language,
                   COALESCE(a.contacted_at, v.contacted_at) IS NOT NULL AS contacted,
                   (a.resolved_at IS NOT NULL OR (
                        v.resolved_at IS NOT NULL AND s.status IN ('rescued_reattempt','rto_confirmed')
                   )) AS resolved,
                   COALESCE(a.contacted_at, v.contacted_at) AS contacted_at,
                   COALESCE(a.resolved_at, CASE WHEN s.status IN ('rescued_reattempt','rto_confirmed')
                                              THEN v.resolved_at END) AS resolved_at,
                   (COALESCE(a.escalated,0) OR s.status='escalated') AS escalated,
                   COALESCE(a.cost,0) + COALESCE(v.cost,0) AS cost
            FROM shipments s {_LATEST} LEFT JOIN activity a ON a.awb=s.awb
                                       LEFT JOIN voice_activity v ON v.awb=s.awb
        """)]
        models = model_usage_snapshot(conn)
    for row in rows:
        row["minutes"] = None
        if row["contacted_at"] and row["resolved_at"]:
            elapsed = datetime.fromisoformat(row["resolved_at"]) - datetime.fromisoformat(row["contacted_at"])
            row["minutes"] = elapsed.total_seconds() / 60
    breakdown = {}
    for field in ("reason_code", "brand", "language"):
        groups = {}
        for row in rows:
            groups.setdefault(row[field], []).append(row)
        breakdown[field] = {key: _counts(group) for key, group in groups.items()}
    result = _counts(rows)
    unit_cost = result["cost_per_rescued_inr"]
    counters = Counter()
    for model in models:
        for key in ("attempts", "successes", "failures", "input_tokens", "output_tokens", "estimated_cost_inr", "skipped"):
            counters[f"{model['provider']}.{model['tier']}.{key}"] += model[key]
    return {**result, "cost_target_inr": 10, "within_cost_target": unit_cost <= 10 if unit_cost is not None else None,
            "breakdown": breakdown, "llm_telemetry": counters, "llm_model_telemetry": models,
            "tms_telemetry": rate_limiter.snapshot()}


def _benchmark_accuracy(rows):
    matched = sum(row["exact_match"] for row in rows)
    return {"total": len(rows), "matched": matched, "accuracy_pct": matched * 100 / len(rows)}


def _benchmark_breakdown(rows, field):
    groups = {}
    for row in rows:
        groups.setdefault(row[field], []).append(row)
    return {value: _benchmark_accuracy(groups[value]) for value in sorted(groups)}


@router.get("/eval-benchmark")
def eval_benchmark():
    try:
        with settings.eval_results_path.open(encoding="utf-8") as source:
            rows = [json.loads(line) for line in source if line.strip()]
        if not rows:
            return {"available": False}
        rescues = sum(row["rescued"] for row in rows)
        cost = sum(row["estimated_cost_inr"] for row in rows)
        return {
            "available": True,
            **_benchmark_accuracy(rows),
            "pii_leaks": sum(row["pii_leak_detected"] for row in rows),
            "forbidden_promises": sum(row["forbidden_promise_detected"] for row in rows),
            "rescues": rescues,
            "avg_tokens": sum(row["input_tokens"] + row["output_tokens"] for row in rows) / len(rows),
            "cost_per_rescued_inr": cost / rescues if rescues else None,
            "fallbacks_used": sum(row["fallback_used"] for row in rows),
            "by_action": _benchmark_breakdown(rows, "expected_action"),
            "by_language": _benchmark_breakdown(rows, "language"),
            "by_reason_code": _benchmark_breakdown(rows, "reason_code"),
        }
    except FileNotFoundError:
        return {"available": False}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise HTTPException(503, "Benchmark results could not be read") from exc


@router.post("/poll-tms")
async def poll_tms(max_pages: int | None = Query(default=None, ge=1)):
    async with TMSClient(db_path=settings.database_path) as tms:
        return await poll_open_ndrs(tms, settings.database_path, max_pages=max_pages)


class BrandConfig(BaseModel):
    tone: str = Field(min_length=1)
    allowed_actions: list[Literal["reattempt", "address_update", "prepaid", "rto", "opt_out",
                                  "no_reply", "close_politely", "no_promise", "redirect"]]
    allowed_languages: list[Literal["en", "hinglish", "hi", "ta"]] = Field(min_length=1)


@router.get("/brands")
def list_brands():
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM brand_configs ORDER BY brand_name").fetchall()
    return {"brands": [
        {"brand_name": row["brand_name"], "tone": row["tone"], "updated_at": row["updated_at"],
         "allowed_actions": json.loads(row["allowed_actions_json"]),
         "allowed_languages": json.loads(row["allowed_languages_json"])}
        for row in rows
    ]}


@router.put("/brands/{brand_name}")
def update_brand(brand_name: str, payload: BrandConfig):
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO brand_configs (brand_name,tone,allowed_actions_json,allowed_languages_json)
               VALUES (?,?,?,?) ON CONFLICT(brand_name) DO UPDATE SET tone=excluded.tone,
               allowed_actions_json=excluded.allowed_actions_json,
               allowed_languages_json=excluded.allowed_languages_json, updated_at=CURRENT_TIMESTAMP""",
            (brand_name, payload.tone, json.dumps(payload.allowed_actions), json.dumps(payload.allowed_languages)),
        )
        conn.notify()
    return {"brand_name": brand_name, **payload.model_dump()}


@router.get("/config")
def ops_config():
    return {"google_sign_in_enabled": bool(settings.google_oauth_client_id)}


@router.get("/escalations.csv")
def export_escalations():
    return StreamingResponse(
        csv_lines(escalation_rows()), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="ndr-escalations.csv"'},
    )


@router.post("/sheets/sync")
async def sync_sheets():
    try:
        return await sync_escalations(escalation_rows())
    except httpx.HTTPError:
        raise HTTPException(502, "Sheets sync failed. CSV download is available.") from None

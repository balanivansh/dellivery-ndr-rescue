import asyncio
import json
import re
from collections import Counter
from dataclasses import dataclass
from threading import Lock
from time import perf_counter

import httpx
import yaml

from app.db.database import get_connection
from config.settings import PROJECT_ROOT, settings

_CONFIG = yaml.safe_load((PROJECT_ROOT / "config/models.yaml").read_text(encoding="utf-8"))
_TOTAL_FIELDS = ("calls", "successes", "failures", "input_tokens", "output_tokens", "estimated_cost_inr")
_usage = Counter()
_lock = Lock()


@dataclass(frozen=True)
class LLMResult:
    data: dict
    model_used: str
    provider: str
    input_tokens: int
    output_tokens: int
    estimated_cost_inr: float
    fallback_used: bool


class LLMUnavailable(Exception):
    pass


def usage_snapshot():
    with _lock:
        return dict(_usage)


def model_usage_snapshot(conn):
    totals = {
        (index, tier["tier"], tier["provider"], tier["model"]): dict.fromkeys(_TOTAL_FIELDS, 0)
        for index, tier in enumerate(_CONFIG["models"])
    }
    for row in conn.execute(
        """SELECT tier_index, tier_label, provider, model, COUNT(*) AS calls,
                  SUM(succeeded) AS successes, COUNT(*) - SUM(succeeded) AS failures,
                  SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
                  SUM(estimated_cost_inr) AS estimated_cost_inr
           FROM llm_call_audit GROUP BY tier_index, tier_label, provider, model
           ORDER BY tier_index, tier_label, provider, model"""
    ):
        index, label, provider, model, *counts = row
        totals[(index, label, provider, model)] = dict(zip(_TOTAL_FIELDS, counts))
    return [
        {"tier_index": index, "provider": provider, "tier": label, "model": model,
         "attempts": counts["calls"], "skipped": 0, **counts}
        for (index, label, provider, model), counts in totals.items()
    ]


def _count(tier, event, amount=1):
    with _lock:
        _usage[f"{tier['provider']}.{tier['tier']}.{event}"] += amount


def pending_confirmation_decision(data):
    if (decision := data.get("pending_decision")) is not None:
        return decision
    if (decision := data.get("pending_confirmation_decision")) is not None:
        return decision
    payload = data.get("payload")
    if isinstance(payload, dict) and (decision := payload.get("pending_decision")) is not None:
        return decision
    return "confirm" if data.get("confirm_pending") is True else None


def _parse(text):
    text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.I)
    data = json.loads(text)
    if not (isinstance(data, dict) and isinstance(data.get("action"), str)
            and isinstance(data.get("reply"), str) and isinstance(data.get("payload"), dict)):
        raise ValueError("Invalid decision")
    if pending_confirmation_decision(data) not in (None, "confirm", "modify", "reject"):
        raise ValueError("Invalid pending decision")
    return data


def _record_attempt(db_path, conversation_id, index, tier, error, inputs, outputs, cost, latency_ms):
    if db_path is None:
        return
    with get_connection(db_path) as conn:
        conn.execute(
            """INSERT INTO llm_call_audit
               (conversation_id, tier_index, tier_label, provider, model, succeeded,
                error_reason, input_tokens, output_tokens, estimated_cost_inr, latency_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (conversation_id, index, tier["tier"], tier["provider"], tier["model"],
             int(error is None), error, inputs, outputs, cost, latency_ms),
        )


class LLMClient:
    def __init__(self, transport=None, *, db_path=None, conversation_id=None):
        self._http = httpx.AsyncClient(transport=transport, timeout=12)
        self._db_path = db_path
        self._conversation_id = conversation_id

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    async def aclose(self):
        await self._http.aclose()

    async def generate(self, system_prompt: str, context: dict, *, db_path=None,
                       conversation_id=None) -> LLMResult:
        db_path = self._db_path if db_path is None else db_path
        conversation_id = self._conversation_id if conversation_id is None else conversation_id
        user = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        for index, tier in enumerate(_CONFIG["models"]):
            provider, model = tier["provider"], tier["model"]
            gemini = provider == "gemini"
            key = settings.gemini_api_key if gemini else settings.groq_api_key
            if not key:
                _count(tier, "skipped")
                continue
            url = _CONFIG["endpoints"][provider].format(model=model)
            if gemini:
                headers = {"x-goog-api-key": key}
                body = {
                    "system_instruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user}]}],
                    "generationConfig": {"responseMimeType": "application/json"},
                }
            else:
                headers = {"Authorization": f"Bearer {key}"}
                body = {
                    "model": model, "response_format": {"type": "json_object"},
                    "messages": [{"role": "system", "content": system_prompt},
                                 {"role": "user", "content": user}],
                }
            _count(tier, "attempts")
            started = perf_counter()
            inputs = outputs = 0
            error = "internal_error"
            try:
                response = await self._http.post(url, headers=headers, json=body)
                raw = response.raise_for_status().json()
                if gemini:
                    usage = raw.get("usageMetadata", {})
                    inputs = int(usage.get("promptTokenCount", 0))
                    outputs = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
                    text = raw["candidates"][0]["content"]["parts"][0]["text"]
                else:
                    usage = raw.get("usage", {})
                    inputs = int(usage.get("prompt_tokens", 0))
                    outputs = int(usage.get("completion_tokens", 0))
                    text = raw["choices"][0]["message"]["content"]
                data = _parse(text)
                error = None
            except httpx.HTTPStatusError as exc:
                error = f"http_{exc.response.status_code}"
            except httpx.TimeoutException:
                error = "timeout"
            except httpx.HTTPError:
                error = "transport_error"
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
                error = "invalid_response"
            except asyncio.CancelledError:
                error = "cancelled"
                raise
            finally:
                cost = (inputs * tier["input_inr_per_million"]
                        + outputs * tier["output_inr_per_million"]) / 1_000_000
                _record_attempt(db_path, conversation_id, index, tier, error, inputs, outputs,
                                cost, (perf_counter() - started) * 1000)
                _count(tier, "failures" if error else "successes")
                _count(tier, "input_tokens", inputs)
                _count(tier, "output_tokens", outputs)
                _count(tier, "estimated_cost_inr", cost)
            if error:
                continue
            return LLMResult(data, model, provider, inputs, outputs, cost, index > 0)
        raise LLMUnavailable("All configured tiers unavailable")

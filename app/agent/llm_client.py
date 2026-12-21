import json
import re
from collections import Counter
from dataclasses import dataclass
from threading import Lock

import httpx
import yaml

from config.settings import PROJECT_ROOT, settings

_CONFIG = yaml.safe_load((PROJECT_ROOT / "config/models.yaml").read_text(encoding="utf-8"))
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


def model_usage_snapshot():
    counters = usage_snapshot()
    return [
        {"provider": model["provider"], "tier": model["tier"], "model": model["model"],
         **{event: counters.get(f"{model['provider']}.{model['tier']}.{event}", 0)
            for event in ("attempts", "failures", "skipped", "successes", "input_tokens", "output_tokens", "estimated_cost_inr")}}
        for model in _CONFIG["models"]
    ]


def _count(tier, event, amount=1):
    with _lock:
        _usage[f"{tier['provider']}.{tier['tier']}.{event}"] += amount


def _parse(text):
    text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.I)
    data = json.loads(text)
    if not (isinstance(data, dict) and isinstance(data.get("action"), str)
            and isinstance(data.get("reply"), str) and isinstance(data.get("payload"), dict)):
        raise ValueError("Invalid decision")
    return data


class LLMClient:
    def __init__(self, transport=None):
        self._http = httpx.AsyncClient(transport=transport, timeout=12)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    async def aclose(self):
        await self._http.aclose()

    async def generate(self, system_prompt: str, context: dict) -> LLMResult:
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
            try:
                response = await self._http.post(url, headers=headers, json=body)
                raw = response.raise_for_status().json()
                if gemini:
                    text = raw["candidates"][0]["content"]["parts"][0]["text"]
                    usage = raw.get("usageMetadata", {})
                    inputs = int(usage.get("promptTokenCount", 0))
                    outputs = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
                else:
                    text = raw["choices"][0]["message"]["content"]
                    usage = raw.get("usage", {})
                    inputs = int(usage.get("prompt_tokens", 0))
                    outputs = int(usage.get("completion_tokens", 0))
                data = _parse(text)
            except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
                _count(tier, "failures")
                continue
            _count(tier, "successes")
            cost = (inputs * tier["input_inr_per_million"]
                    + outputs * tier["output_inr_per_million"]) / 1_000_000
            _count(tier, "input_tokens", inputs)
            _count(tier, "output_tokens", outputs)
            _count(tier, "estimated_cost_inr", cost)
            return LLMResult(data, model, provider, inputs, outputs, cost, index > 0)
        raise LLMUnavailable("All configured tiers unavailable")

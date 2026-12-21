import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Lock
from typing import Literal

from config.settings import settings

RetryMetric = Literal["http_429", "server_retries", "connection_retries"]


@dataclass
class _KeyUsage:
    timestamps: deque[float] = field(default_factory=deque)
    total_requests: int = 0
    http_429: int = 0
    server_retries: int = 0
    connection_retries: int = 0


class RateLimiter:
    def __init__(self, limit: int | None = None):
        self.limit = settings.tms_rate_limit_per_min if limit is None else limit
        if not 1 <= self.limit <= settings.tms_rate_limit_per_min:
            raise ValueError("Rate limit must be between 1 and the configured TMS cap")
        self._keys: dict[str, _KeyUsage] = {}
        self._lock = Lock()

    @staticmethod
    def _key_id(api_key: str) -> str:
        return sha256(api_key.encode()).hexdigest()

    @staticmethod
    def _prune(usage: _KeyUsage, now: float) -> None:
        while usage.timestamps and now - usage.timestamps[0] >= 60:
            usage.timestamps.popleft()

    async def acquire(self, api_key: str) -> None:
        key_id = self._key_id(api_key)
        while True:
            with self._lock:
                usage = self._keys.setdefault(key_id, _KeyUsage())
                now = time.monotonic()
                self._prune(usage, now)
                if len(usage.timestamps) < self.limit:
                    usage.timestamps.append(now)
                    usage.total_requests += 1
                    return
                delay = 60 - (now - usage.timestamps[0])
            await asyncio.sleep(delay)

    def record(self, api_key: str, metric: RetryMetric) -> None:
        with self._lock:
            usage = self._keys.setdefault(self._key_id(api_key), _KeyUsage())
            setattr(usage, metric, getattr(usage, metric) + 1)

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            now = time.monotonic()
            result = {}
            for key_id, usage in self._keys.items():
                self._prune(usage, now)
                result[key_id] = {
                    "requests_last_60s": len(usage.timestamps),
                    "total_requests": usage.total_requests,
                    "http_429": usage.http_429,
                    "server_retries": usage.server_retries,
                    "connection_retries": usage.connection_retries,
                }
            return result


rate_limiter = RateLimiter()

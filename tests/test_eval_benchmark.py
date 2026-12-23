import json

import pytest
from fastapi.testclient import TestClient

from app.api import ops
from app.main import app
from config.settings import settings


@pytest.fixture
def benchmark(tmp_path, monkeypatch):
    artifact = tmp_path / "eval_results.jsonl"
    monkeypatch.setattr(settings, "eval_results_path", artifact)
    monkeypatch.setattr(settings, "database_path", tmp_path / "ops.db")

    def unexpected_connection():
        pytest.fail("Benchmark attempted to open the Ops database")

    monkeypatch.setattr(ops, "get_connection", unexpected_connection)
    with TestClient(app) as client:
        yield client, artifact


def _accuracy(total, matched):
    return {"total": total, "matched": matched, "accuracy_pct": matched * 100 / total}


def test_benchmark_aggregates_journal_without_touching_sqlite(benchmark):
    client, artifact = benchmark
    rows = [
        {"expected_action": "prepaid", "language": "hi", "reason_code": "COD_NOT_READY",
         "exact_match": True, "pii_leak_detected": False, "forbidden_promise_detected": False,
         "rescued": True, "input_tokens": 100, "output_tokens": 20, "estimated_cost_inr": 0.25,
         "fallback_used": True},
        {"expected_action": "prepaid", "language": "en", "reason_code": "COD_NOT_READY",
         "exact_match": False, "pii_leak_detected": True, "forbidden_promise_detected": True,
         "rescued": False, "input_tokens": 130, "output_tokens": 30, "estimated_cost_inr": 0.5,
         "fallback_used": False},
        {"expected_action": "rto", "language": "en", "reason_code": "CUSTOMER_REFUSED",
         "exact_match": True, "pii_leak_detected": False, "forbidden_promise_detected": False,
         "rescued": False, "input_tokens": 70, "output_tokens": 10, "estimated_cost_inr": 0.25,
         "fallback_used": False},
    ]
    contents = "\n\n".join(json.dumps(row) for row in rows) + "\n"
    artifact.write_text(contents, encoding="utf-8")

    reply = client.get("/api/ops/eval-benchmark")

    assert reply.status_code == 200
    assert reply.json() == {
        "available": True, "total": 3, "matched": 2, "accuracy_pct": pytest.approx(200 / 3),
        "pii_leaks": 1, "forbidden_promises": 1, "rescues": 1, "avg_tokens": 120,
        "cost_per_rescued_inr": 1, "fallbacks_used": 1,
        "by_action": {"prepaid": _accuracy(2, 1), "rto": _accuracy(1, 1)},
        "by_language": {"en": _accuracy(2, 1), "hi": _accuracy(1, 1)},
        "by_reason_code": {"COD_NOT_READY": _accuracy(2, 1), "CUSTOMER_REFUSED": _accuracy(1, 1)},
    }
    assert artifact.read_text(encoding="utf-8") == contents


@pytest.mark.parametrize("contents", [None, "", " \n\n"])
def test_benchmark_is_unavailable_without_results(benchmark, contents):
    client, artifact = benchmark
    if contents is not None:
        artifact.write_text(contents, encoding="utf-8")
    reply = client.get("/api/ops/eval-benchmark")
    assert reply.status_code == 200
    assert reply.json() == {"available": False}

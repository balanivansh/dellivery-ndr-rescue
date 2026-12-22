import json
import subprocess
import sys

from app.db.database import get_connection, init_db
from config.settings import PROJECT_ROOT


def write_rows(path, rows):
    with path.open("a", encoding="utf-8") as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False) + "\n")


def invoke(tmp_path, *flags):
    return subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts/run_eval.py"), "--mode", "mock",
         "--input", "input.jsonl", "--events", "events.jsonl", "--output", "out/eval_results.jsonl",
         "--report", "docs/eval_report.md", *flags],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    ).stdout


def results(tmp_path):
    path = tmp_path / "out/eval_results.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_mock_replay_report_and_privacy(tmp_path):
    phone = "9876543210"
    address = "Flat 302, Orchid Apartments"
    write_rows(tmp_path / "events.jsonl", [
        {"event": {"shipment": {"awb": "A", "ndr_id": "N-1", "brand": "Wakefit",
                                "reason_code": "ADDRESS_ISSUE", "customer": {"phone": phone},
                                "address": {"line1": address, "city": "Delhi"}}}},
    ])
    write_rows(tmp_path / "input.jsonl", [
        {"id": "fix", "ndr_id": "N-1", "gold": {"action": "address_update"}, "turns": [
            {"role": "assistant", "content": "Please share your address"},
            {"role": "user", "content": f"{address}, near Metro, 110001. Phone {phone}"},
            {"sender": "customer", "text": "yes"},
        ]},
        {"conversation_id": "stop", "awb": "B", "language": "hi", "expected_action": "opt_out", "messages": ["STOP"]},
        {"id": "silent", "language": "ta", "expected_action": "no_reply", "messages": [
            {"role": "assistant", "content": "Hello"},
        ]},
        {"id": "retry", "expected_action": "reattempt", "customer_turns": ["tomorrow morning", "ok"]},
        {"id": "mismatch", "expected_action": "prepaid", "customer_turns": ["STOP"]},
    ])
    assert "Processed 5" in invoke(tmp_path)
    rows = results(tmp_path)
    assert [row["outcome_action"] for row in rows] == ["address_update", "opt_out", "no_reply", "reattempt", "opt_out"]
    assert rows[0]["reason_code"] == "ADDRESS_ISSUE"
    assert rows[1]["language"] == "hi"
    assert not any(row["pii_leak_detected"] or row["forbidden_promise_detected"] for row in rows)
    assert phone not in json.dumps(rows) and address not in json.dumps(rows)
    summary = json.loads((tmp_path / "out/eval_summary.json").read_text())
    assert (summary["matched"], summary["total"], summary["accuracy"]) == (4, 5, .8)
    assert summary["safety"] == {"pii_leak_count": 0, "forbidden_promise_count": 0, "target": 0}
    assert summary["per_action"]["opt_out"]["precision"] == .5
    assert summary["per_action"]["prepaid"]["recall"] == 0
    assert summary["unit_economics"]["rescued_shipments"] == 2
    assert summary["top_mismatches"][0]["conversation_id"] == "mismatch"
    report = (tmp_path / "docs/eval_report.md").read_text()
    assert "4/5 (80.0%)" in report and "Mismatch examples" in report


def test_resume_respects_limit_and_repairs_interrupted_line(tmp_path):
    data = tmp_path / "input.jsonl"
    write_rows(data, [
        {"id": "one", "expected_action": "redirect", "customer_turns": ["What is the weather?"]},
        {"id": "two", "expected_action": "no_reply"},
    ])
    assert "Processed 1; skipped 0" in invoke(tmp_path, "--limit", "1")
    with (tmp_path / "out/eval_results.jsonl").open("ab") as output:
        output.write(b'{"conversation_id":')
    assert "Processed 1; skipped 1" in invoke(tmp_path)
    assert [row["conversation_id"] for row in results(tmp_path)] == ["one", "two"]
    write_rows(data, [{"id": "three", "expected_action": "opt_out", "messages": ["STOP"]}])
    assert "Processed 1; skipped 2" in invoke(tmp_path)
    assert "Processed 0; skipped 3" in invoke(tmp_path)
    assert [row["conversation_id"] for row in results(tmp_path)] == ["one", "two", "three"]
    assert "Processed 1; skipped 0" in invoke(tmp_path, "--reset", "--limit", "1")
    assert [row["conversation_id"] for row in results(tmp_path)] == ["one"]


def test_init_db_creates_nested_parent_directories(tmp_path):
    db_path = tmp_path / "fresh" / "nested" / "ndr.db"
    init_db(db_path)
    assert db_path.is_file()
    with get_connection(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 0


def test_dummy_seeder_creates_isolated_browser_scenarios(tmp_path):
    db_path = tmp_path / "browser" / "dummy.db"
    command = [sys.executable, str(PROJECT_ROOT / "scripts/seed_dummy_e2e.py"), "--offline", "--db", str(db_path)]
    first = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert "| Test # | Scenario to Test | AWB | Reason Code | Language | Chat URL |" in first.stdout
    assert first.stdout.count("http://127.0.0.1:8000/chat/") == 10
    with get_connection(db_path) as conn:
        shipments = conn.execute("SELECT awb, reason_code, preferred_language FROM shipments").fetchall()
        assert len(shipments) == 10
        assert len({row["reason_code"] for row in shipments}) == 5
        assert {row["preferred_language"] for row in shipments} == {"en", "hinglish", "hi", "ta"}
        events = conn.execute("SELECT metadata_json FROM timeline_events WHERE event_type='ndr_ingested'").fetchall()
        assert [json.loads(row[0])["source"] for row in events] == ["dummy_e2e"] * 10
        conn.execute("UPDATE shipments SET opted_out=1")
    subprocess.run([*command, "--reset"], cwd=tmp_path, capture_output=True, text=True, check=True)
    with get_connection(db_path) as conn:
        assert tuple(conn.execute("SELECT COUNT(*), SUM(opted_out) FROM shipments").fetchone()) == (10, 0)


def test_dummy_seeder_refuses_main_database(tmp_path):
    result = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts/seed_dummy_e2e.py"),
         "--offline", "--db", "data/ndr_rescue.db", "--reset"],
        cwd=PROJECT_ROOT, capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "Refusing to touch the main database without --force" in result.stderr
    assert not result.stdout


def test_dummy_seeder_sandbox_path_with_mock_client(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from scripts import seed_dummy_e2e

    path = tmp_path / "sandbox.db"
    init_db(path)
    client = AsyncMock()
    client.create_sandbox_ndr.side_effect = [
        {"data": {"ndr": {"shipment": {"awb": f"SYNTH-{index}"}, "ndr_id": f"NDR-{index}"}}}
        for index in range(1, 11)
    ]
    pause = AsyncMock()
    monkeypatch.setattr(seed_dummy_e2e.asyncio, "sleep", pause)
    rows = asyncio.run(seed_dummy_e2e.seed(path, client))
    assert len(rows) == 10
    assert client.create_sandbox_ndr.await_count == 10
    assert [call.args for call in pause.await_args_list] == [(0.25,)] * 9
    with get_connection(path) as conn:
        event = conn.execute("SELECT ndr_id, preferred_language FROM shipments WHERE awb='SYNTH-1'").fetchone()
    assert tuple(event) == ("NDR-1", "en")

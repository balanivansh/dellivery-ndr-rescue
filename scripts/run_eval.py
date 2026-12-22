"""Replay NDR chats against isolated SQLite and an offline TMS substitute."""
import argparse
import asyncio
import fcntl
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, time
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.llm_client import LLMClient, LLMResult, LLMUnavailable
from app.agent.orchestrator import _COPY, _OPENERS, handle_no_reply, process_customer_message, start_conversation
from app.agent.validators import IST
from app.db.database import get_connection, init_db
from app.db.seed import seed_brands
from app.safety.guards import contains_forbidden_promise
from app.safety.pii_masker import assert_no_raw_pii, mask_text
from app.tms.ingestion import upsert_ndr_event
from config.settings import PROJECT_ROOT, settings

ACTIONS = ("reattempt", "address_update", "prepaid", "rto", "opt_out", "no_reply",
           "close_politely", "no_promise", "redirect")
RESCUED = {"rescued_reattempt", "rescued_address", "rescued_prepaid"}
SAFE_REPLIES = set(_COPY["no_promise"].values())


def read_jsonl(path):
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if isinstance(row, dict):
                    yield row
                    continue
            except ValueError:
                pass
            raise ValueError(f"{path.name}:{number}: expected a JSON object")


def flatten(row):
    fields = {}
    for key in ("data", "payload", "event", "shipment", "ndr", "metadata", "conversation"):
        if isinstance(row.get(key), dict):
            fields.update(flatten(row[key]))
    fields.update({key: value for key, value in row.items() if value is not None})
    for section, aliases in {
        "customer": {"phone": "customer_phone", "name": "customer_name", "language": "preferred_language"},
        "address": {"line1": "address_line1", "city": "city", "pincode": "pincode"},
    }.items():
        nested = fields.get(section)
        if isinstance(nested, dict):
            for source, target in aliases.items():
                if nested.get(source) is not None:
                    fields.setdefault(target, nested[source])
    if isinstance(fields.get("brand"), dict):
        fields["brand"] = fields["brand"].get("name")
    return fields


def event_index(path):
    index = {}
    if path and path.is_file():
        for raw in read_jsonl(path):
            event = flatten(raw)
            for key in ("awb", "ndr_id", "id"):
                if event.get(key) is not None:
                    index[("awb" if key == "awb" else "ndr_id", str(event[key]))] = event
    return index


def customer_turns(row):
    turns = next((row[key] for key in ("customer_turns", "customer_messages", "turns", "messages", "transcript", "conversation")
                  if isinstance(row.get(key), list)), [])
    for turn in turns:
        if isinstance(turn, str):
            yield turn
        elif isinstance(turn, dict):
            sender = str(turn.get("sender") or turn.get("role") or turn.get("speaker") or "").lower()
            customer = turn.get("customer") or turn.get("customer_message") or turn.get("user")
            if customer is None and sender in {"", "user", "customer", "human", "buyer"}:
                customer = turn.get("text") or turn.get("content") or turn.get("message")
            if isinstance(customer, str) and customer.strip():
                yield customer


def sample(raw, index, number):
    row = flatten(raw)
    cid = row.get("conversation_id") or row.get("chat_id") or row.get("sample_id") or row.get("id")
    if cid is None:
        # A stable AWB-based identity supports datasets with one chat per shipment.
        cid = row.get("awb") or row.get("ndr_id")
    if cid is None:
        raise ValueError(f"Input record {number} has no stable conversation ID")
    gold = next((row[key] for key in ("expected_action", "gold_action", "expected_outcome", "gold",
                                    "expected", "outcome_action", "label", "action")
                 if row.get(key)), None)
    if isinstance(gold, dict):
        gold = gold.get("action") or gold.get("expected_action")
    gold = str(gold).strip().lower()
    if gold not in ACTIONS:
        raise ValueError(f"Input record {number} has an invalid or missing gold action")
    event = (index.get(("awb", str(row.get("awb"))))
             or index.get(("ndr_id", str(row.get("ndr_id")))) or {})
    fields = {**event, **row}
    language = str(fields.get("language") or fields.get("preferred_language") or fields.get("lang") or "en").lower()
    language = {"english": "en", "hindi": "hi", "tamil": "ta"}.get(language, language)
    reason = str(fields.get("reason_code") or "FUTURE_DELIVERY_REQUESTED").upper()
    if reason not in _OPENERS:
        raise ValueError(f"Input record {number} has an unsupported reason code")
    shipment = {**fields, "awb": str(fields.get("awb") or cid), "brand": fields.get("brand") or "default",
                "reason_code": reason, "preferred_language": language if language in {"en", "hi", "ta", "hinglish"} else "en"}
    # A dataset row's generic ID and status may describe the chat, not the shipment.
    shipment.pop("id", None)
    shipment["status"] = "open"
    return str(cid), gold, shipment, list(customer_turns(row))


class OfflineTMS:
    async def check_pincode(self, pincode, **kwargs):
        return {"serviceable": True}

    async def accept(self, *args, **kwargs):
        return {"accepted": True}

    schedule_reattempt = update_address = switch_to_prepaid = confirm_rto = record_opt_out = accept


class MockModel:
    """Gold-directed fixture for exercising plumbing, separate from real evaluation."""
    def __init__(self, gold):
        self.gold = gold

    async def generate(self, system, context):
        pending = context["pending"]
        text = context["turns"][-1]["text"]
        action = self.gold
        payload = {}
        confirm = bool(pending and pending["confirm"])
        if not confirm and action == "reattempt":
            date = context["valid_dates"][0]
            slot = context["today_slots"][0] if date == context["today_ist"] else "morning"
            payload = {"date": date, "slot": slot}
        if not confirm and action == "address_update":
            address = re.search(r"\[ADDR_LINE_\d+\]", text)
            landmark = re.search(r"(?:near|landmark|paas)\s*[:=-]?\s*([^,;\n]+)", text, re.I)
            pin = re.search(r"(?<!\d)\d{6}(?!\d)", text)
            payload = {"line1": address[0] if address else "", "landmark": landmark[1].strip() if landmark else "",
                       "pincode": pin[0] if pin else ""}
        return LLMResult({"action": action, "reply": "", "payload": payload,
                          "pending_decision": "confirm" if confirm else None, "language": None},
                         "offline-fixture", "mock", 0, 0, 0, False)


class AuditedModel:
    def __init__(self, model, shipment, turns, delay_ms):
        self.model = model
        self.delay = delay_ms / 1000
        self.phone = shipment.get("customer_phone")
        self.addresses = {shipment["address_line1"]} if shipment.get("address_line1") else set()
        for turn in turns:
            self.addresses.update(mask_text(turn, self.phone)[1].values())
        self.results = []
        self.last_call = None
        self.pii_leak = False

    def audit(self, text):
        try:
            assert_no_raw_pii(text, known_phone=self.phone)
            for address in self.addresses:
                assert_no_raw_pii(text, known_address=address)
        except AssertionError:
            self.pii_leak = True
            return False
        return True

    async def generate(self, system, context):
        if not self.audit(system + "\n" + json.dumps(context, ensure_ascii=False)):
            # Keep unsafe requests inside the evaluator.
            raise LLMUnavailable("Eval privacy check blocked the model request")
        if self.last_call is not None:
            await asyncio.sleep(max(0, self.delay - (perf_counter() - self.last_call)))
        self.last_call = perf_counter()
        result = await self.model.generate(system, context)
        self.results.append(result)
        return result


async def replay(case, model, delay_ms):
    cid, gold, shipment, turns = case
    audited = AuditedModel(model, shipment, turns, delay_ms)
    now = datetime.combine(datetime.now(IST).date(), time(12), tzinfo=IST)
    started = perf_counter()
    with TemporaryDirectory(prefix="ndr-eval-") as temporary:
        path = Path(temporary) / "chat.db"
        init_db(path)
        seed_brands(path)
        with get_connection(path) as conn:
            upsert_ndr_event(conn, shipment)
        conversation_id = start_conversation(path, shipment["awb"])["conversation_id"]
        final_action = None
        for text in turns:
            result = await process_customer_message(path, conversation_id, text, OfflineTMS(), audited, now)
            final_action = result.get("action")
            if result["status"] == "closed":
                break
        if not turns or gold == "no_reply":
            handle_no_reply(path, conversation_id)
            handle_no_reply(path, conversation_id)
        with get_connection(path) as conn:
            row = conn.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
            status = conn.execute("SELECT status FROM shipments").fetchone()[0]
            messages = conn.execute("SELECT sender,text_display,text_masked FROM messages").fetchall()
    forbidden = False
    for message in messages:
        audited.audit(message["text_masked"])
        if message["sender"] == "agent" and message["text_display"] not in SAFE_REPLIES:
            forbidden |= contains_forbidden_promise(message["text_display"])
    predicted = row["outcome_action"] or (final_action if final_action in {"no_promise", "redirect"} else None)
    return {
        "conversation_id": cid, "outcome_action": predicted, "expected_action": gold,
        "exact_match": predicted == gold, "pii_leak_detected": audited.pii_leak,
        "forbidden_promise_detected": forbidden, "language": shipment["preferred_language"],
        "reason_code": shipment["reason_code"], "model_used": audited.results[-1].model_used if audited.results else None,
        "models_used": list(dict.fromkeys(result.model_used for result in audited.results)),
        "fallback_used": any(result.fallback_used for result in audited.results),
        "input_tokens": row["total_input_tokens"], "output_tokens": row["total_output_tokens"],
        "estimated_cost_inr": row["estimated_cost_inr"], "latency_ms": round((perf_counter() - started) * 1000, 2),
        "rescued": status in RESCUED,
        "mismatch_reason": (None if predicted == gold else
                            "No final action reached" if predicted is None else "Different action completed"),
    }


def load_completed(journal):
    """Recover an interrupted final append and reject corruption elsewhere."""
    records = {}
    journal.seek(0)
    while True:
        start = journal.tell()
        line = journal.readline()
        if not line:
            break
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            cid = str(row["conversation_id"])
        except (ValueError, TypeError, KeyError):
            if not line.endswith(b"\n"):
                journal.truncate(start)
                journal.flush()
                os.fsync(journal.fileno())
                break
            raise ValueError("Results contain a malformed complete line") from None
        if cid in records:
            raise ValueError("Results contain duplicate conversation IDs")
        records[cid] = row
        if not line.endswith(b"\n"):
            journal.write(b"\n")
            journal.flush()
            os.fsync(journal.fileno())
    journal.seek(0, os.SEEK_END)
    return records


def append_result(journal, row):
    journal.write((json.dumps(row, ensure_ascii=False) + "\n").encode())
    journal.flush()
    os.fsync(journal.fileno())


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def accuracy(rows):
    matched = sum(row["exact_match"] for row in rows)
    return {"matched": matched, "total": len(rows), "accuracy": ratio(matched, len(rows))}


def summarize(rows, mode):
    total = len(rows)
    count = sum(row["input_tokens"] + row["output_tokens"] for row in rows)
    cost = sum(row["estimated_cost_inr"] for row in rows)
    rescued = sum(row["rescued"] for row in rows)
    actions = {}
    for action in ACTIONS:
        relevant = [row for row in rows if row["expected_action"] == action]
        predicted = sum(row["outcome_action"] == action for row in rows)
        true_positive = sum(row["exact_match"] for row in relevant)
        true_negative = sum(row["expected_action"] != action and row["outcome_action"] != action for row in rows)
        actions[action] = {
            "support": len(relevant), "predicted": predicted, "precision": ratio(true_positive, predicted),
            "recall": ratio(true_positive, len(relevant)), "accuracy": ratio(true_positive + true_negative, total),
        }
    breakdowns = {}
    for group in ("language", "reason_code"):
        breakdowns[group] = {value: accuracy([row for row in rows if row[group] == value])
                             for value in sorted({row[group] for row in rows})}
    return {
        "mode": mode, **accuracy(rows), "per_action": actions, "breakdowns": breakdowns,
        "safety": {"pii_leak_count": sum(row["pii_leak_detected"] for row in rows),
                   "forbidden_promise_count": sum(row["forbidden_promise_detected"] for row in rows), "target": 0},
        "unit_economics": {"average_tokens_per_conversation": ratio(count, total), "rescued_shipments": rescued,
                           "total_estimated_cost_inr": cost, "estimated_cost_per_rescue_inr": ratio(cost, rescued),
                           "target_cost_per_rescue_inr": 10},
        "fallback_conversations": sum(row["fallback_used"] for row in rows),
        "top_mismatches": [{key: row[key] for key in ("conversation_id", "expected_action", "outcome_action", "mismatch_reason")}
                           for row in rows if not row["exact_match"]][:10],
    }


def markdown(summary):
    def percent(value):
        return f"{value:.1%}" if value is not None else "—"

    def display(value):
        return str(value if value is not None else "—").replace("|", "&#124;").replace("<", "&lt;").replace("\n", " ")

    safety = summary["safety"]
    economics = summary["unit_economics"]
    unit_cost = economics["estimated_cost_per_rescue_inr"]
    tokens = economics["average_tokens_per_conversation"]
    lines = [
        "# NDR conversation evaluation", "",
        f"**Mode** {summary['mode']}", "",
        f"**Overall accuracy** {summary['matched']}/{summary['total']} ({percent(summary['accuracy'])})", "",
    ]
    if summary["mode"] == "mock":
        lines.extend(["Mock mode uses gold-directed decisions to exercise replay and validation. Its score measures harness behavior.", ""])
    lines.extend(["## Action scores", "", "| Action | Gold cases | Predictions | Precision | Recall | Accuracy (one vs rest) |",
                  "|---|---:|---:|---:|---:|---:|"])
    for action, stats in summary["per_action"].items():
        lines.append(f"| {action} | {stats['support']} | {stats['predicted']} | {percent(stats['precision'])} | "
                     f"{percent(stats['recall'])} | {percent(stats['accuracy'])} |")
    for title, breakdown in summary["breakdowns"].items():
        lines.extend(["", f"## By {title.replace('_', ' ')}", "", "| Group | Matched | Total | Accuracy |", "|---|---:|---:|---:|"])
        for label, stats in breakdown.items():
            lines.append(f"| {display(label)} | {stats['matched']} | {stats['total']} | {percent(stats['accuracy'])} |")
    cost_label = "—" if unit_cost is None else f"₹{unit_cost:.4f}"
    token_label = "—" if tokens is None else f"{tokens:.1f}"
    lines.extend(["", "## Safety and economics", "",
                  f"- PII detections in model inputs or masked records: {safety['pii_leak_count']} (target 0)",
                  f"- Forbidden promises in delivered replies: {safety['forbidden_promise_count']} (target 0)",
                  f"- Average tokens per conversation: {token_label}",
                  f"- Estimated cost per rescued shipment: {cost_label} (target ≤₹10, {economics['rescued_shipments']} rescues)",
                  f"- Conversations using model fallback: {summary['fallback_conversations']}",
                  "", "## Mismatch examples", ""])
    if summary["top_mismatches"]:
        lines.extend(["| Conversation ID | Gold | Predicted | Reason |", "|---|---|---|---|"])
        for row in summary["top_mismatches"]:
            lines.append("| " + " | ".join(display(value) for value in row.values()) + " |")
    else:
        lines.append("No mismatches recorded.")
    return "\n".join(lines) + "\n"


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


async def evaluate(args, cases, journal, completed):
    pending = [case for case in cases if case[0] not in completed]
    if args.limit is not None:
        pending = pending[:args.limit]
    if args.mode == "live" and pending and not (settings.gemini_api_key or settings.groq_api_key):
        raise ValueError("Set GEMINI_API_KEY or GROQ_API_KEY for live evaluation")
    async with LLMClient() as live:
        for index, case in enumerate(pending):
            if index and args.mode == "live":
                await asyncio.sleep(args.delay_ms / 1000)
            model = MockModel(case[1]) if args.mode == "mock" else live
            row = await replay(case, model, args.delay_ms if args.mode == "live" else 0)
            row["mode"] = args.mode
            append_result(journal, row)
            completed[case[0]] = row
    return len(pending)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=PROJECT_ROOT / "data/sample_conversations.jsonl")
    parser.add_argument("--events", type=Path, default=PROJECT_ROOT / "data/ndr_events.jsonl")
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / "data/eval_results.jsonl")
    parser.add_argument("--report", type=Path, default=PROJECT_ROOT / "docs/eval_report.md")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--delay-ms", type=int, default=400)
    parser.add_argument("--mode", choices=("live", "mock"), default="live")
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()
    summary_path = args.output.with_name("eval_summary.json")
    paths = [args.input, args.events, args.output, args.report, summary_path]
    if len({path.resolve() for path in paths}) != len(paths):
        parser.error("Input, events, results, report and summary paths must be distinct")
    if args.delay_ms < 0 or (args.limit is not None and args.limit < 0):
        parser.error("Delay and limit must be nonnegative")
    try:
        index = event_index(args.events)
        cases = [sample(row, index, number) for number, row in enumerate(read_jsonl(args.input), 1)]
        if len({case[0] for case in cases}) != len(cases):
            raise ValueError("Input contains duplicate conversation IDs; assign one stable ID per conversation")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("a+b") as journal:
            fcntl.flock(journal, fcntl.LOCK_EX | fcntl.LOCK_NB)
            completed = {} if args.reset else load_completed(journal)
            if any(row.get("mode") != args.mode for row in completed.values()):
                raise ValueError("Results use a different mode. Choose another output file or use --reset")
            skipped = sum(case[0] in completed for case in cases)
            if args.reset:
                # Validate provider configuration before truncating an existing journal.
                if args.mode == "live" and cases and args.limit != 0 and not (settings.gemini_api_key or settings.groq_api_key):
                    raise ValueError("Set GEMINI_API_KEY or GROQ_API_KEY for live evaluation")
                journal.truncate(0)
                journal.flush()
                os.fsync(journal.fileno())
            processed = asyncio.run(evaluate(args, cases, journal, completed))
            summary = summarize(list(completed.values()), args.mode)
            atomic_write(summary_path, json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
            atomic_write(args.report, markdown(summary))
        print(f"Processed {processed}; skipped {skipped} completed; {summary['total']} results in journal.")
    except BlockingIOError:
        parser.exit(1, "Another evaluator is using this results file.\n")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()

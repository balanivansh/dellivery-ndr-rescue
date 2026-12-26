# Dellivery NDR Rescue

Recover failed delivery attempts through multilingual customer chat, guided Ops intervention and idempotent TMS write-backs. The Ops Console shows which shipments were rescued, how long resolution took, and how much each rescue cost against the ₹10 target.

## Live demo links

| Surface | URL |
| --- | --- |
| Ops Console | [Live Ops](https://dellivery-ndr-rescue-o5x5.onrender.com/ops) |
| Customer chat | [Hinglish address demo](https://dellivery-ndr-rescue-o5x5.onrender.com/chat/DLVSE95B1198) |
| Customer chat | [English takeover demo](https://dellivery-ndr-rescue-o5x5.onrender.com/chat/DLVSE83D61BC) |
| API / DB health | [Health check](https://dellivery-ndr-rescue-o5x5.onrender.com/health) |

The final live evaluation matched **284/300 (94.7%)** overall and **210/220 (95.5%)** on the blind set, with **0 PII leaks**, **0 forbidden promises**, and an estimated **₹0.1268 per rescue**.

## How it works

FastAPI serves the React/Vite console and customer chat from one service. SQLite stores shipments, conversations and timelines. Configuration comes from `config/` and copy from `prompts/`. The TMS client caps requests at 30 RPM per key, retries transient failures and uses deterministic `Idempotency-Key` values for writes. Address changes check pincode serviceability before a write.

The configured model chain uses Gemini 3 Flash Preview, Gemini 3.1 Flash Lite, Groq Qwen 3.8 27B and Groq GPT OSS 120B in order, subject to provider free-tier availability. The privacy shield removes phone numbers and replaces street addresses with tokens. The local workflow can restore an address for an authorized shipment action. Deterministic guards enforce opt-outs, brand policy, prohibited promises, and reattempts from today through three days ahead in IST, excluding Sundays.

## Stakeholder demo

1. Open **Ops Console** and select **Poll TMS Now** with a sandbox key configured.
2. **Ritu · Ops Head** reviews rescue rates, resolution time and cost, then adjusts brand policy.
3. **Fatima · NDR Desk** opens a shipment, enables human takeover and sends a manual reply. Open `/chat/{awb}` in another tab to see it appear on the next refresh. Use **Sync escalations** for an authenticated Sheets webhook or **Export CSV** for the same queue data.
4. **Karan · TMS Admin** checks request and retry telemetry, model fallback usage, idempotency keys and masked transcripts.

The role switcher is demo navigation. Restrict Ops and grading routes to authorized users before hosting customer data.

## Exact grading API

Both POST routes return HTTP 404 when `ENABLE_EVAL_API=false`. Successful requests use these JSON bodies.

| Endpoint | Request | Response |
| --- | --- | --- |
| `POST /api/eval/conversations` | `{"awb":"<awb>","tms_api_key":"<key>"}` | `{"conversation_id":"<id>","messages":[{"text":"<opening message>"}]}` |
| `POST /api/eval/conversations/{conversation_id}/messages` | `{"text":"<message>"}` | `{"messages":[{"text":"<reply>"}]}` or `{"messages":[]}` |

The grading API uses the supplied TMS key and awaits serviceability checks and write-backs before responding.

## Local and Docker quickstart

With Python 3.11+ and Node 20 installed, copy `.env.example` to `.env` and configure the TMS and model provider keys. Sheets settings are optional.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
(cd frontend && npm ci && npm run build)
uvicorn app.main:app --host 127.0.0.1 --port 8000
pytest -v
```

Run tests in a separate terminal with the virtual environment active. The suite has **179 passing tests**. See [frontend setup](frontend/README.md) for the Vite dev server and the Sheets webhook contract.

```sh
docker build -t dellivery-ndr-rescue .
docker run --rm --env-file .env -e DATABASE_PATH=/srv/ndr/data/ndr_rescue.db \
  -v ndr-data:/srv/ndr/data -p 8000:8000 dellivery-ndr-rescue
```

The [Render blueprint](render.yaml) deploys the same container and checks `/health`. The image includes a sanitized eight-shipment snapshot at `data/demo_seed.db`. On startup, the app copies it into an empty live database before serving requests, so a replacement Free-tier container starts with populated dashboards and two open chats. Use persistent storage for live changes that need to survive a replacement.

`DEMO_SEED_DB_PATH` selects the snapshot. Seeding defaults to enabled for the standard live SQLite path outside pytest. Set `AUTO_SEED_DEMO_ON_EMPTY=true` to opt in on a custom database path, or `false` to disable it. A database with shipments takes precedence over the snapshot.

## Seed the live sandbox demo

Start the app with the same sandbox `TMS_API_KEY` as the command and at least one configured LLM key.

```sh
python scripts/seed_demo.py --base-url http://127.0.0.1:8000
```

Use your deployed app URL to create a fresh sandbox batch on Render. Rerunning the same URL and `--batch` label reuses the same eight sandbox shipments. The script verifies live outcomes and audited TMS writes, escalates one no-reply case, and prints the two open chat URLs. To refresh the baked-in snapshot, run the script against a clean local database with automatic seeding disabled, then sanitize the resulting SQLite snapshot before packaging it.

## Bonus features

- **Google Sheets escalation sync** sends Fatima’s queue through an authenticated webhook, with CSV export available from the Ops Desk.
- **300-Chat Benchmark** shows read-only evaluation results in Ritu’s dashboard.
- **Outbound Voice Call Fallback** lets Fatima’s team call an escalated shipment or an open **Customer not reachable** shipment.

### Outbound Voice Call Fallback

Select **Trigger Voice Call** in Fatima’s Ops Desk. Reviewers can use the default `VOICE_PROVIDER=simulator` without Twilio credentials and choose reschedule, return, Ops escalation, or no answer. Reschedule and return require a valid sandbox TMS key and generate audited writes. IVR option 3 escalates the shipment and enables human takeover in the Ops Desk.

For outbound calls, set `VOICE_PROVIDER=twilio`, `PUBLIC_BASE_URL` to the public HTTPS app URL, and configure `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and `TWILIO_FROM_NUMBER`. Set `VOICE_DEMO_TO_NUMBER` to a verified trial destination. The trial-safe Calls API request sends `To`, `From`, and `Url=` pointing to the app’s TwiML endpoint. Status callbacks are disabled by default. The Hindi and Indian English prompts default to `Polly.Kajal-Neural`. Enable `VOICE_VALIDATE_TWILIO_SIGNATURE=true` to verify callbacks. Set `VOICE_ENABLED=false` to disable dialing and callbacks.

Voice reschedules skip Sundays. The TMS payload uses its standard `morning` slot and records the requested 10 AM–2 PM IST window in the scheduling note.

## Run the 300-chat evaluation

Place `sample_conversations.jsonl` in `data/`. The optional `ndr_events.jsonl` supplies shipment fields by AWB or NDR ID. A minimal input record looks like this:

```json
{"conversation_id":"sample-001","awb":"SANDBOX-001","reason_code":"CUSTOMER_NOT_REACHABLE","language":"en","expected_action":"opt_out","messages":[{"role":"user","content":"STOP"}]}
```

```sh
python scripts/run_eval.py --limit 20
python scripts/run_eval.py
```

The second command resumes from the same journal. Live mode uses real model providers, temporary databases and an offline TMS substitute. Use `--mode mock` with a separate `--output` and `--report` to check the replay pipeline without provider traffic. Never use mock scores as model accuracy. Use `--reset` to discard a previous journal. The summary JSON is saved beside the output JSONL.

Ritu’s **300-Chat Benchmark** reads aggregate results from `data/eval_results.jsonl`. The Docker build includes that result journal when present. Set `EVAL_RESULTS_PATH` to serve a different journal from a mounted volume.

[Discovery note](docs/discovery.md) · [Evaluation report](docs/eval_report.md)

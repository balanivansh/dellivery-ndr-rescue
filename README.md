# Dellivery NDR Rescue

Recover failed delivery attempts through multilingual customer chat, guided Ops intervention and idempotent TMS write-backs. The Ops Console shows which shipments were rescued, how long resolution took, and how much each rescue cost against the ₹10 target.

## Demo access

No password is required for the seeded demo. Open `/ops` to switch between **Ritu** (Ops Head), **Fatima** (NDR Desk), and **Karan** (TMS Admin). The root path `/` also opens the Ops Console. Open customer chat at `/chat/{awb}` from a shipment in the NDR Desk or through one of the links below.

| Surface | URL |
| --- | --- |
| Ops Console | [Live Ops](https://dellivery-ndr-rescue-o5x5.onrender.com/ops) |
| Customer chat | [Hinglish address demo](https://dellivery-ndr-rescue-o5x5.onrender.com/chat/DLVSE95B1198) |
| Customer chat | [Hindi no-reply shipment · DLVS8FF5AE3C](https://dellivery-ndr-rescue-o5x5.onrender.com/chat/DLVS8FF5AE3C) |
| Customer chat | [English takeover demo · DLVSE83D61BC](https://dellivery-ndr-rescue-o5x5.onrender.com/chat/DLVSE83D61BC) |
| API / DB health | [Health check](https://dellivery-ndr-rescue-o5x5.onrender.com/health) |

These AWBs come from the bundled snapshot. Their state may change during a live demo. The role switcher changes views. It provides no authentication. Use demo or sandbox data on the public deployment. For automated grading, provide your own TMS sandbox key in the first eval request below.

## Feature status

| Rubric | Status | Behavior and scope |
| --- | --- | --- |
| M1 · Discovery | Complete | The discovery note covers users, the current workflow, scope, measurable pilot targets, and risks. |
| M2 · TMS integration | Implemented | Webhook intake, manual paginated polling, retries with backoff, a 30 RPM cap per key per process, and idempotent writes. |
| M3 · Conversation agent | Prototype | Reason-specific openers, four language modes, confirmed shipment updates, polite closure for abuse, and redirects for unrelated turns. Ops manually triggers the single reminder and the follow-up escalation. |
| M4 · Write-back and timeline | Implemented | Re-attempt, address, and RTO writes are idempotent. The per-shipment timeline orders workflow events by timestamp and ID. The TMS audit summarizes retries. |
| M5 · Ops Console | Prototype | Live filters, transcript, human takeover, and contacted, resolved, rescue-rate, and median-resolution metrics. Roles are demo views without authentication. |
| M6 · Safety | Partial | Python masks phone numbers and street addresses before model calls, guards against forbidden promises, and handles shipment-level STOP. Free-text names are not redacted, and restricted-use SQLite data includes raw chat content and TMS write bodies. |
| G1 · Evaluation and unit economics | Implemented | The 300-chat harness reports exact outcome match, detector findings, and estimated ₹ per rescue. It uses an offline TMS substitute even in live-model mode. |
| G2 · Per-brand policy | Partial | Policy supplies tone to the model, selects the opener language, and restricts write actions. Language switches during the conversation can bypass the brand's allowed-language list. |
| Bonus · Outbound Voice Call Fallback | Implemented | Ops can trigger eligible calls using the default simulator or Twilio with `Polly.Kajal-Neural`. Twilio requires credentials, a public callback URL, and a verified destination on trial accounts. |
| Bonus · Pincode Serviceability Check | Implemented | TMS serviceability is checked before a corrected address is written. |
| Bonus · Native Hindi & Tamil Script Replies | Implemented | Customer chat supports Hindi in Devanagari and Tamil in Tamil script. |

See the [architecture and data model](ARCHITECTURE.md) and the [discovery note](docs/discovery.md).

## Stakeholder demo

1. Open **Ops Console** and select **Poll TMS Now** with a sandbox key configured.
2. **Ritu · Ops Head** reviews rescue rates, resolution time and cost, then adjusts brand policy.
3. **Fatima · NDR Desk** opens a shipment, enables human takeover and sends a manual reply. Open `/chat/{awb}` in another tab to see the chat update. Use **Sync escalations** for an authenticated Sheets webhook or **Export CSV** for the same queue data.
4. **Karan · TMS Admin** checks request and retry telemetry, model fallback usage, idempotency keys and masked transcripts.

The role switcher is demo navigation. Restrict Ops and grading routes to authorized users before hosting customer data.

## Exact grading API

Both POST routes are controlled by `ENABLE_EVAL_API`, which defaults to `true` and is set to `"true"` in [render.yaml](render.yaml). Setting it to `false` makes both routes return HTTP 404.

| Endpoint | Request | Response |
| --- | --- | --- |
| `POST /api/eval/conversations` | `{"awb":"<awb>","tms_api_key":"<key>"}` | `{"conversation_id":"<id>","messages":[{"text":"<opening message>"}]}` |
| `POST /api/eval/conversations/{conversation_id}/messages` | `{"text":"<message>"}` | `{"messages":[{"text":"<reply>"}]}` or `{"messages":[]}` |

The first route uses the supplied sandbox key to look up the NDR by AWB and fetch shipment details when needed. The second route reuses that key and awaits any serviceability check and TMS write-back attempt before responding.

## Local and Docker quickstart

From the repository root with Python 3.11+ and Node 20 installed, copy [`.env.example`](.env.example) to `.env`. Credential and phone fields in the template are blank. Fill in `TMS_API_KEY` for live sandbox reads and writes. Set `GEMINI_API_KEY`, `GROQ_API_KEY`, or both for model turns. The seeded screens can be browsed without keys. Sheets and Twilio credentials are optional.

```sh
python3 -m venv .venv
cp .env.example .env
.venv/bin/python -m pip install -r requirements.txt
(cd frontend && npm ci)
```

Start the backend and frontend in separate terminals from the repository root.

```sh
# Backend
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload

# Frontend in a second terminal
cd frontend
npm run dev
```

Open `http://localhost:5173/ops` or `http://localhost:5173/chat/DLVSE83D61BC`. Vite proxies `/api` and `/health` to port 8000. For a single-service run, build with `(cd frontend && npm run build)` before starting FastAPI, then open `http://127.0.0.1:8000/ops`.

Run `.venv/bin/pytest -v` from the repository root. The suite has **179 passing tests**. See [frontend setup](frontend/README.md) for the Sheets webhook contract.

### Docker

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

1. **Outbound Voice Call Fallback** supports the default `simulator` mode and outbound Twilio calls with `Polly.Kajal-Neural`.
2. **Pincode Serviceability Check** verifies the corrected pincode with the TMS before an address update.
3. **Native Hindi & Tamil Script Replies** use Devanagari for Hindi and Tamil script for Tamil in customer chat.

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

## AI usage log

- **In the product.** The four-tier fallback runs Gemini 3 Flash Preview, Gemini 3.1 Flash Lite, Groq Qwen 3.8 27B, then Groq GPT OSS 120B. The model classifies multilingual intent, extracts entities such as slot and pincode, and generates a contextual reply candidate. The orchestrator selects localized templates for customer-facing replies.
- **Deterministic Python.** The application masks phone and address patterns, handles `STOP`, validates pincode serviceability, normalizes and validates dates and slots, checks for forbidden promises, and executes confirmed TMS writes with idempotency keys. Re-attempts are limited to today through three days ahead in IST, excluding Sundays.
- **Development and verification.** Codex assisted with repository audits, the Ops metric display, and submission documentation. Changes were checked against source and verified with **179 passing pytest tests**. Separately, the recorded 300-conversation live-model eval matched **284/300 (94.7%) overall** and **210/220 (95.5%) on the blind set**, with **0 PII leaks detected by the harness**, **0 forbidden promises detected**, and an estimated **₹0.1268 per rescue**. The harness covers detected phone and address patterns. Free-text name leakage is outside that measure.

[Evaluation report](docs/eval_report.md)

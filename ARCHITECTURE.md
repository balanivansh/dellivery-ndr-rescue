# Dellivery NDR Rescue architecture

FastAPI serves the React application and its APIs in one deployment. SQLite holds the shipment workflow state. The in-process SSE broadcaster tells the browser when to refetch current state from the API.

## Request and data flow

```mermaid
flowchart LR
    TMS["TMS Sandbox"]
    Twilio["Twilio IVR · Polly.Kajal-Neural"]
    subgraph App["FastAPI service"]
        Client["TMS Client · 30 RPM per key<br/>Retries and idempotent writes"]
        Intake["NDR intake<br/>Webhook and paginated polling"]
        Agent["Agent Orchestrator<br/>Safety Guards and Validators"]
        Models["4-tier LLM fallback<br/>Gemini Flash → Gemini Flash Lite → Groq Qwen → Groq GPT OSS"]
        Voice["Outbound Voice Fallback<br/>Simulator and Twilio"]
        Store[("SQLite · shipments, chat, timeline and audits")]
        Events["In-process SSE Event Bus"]
        API["Chat, Ops and Eval APIs"]
    end
    Chat["Customer Chat"]
    Ops["Ops Console"]
    Grader["Grading client"]

    TMS <-->|"Lookups, pincode checks and write-backs"| Client
    TMS -->|"ndr.created webhook"| Intake
    Client -->|"Polled NDRs"| Intake
    Intake -->|"Upsert by AWB"| Store
    Client <-->|"Pincode or confirmed action"| Agent
    Client <-->|"Write audit and cached success"| Store
    Agent <-->|"Masked context and structured decision"| Models
    Agent <-->|"State, messages and timeline"| Store
    API <-->|"Start or advance conversation"| Agent
    API <-->|"Read views and update takeover or policy"| Store
    API <-->|"Trigger, simulate or review calls"| Voice
    Voice <-->|"Eligibility, call state and timeline"| Store
    Voice <-->|"Reschedule or return"| Client
    Voice <-->|"Call creation, TwiML and callbacks"| Twilio
    Store -->|"Invalidations after commit"| Events
    Chat <-->|"Chat snapshot and message"| API
    Ops <-->|"Queue, metrics and desk actions"| API
    Grader <-->|"Conversation and message hooks"| API
    Events -->|"chat_updated"| Chat
    Events -->|"ops_updated"| Ops
```

1. **Intake.** The TMS webhook at `POST /api/webhooks/tms` and the Ops poll at `POST /api/ops/poll-tms` both upsert NDRs by AWB. Eval starts with a sandbox lookup using the grader's key. Opening a chat selects a reason- and language-specific opener. [TMS intake](app/tms/ingestion.py) · [Eval hooks](app/api/eval.py)
2. **Chat and write-back.** The orchestrator masks contact and street-address data it can detect, builds context, and reads a structured model decision. It validates the action and requires confirmation for shipment changes. It uses the TMS client for writes and awaits the result before returning the outcome reply. Retries reuse the same idempotency key. [Orchestrator](app/agent/orchestrator.py) · [TMS client](app/tms/client.py)
3. **Desk and voice.** The desk can pause automated chat through takeover. Voice is triggered from Ops for eligible unreachable or escalated shipments. Simulator inputs use the same action handler as Twilio gathers. Option 3 escalates and enables takeover. After a commit, `GET /api/events/stream` signals clients to fetch the updated records separately. [Voice service](app/services/voice_call.py) · [Database transactions](app/db/database.py) · [SSE](app/api/events.py)

## SQLite data model

The schema lives in [app/db/database.py](app/db/database.py). Connections enable foreign keys and write-ahead logging.

| Table | Key columns and relationships |
| --- | --- |
| `shipments` | `awb` primary key. Stores `ndr_id`, `brand`, `reason_code`, customer and address fields, `status`, `opted_out`, and `human_takeover`. |
| `conversations` | `id` primary key. `awb` references `shipments.awb` and can repeat across conversations. Stores `language`, `state`, pending and outcome JSON, reminder and escalation flags, token totals, cost, and `resolved_at`. Eval conversations persist the supplied sandbox key in `tms_api_key_override` for subsequent turns. |
| `messages` | Integer `id` primary key and required `conversation_id` referencing `conversations.id`. Stores `sender`, raw or customer-visible `text_display`, `text_masked`, language, model, token counts, and creation time. |
| `timeline_events` | Integer `id` primary key, required shipment `awb`, and optional `conversation_id`. Stores event type, summary, metadata JSON, optional idempotency key, and timestamp. Ops orders the timeline by `created_at, id`. |
| `voice_calls` | `id` primary key and required shipment `awb`. Stores provider, provider call SID, locale, status, mapped input and action, action state, TMS idempotency key, schedule date, duration, and estimated cost. |
| `tms_write_audit` | Integer `id` primary key, nullable shipment `awb`, and unique `idempotency_key`. Stores action, raw request and response bodies, HTTP status, attempt count, and success. The client can reuse a successful response by key. |
| `llm_call_audit` | Integer `id` primary key and optional `conversation_id` with `ON DELETE SET NULL`. Stores model tier, provider, model, success or error class, token counts, cost, and latency. |
| `brand_configs` | `brand_name` primary key with tone, allowed actions, allowed languages, and timestamp. The agent looks up the shipment's brand by name and falls back to the `default` row. The relationship has no database foreign key. |

## Engineering trade-offs

| Choice | Trade-off |
| --- | --- |
| SQLite on Render | A bundled snapshot restores an empty database on startup. The current Render blueprint mounts no persistent disk, so container replacement can lose live changes. Postgres would persist shared state across instances and require a persistence migration and managed service. |
| In-process limiter and SSE | The limiter caps requests at 30 RPM per key within one process, and SSE subscribers receive changes published by their process. More workers or replicas would need a shared limiter and event transport. Redis is one option for both. |
| Simulator by default | `VOICE_PROVIDER=simulator` lets reviewers exercise IVR choices without Twilio credentials. Simulator reschedule and return still use the configured TMS sandbox. Twilio adds real calls and requires credentials, reachable callbacks, and a verified trial destination. |
| Regex phone and address masking | Patterns and known shipment fields keep common phone and address forms out of model context. Free-text names remain unmasked to avoid multilingual false positives, and unfamiliar address formats can evade detection. Raw customer-display text, TMS audit bodies, and eval credentials are persisted in SQLite, so the database requires restricted access. |
| Deterministic validation after the LLM | The model proposes a structured decision and Python checks policy, eligibility, confirmation, and forbidden promises before executing writes. This limits what a model decision can do compared with direct tool execution, at the cost of more explicit workflow state and templates. Brand language allowlists apply to openers. Later language switches can bypass them. |

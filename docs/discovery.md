# Discovery note: Dellivery NDR Rescue

**Decision requested.** Approve a five-day build and a four-week operations pilot for automated recovery of non-delivered COD shipments. The pilot should show whether fast, language-aware outreach can recover deliveries before they become returns to origin (RTO), while keeping operations, privacy, and brand promises under control.

## Situation and people

About 18% of cash-on-delivery (COD) orders fail on their first delivery attempt. The 40-person Gurugram NDR desk currently works from spreadsheets and manually calls customers. It reaches only about 35% of them, often after a courier has already marked the shipment RTO. Each RTO costs a brand roughly ₹150–₹200 in two-way freight, and repeated failures contribute to brand churn. The opportunity is therefore both immediate cost recovery and better partner retention.

Ritu Malhotra, Head of Last-Mile Operations, sponsors the pilot and owns its business outcome. Fatima, NDR Desk Lead, will shape desk workflow, escalation, and human takeover for the Gurugram team. Karan, TMS Engineer, will validate event delivery, write-back behavior, serviceability checks, and legacy-system limits. The broader stakeholders are 2,000 D2C brand partners with different communication policies and COD end-customers across India, who need a useful response in a language they understand. These groups should review the first working flows before the pilot expands.

## Pilot outcome and measurement

The four-week pilot has five explicit thresholds: first outreach within 30 minutes of an NDR event in the customer's language; RTO rate reduced from 31% to below 24%; re-attempt success above 70%; median time to resolution below two hours; and unit cost at or below ₹10 per rescued shipment. These measures should be visible by brand, reason code, and language, alongside denominator counts. A rescue should mean a confirmed successful delivery or an operationally accepted recovery outcome, with its definition fixed before reporting. Fatima should review unresolved cases and takeover volume daily, while Ritu receives a weekly trend against the baseline.

## Five-day build boundary

The build covers automated WhatsApp-style web chat in English, Hinglish, native Hindi, and native Tamil. It must handle all five NDR reasons: `ADDRESS_ISSUE`, `COD_NOT_READY`, `CUSTOMER_NOT_REACHABLE`, `CUSTOMER_REFUSED`, and `FUTURE_DELIVERY_REQUESTED`. The opening message must reflect the actual reason; a later-delivery request, for example, must be acknowledged as such. Each shipment needs a timeline of events, messages, decisions, and TMS write-backs so desk agents can understand and take over a case without reconstructing it from spreadsheets.

TMS integration needs a poller plus webhook ingestion, a 30-request-per-minute ceiling, retries for transient server errors, idempotent write-backs, and a pincode serviceability check before scheduling. Re-attempt dates should be restricted to today through three days ahead in IST, never on Sunday, with morning, afternoon, or evening slots. A role-based Ops Console should show live cases, enable human takeover, and expose pilot metrics. Per-brand configuration should control tone, permitted actions, and languages. A 300-chat evaluation harness should exercise normal, ambiguous, multilingual, and safety-sensitive paths before release.

The customer experience must offer a clear `STOP` opt-out and avoid unauthorized refund, discount, or free-delivery promises. Phone numbers and street addresses must be masked before any LLM request and excluded from AI logs. Address corrections can be collected in the customer channel, but the AI-facing representation must be stripped of street-level detail. Brand-specific restrictions and final TMS eligibility checks must be enforced by deterministic code, rather than left to a model's interpretation.

## Exclusions and delivery sequence

The pilot does not modify courier apps, integrate brand ERP systems, process refunds, or complete real WhatsApp Business API template approval. The customer channel is a simulated WhatsApp-style web chat. Outbound voice calls are deferred to a post-base stretch phase. These exclusions keep the five-day build focused on a measurable rescue loop without depending on external approval cycles.

Foundation work establishes configuration, prompts, database records, and a health check. The next increments can then add TMS intake and write-back, conversation and safety logic, evaluation and operations workflows, and the web interface. Before live traffic, Karan should verify write idempotency against TMS behavior, Fatima should accept takeover and escalation flows, and Ritu should approve the pilot dashboard definitions. The first cohort can be narrowed by brand or reason if throughput, data quality, or quota is uncertain.

## Principal risks and controls

Legacy TMS instability could delay updates or double-book a re-attempt. A rate limiter, `Idempotency-Key` on every write, retries on `5xx`, and a poller backup to webhooks reduce this risk; the timeline and write audit make failures visible. Legal exposure from customer data is the highest trust risk, so a pre-LLM masking shield must block phone numbers and street addresses before prompts or AI logs are created. Brand-damaging promises require deterministic policy guardrails and safe responses, with human escalation where policy is unclear. Quota exhaustion or model latency should be contained by one AI call per turn and a four-tier Gemini-to-Groq fallback chain. Production token rates in configuration are planning estimates for the unit-cost metric, not a guarantee of free capacity. The pilot should track fallback rate, latency, and actual spend so operators can react before customer response times or the ₹10 target deteriorate.
